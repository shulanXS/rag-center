"""Chunk deletion paths.

All deletions follow the outbox protocol: the PostgreSQL rows are
removed inside the caller's transaction and an outbox event records
that Elasticsearch must be updated. The old implementation deleted from
ES *first* and then removed the PG rows, which is the wrong order — an
ES failure aborted the PG delete and left the two stores diverged,
while an ES success followed by a PG rollback deleted live data from
the search index.

Because PG is now the single source of truth, ES deletion is a
projection that the outbox projector applies later. A stalled or
failing ES can no longer block a legitimate delete.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.index_version_repository import IndexVersionRepository
from app.services.outbox_service import OutboxService

logger = get_logger(__name__)


async def purge_document_chunks(
    db: AsyncSession,
    document_id: str,
    *,
    index_version: str | None = None,
    tenant_id: str | None = None,
) -> None:
    """Remove a document's chunks from PG and announce the ES cleanup.

    The caller owns the transaction; this function only flushes.
    """
    chunk_repository = ChunkRepository(db)
    await chunk_repository.delete_by_document_id(document_id, index_version=index_version)

    resolved_tenant_id = tenant_id
    if resolved_tenant_id is None:
        resolved_tenant_id = await _resolve_tenant_id(db, document_id)

    if resolved_tenant_id is not None:
        await OutboxService(db).emit_document_chunks_deleted(
            tenant_id=resolved_tenant_id,
            document_id=document_id,
            index_version=index_version,
        )

    logger.info(
        "BUSINESS_NODE | purge_document_chunks_success | document_id=%s | "
        "index_version=%s | tenant_id=%s",
        document_id,
        index_version,
        resolved_tenant_id,
    )


async def purge_kb_all_versions(
    db: AsyncSession,
    tenant_id: str,
    kb_id: str,
) -> int:
    """Delete every chunk of one knowledge base across all index versions.

    The previous implementation looped over each document and called
    ``purge_document_chunks`` per document, which produced one
    ``_delete_by_query`` per document on the ES side. For large KBs
    that was O(N) round-trips. This path collapses the work to a
    single ES ``_delete_by_query`` per index version, plus a single
    batched chunk delete on the SQL side per version.

    The ES work is now announced through the outbox, so this function
    performs exactly one PG round-trip per version and no ES calls at
    all. The projector performs the matching ES deletes afterwards.

    Returns the number of chunk rows removed.
    """
    chunk_repo = ChunkRepository(db)
    version_repo = IndexVersionRepository(db)
    versions = await version_repo.list_by_kb(tenant_id, kb_id)
    version_strs = [v.version for v in versions]

    outbox = OutboxService(db)
    total_chunks = 0
    for version in version_strs:
        # Pre-count so the operator-visible metric is accurate even
        # though we issue a single DELETE.
        total_chunks += await chunk_repo.count_by_kb_id(
            tenant_id, kb_id, index_version=version
        )
        await chunk_repo.delete_by_kb_version(tenant_id, kb_id, version)
        await outbox.emit_kb_version_deleted(
            tenant_id=tenant_id,
            kb_id=kb_id,
            index_version=version,
        )

    if version_strs:
        # A KB-wide delete covers every version at once; emit it as
        # well so a partially-applied projection can still converge.
        await outbox.emit_kb_deleted(tenant_id=tenant_id, kb_id=kb_id)

    logger.info(
        "BUSINESS_NODE | purge_kb_all_versions_success | tenant_id=%s | "
        "kb_id=%s | versions=%s | chunk_count=%s",
        tenant_id,
        kb_id,
        version_strs,
        total_chunks,
    )
    return total_chunks


async def _resolve_tenant_id(db: AsyncSession, document_id: str) -> str | None:
    """Best-effort lookup of the owning tenant for a document."""
    from sqlalchemy import select

    from app.models.document import Document

    stmt = select(Document.tenant_id).where(Document.id == document_id)
    try:
        return await db.scalar(stmt)
    except Exception:  # pragma: no cover - defensive
        logger.exception("PURGE_TENANT_LOOKUP_FAILED | document_id=%s", document_id)
        return None
