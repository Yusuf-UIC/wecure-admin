r"""Copy all data from the old SQLite database into PostgreSQL, keeping every id.

    .venv\Scripts\python scripts\sqlite_to_postgres.py [path\to\wcg.db]

The PostgreSQL database (WCG_DATABASE_URL) must be empty: run it before the first start on PostgreSQL,
or after `docker compose down -v`. The schema is created through the Alembic migrations first.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, func, select, text  # noqa: E402

from app import config  # noqa: E402
from app import models  # noqa: E402,F401
from app.db import Base, engine as pg  # noqa: E402
from app.migrate import upgrade_db  # noqa: E402


def main() -> None:
    src_path = Path(sys.argv[1] if len(sys.argv) > 1 else config.DATA_DIR / "wcg.db")
    if not src_path.exists():
        sys.exit(f"SQLite file not found: {src_path}")
    if pg.dialect.name != "postgresql":
        sys.exit("WCG_DATABASE_URL must point at PostgreSQL.")
    upgrade_db()
    src = create_engine(f"sqlite:///{src_path.as_posix()}")
    with pg.begin() as dst:
        if dst.scalar(select(func.count()).select_from(models.User.__table__)):
            sys.exit("PostgreSQL already has data - refusing to overwrite. Use an empty database.")
        with src.connect() as s:
            for table in Base.metadata.sorted_tables:  # parents before children
                rows = [dict(r._mapping) for r in s.execute(select(table))]
                if rows:
                    dst.execute(table.insert(), rows)
                print(f"{table.name:22} {len(rows):6} rows")
        # Move each id sequence past the copied ids so new rows don't collide.
        for table in Base.metadata.sorted_tables:
            if "id" in table.c and table.c.id.autoincrement:
                dst.execute(text(
                    f"SELECT setval(pg_get_serial_sequence('{table.name}', 'id'), "
                    f"COALESCE((SELECT MAX(id) FROM {table.name}), 0) + 1, false)"))
    print("Done. Uploaded files stay in", config.UPLOAD_DIR)


if __name__ == "__main__":
    main()
