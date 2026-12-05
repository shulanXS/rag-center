"""Authoritative employee, library and revision lookups for the single-enterprise pilot."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from hashlib import sha256

import psycopg
from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.core.config import settings

from . import runtime

TENANT = os.getenv(
    "POLICY_TENANT", "policy-pilot" if os.getenv("POLICY_PROFILE") == "demo" else "enterprise"
)


# API lifespan and each Celery child own the pool used on their event loop.
_pools: dict[asyncio.AbstractEventLoop, AsyncConnectionPool] = {}


def _dsn():
    return settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)


async def open_service_pool(application_name):
    loop = asyncio.get_running_loop()
    if loop in _pools:
        return
    pool = AsyncConnectionPool(
        _dsn(),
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
        async with await psycopg.AsyncConnection.connect(_dsn(), row_factory=dict_row) as conn:
            yield conn


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


async def one(db, query, args=()):
    return await (await db.execute(query, args)).fetchone()


async def rows(db, query, args=()):
    return await (await db.execute(query, args)).fetchall()


async def libraries(db, subject):
    return await rows(
        db,
        """
        SELECT l.*, k.name, k.active_index_version FROM policy.library l
        JOIN knowledge_bases k ON k.id=l.kb_id
        JOIN policy.membership m ON m.group_name=l.group_name
        JOIN policy.employee e ON e.subject=m.subject
        WHERE e.active AND e.subject=%s AND k.tenant_id=%s ORDER BY l.kb_id
    """,
        (subject, TENANT),
    )


def effective_bounds(day: date):
    """The handbook requires visibility on the business date and when access is requested."""
    if runtime.handbook_demo():
        today = datetime.now(UTC).date()
        return min(day, today), max(day, today)
    return day, day


async def sections(db, subject, day: date, *, chunk_ids=None, revision_ids=None, policy_code=None):
    """Return canonical PG text only, with every join constrained to its owning library."""
    filters = [
        (
            "(r.audience='全员' OR (r.audience='HR' AND EXISTS "
            "(SELECT 1 FROM policy.membership a WHERE a.subject=e.subject AND a.group_name='hr')))"
        )
    ]
    args = [subject, TENANT, *effective_bounds(day)]
    if policy_code is not None:
        filters.append("r.policy_code=%s AND s.rule->>'topic'='exception'")
        args.append(policy_code)
    chunk_join = ""
    chunk_id = "NULL::text"
    if chunk_ids is not None:
        chunk_id = "c.id"
        chunk_join = """ JOIN chunks c ON c.document_id=r.id AND c.kb_id=k.id
            AND c.tenant_id=k.tenant_id AND c.section_id=s.section_id
            AND c.index_version=k.active_index_version """
        filters.append("c.id=ANY(%s)")
        args.append(list(chunk_ids))
    if revision_ids is not None:
        filters.append("r.id=ANY(%s)")
        args.append(list(revision_ids))
    where = "".join(" AND " + f for f in filters)
    return await rows(
        db,
        f"""
        SELECT {chunk_id} AS chunk_id, s.body AS content, s.rule, s.section_id, s.heading, d.title, r.id AS revision_id,
               r.kb_id, r.policy_code, r.audience, r.source, r.effective_from,
               r.effective_until, l.destinations
        FROM policy.revision r JOIN policy.library l ON l.kb_id=r.kb_id
        JOIN policy.membership m ON m.group_name=l.group_name
        JOIN policy.employee e ON e.subject=m.subject
        JOIN knowledge_bases k ON k.id=r.kb_id
        JOIN documents d ON d.id=r.id AND d.kb_id=k.id AND d.tenant_id=k.tenant_id
        JOIN policy.section s ON s.revision_id=r.id {chunk_join}
        WHERE e.subject=%s AND e.active AND k.tenant_id=%s AND r.state='published'
          AND r.effective_from<=%s AND (r.effective_until IS NULL OR r.effective_until>%s)
    """
        + where
        + " ORDER BY r.id,s.ordinal",
        args,
    )


async def validate_inputs(db, subject, day, inputs):
    employee = await one(
        db, "SELECT subject FROM policy.employee WHERE subject=%s AND active FOR SHARE", (subject,)
    )
    if not employee:
        raise HTTPException(403)
    if inputs:
        await rows(
            db,
            "SELECT id FROM policy.revision WHERE id=ANY(%s) ORDER BY id FOR SHARE",
            (list(inputs),),
        )
    actual = await sections(db, subject, day, revision_ids=inputs)
    if set(inputs) != {r["revision_id"] for r in actual}:
        raise HTTPException(403, "材料已撤回或权限已变化，请重新提问。")
