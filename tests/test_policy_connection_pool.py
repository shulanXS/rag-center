"""Exercise service transactions on a real PostgreSQL backend."""

import asyncio
import os

import pytest

from app.core.config import settings
from app.policy.storage import close_service_pool, one, open_service_pool, transaction


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="requires TEST_DATABASE_URL")
def test_service_pool_bounds_and_rolls_back(monkeypatch):
    monkeypatch.setattr(settings, "database_url", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setattr(settings, "db_pool_size", 1)

    async def checkout():
        async with transaction() as db:
            row = await one(
                db, "SELECT pg_backend_pid() AS pid, count(*) AS rows FROM pool_rollback_probe"
            )
            await db.execute("SELECT pg_sleep(0.01)")
            return row

    async def exercise():
        await open_service_pool("policy-test")
        try:
            async with transaction() as db:
                await db.execute("CREATE TEMP TABLE pool_rollback_probe (n int)")
                backend = (await one(db, "SELECT pg_backend_pid() AS pid"))["pid"]
            with pytest.raises(ValueError, match="rollback"):
                async with transaction() as db:
                    await db.execute("INSERT INTO pool_rollback_probe VALUES (1)")
                    raise ValueError("rollback")
            assert (
                await asyncio.gather(*(checkout() for _ in range(6)))
                == [{"pid": backend, "rows": 0}] * 6
            )
        finally:
            await close_service_pool()

    asyncio.run(exercise())
