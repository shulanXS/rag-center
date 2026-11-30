import asyncio
from datetime import UTC, datetime

import httpx
from celery.exceptions import MaxRetriesExceededError
from sqlalchemy.ext.asyncio import AsyncSession

from app.celery_app import celery_app
from app.core.exceptions import AppError, ErrorCode
from app.core.logging import get_logger
from app.db.async_session import AsyncSessionLocal
from app.repositories.document_repository import DocumentRepository
from app.services.consistency_service import ConsistencyService
from app.services.index_version_service import IndexVersionService
from app.services.indexing_service import create_indexing_service
from app.services.reference_relation_service import ReferenceRelationService
from app.utils.status import DocumentStatus

logger = get_logger(__name__)

RETRYABLE_ERROR_CODES = {
    ErrorCode.API_TIMEOUT.code,
    ErrorCode.API_REQUEST_ERROR.code,
    ErrorCode.EMBEDDING_FAILED.code,
    ErrorCode.SYSTEM_BUSY.code,
}


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, AppError):
        return exc.code in RETRYABLE_ERROR_CODES
    return isinstance(
        exc, (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, ConnectionError)
    )


async def _mark_document_failed(
    db: AsyncSession, document_id: str, error_message: str
) -> None:
    repository = DocumentRepository(db)
    document = await repository.get_by_id(document_id)
    if document is None or document.status != DocumentStatus.PROCESSING:
        return
    await repository.update_status(
        document,
        status=DocumentStatus.FAILED,
        error_message=error_message,
    )
    await db.commit()
    logger.error(
        "BUSINESS_NODE | index_document_task_failed | document_id=%s | error=%s",
        document_id,
        error_message,
    )


@celery_app.task(bind=True, max_retries=2, default_retry_delay=10)
def index_document_task(self, document_id: str, reparse: bool = False) -> None:
    """Index one document.

    The worker owns a **fresh** ``AsyncSession`` for the task; the
    session is closed when the task finishes. Each task therefore runs
    in its own transaction and cannot interfere with a concurrently
    running task.
    """

    async def _run() -> None:
        db = AsyncSessionLocal()
        try:
            service = create_indexing_service(db)
            await service.index_existing_document(document_id, reparse=reparse)
        finally:
            await db.close()

    try:
        asyncio.run(_run())
    except Exception as exc:
        if _is_retryable(exc) and self.request.retries < self.max_retries:
            logger.warning(
                "BUSINESS_NODE | index_document_task_retry | document_id=%s | "
                "retry=%s | error_type=%s | error=%s",
                document_id,
                self.request.retries,
                type(exc).__name__,
                str(exc),
            )
            try:
                raise self.retry(exc=exc)
            except MaxRetriesExceededError:
                asyncio.run(_mark_document_failed_sync(document_id, f"索引重试耗尽: {exc}"))
                raise
        # Every failure path marks the document as FAILED and re-raises.
        # The previous code only re-raised for non-AppError exceptions,
        # which left AppError failures with the document stuck in
        # PROCESSING forever.
        if isinstance(exc, AppError):
            logger.error(
                "BUSINESS_NODE | index_document_task_app_error | document_id=%s | "
                "code=%s | msg=%s",
                document_id,
                exc.code,
                exc.msg,
            )
            asyncio.run(_mark_document_failed_sync(document_id, exc.msg))
        else:
            asyncio.run(_mark_document_failed_sync(document_id, str(exc)))
            logger.exception(
                "BUSINESS_NODE | index_document_task_unhandled | document_id=%s",
                document_id,
            )
        raise


async def _mark_document_failed_sync(document_id: str, error_message: str) -> None:
    db = AsyncSessionLocal()
    try:
        await _mark_document_failed(db, document_id, error_message)
    finally:
        await db.close()


