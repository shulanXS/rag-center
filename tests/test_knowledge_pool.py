"""Exercise service transactions on a real PostgreSQL backend."""

import asyncio
import os

import pytest

from app.knowledge.storage import close_service_pool, one, open_service_pool, settings, transaction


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
        await open_service_pool("knowledge-test")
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


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="requires TEST_DATABASE_URL")
def test_logout_revokes_current_and_pre_cutover_sessions(monkeypatch):
    import secrets

    import httpx

    from app.knowledge import auth, index
    from app.knowledge.api import app
    from app.knowledge.storage import digest

    monkeypatch.setattr(settings, "database_url", os.environ["TEST_DATABASE_URL"])
    old, new = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    subject = "34000000-0000-4000-8000-000000000001"

    async def seed():
        await index.init()
        async with transaction() as db:
            for token in [old, new]:
                await db.execute(
                    "INSERT INTO policy.session VALUES(%s,%s,now()+interval '1 hour')",
                    (digest(token), subject),
                )

    async def exercise():
        await seed()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=auth.PUBLIC
            ) as client,
        ):
            client.cookies.set("policy_session", old)
            assert (await client.get("/api/me")).status_code == 200
            client.cookies.set("knowledge_session", new)
            response = await client.post("/auth/logout", headers={"Origin": auth.PUBLIC})
            assert response.status_code == 303
            assert all("policy_session=" not in c for c in response.headers.get_list("set-cookie"))
            client.cookies.clear()
            for name, token in [("policy_session", old), ("knowledge_session", new)]:
                response = await client.get("/api/me", headers={"Cookie": f"{name}={token}"})
                assert response.status_code == 401

    asyncio.run(exercise())
