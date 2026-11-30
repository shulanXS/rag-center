from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError, ErrorCode
from app.core.index_schema import (
    normalize_schema_version,
    schema_for_index_version,
)
from app.core.index_versions import DEFAULT_INDEX_VERSION
from app.core.logging import get_logger
from app.models.index_version import KnowledgeBaseIndexVersion
from app.repositories.chunk_relation_repository import ChunkRelationRepository
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.document_repository import DocumentRepository
from app.repositories.index_version_repository import IndexVersionRepository
from app.repositories.knowledge_base_repository import KnowledgeBaseRepository
from app.schemas.knowledge_base import IndexVersionData, RebuildIndexData
from app.services.consistency_service import ConsistencyService
from app.services.indexing_service import create_indexing_service
from app.services.outbox_service import OutboxService
from app.services.reference_relation_service import ReferenceRelationService
from app.utils.id_generator import generate_uuid
from app.utils.status import DocumentStatus

logger = get_logger(__name__)
VERSION_RE = re.compile(r"^v(\d+)$")


def _advisory_lock_key(tenant_id: str, kb_id: str) -> int:
    """Stable 64-bit key for ``pg_advisory_xact_lock``.

    The key is derived from the tenant and knowledge base identifiers
    so that locks on different knowledge bases never contend.
    """
    import hashlib

    digest = hashlib.sha256(f"{tenant_id}:{kb_id}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def utc_now() -> datetime:
    return datetime.now(UTC)


class IndexVersionService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.knowledge_base_repository = KnowledgeBaseRepository(db)
        self.version_repository = IndexVersionRepository(db)
        self.document_repository = DocumentRepository(db)
        self.chunk_repository = ChunkRepository(db)
        self.relation_repository = ChunkRelationRepository(db)
        self.outbox = OutboxService(db)
        self.consistency = ConsistencyService(db)

    async def create_initial(
        self,
        *,
        tenant_id: str,
        kb_id: str,
        version: str = DEFAULT_INDEX_VERSION,
        schema_version: str | None = None,
    ) -> None:
        build_id = generate_uuid()
        await self.version_repository.create(
            KnowledgeBaseIndexVersion(
                id=generate_uuid(),
                build_id=build_id,
                tenant_id=tenant_id,
                kb_id=kb_id,
                version=version,
                schema_version=normalize_schema_version(
                    schema_version or schema_for_index_version(version)
                ),
                status="active",
                document_count=0,
                chunk_count=0,
                completed_at=utc_now(),
                activated_at=utc_now(),
            )
        )

    async def list_versions(
        self, tenant_id: str, kb_id: str
    ) -> list[IndexVersionData]:
        await self._get_kb_or_raise(tenant_id, kb_id)
        items = await self.version_repository.list_by_kb(tenant_id, kb_id)
        return [self._to_data(item) for item in items]

    async def queue_rebuild(self, tenant_id: str, kb_id: str) -> RebuildIndexData:
        data = await self.start_rebuild(tenant_id, kb_id)

        # Dispatch the rebuild as independent batch tasks. Each batch
        # task increments ``completed_batches`` on the version row and
        # the one that observes the last batch performs the
        # finalisation. No Celery ``chain`` is used: a chain aborts on
        # the first failure, which used to leave the version stuck in
        # ``building`` forever and permanently lock the knowledge base.
        await self.rebuild_dispatch(tenant_id, kb_id, data.version)
        return data

    async def start_rebuild(self, tenant_id: str, kb_id: str) -> RebuildIndexData:
        await self._get_kb_or_raise(tenant_id, kb_id)
        if await self.version_repository.get_building(tenant_id, kb_id) is not None:
            raise AppError(
                ErrorCode.SYSTEM_BUSY,
                msg="该知识库已有索引版本正在构建",
                context={"tenant_id": tenant_id, "kb_id": kb_id},
            )
        version = await self._next_version(tenant_id, kb_id)
        item = await self.version_repository.create(
            KnowledgeBaseIndexVersion(
                id=generate_uuid(),
                build_id=generate_uuid(),
                tenant_id=tenant_id,
                kb_id=kb_id,
                version=version,
                schema_version=normalize_schema_version(
                    schema_for_index_version(version)
                ),
                status="building",
                document_count=0,
                chunk_count=0,
                total_batches=0,
                completed_batches=0,
                failed_batches=0,
                indexed_document_count=0,
            )
        )
        await self.db.commit()
        return RebuildIndexData(kb_id=kb_id, version=item.version, status=item.status)

    async def rebuild(self, tenant_id: str, kb_id: str, version: str) -> None:
        item = await self.version_repository.get(tenant_id, kb_id, version)
        if item is None or item.status != "building":
            return
        documents = await self.document_repository.list_by_kb_id(kb_id)
        documents = [
            document
            for document in documents
            if document.tenant_id == tenant_id
            and document.status == DocumentStatus.SUCCESS
            and document.content.strip()
        ]
        # In-process rebuild: used by tests and the legacy single-shot
        # path. Production uses ``rebuild_dispatch`` which fans the
        # work out to Celery sub-tasks.
        try:
            indexing_service = create_indexing_service(self.db)
            for document in documents:
                await indexing_service.index_document_version(
                    document,
                    index_version=version,
                    commit=True,
                    schema_version=item.schema_version,
                    build_id=item.build_id,
                )
            relation_count = await ReferenceRelationService(self.db).rebuild(
                tenant_id=tenant_id,
                kb_id=kb_id,
                index_version=version,
            )
            item.document_count = len(documents)
            item.chunk_count = await self.chunk_repository.count_by_kb_id(
                tenant_id, kb_id, index_version=version
            )
            await self.db.commit()

            # Same invariant as the Celery path: the build is only
            # ``ready`` when the derived index matches the source of
            # truth.
            consistency = ConsistencyService(self.db)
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
                raise RuntimeError(
                    report.reason or "PG 与 ES 索引计数不一致"
                )
            item.status = "ready"
            item.completed_at = utc_now()
            item.error_message = None
            await self.db.commit()
            logger.info(
                "INDEX_VERSION_READY | tenant_id=%s | kb_id=%s | version=%s | "
                "document_count=%s | chunk_count=%s | relation_count=%s",
                tenant_id,
                kb_id,
                version,
                item.document_count,
                item.chunk_count,
                relation_count,
            )
        except Exception as exc:
            await self._mark_rebuild_failed(tenant_id, kb_id, version, str(exc))
            raise

    async def rebuild_dispatch(
        self,
        tenant_id: str,
        kb_id: str,
        version: str,
        *,
        batch_size: int | None = None,
    ) -> int:
        """Fan out the rebuild work to independent Celery batch tasks.

        Returns the number of sub-tasks dispatched.

        The batches are **not** chained. Each batch task is dispatched
        on its own and, when it finishes, increments
        ``completed_batches`` on the version row. Whichever task
        observes ``completed_batches == total_batches`` performs the
        finalisation under a row lock, so exactly one winner flips the
        version to ``ready``.

        A Celery ``chain`` was the previous design and it was the root
        cause of the "knowledge base permanently locked" defect: a
        single failing batch aborted the chain, the finalisation task
        never ran, and the version stayed ``building`` forever. With
        independent tasks a failure is recorded on the version row and
        the build converges to ``failed`` instead.
        """
        from app.tasks.indexing import index_kb_batch_task

        effective_batch_size = batch_size or settings.index_build_batch_size

        documents = await self.document_repository.list_by_kb_id(kb_id)
        documents = [
            document
            for document in documents
            if document.tenant_id == tenant_id
            and document.status == DocumentStatus.SUCCESS
            and document.content.strip()
        ]
        batches = [
            documents[i : i + effective_batch_size]
            for i in range(0, len(documents), effective_batch_size)
        ]

        item = await self.version_repository.get(tenant_id, kb_id, version)
        if item is not None:
            item.total_batches = len(batches)
            item.completed_batches = 0
            item.failed_batches = 0
            item.indexed_document_count = 0
            await self.db.commit()

        # No documents: nothing to batch. Finalise straight away so
        # the version does not linger in ``building``.
        if not batches:
            from app.tasks.indexing import finalize_index_version_task

            finalize_index_version_task.delay(tenant_id, kb_id, version)
            return 0

        for batch_idx, batch in enumerate(batches):
            index_kb_batch_task.delay(
                tenant_id,
                kb_id,
                version,
                batch_idx,
                [document.id for document in batch],
            )
        return len(batches)

    async def _mark_rebuild_failed(
        self,
        tenant_id: str,
        kb_id: str,
        version: str,
        error: str,
    ) -> None:
        """Roll back partial chunks/relations and mark the version as
        failed. Used by both the in-process and the batched rebuild
        paths.

        The PG cleanup happens first and the ES cleanup is announced
        through the outbox — ES is a derived index, so a failing ES
        must never prevent the authoritative PG state from converging
        to ``failed``.
        """
        try:
            await self.chunk_repository.delete_by_kb_version(tenant_id, kb_id, version)
            await self.relation_repository.delete_by_kb_version(tenant_id, kb_id, version)
            await self.outbox.emit_kb_version_deleted(
                tenant_id=tenant_id,
                kb_id=kb_id,
                index_version=version,
            )
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception(
                "INDEX_VERSION_CLEANUP_FAILED | tenant_id=%s | kb_id=%s | version=%s",
                tenant_id,
                kb_id,
                version,
            )
        item = await self.version_repository.get(tenant_id, kb_id, version)
        if item is not None:
            item.status = "failed"
            item.error_message = error[:2000]
            item.completed_at = utc_now()
            await self.db.commit()

    async def activate(
        self, tenant_id: str, kb_id: str, version: str
    ) -> IndexVersionData:
        knowledge_base = await self._get_kb_or_raise(tenant_id, kb_id)
        target = await self.version_repository.get(tenant_id, kb_id, version)
        if target is None:
            raise AppError(ErrorCode.NOT_FOUND, msg="索引版本不存在")
        if target.status == "active":
            return self._to_data(target)
        if target.status not in {"ready", "archived"}:
            raise AppError(
                ErrorCode.PARAM_ERROR,
                msg="只有已就绪或已归档的索引版本可以激活",
                context={"status": target.status, "version": version},
            )

        current = await self.version_repository.get(
            tenant_id, kb_id, knowledge_base.active_index_version
        )
        if current is not None and current.status == "active":
            current.status = "archived"
            await self.db.flush()
        target.status = "active"
        target.activated_at = utc_now()
        knowledge_base.active_index_version = version
        await self.db.commit()
        await self.db.refresh(target)
        return self._to_data(target)

    async def delete_version(self, tenant_id: str, kb_id: str, version: str) -> None:
        knowledge_base = await self._get_kb_or_raise(tenant_id, kb_id)
        item = await self.version_repository.get(tenant_id, kb_id, version)
        if item is None:
            raise AppError(ErrorCode.NOT_FOUND, msg="索引版本不存在")
        if knowledge_base.active_index_version == version or item.status == "active":
            raise AppError(ErrorCode.PARAM_ERROR, msg="活动索引版本不能删除")
        if item.status == "building":
            raise AppError(ErrorCode.SYSTEM_BUSY, msg="正在构建的索引版本不能删除")

        await self.relation_repository.delete_by_kb_version(tenant_id, kb_id, version)
        await self.chunk_repository.delete_by_kb_version(tenant_id, kb_id, version)
        # ES cleanup is a projection of the PG delete, not a
        # precondition for it.
        await self.outbox.emit_kb_version_deleted(
            tenant_id=tenant_id,
            kb_id=kb_id,
            index_version=version,
        )
        await self.version_repository.delete(item)
        await self.db.commit()

    async def ensure_not_building(self, tenant_id: str, kb_id: str) -> None:
        if await self.version_repository.get_building(tenant_id, kb_id) is not None:
            raise AppError(
                ErrorCode.SYSTEM_BUSY,
                msg="知识库正在构建新索引，暂时不能修改文档",
                context={"tenant_id": tenant_id, "kb_id": kb_id},
            )

    # ------------------------------------------------------------------
    # Build state machine
    # ------------------------------------------------------------------

    async def record_batch_success(
        self,
        tenant_id: str,
        kb_id: str,
        version: str,
        *,
        document_count: int = 0,
    ) -> bool:
        """Record a successful batch and report whether the build is done.

        The counter update happens in its own transaction so that a
        crashed worker cannot lose the progress other batches made.

        The row is locked with ``SELECT ... FOR UPDATE`` before the
        counters are read and written. Without the lock two batches
        that finish at the same time would both read the same
        ``completed_batches`` value and both write ``n + 1`` — the
        counter would then never reach ``total_batches`` and the build
        would stall in ``building`` until the stale-build reaper killed
        it.

        Returns ``True`` when this batch was the last one, meaning the
        caller should attempt finalisation.
        """
        item = await self.version_repository.get_for_update(
            tenant_id, kb_id, version
        )
        if item is None or item.status != "building":
            return False
        item.completed_batches = (item.completed_batches or 0) + 1
        item.indexed_document_count = (item.indexed_document_count or 0) + document_count
        await self.db.commit()
        total = item.total_batches or 0
        return total > 0 and item.completed_batches >= total

    async def record_batch_failure(
        self,
        tenant_id: str,
        kb_id: str,
        version: str,
        *,
        error: str,
    ) -> None:
        """Record a failed batch and converge the build to ``failed``.

        This is what prevents the "permanently locked knowledge base"
        failure mode: a batch that cannot succeed must not leave the
        version in ``building`` forever.
        """
        item = await self.version_repository.get(tenant_id, kb_id, version)
        if item is None or item.status != "building":
            return
        item.failed_batches = (item.failed_batches or 0) + 1
        await self.db.commit()
        await self._mark_rebuild_failed(tenant_id, kb_id, version, error)

    async def reap_stale_builds(
        self, *, stale_minutes: int | None = None
    ) -> list[str]:
        """Fail every build that has been stuck in ``building`` too long.

        Returns the list of reaped version identifiers. A knowledge base
        whose build died (worker crash, lost broker message, batch
        failure) becomes mutable again instead of being bricked.
        """
        minutes = (
            stale_minutes if stale_minutes is not None else settings.index_build_stale_minutes
        )
        cutoff = utc_now() - timedelta(minutes=minutes)
        stale_items = await self.version_repository.list_building_before(cutoff)
        reaped: list[str] = []
        for item in stale_items:
            logger.warning(
                "STALE_INDEX_VERSION_REAP | tenant_id=%s | kb_id=%s | version=%s | "
                "age_minutes=%s",
                item.tenant_id,
                item.kb_id,
                item.version,
                minutes,
            )
            await self._mark_rebuild_failed(
                item.tenant_id,
                item.kb_id,
                item.version,
                f"索引构建超时（超过 {minutes} 分钟未完成），已自动标记为失败",
            )
            reaped.append(item.version)
        return reaped

    async def _next_version(self, tenant_id: str, kb_id: str) -> str:
        """Allocate the next build generation for a knowledge base.

        Two concurrent rebuild requests would previously compute the
        same ``vN`` and collide on the
        ``uq_kb_index_versions_tenant_kb_version`` unique constraint.
        A PostgreSQL transaction-scoped advisory lock keyed on
        (tenant, kb) serialises the allocation so the second caller
        waits and then sees the first caller's row.
        """
        lock_key = _advisory_lock_key(tenant_id, kb_id)
        try:
            await self.db.execute(select(func.pg_advisory_xact_lock(lock_key)))
        except Exception:  # noqa: BLE001 - the advisory lock is best-effort hardening
            # The advisory lock is a best-effort hardening measure; if
            # the database does not support it we fall back to the
            # previous behaviour rather than failing the rebuild.
            await self.db.rollback()
            logger.warning(
                "INDEX_VERSION_ADVISORY_LOCK_UNAVAILABLE | tenant_id=%s | kb_id=%s",
                tenant_id,
                kb_id,
            )

        numbers = []
        for item in await self.version_repository.list_by_kb(tenant_id, kb_id):
            match = VERSION_RE.match(item.version)
            if match:
                numbers.append(int(match.group(1)))
        return f"v{max(numbers, default=1) + 1}"

    async def _get_kb_or_raise(self, tenant_id: str, kb_id: str):
        knowledge_base = await self.knowledge_base_repository.get_by_id_and_tenant(
            kb_id, tenant_id
        )
        if knowledge_base is None:
            raise AppError(
                ErrorCode.KNOWLEDGE_BASE_NOT_FOUND,
                context={"tenant_id": tenant_id, "kb_id": kb_id},
            )
        return knowledge_base

    @staticmethod
    def _to_data(item: KnowledgeBaseIndexVersion) -> IndexVersionData:
        return IndexVersionData(
            version=item.version,
            status=item.status,
            document_count=item.document_count,
            chunk_count=item.chunk_count,
            error_message=item.error_message,
            created_at=item.created_at,
            completed_at=item.completed_at,
            activated_at=item.activated_at,
        )
