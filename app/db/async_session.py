"""Asynchronous database engine and session factory.

The synchronous engine in :mod:`app.db.session` is retained for Alembic
migrations and for the handful of scripts that have not been migrated
yet. Everything on the request path uses this module.

The async engine points at the **same database** as the sync engine —
there is one source of truth, only two ways to reach it.

The session factory (:data:`AsyncSessionLocal`) is also the unit of
concurrency for the retrieval layer: every concurrent branch of a
retrieval opens its **own** session through the factory. SQLAlchemy
sessions are explicitly not safe for concurrent use, so sharing one
session across ``asyncio.gather`` branches would corrupt the
transaction state.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable

from pgvector.psycopg import register_vector_async
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.util import await_only

from app.core.config import settings


def _async_database_url() -> str:
    """Derive the async driver URL from the configured sync URL."""
    url = settings.database_url
    if "+asyncpg" in url:
        return url.replace("+asyncpg", "")
    if url.startswith("postgresql+psycopg://"):
        # psycopg 3 supports both sync and async under the same
        # driver name; SQLAlchemy selects the async dialect when the
        # engine is created with create_async_engine.
        return url
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    return url


async_engine: AsyncEngine = create_async_engine(
    _async_database_url(),
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout_seconds,
    pool_recycle=settings.db_pool_recycle_seconds,
    pool_pre_ping=settings.db_pool_pre_ping,
    echo=settings.db_echo,
    future=True,
)


@event.listens_for(async_engine.sync_engine, "connect")
def register_pgvector_async(dbapi_connection, _connection_record) -> None:
    """Register the pgvector type on every new async connection.

    ``register_vector_async`` is a coroutine function, so calling it
    without awaiting it did nothing except emit a
    ``RuntimeWarning: coroutine ... was never awaited``. The ``vector``
    type was therefore never registered on the async connections, and
    PostgreSQL returned the column as a plain string instead of a
    parsed vector.

    The registration itself is I/O (it queries the system catalog for
    the type OIDs), so it cannot be performed synchronously. The
    ``connect`` event is a *synchronous* callback that nevertheless runs
    inside SQLAlchemy's greenlet context, which is exactly what
    :func:`sqlalchemy.util.await_only` is for: it suspends the
    greenlet and lets the event loop await the coroutine.
    """
    raw_connection = getattr(dbapi_connection, "_connection", None)
    if raw_connection is None:  # pragma: no cover - defensive
        return
    await_only(register_vector_async(raw_connection))


AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
)

#: A callable that hands out a brand new :class:`AsyncSession`.
#:
#: This is the contract the retrieval layer depends on: one factory
#: call per concurrent branch guarantees that no two branches ever share
#: a session.
SessionFactory = Callable[[], AsyncSession]


def get_session_factory() -> SessionFactory:
    """Return the process-wide session factory."""

    def _factory() -> AsyncSession:
        return AsyncSessionLocal()

    return _factory


async def get_async_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency that yields an ``AsyncSession``.

    The session is closed when the request finishes. A rollback on
    exit makes sure a failed request never leaves a poisoned
    transaction in the pool.
    """
    session = AsyncSessionLocal()
    try:
        yield session
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


__all__ = [
    "AsyncSessionLocal",
    "SessionFactory",
    "async_engine",
    "get_async_db",
    "get_session_factory",
]
