"""Celery tasks for lifecycle management: document retention cleanup."""

from __future__ import annotations

import asyncio
import datetime
import logging

from sqlalchemy import select

from app.celery_app import celery_app
from app.core.config import settings
from app.db.async_session import AsyncSessionLocal
from app.models.document import Document
from app.services.chunk_purge_service import purge_document_chunks
from app.utils.file_storage import get_encrypted_file_storage
from app.utils.status import DocumentStatus

logger = logging.getLogger(__name__)


@celery_app.task(name="app.tasks.cleanup.purge_expired_documents")
def purge_expired_documents() -> dict:
    """
    Celery Beat task that runs on a daily schedule (e.g. at 03:00 UTC).

    Looks up all documents whose ``created_at`` is older than
    ``document_retention_days``, deletes their encrypted files from disk,
    removes their chunks (PG + the ES projection through the outbox),
    and sets their status to FAILED with a "retention expired" message.
    Documents in PROCESSING status are skipped so in-flight indexing is
    not interrupted.

    The chunk cleanup matters: previously the task only removed the
    files and marked the document FAILED, which left the chunks in
    PostgreSQL **and** in Elasticsearch forever.
    """
    retention_days = settings.document_retention_days
    if retention_days <= 0:
        logger.info(
            "PURGE_EXPIRED_DOCUMENTS_SKIP | retention_days=%s | message=no-op",
            retention_days,
        )
        return {"skipped": True, "reason": "retention disabled"}

    cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
        days=retention_days
    )

    async def _run() -> dict:
        db = AsyncSessionLocal()
        try:
            stmt = (
                select(Document)
                .where(Document.created_at < cutoff)
                .where(Document.status != DocumentStatus.PROCESSING)
            )
            expired_docs = list((await db.scalars(stmt)).all())

            storage = get_encrypted_file_storage()
            removed_files = 0
            for doc in expired_docs:
                count = storage.delete_document(
                    tenant_id=doc.tenant_id,
                    document_id=doc.id,
                )
                removed_files += count
                # Remove the chunks from PG and announce the ES cleanup
                # through the outbox, so the derived index converges on
                # the same state as the authoritative store.
                await purge_document_chunks(
                    db,
                    doc.id,
                    tenant_id=doc.tenant_id,
                )
                doc.status = DocumentStatus.FAILED
                doc.error_message = "Retention expired"

            await db.commit()
            logger.info(
                "PURGE_EXPIRED_DOCUMENTS_SUCCESS | docs=%s | files=%s | cutoff=%s",
                len(expired_docs),
                removed_files,
                cutoff.isoformat(),
            )
            return {
                "docs_processed": len(expired_docs),
                "files_removed": removed_files,
                "cutoff": cutoff.isoformat(),
            }
        except Exception:
            await db.rollback()
            logger.exception("PURGE_EXPIRED_DOCUMENTS_FAILED")
            raise
        finally:
            await db.close()

    return asyncio.run(_run())


__all__ = ["purge_expired_documents"]