@celery_app.task(
    bind=True,
    max_retries=1,
    default_retry_delay=30,
    name="app.tasks.indexing.index_kb_batch_task",
)
def index_kb_batch_task(
    self,
    tenant_id: str,
    kb_id: str,
    version: str,
    batch_idx: int,
    document_ids: list[str],
) -> None:
    """Index a single batch of documents of a rebuild.

    Transaction boundary: **one transaction per document**. Each
    document's chunk rows and its outbox event are committed
    independently, so a failure in one document cannot discard the
    work already done for the others.

    This is the fix for the silent data-loss defect: the previous
    implementation only flushed (never committed) and the session
    close rolled everything back, so Elasticsearch ended up with the
    chunks while PostgreSQL ended up with none — and the version was
    still marked ``ready``.

    The batch then records its outcome on the version row. The task
    that observes the last completed batch performs the finalisation.
    """

    async def _run() -> None:
        db = AsyncSessionLocal()
        indexed_count = 0
        failed_documents: list[str] = []
        try:
            indexing_service = create_indexing_service(db)
            repository = DocumentRepository(db)
            build = await IndexVersionService(db).version_repository.get(
                tenant_id, kb_id, version
            )
            if build is None:
                raise RuntimeError(
                    f"index version {version} of knowledge base {kb_id} does not exist"
                )
            for document_id in document_ids:
                document = await repository.get_by_id(document_id)
                if document is None:
                    logger.warning(
                        "INDEX_KB_BATCH_DOC_MISSING | tenant_id=%s | kb_id=%s | "
                        "version=%s | batch=%s | document_id=%s",
                        tenant_id,
                        kb_id,
                        version,
                        batch_idx,
                        document_id,
                    )
                    continue
                try:
                    # commit=True: each document is its own transaction.
                    # The build identity (schema format + build id) comes
                    # from the version row so the chunk format is never
                    # inferred from the generation name.
                    await indexing_service.index_document_version(
                        document,
                        index_version=version,
                        commit=True,
                        schema_version=build.schema_version,
                        build_id=build.build_id,
                    )
                    indexed_count += 1
                except Exception as exc:
                    # Roll back this document only, then continue with the
                    # rest of the batch.
                    await db.rollback()
                    failed_documents.append(document_id)
                    logger.exception(
                        "INDEX_KB_BATCH_DOC_FAILED | tenant_id=%s | kb_id=%s | "
                        "version=%s | batch=%s | document_id=%s | error=%s",
                        tenant_id,
                        kb_id,
                        version,
                        batch_idx,
                        document_id,
                        type(exc).__name__,
                    )
                    # Continue with the next document in the batch so a
                    # single bad document does not block the rest.

            logger.info(
                "INDEX_KB_BATCH_DONE | tenant_id=%s | kb_id=%s | version=%s | "
                "batch=%s | document_count=%s | indexed_count=%s | failed_count=%s",
                tenant_id,
                kb_id,
                version,
                batch_idx,
                len(document_ids),
                indexed_count,
                len(failed_documents),
            )

            service = IndexVersionService(db)
            if failed_documents:
                # A batch with failures cannot produce a ``ready`` version:
                # the PG data would be incomplete. Converge to ``failed``
                # so the knowledge base is not bricked.
                await service.record_batch_failure(
                    tenant_id,
                    kb_id,
                    version,
                    error=(
                        f"批次 {batch_idx} 中 {len(failed_documents)} 个文档索引失败: "
                        f"{', '.join(failed_documents[:10])}"
                    ),
                )
                return

            is_last_batch = await service.record_batch_success(
                tenant_id,
                kb_id,
                version,
                document_count=indexed_count,
            )
            if is_last_batch:
                await _finalize(tenant_id, kb_id, version)
        finally:
            await db.close()

    try:
        asyncio.run(_run())
    except Exception as exc:
        if _is_retryable(exc) and self.request.retries < self.max_retries:
            raise self.retry(exc=exc)
        # A non-retryable failure of the whole batch must still move
        # the version out of ``building`` so the knowledge base stays
        # usable.
        try:
            asyncio.run(
                _record_batch_failure_sync(
                    tenant_id, kb_id, version, f"批次 {batch_idx} 索引失败: {exc}"
                )
            )
        except Exception:
            logger.exception(
                "INDEX_KB_BATCH_FAILURE_RECORD_FAILED | tenant_id=%s | kb_id=%s | version=%s",
                tenant_id,
                kb_id,
                version,
            )
        raise


