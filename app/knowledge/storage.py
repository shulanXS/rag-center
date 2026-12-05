"""Connection pools and transactions for API requests and the index publisher."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field
from pydantic_settings import BaseSettings


class DatabaseSettings(BaseSettings):
    database_url: str = (
        "postgresql+psycopg://postgres:synthetic-local-only@127.0.0.1:18967/knowledge"
    )
    db_pool_size: int = Field(default=10, ge=1, le=200)
    db_pool_timeout_seconds: int = Field(default=30, ge=1)


settings = DatabaseSettings()

# Each event loop owns its pool.
_pools: dict[asyncio.AbstractEventLoop, AsyncConnectionPool] = {}


def database_dsn():
    return settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)


async def open_service_pool(application_name):
    loop = asyncio.get_running_loop()
    if loop in _pools:
        return
    pool = AsyncConnectionPool(
        database_dsn(),
        kwargs={"row_factory": dict_row, "application_name": application_name},
        open=False,
        min_size=1,
        max_size=settings.db_pool_size,
        timeout=settings.db_pool_timeout_seconds,
        check=AsyncConnectionPool.check_connection,
    )
    try:
        await pool.open(wait=True, timeout=settings.db_pool_timeout_seconds)
    except BaseException:
        await pool.close()
        raise
    _pools[loop] = pool


async def close_service_pool():
    pool = _pools.pop(asyncio.get_running_loop(), None)
    if pool is not None:
        await pool.close()


@asynccontextmanager
async def transaction():
    pool = _pools.get(asyncio.get_running_loop())
    if pool is not None:
        async with pool.connection() as conn:
            yield conn
    else:
        # One-shot administrative commands have no service lifespan.
        async with await psycopg.AsyncConnection.connect(
            database_dsn(), row_factory=dict_row
        ) as conn:
            yield conn


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


async def one(db, query, args=()):
    return await (await db.execute(query, args)).fetchone()


async def rows(db, query, args=()):
    return await (await db.execute(query, args)).fetchall()
