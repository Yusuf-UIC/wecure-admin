"""Bring the database schema up to date with Alembic (run at startup and from the CLI)."""
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from . import config
from .db import migration_engine


def alembic_config() -> Config:
    cfg = Config(str(config.BASE_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(config.BASE_DIR / "migrations"))
    cfg.attributes["configure_logger"] = False  # keep uvicorn's logging as it is
    return cfg


def upgrade_db() -> None:
    cfg = alembic_config()
    engine = migration_engine()
    cfg.attributes["engine"] = engine
    tables = set(inspect(engine).get_table_names())
    if "alembic_version" not in tables and "cases" in tables:
        # A database created before migrations existed (Base.metadata.create_all): adopt it as-is.
        command.stamp(cfg, "head")
    command.upgrade(cfg, "head")


if __name__ == "__main__":
    upgrade_db()
    print("Database schema is up to date.")