async def _record_batch_failure_sync(
    tenant_id: str, kb_id: str, version: str, error: str
) -> None:
    db = AsyncSessionLocal()
    try:
        await IndexVersionService(db).record_batch_failure(
            tenant_id,
            kb_id,
            version,
            error=error,
        )
    except Exception:
        await db.rollback()
        raise
    finally:
        await db.close()


@celery_app.task(
    bind=True,
    name="app.tasks.indexing.finalize_index_version_task",
)
def finalize_index_version_task(
    self,
    tenant_id: str,
    kb_id: str,
    version: str,
) -> None:
    """Finalise a rebuild: rebuild reference relations and flip the
    version status to ``ready`` (or ``failed``).

    The task is idempotent and guarded by a row lock, so it is safe to
    run more than once — only one caller wins the transition.
    """
    asyncio.run(_finalize(tenant_id, kb_id, version))


async def _finalize(tenant_id: str, kb_id: str, version: str) -> None:
    """Shared finalisation body used by the task and the batch runner.

    The finalisation performs four steps:

    1. rebuild the reference relations of the build,
    2. flush the pending outbox events so the derived Elasticsearch
       index actually reflects the freshly written chunks,
    3. **verify** that the projection matches the PostgreSQL source of
       truth, and
    4. flip the version to ``ready`` — or to ``failed`` when the
       verification fails.

    Step 3 is what turns "PG is the source of truth" from an
    aspiration into an enforced invariant: a build whose projection is
    incomplete is never activated.
    """
    db = AsyncSessionLocal()
    try:
        service = IndexVersionService(db)
        try:
            # Lock the version row so exactly one caller performs the
            # transition to ``ready``.
            item = await service.version_repository.get_for_update(
                tenant_id, kb_id, version
            )
            if item is None or item.status != "building":
                return

            relation_count = await ReferenceRelationService(db).rebuild(
                tenant_id=tenant_id,
                kb_id=kb_id,
                index_version=version,
            )
            chunk_count = await service.chunk_repository.count_by_kb_id(
                tenant_id, kb_id, index_version=version
            )
            # document_count is exact: the batch tasks accumulated it
            # on the version row as they went.
            item.document_count = item.indexed_document_count or 0
            item.chunk_count = chunk_count
            await db.commit()

            # Apply the pending projection before verifying it. The
            # outbox is asynchronous by design, so ES would otherwise
            # legitimately lag behind PG by a few seconds and the
            # verification would report a phantom divergence.
            consistency = ConsistencyService(db)
            projection = await consistency.flush_projection()
            if projection.get("failed"):
                raise RuntimeError(
                    "索引投影失败，无法完成一致性校验: "
                    f"failed={projection.get('failed')}"
                )

            report = await consistency.verify_build(
                tenant_id=tenant_id,
                kb_id=kb_id,
                index_version=version,
            )
            if not report.consistent:
                logger.error(
                    "INDEX_VERSION_INCONSISTENT | tenant_id=%s | kb_id=%s | version=%s | "
                    "pg_count=%s | es_count=%s | missing_in_es=%s | missing_in_pg=%s",
                    tenant_id,
                    kb_id,
                    version,
                    report.pg_count,
                    report.es_count,
                    len(report.missing_in_es),
                    len(report.missing_in_pg),
                )
                raise RuntimeError(report.reason or "PG 与 ES 索引计数不一致")

            item = await service.version_repository.get_for_update(
                tenant_id, kb_id, version
            )
            if item is None or item.status != "building":
                return
            item.status = "ready"
            item.completed_at = datetime.now(UTC)
            item.error_message = None
            await db.commit()
            logger.info(
                "INDEX_VERSION_READY | tenant_id=%s | kb_id=%s | version=%s | "
                "document_count=%s | chunk_count=%s | relation_count=%s | "
                "pg_count=%s | es_count=%s",
                tenant_id,
                kb_id,
                version,
                item.document_count,
                chunk_count,
                relation_count,
                report.pg_count,
                report.es_count,
            )
        except Exception as exc:
            await db.rollback()
            await service._mark_rebuild_failed(tenant_id, kb_id, version, str(exc))
            raise
    finally:
        await db.close()


__all__ = [
    "finalize_index_version_task",
    "index_document_task",
    "index_kb_batch_task",
]
