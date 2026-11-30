"""Helpers for resolving the session a repository operation should use.

SQLAlchemy sessions are **not** safe for concurrent use. The retrieval
layer runs several branches concurrently (``asyncio.gather``), so every
read that can happen inside a branch must use its own session.

Repositories therefore accept an optional ``session_factory``. When one
is supplied, read operations open a short-lived session of their own;
when it is not, they use the session they were constructed with (the
write path, where the transaction boundary is owned by the caller).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.async_session import SessionFactory


@asynccontextmanager
async def resolve_session(
    db: AsyncSession | None,
    session_factory: SessionFactory | None,
) -> AsyncIterator[AsyncSession]:
    """Yield the session to use for one repository operation.

    Prefers a freshly opened session when a factory is available, and
    falls back to the ambient session otherwise.
    """
    if session_factory is not None:
        session = session_factory()
        try:
            yield session
        finally:
            await session.close()
        return
    if db is None:
        raise RuntimeError("no session available: neither db nor session_factory was provided")
    yield db


__all__ = ["resolve_session"]
