"""Shared fixtures for the test suite.

The integration tests need a **real PostgreSQL** database: the
defects they guard (silent data loss on commit, a permanently locked
knowledge base, cross-version data leaks) only reproduce when the
actual transaction, row-lock and constraint semantics of PostgreSQL
are in play. A mocked session cannot reproduce them.

The fixture is therefore opt-in:

* It is skipped when ``TEST_DATABASE_URL`` is not set, or when the
  database cannot be reached. The unit tests keep running everywhere.
* It creates a **dedicated schema** per test session and drops it
  afterwards, so a test run never touches the development database.

Set the environment variable to enable it::

    TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/rag_center
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, TypeVar

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# The database URL used by the integration tests. It is deliberately a
# *separate* variable from ``DATABASE_URL`` so a test run can never
# touch a production database by accident.
TEST_DATABASE_URL_ENV = "TEST_DATABASE_URL"

T = TypeVar("T")


def _test_database_url() -> str | None:
    value = os.environ.get(TEST_DATABASE_URL_ENV, "").strip()
    if not value:
        return None
    if value.startswith("postgresql://"):
        return "postgresql+psycopg://" + value[len("postgresql://") :]
    if value.startswith("postgres://"):
        return "postgresql+psycopg://" + value[len("postgres://") :]
    return value


@pytest.fixture(scope="session")
def integration_database_url() -> str:
    """The URL of the database used by the integration tests.

    The test is skipped — not failed — when the database is not
    configured or not reachable. That keeps the unit suite runnable
    on a machine without PostgreSQL while still giving the CI (and a
    developer with a database) the full coverage.
    """
    url = _test_database_url()
    if url is None:
        if os.getenv("REQUIRE_INTEGRATION_DB") == "1":
            pytest.fail("TEST_DATABASE_URL is required for the integration test job")
        pytest.skip(
            f"{TEST_DATABASE_URL_ENV} is not set; skipping the PostgreSQL integration tests"
        )
    return url


def _create_all(connection) -> None:
    """Create every application table in the current schema."""
    # Importing the models registers them on ``Base.metadata``.
    import app.models.api_key
    import app.models.chunk
    import app.models.chunk_relation
    import app.models.document
    import app.models.index_version
    import app.models.knowledge_base
    import app.models.outbox_event
    import app.models.research_task
    import app.models.tenant  # noqa: F401
    from app.db.base import Base

    Base.metadata.create_all(bind=connection)


@pytest.fixture(scope="session")
def integration_schema(integration_database_url: str) -> Iterator[str]:
    """Create a dedicated schema for the test session.

    Every table of the application is created inside this schema, so
    the tests never write to the ``public`` schema and never see the
    development data. The schema is dropped on teardown.

    Two details matter here:

    * ``schema_translate_map`` is used to place the tables. Setting
      ``search_path`` alone is not enough: SQLAlchemy emits
      unqualified table names, and without the translation map the
      tables would be created in ``public`` — the very schema the
      development data lives in.
    * ``public`` stays on the ``search_path`` because the ``vector``
      extension type lives there. A schema without it cannot create
      the ``chunks.embedding`` column at all.
    """
    schema = f"test_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(
        integration_database_url,
        poolclass=NullPool,
        future=True,
    )

    async def _create() -> None:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
            scoped = await conn.execution_options(schema_translate_map={None: schema})
            await scoped.run_sync(_create_all)

    async def _drop() -> None:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))

    try:
        asyncio.run(_create())
    except Exception as exc:
        asyncio.run(engine.dispose())
        if os.getenv("REQUIRE_INTEGRATION_DB") == "1":
            raise
        pytest.skip(f"cannot reach the integration database: {exc}")

    yield schema

    try:
        asyncio.run(_drop())
    finally:
        asyncio.run(engine.dispose())


@dataclass
class IntegrationContext:
    """The handle an integration test uses to talk to the database.

    ``db`` is an :class:`AsyncSession` bound to the isolated test
    schema. ``run`` executes a coroutine **on the same event loop**
    that owns the session.

    Keeping both on one loop is not a stylistic choice: a SQLAlchemy
    session binds its connection to the loop that created it, and
    closing it from a different loop raises ``RuntimeError``. The
    project does not depend on ``pytest-asyncio``, so the tests drive
    their coroutines explicitly through :meth:`run`.
    """

    db: AsyncSession
    run: Callable[[Coroutine[Any, Any, T]], T]


@asynccontextmanager
async def _session_scope(
    url: str, schema: str
) -> AsyncIterator[AsyncSession]:
    """Open a session bound to the isolated test schema."""
    engine = create_async_engine(
        url,
        future=True,
        connect_args={"options": f"-c search_path={schema},public"},
    )
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    try:
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest.fixture
def integration(
    integration_database_url: str,
    integration_schema: str,
) -> Iterator[IntegrationContext]:
    """An :class:`IntegrationContext` bound to the isolated test schema.

    The session is rolled back when the test finishes, so the tests
    stay independent of each other even though they share one schema.
    """
    runner = asyncio.Runner()

    # The async context manager is entered *and* exited on the runner's
    # loop, so the session never leaves its event loop.
    manager = _session_scope(integration_database_url, integration_schema)
    session = runner.run(manager.__aenter__())
    context = IntegrationContext(db=session, run=runner.run)
    try:
        yield context
    finally:
        try:
            runner.run(manager.__aexit__(None, None, None))
        finally:
            runner.close()
