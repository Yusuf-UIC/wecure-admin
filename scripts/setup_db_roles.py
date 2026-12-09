"""Create the least-privilege database role the portals run as in production.

The owner role (from docker-compose / your DBA) owns the schema and runs migrations. The app role can only
read and write rows: it cannot create, alter or drop tables, cannot change or delete audit history, and
cannot touch other databases.

    set WCG_APP_DB_PASSWORD=<long random password>
    .venv\\Scripts\\python -m scripts.setup_db_roles

Uses WCG_MIGRATION_DATABASE_URL (or WCG_DATABASE_URL) as the owner connection. Then run the apps with
    WCG_MIGRATION_DATABASE_URL=postgresql+psycopg://<owner>:<owner pw>@host/db   (migrations at startup)
    WCG_DATABASE_URL=postgresql+psycopg://wcg_app:<app pw>@host/db              (everything else)
Safe to run again after new migrations (it re-applies the grants).
"""
import os
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app import config
from app.migrate import upgrade_db


def main() -> int:
    owner_url = config.MIGRATION_DATABASE_URL or config.DATABASE_URL
    if not owner_url.startswith("postgresql"):
        print("This script is for PostgreSQL.")
        return 2
    role = os.getenv("WCG_APP_DB_USER", "wcg_app")
    password = os.getenv("WCG_APP_DB_PASSWORD", "")
    if len(password) < 16:
        print("Set WCG_APP_DB_PASSWORD to a random password of at least 16 characters.")
        return 2
    if not role.replace("_", "").isalnum():
        print("WCG_APP_DB_USER may only contain letters, digits and underscores.")
        return 2
    upgrade_db()  # tables must exist before they can be granted
    url = make_url(owner_url)
    owner, dbname = url.username, url.database
    engine = create_engine(owner_url, hide_parameters=True)
    with engine.begin() as c:
        quoted_pw = c.exec_driver_sql("SELECT quote_literal(%s)", (password,)).scalar()
        exists = c.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).scalar()
        verb = "ALTER" if exists else "CREATE"
        c.exec_driver_sql(f'{verb} ROLE "{role}" LOGIN PASSWORD {quoted_pw} '
                          "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS")
        for sql in [
            f'REVOKE ALL ON DATABASE "{dbname}" FROM PUBLIC',
            f'GRANT CONNECT ON DATABASE "{dbname}" TO "{role}"',
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
            f'GRANT USAGE ON SCHEMA public TO "{role}"',
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}"',
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}"',
            # Audit history: append and read only. Schema version: read only.
            f'REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM "{role}"',
            f'REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON alembic_version FROM "{role}"',
            # Tables created by future migrations get the same row-level rights automatically.
            f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner}" IN SCHEMA public '
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO "{role}"',
            f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner}" IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO "{role}"',
        ]:
            c.exec_driver_sql(sql)
    print(f'Role "{role}" is ready with row-level rights only on database "{dbname}".')
    return 0


if __name__ == "__main__":
    sys.exit(main())
