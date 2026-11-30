"""Projection of outbox events onto the Elasticsearch index.

The projector is the only component that talks to ES on behalf of the
write path. It reads unprocessed ``outbox_events`` rows and applies
each one:

* ``chunk_indexed``       → bulk-index the chunk documents
* ``chunk_deleted``       → ``_delete_by_query`` for one document
* ``kb_version_deleted``  → ``_delete_by_query`` for one (kb, version)
* ``kb_deleted``          → ``_delete_by_query`` for one knowledge base
* ``rebuild_es``          → wipe the index and re-project everything
  from PG

Because PG is the source of truth, a failed projection is never data
loss: the event stays in the table, ``attempts`` is incremented, and
the next run retries it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.models.outbox_event import (
    EVENT_CHUNK_DELETED,
    EVENT_CHUNK_INDEXED,
    EVENT_KB_DELETED,
    EVENT_KB_VERSION_DELETED,
    EVENT_REBUILD_ES,
    OutboxEvent,
)
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.outbox_event_repository import OutboxEventRepository
from app.services.outbox_service import OutboxService

logger = get_logger(__name__)

#: How many events a single projector run may consume.
DEFAULT_PROJECTION_BATCH_SIZE = 200


@dataclass(slots=True)
class ProjectionResult:
    processed: int = 0
    failed: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


class OutboxProjector:
    """Applies pending outbox events to Elasticsearch."""

    def __init__(self, db: AsyncSession, *, keyword_search_provider=None) -> None:
        self.db = db
        self.repository = OutboxEventRepository(db)
        self.outbox = OutboxService(db)
        self.chunk_repository = ChunkRepository(db)
        self._provider = keyword_search_provider

    # ------------------------------------------------------------------
    # Provider plumbing
    # ------------------------------------------------------------------

    @property
    def provider(self):
        """The ES provider, or ``None`` when ES is not enabled.

        When no keyword-search provider is configured there is no
        derived index to maintain, so every event is a no-op and is
        marked processed immediately.
        """
        if self._provider is not None:
            return self._provider
        if settings.keyword_search_provider != "elasticsearch":
            return None
        from app.providers.keyword_search.elasticsearch import (
            ElasticsearchKeywordSearchProvider,
        )

        self._provider = ElasticsearchKeywordSearchProvider()
        return self._provider

    # ------------------------------------------------------------------
    # Projection
    # ------------------------------------------------------------------

    async def project_pending(
        self, *, limit: int = DEFAULT_PROJECTION_BATCH_SIZE
    ) -> ProjectionResult:
        events = await self.repository.list_unprocessed(limit=limit)
        result = ProjectionResult()
        for event in events:
            try:
                await self._apply(event)
            except Exception as exc:
                await self.db.rollback()
                logger.exception(
                    "OUTBOX_PROJECTION_FAILED | event_id=%s | event_type=%s | "
                    "aggregate=%s:%s | error=%s",
                    event.id,
                    event.event_type,
                    event.aggregate_type,
                    event.aggregate_id,
                    type(exc).__name__,
                )
                await self._record_failure(event, exc)
                result.failed += 1
                result.errors.append(f"{event.event_type}: {exc}")
                continue
            await self.repository.mark_processed(event)
            await self.db.commit()
            result.processed += 1
        return result

    async def _apply(self, event: OutboxEvent) -> None:
        provider = self.provider
        if provider is None:
            # No derived index to maintain — the event is trivially done.
            logger.info(
                "OUTBOX_PROJECTION_SKIPPED_NO_PROVIDER | event_id=%s | event_type=%s",
                event.id,
                event.event_type,
            )
            return

        if event.event_type == EVENT_CHUNK_INDEXED:
            documents = list(event.payload.get("documents") or [])
            if documents:
                await provider.add_chunks(documents)
            return

        if event.event_type == EVENT_CHUNK_DELETED:
            await provider.delete_by_document_id(
                str(event.payload.get("document_id") or ""),
                index_version=event.payload.get("index_version"),
            )
            return

        if event.event_type == EVENT_KB_VERSION_DELETED:
            await provider.delete_by_kb_version(
                tenant_id=str(event.payload.get("tenant_id") or ""),
                kb_id=str(event.payload.get("kb_id") or ""),
                index_version=str(event.payload.get("index_version") or ""),
            )
            return

        if event.event_type == EVENT_KB_DELETED:
            await provider.delete_by_kb_id(
                tenant_id=str(event.payload.get("tenant_id") or ""),
                kb_id=str(event.payload.get("kb_id") or ""),
            )
            return

        if event.event_type == EVENT_REBUILD_ES:
            await self._rebuild_from_pg(provider)
            return

        raise ValueError(f"unknown outbox event type: {event.event_type}")

    async def _rebuild_from_pg(self, provider) -> None:
        """Repopulate the whole ES index from PG.

        This is the escape hatch that makes PG the real source of
        truth: even a completely destroyed ES index can be restored
        from PostgreSQL alone.
        """
        tenant_id = await self.db.scalar(_tenant_filter_sql())
        logger.info(
            "OUTBOX_REBUILD_ES_START | tenant_id=%s | kb_id=%s",
            tenant_id,
            "*",
        )
        await provider.ensure_index()
        total = 0
        for chunk in await self.chunk_repository.iter_all_for_projection():
            await provider.add_chunks([_chunk_to_document(chunk)])
            total += 1
        logger.info(
            "OUTBOX_REBUILD_ES_DONE | tenant_id=%s | kb_id=%s | chunk_count=%s",
            tenant_id,
            "*",
            total,
        )

    async def _record_failure(self, event: OutboxEvent, exc: BaseException) -> None:
        try:
            await self.db.rollback()
            # Re-read the event: the rollback may have expired it.
            fresh = await self.repository.list_unprocessed(limit=1)
            target = next((item for item in fresh if item.id == event.id), None)
            if target is None:
                return
            await self.repository.mark_failed(target, error=str(exc))
            await self.db.commit()
        except Exception:  # pragma: no cover - best effort bookkeeping
            await self.db.rollback()
            logger.exception("OUTBOX_FAILURE_RECORD_FAILED | event_id=%s", event.id)


def _chunk_to_document(chunk) -> dict:
    """Convert a PG ``Chunk`` row into the ES document shape."""
    return {
        "tenant_id": chunk.tenant_id,
        "kb_id": chunk.kb_id,
        "document_id": chunk.document_id,
        "chunk_id": chunk.id,
        "title": chunk.title,
        "content": chunk.content,
        "retrieval_text": chunk.retrieval_text,
        "index_version": chunk.index_version,
        "schema_version": chunk.schema_version,
        "build_id": chunk.build_id,
        "section_id": chunk.section_id,
        "parent_section_id": chunk.parent_section_id,
        "order_index": chunk.order_index,
        "metadata": chunk.metadata_ or {},
    }


def _tenant_filter_sql():
    from sqlalchemy import select

    from app.models.chunk import Chunk

    return select(Chunk.tenant_id).limit(1)


async def enqueue_full_rebuild(db: AsyncSession) -> None:
    """Queue a full ES rebuild from PG."""
    await OutboxService(db).emit_rebuild_es()


async def outbox_pending_count(db: AsyncSession) -> int:
    return await OutboxEventRepository(db).count_unprocessed()


def _now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "DEFAULT_PROJECTION_BATCH_SIZE",
    "OutboxProjector",
    "ProjectionResult",
    "enqueue_full_rebuild",
    "outbox_pending_count",
]
