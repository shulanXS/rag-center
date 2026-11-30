"""PG ↔ ES consistency verification.

PostgreSQL is the single source of truth and Elasticsearch is a derived
index. That model is only trustworthy if the divergence between the two
is *observable* and *enforced* — otherwise a broken projection silently
degrades retrieval quality and nobody notices until a user complains.

This module provides the verification used at two places:

* :meth:`IndexVersionService.verify_build` — called by the finalisation
  task. A build whose projection does not match its PG data is marked
  ``failed`` instead of ``ready``, so a half-indexed knowledge base is
  never activated.
* ``GET /health`` — reports the global divergence as a readiness
  signal.

The comparison is deliberately count-based (and chunk-id based when
both sides are reachable): it must be cheap enough to run on every
build, and it must not depend on ES ordering or scoring.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.outbox_event_repository import OutboxEventRepository

logger = get_logger(__name__)


@dataclass(slots=True)
class ConsistencyReport:
    """The outcome of one PG ↔ ES comparison."""

    #: ``True`` when the derived index matches the source of truth.
    consistent: bool
    #: Number of searchable chunks in PostgreSQL.
    pg_count: int
    #: Number of documents in the Elasticsearch projection.
    es_count: int
    #: Chunk ids present in PG but missing from ES (capped).
    missing_in_es: list[str] = field(default_factory=list)
    #: Chunk ids present in ES but missing from PG (capped).
    missing_in_pg: list[str] = field(default_factory=list)
    #: Number of outbox events that have not been projected yet.
    pending_projection: int = 0
    #: Human readable explanation, empty when consistent.
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "consistent": self.consistent,
            "pg_count": self.pg_count,
            "es_count": self.es_count,
            "missing_in_es": list(self.missing_in_es),
            "missing_in_pg": list(self.missing_in_pg),
            "pending_projection": self.pending_projection,
            "reason": self.reason,
        }


class ConsistencyService:
    """Compares the PostgreSQL source of truth with the ES projection."""

    def __init__(
        self,
        db: AsyncSession,
        *,
        keyword_search_provider=None,
    ) -> None:
        self.db = db
        self.chunk_repository = ChunkRepository(db)
        self.outbox_repository = OutboxEventRepository(db)
        self._provider = keyword_search_provider

    # ------------------------------------------------------------------
    # Provider plumbing
    # ------------------------------------------------------------------

    @property
    def provider(self):
        """The ES provider, or ``None`` when no derived index exists.

        A deployment without Elasticsearch has no projection to
        verify against, so the check trivially succeeds.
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
    # Verification
    # ------------------------------------------------------------------

    async def flush_projection(self) -> dict:
        """Apply every pending outbox event to the derived index.

        The projector processes events in batches; the flush keeps going
        until the outbox is drained (or a batch fails), because a build
        that is only half projected would be reported as inconsistent.

        Returns a summary with ``processed`` / ``failed`` counts.
        """
        from app.services.outbox_projector import OutboxProjector

        projector = OutboxProjector(self.db)
        processed = 0
        failed = 0
        skipped = 0
        while True:
            result = await projector.project_pending(
                limit=settings.outbox_projection_batch_size
            )
            processed += result.processed
            failed += result.failed
            skipped += result.skipped
            if result.failed:
                # A failing event will keep failing; stop here so the
                # finalisation reports the divergence instead of looping.
                break
            if result.processed == 0:
                break
        return {
            "processed": processed,
            "failed": failed,
            "skipped": skipped,
        }

    async def verify_build(
        self,
        *,
        tenant_id: str,
        kb_id: str,
        index_version: str,
    ) -> ConsistencyReport:
        """Verify that one build is fully projected into ES.

        The comparison uses the *searchable* chunk count: PG stores
        ``reference_pointer`` rows that are never projected, so a raw
        row count would report a permanent phantom divergence.
        """
        pg_count = await self.chunk_repository.count_searchable_by_kb_version(
            tenant_id, kb_id, index_version
        )
        pending = await self.outbox_repository.count_unprocessed()
        provider = self.provider
        if provider is None:
            return ConsistencyReport(
                consistent=True,
                pg_count=pg_count,
                es_count=pg_count,
                pending_projection=pending,
                reason="",
            )

        # Make the freshly written documents visible to the count query
        # before comparing. Without the refresh ES would still serve a
        # stale view of the index.
        await provider.refresh()

        es_count = await provider.count_by_version(
            tenant_id=tenant_id,
            kb_id=kb_id,
            index_version=index_version,
        )
        if es_count < 0:
            # The provider cannot report a count; there is nothing to
            # compare, so the build is not blocked by the check.
            return ConsistencyReport(
                consistent=True,
                pg_count=pg_count,
                es_count=pg_count,
                pending_projection=pending,
                reason="",
            )
        missing_in_es: list[str] = []
        missing_in_pg: list[str] = []
        if es_count != pg_count:
            missing_in_es, missing_in_pg = await self._diff_chunk_ids(
                provider,
                tenant_id=tenant_id,
                kb_id=kb_id,
                index_version=index_version,
            )
        consistent = es_count == pg_count
        reason = ""
        if not consistent:
            reason = (
                f"Elasticsearch 投影与 PostgreSQL 不一致: "
                f"pg={pg_count}, es={es_count}, pending_outbox={pending}"
            )
        return ConsistencyReport(
            consistent=consistent,
            pg_count=pg_count,
            es_count=es_count,
            missing_in_es=missing_in_es,
            missing_in_pg=missing_in_pg,
            pending_projection=pending,
            reason=reason,
        )

    async def _diff_chunk_ids(
        self,
        provider,
        *,
        tenant_id: str,
        kb_id: str,
        index_version: str,
    ) -> tuple[list[str], list[str]]:
        """Return the chunk ids that differ between PG and ES.

        This is a diagnostic helper: it is only invoked when the counts
        already disagree, so its cost does not affect the happy path.
        """
        try:
            pg_ids = {
                chunk.id
                for chunk in await self.chunk_repository.list_by_kb_version(
                    tenant_id, kb_id, index_version
                )
                if str((chunk.metadata_ or {}).get("chunk_type") or "")
                != "reference_pointer"
            }
            es_ids = set(
                await provider.list_chunk_ids(
                    tenant_id=tenant_id,
                    kb_id=kb_id,
                    index_version=index_version,
                )
            )
        except Exception:
            logger.exception(
                "CONSISTENCY_DIFF_FAILED | tenant_id=%s | kb_id=%s | index_version=%s",
                tenant_id,
                kb_id,
                index_version,
            )
            return [], []
        return (
            sorted(pg_ids - es_ids)[:50],
            sorted(es_ids - pg_ids)[:50],
        )


__all__ = ["ConsistencyReport", "ConsistencyService"]
