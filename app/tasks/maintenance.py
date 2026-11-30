"""Celery tasks for the maintenance queue.

These tasks are deliberately kept off the indexing and research
queues: they are periodic background work and must never compete with
latency-sensitive user requests for worker capacity.

* ``project_outbox_events`` — applies pending outbox events to
  Elasticsearch. This is the projection half of the "PG is the source
  of truth" protocol.
* ``reap_stale_index_versions`` — recovers knowledge bases whose index
  build died halfway through. Without this a single failed batch used
  to leave the knowledge base permanently locked in ``building``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from celery.exceptions import MaxRetriesExceededError

from app.celery_app import celery_app
from app.core.config import settings
from app.db.async_session import AsyncSessionLocal
from app.services.outbox_projector import (
    DEFAULT_PROJECTION_BATCH_SIZE,
    OutboxProjector,
)

logger = logging.getLogger(__name__)

PROJECTION_TASK_MAX_RETRIES = 3
PROJECTION_TASK_RETRY_DELAY_SECONDS = 30


@celery_app.task(
    bind=True,
    max_retries=PROJECTION_TASK_MAX_RETRIES,
    default_retry_delay=PROJECTION_TASK_RETRY_DELAY_SECONDS,
    name="app.tasks.maintenance.project_outbox_events",
)
def project_outbox_events(self, limit: int = DEFAULT_PROJECTION_BATCH_SIZE) -> dict:
    """Apply pending outbox events to the Elasticsearch index.

    The task is idempotent: an event that was already applied is
    marked processed, and an event that failed keeps its ``attempts``
    counter so the next run retries it.
    """

    async def _run() -> dict:
        db = AsyncSessionLocal()
        try:
            projector = OutboxProjector(db)
            result = await projector.project_pending(limit=limit)
            return {
                "processed": result.processed,
                "failed": result.failed,
                "skipped": result.skipped,
            }
        finally:
            await db.close()

    try:
        summary = asyncio.run(_run())
    except Exception:
        logger.exception("OUTBOX_PROJECTION_TASK_FAILED")
        raise

    if summary["failed"] and self.request.retries < self.max_retries:
        logger.warning(
            "OUTBOX_PROJECTION_RETRY | failed=%s | retry=%s",
            summary["failed"],
            self.request.retries,
        )
        try:
            raise self.retry(exc=RuntimeError("outbox projection partially failed"))
        except MaxRetriesExceededError:
            logger.error("OUTBOX_PROJECTION_RETRIES_EXHAUSTED | failed=%s", summary["failed"])
            raise
    logger.info(
        "OUTBOX_PROJECTION_DONE | processed=%s | failed=%s | skipped=%s",
        summary["processed"],
        summary["failed"],
        summary["skipped"],
    )
    return summary


@celery_app.task(name="app.tasks.maintenance.purge_processed_outbox_events")
def purge_processed_outbox_events() -> dict:
    """Delete outbox rows that have already been projected.

    The outbox is an audit log of the PG → ES projection. Keeping it
    forever would grow the table without bound, so processed events are
    removed after ``settings.outbox_retention_hours``.

    Only *processed* rows are removed: an unprocessed event is the
    record of a change that still has to reach the derived index, and
    deleting it would lose data.
    """
    from datetime import timedelta

    from app.repositories.outbox_event_repository import OutboxEventRepository

    hours = settings.outbox_retention_hours
    cutoff = datetime.now(UTC) - timedelta(hours=hours)

    async def _run() -> int:
        db = AsyncSessionLocal()
        try:
            removed = await OutboxEventRepository(db).delete_processed_before(
                cutoff=cutoff
            )
            await db.commit()
            return removed
        except Exception:
            await db.rollback()
            raise
        finally:
            await db.close()

    try:
        removed = asyncio.run(_run())
    except Exception:
        logger.exception("OUTBOX_PURGE_FAILED")
        raise
    if removed:
        logger.info("OUTBOX_PURGE_DONE | removed=%s | cutoff=%s", removed, cutoff)
    return {"removed": removed}


@celery_app.task(name="app.tasks.maintenance.reap_stale_index_versions")
def reap_stale_index_versions() -> dict:
    """Recover knowledge bases stuck in a ``building`` state.

    A version that has been building for longer than
    ``settings.index_build_stale_minutes`` is assumed to be orphaned
    (worker crashed, broker lost the message, batch failed). Its
    partial PG data is removed, the version is marked ``failed`` with
    a clear reason, and the knowledge base becomes mutable again.

    This is the safety net that makes the build state machine
    self-healing: a failed batch can never permanently lock a
    knowledge base.
    """
    from app.services.index_version_service import IndexVersionService

    async def _run() -> list[str]:
        db = AsyncSessionLocal()
        try:
            service = IndexVersionService(db)
            return await service.reap_stale_builds()
        except Exception:
            await db.rollback()
            raise
        finally:
            await db.close()

    try:
        reaped = asyncio.run(_run())
    except Exception:
        logger.exception("STALE_INDEX_VERSION_REAP_FAILED")
        raise
    if reaped:
        logger.warning(
            "STALE_INDEX_VERSIONS_REAPED | count=%s | versions=%s",
            len(reaped),
            reaped,
        )
    return {"reaped": len(reaped), "versions": reaped}


__all__ = [
    "project_outbox_events",
    "purge_processed_outbox_events",
    "reap_stale_index_versions",
]
