"""Alembic environment. The database URL always comes from app.config (WCG_DATABASE_URL / .env)."""
from logging.config import fileConfig

from alembic import context

from app import config as app_config
from app import models  # noqa: F401  - registers every table on Base.metadata
from app.db import Base, migration_engine

config = context.config
# Only configure logging when run from the alembic CLI, not when the app runs migrations at startup.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(url=app_config.MIGRATION_DATABASE_URL or app_config.DATABASE_URL, target_metadata=target_metadata, literal_binds=True,
                      dialect_opts={"paramstyle": "named"}, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = config.attributes.get("engine") or migration_engine()
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True,
                          render_as_batch=connection.dialect.name == "sqlite")
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
