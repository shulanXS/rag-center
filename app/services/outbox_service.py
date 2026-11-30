"""Outbox emission helpers.

Every write path that changes chunk data in PostgreSQL must emit the
matching outbox event **inside the same transaction**. The helper
functions here are thin wrappers over :class:`OutboxEventRepository`
so the event payloads stay consistent across call sites (indexing,
purging, KB deletion, version deletion).
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.outbox_event import (
    EVENT_CHUNK_DELETED,
    EVENT_CHUNK_INDEXED,
    EVENT_KB_DELETED,
    EVENT_KB_VERSION_DELETED,
    EVENT_REBUILD_ES,
)
from app.repositories.outbox_event_repository import OutboxEventRepository

# Aggregate types group related events so the projector can reason
# about them (and so operators can query by aggregate).
AGGREGATE_CHUNK = "chunk"
AGGREGATE_DOCUMENT = "document"
AGGREGATE_KB = "knowledge_base"
AGGREGATE_KB_VERSION = "knowledge_base_index_version"
AGGREGATE_SYSTEM = "system"


class OutboxService:
    """Emits outbox events for chunk mutations.

    The service never commits. Committing is the caller's job: the
    event and the data change must land together or not at all.
    """

    def __init__(self, db: AsyncSession) -> None:
        self.repository = OutboxEventRepository(db)

    async def emit_chunks_indexed(
        self,
        *,
        tenant_id: str,
        kb_id: str,
        index_version: str,
        chunks: list[dict],
    ) -> None:
        """Announce that ``chunks`` must be projected into ES.

        The payload carries the full chunk documents (minus the
        embedding, which ES does not store) so the projector does not
        have to re-read PG for every event. This keeps the projector
        fast and makes the event self-contained, which in turn makes
        replaying it after a partial ES failure trivial.
        """
        if not chunks:
            return
        documents = [_to_es_document(chunk) for chunk in chunks]
        await self.repository.enqueue(
            aggregate_type=AGGREGATE_CHUNK,
            aggregate_id=f"{tenant_id}:{kb_id}:{index_version}",
            event_type=EVENT_CHUNK_INDEXED,
            payload={
                "tenant_id": tenant_id,
                "kb_id": kb_id,
                "index_version": index_version,
                "documents": documents,
            },
        )

    async def emit_document_chunks_deleted(
        self,
        *,
        tenant_id: str,
        document_id: str,
        index_version: str | None = None,
    ) -> None:
        await self.repository.enqueue(
            aggregate_type=AGGREGATE_DOCUMENT,
            aggregate_id=document_id,
            event_type=EVENT_CHUNK_DELETED,
            payload={
                "tenant_id": tenant_id,
                "document_id": document_id,
                "index_version": index_version,
            },
        )

    async def emit_kb_version_deleted(
        self,
        *,
        tenant_id: str,
        kb_id: str,
        index_version: str,
    ) -> None:
        await self.repository.enqueue(
            aggregate_type=AGGREGATE_KB_VERSION,
            aggregate_id=f"{tenant_id}:{kb_id}:{index_version}",
            event_type=EVENT_KB_VERSION_DELETED,
            payload={
                "tenant_id": tenant_id,
                "kb_id": kb_id,
                "index_version": index_version,
            },
        )

    async def emit_kb_deleted(self, *, tenant_id: str, kb_id: str) -> None:
        await self.repository.enqueue(
            aggregate_type=AGGREGATE_KB,
            aggregate_id=kb_id,
            event_type=EVENT_KB_DELETED,
            payload={"tenant_id": tenant_id, "kb_id": kb_id},
        )

    async def emit_rebuild_es(self, *, tenant_id: str | None = None) -> None:
        """Ask the projector to rebuild the whole ES index from PG."""
        await self.repository.enqueue(
            aggregate_type=AGGREGATE_SYSTEM,
            aggregate_id="rebuild_es",
            event_type=EVENT_REBUILD_ES,
            payload={"tenant_id": tenant_id},
        )


def _to_es_document(chunk: dict) -> dict:
    """Project an indexing chunk dict into the ES ``_source`` shape.

    This mirrors the mapping built by
    :meth:`ElasticsearchKeywordSearchProvider._index_body` so the
    projector can index a document without re-deriving the shape.
    """
    return {
        "tenant_id": chunk.get("tenant_id"),
        "kb_id": chunk.get("kb_id"),
        "document_id": chunk.get("document_id"),
        "chunk_id": chunk.get("chunk_id"),
        "title": chunk.get("title"),
        "content": chunk.get("content"),
        "retrieval_text": chunk.get("retrieval_text"),
        "index_version": chunk.get("index_version"),
        "section_id": chunk.get("section_id"),
        "parent_section_id": chunk.get("parent_section_id"),
        "order_index": chunk.get("order_index"),
        "metadata": chunk.get("metadata") or {},
    }


__all__ = [
    "AGGREGATE_CHUNK",
    "AGGREGATE_DOCUMENT",
    "AGGREGATE_KB",
    "AGGREGATE_KB_VERSION",
    "AGGREGATE_SYSTEM",
    "OutboxService",
]
