"""Synchronous database engine.

Retained for Alembic migrations and for the scripts that have not been
migrated to the async stack yet. The API and the Celery workers use
:mod:`app.db.async_session` instead.

Both engines point at the same database and share the same pool
configuration, so behaviour is identical no matter which one is used.
"""

from collections.abc import Generator

from pgvector.psycopg import register_vector
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings

engine = create_engine(
    settings.database_url,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout_seconds,
    pool_recycle=settings.db_pool_recycle_seconds,
    pool_pre_ping=settings.db_pool_pre_ping,
    echo=settings.db_echo,
    future=True,
)


@event.listens_for(engine, "connect")
def register_pgvector(dbapi_connection, _connection_record) -> None:
    register_vector(dbapi_connection)


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
