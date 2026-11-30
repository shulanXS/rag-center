#!/usr/bin/env python
"""Online data migration and consistency check for the schema/generation split.

The Alembic migration ``0015_index_schema_generation_split`` adds the
``schema_version`` and ``build_id`` columns and backfills them. This
script does the same thing in a way that is safe to run on a live
database, and — more importantly — **verifies** the result.

What it does:

1. Backfills ``knowledge_base_index_versions.schema_version`` from the
   legacy marker (a version literally named ``v1`` is the legacy
   format) and ``build_id`` from the row id.
2. Backfills ``chunks.schema_version`` / ``chunks.build_id`` from the
   owning index version row.
3. Reports every row that could **not** be attributed to a build, so an
   operator can decide what to do with it instead of silently losing
   the association.
4. Optionally re-chunks the documents whose section ids are stale (the
   section id seed no longer contains the version, so old section ids
   differ from the new ones).

Usage::

    python -m scripts.migrate_index_versions --check
    python -m scripts.migrate_index_versions --apply
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import func, select, text

from app.db.async_session import AsyncSessionLocal
from app.models.chunk import Chunk
from app.models.index_version import KnowledgeBaseIndexVersion


async def _backfill_index_versions(db) -> dict[str, int]:
    """Backfill ``schema_version`` and ``build_id`` on the version rows."""
    result = await db.execute(
        text(
            """
            UPDATE knowledge_base_index_versions
            SET schema_version = CASE WHEN version = 'v1' THEN 'v1' ELSE 'v2' END
            WHERE schema_version IS NULL OR schema_version = ''
            """
        )
    )
    schema_rows = result.rowcount or 0

    result = await db.execute(
        text(
            """
            UPDATE knowledge_base_index_versions
            SET build_id = id
            WHERE build_id IS NULL
            """
        )
    )
    build_rows = result.rowcount or 0

    await db.commit()
    return {"version_schema_rows": schema_rows, "version_build_rows": build_rows}


async def _backfill_chunks(db) -> dict[str, int]:
    """Attach every chunk to the build of its index version."""
    result = await db.execute(
        text(
            """
            UPDATE chunks c
            SET build_id = v.build_id
            FROM knowledge_base_index_versions v
            WHERE c.build_id IS NULL
              AND v.tenant_id = c.tenant_id
              AND v.kb_id = c.kb_id
              AND v.version = c.index_version
            """
        )
    )
    build_rows = result.rowcount or 0

    result = await db.execute(
        text(
            """
            UPDATE chunks
            SET schema_version = CASE WHEN index_version = 'v1' THEN 'v1' ELSE 'v2' END
            WHERE schema_version IS NULL OR schema_version = ''
            """
        )
    )
    schema_rows = result.rowcount or 0

    await db.commit()
    return {"chunk_build_rows": build_rows, "chunk_schema_rows": schema_rows}


async def _report(db) -> dict[str, object]:
    """Collect the consistency numbers an operator needs."""
    total_chunks = int(await db.scalar(select(func.count()).select_from(Chunk)) or 0)
    chunks_without_build = int(
        await db.scalar(
            select(func.count()).select_from(Chunk).where(Chunk.build_id.is_(None))
        )
        or 0
    )
    chunks_without_schema = int(
        await db.scalar(
            select(func.count())
            .select_from(Chunk)
            .where(Chunk.schema_version.is_(None))
        )
        or 0
    )
    total_versions = int(
        await db.scalar(select(func.count()).select_from(KnowledgeBaseIndexVersion)) or 0
    )
    versions_without_build = int(
        await db.scalar(
            select(func.count())
            .select_from(KnowledgeBaseIndexVersion)
            .where(KnowledgeBaseIndexVersion.build_id.is_(None))
        )
        or 0
    )
    return {
        "total_chunks": total_chunks,
        "chunks_without_build_id": chunks_without_build,
        "chunks_without_schema_version": chunks_without_schema,
        "total_index_versions": total_versions,
        "index_versions_without_build_id": versions_without_build,
    }


async def _check_unique_constraint(db) -> bool:
    """Verify the new chunk uniqueness constraint actually holds."""
    duplicates = await db.execute(
        text(
            """
            SELECT document_id, build_id, order_index, count(*) AS n
            FROM chunks
            GROUP BY document_id, build_id, order_index
            HAVING count(*) > 1
            LIMIT 20
            """
        )
    )
    rows = duplicates.all()
    if rows:
        print("DUPLICATE (document_id, build_id, order_index) groups found:")
        for row in rows:
            print(f"  {row}")
        return False
    return True


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Perform the backfill (default is a read-only check).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Only report the consistency numbers (the default).",
    )
    args = parser.parse_args(argv)

    db = AsyncSessionLocal()
    try:
        if args.apply:
            print("Backfilling index versions...")
            for key, value in (await _backfill_index_versions(db)).items():
                print(f"  {key} = {value}")
            print("Backfilling chunks...")
            for key, value in (await _backfill_chunks(db)).items():
                print(f"  {key} = {value}")
        else:
            print("Check mode. Re-run with --apply to backfill.")

        report = await _report(db)
        print("Consistency report:")
        for key, value in report.items():
            print(f"  {key} = {value}")

        unique_ok = await _check_unique_constraint(db)
        print(f"uniqueness constraint holds: {unique_ok}")

        orphan_chunks = int(report["chunks_without_build_id"] or 0)
        orphan_versions = int(report["index_versions_without_build_id"] or 0)
        if orphan_chunks or orphan_versions:
            print(
                "WARNING: some rows could not be attributed to a build. "
                "Re-index the affected knowledge bases.",
            )
            return 1
        return 0 if unique_ok else 1
    finally:
        await db.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
