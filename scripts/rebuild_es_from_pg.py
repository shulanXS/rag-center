#!/usr/bin/env python
"""Rebuild the Elasticsearch index from PostgreSQL.

PostgreSQL is the single source of truth for chunk data; Elasticsearch
is a **derived** index. That means a destroyed, stale or partially
written ES index can always be restored from PG alone — which is
exactly what this script does.

It replaces the manual, one-off ``scripts/backfill_v1_index_version.py``
procedure: that script patched a single legacy version in place, this
one reconstructs the whole index from the authoritative rows.

Usage::

    python -m scripts.rebuild_es_from_pg            # enqueue an outbox rebuild
    python -m scripts.rebuild_es_from_pg --direct    # rebuild now, in-process
    python -m scripts.rebuild_es_from_pg --verify    # compare PG and ES counts
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import func, select

from app.db.async_session import AsyncSessionLocal
from app.models.chunk import Chunk
from app.models.index_version import KnowledgeBaseIndexVersion


async def _enqueue(db) -> None:
    """Queue the rebuild through the outbox so it runs on the worker."""
    from app.services.outbox_projector import enqueue_full_rebuild

    await enqueue_full_rebuild(db)
    await db.commit()
    print("Rebuild event enqueued. The maintenance worker will apply it.")


async def _direct(db) -> None:
    """Rebuild the ES index in this process, straight from PG."""
    from app.services.outbox_projector import OutboxProjector

    projector = OutboxProjector(db)
    provider = projector.provider
    if provider is None:
        print("No keyword-search provider is configured; nothing to rebuild.")
        return
    await projector._rebuild_from_pg(provider)
    await db.commit()
    print("Rebuild complete.")


async def _verify(db) -> int:
    """Compare the PG and ES chunk counts per knowledge base.

    A mismatch means the derived index is out of sync with the source
    of truth and should be rebuilt.
    """
    from app.services.outbox_projector import OutboxProjector

    provider = OutboxProjector(db).provider
    if provider is None:
        print("No keyword-search provider is configured; nothing to verify.")
        return 0

    rows = (
        await db.execute(
            select(
                Chunk.tenant_id,
                Chunk.kb_id,
                Chunk.index_version,
                func.count(),
            ).group_by(Chunk.tenant_id, Chunk.kb_id, Chunk.index_version)
        )
    ).all()

    mismatches = 0
    for tenant_id, kb_id, index_version, pg_count in rows:
        es_count = await provider.count_by_version(
            tenant_id=tenant_id,
            kb_id=kb_id,
            index_version=index_version,
        )
        status = "OK" if es_count == pg_count else "MISMATCH"
        if status != "OK":
            mismatches += 1
        print(
            f"{status} | tenant={tenant_id} kb={kb_id} version={index_version} "
            f"pg={pg_count} es={es_count}"
        )

    # Rows in the version table without any chunk row are reported too,
    # so an empty rebuild is not mistaken for a healthy one.
    empty_versions = (
        await db.execute(
            select(KnowledgeBaseIndexVersion.tenant_id, KnowledgeBaseIndexVersion.kb_id,
                   KnowledgeBaseIndexVersion.version)
            .where(
                ~(
                    select(func.count())
                    .select_from(Chunk)
                    .where(
                        Chunk.tenant_id == KnowledgeBaseIndexVersion.tenant_id,
                        Chunk.kb_id == KnowledgeBaseIndexVersion.kb_id,
                        Chunk.index_version == KnowledgeBaseIndexVersion.version,
                    )
                    .scalar_subquery()
                ).exists()
            )
        )
    ).all()
    for tenant_id, kb_id, version in empty_versions:
        print(f"EMPTY | tenant={tenant_id} kb={kb_id} version={version} has no chunk rows")

    print(f"mismatched knowledge bases: {mismatches}")
    return 1 if mismatches else 0


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--direct",
        action="store_true",
        help="Rebuild immediately instead of enqueueing an outbox event.",
    )
    group.add_argument(
        "--verify",
        action="store_true",
        help="Compare the PG and ES chunk counts and report mismatches.",
    )
    args = parser.parse_args(argv)

    db = AsyncSessionLocal()
    try:
        if args.verify:
            return await _verify(db)
        if args.direct:
            await _direct(db)
        else:
            await _enqueue(db)
        return 0
    finally:
        await db.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
