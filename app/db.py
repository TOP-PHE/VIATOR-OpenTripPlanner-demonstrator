"""Database engine + session factory.

Models live in `app.models`. Schema management is owned by Alembic
(`alembic upgrade head`), not by `Base.metadata.create_all()` — this avoids
drift between the ORM definition and the migrations of record.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from .settings import Settings, settings


def engine_options(config: Settings) -> dict[str, Any]:
    """The pool and connection arguments of the engine, from the settings.

    `pool_pre_ping` drops a connection postgres closed (a restart) before a
    request gets it. `application_name` names the process's connections on the
    server, so `pg_stat_activity` and `pg_stat_statements` tell web from worker.
    """
    return {
        "future": True,
        "pool_pre_ping": True,
        "pool_size": config.db_pool_size,
        "max_overflow": config.db_max_overflow,
        "pool_timeout": config.db_pool_timeout_seconds,
        "connect_args": {"application_name": config.db_application_name},
    }


engine = create_engine(settings.database_url, **engine_options(settings))

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    future=True,
)


def get_db() -> Iterator[Session]:
    """FastAPI dependency: yields a SQLAlchemy session and ensures it's closed."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
