from sqlalchemy import String, create_engine, event, inspect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from . import config

_sqlite = config.DATABASE_URL.startswith("sqlite")
# PostgreSQL guard rails: no query may run longer than 60 s and no transaction may sit idle holding locks,
# and the connection is labelled so it is easy to spot in pg_stat_activity.
_PG_ARGS = {"options": "-c statement_timeout=60000 -c idle_in_transaction_session_timeout=120000",
            "application_name": "wcg-portal"}
engine = create_engine(
    config.DATABASE_URL,
    connect_args={"check_same_thread": False} if _sqlite else _PG_ARGS,
    pool_pre_ping=not _sqlite,  # drop dead connections after a database restart
    hide_parameters=True,  # never write query values (patient data) into error logs
)
SessionLocal = sessionmaker(bind=engine)


def migration_engine():
    """Engine with schema rights for migrations: WCG_MIGRATION_DATABASE_URL when set (so the app itself can
    run as a least-privilege role), otherwise the app's own engine."""
    if config.MIGRATION_DATABASE_URL and config.MIGRATION_DATABASE_URL != config.DATABASE_URL:
        return create_engine(config.MIGRATION_DATABASE_URL, hide_parameters=True)
    return engine


class Base(DeclarativeBase):
    pass


@event.listens_for(Session, "before_flush")
def _fit_strings(session, flush_context, instances):
    """PostgreSQL enforces VARCHAR lengths (SQLite never did). Trim over-long text to the column size
    so a long form value is stored, as before, instead of failing the whole request."""
    for obj in list(session.new) + list(session.dirty):
        mapper = inspect(obj).mapper
        for col in mapper.columns:
            if isinstance(col.type, String) and col.type.length:
                attr = mapper.get_property_by_column(col).key
                value = getattr(obj, attr, None)
                if isinstance(value, str) and len(value) > col.type.length:
                    setattr(obj, attr, value[: col.type.length])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
