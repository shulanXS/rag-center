from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError, ErrorCode
from app.repositories.document_repository import DocumentRepository
from app.repositories.knowledge_base_repository import KnowledgeBaseRepository
from app.repositories.tenant_repository import TenantRepository


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """The deployment's resource limits.

    These used to be fields of a tenant's purchased plan, resolved per
    request through ``PlanContext``. They are not a billing artefact:
    they protect Redis, the model providers and the indexing worker. A
    second deployment with different pressure changes its settings, not
    a row in ``tenants``.
    """

    max_kb: int
    max_documents_per_kb: int
    max_processing_documents: int

    @classmethod
    def from_settings(cls) -> ResourceLimits:
        return cls(
            max_kb=settings.max_kb,
            max_documents_per_kb=settings.max_documents_per_kb,
            max_processing_documents=settings.max_processing_documents,
        )


class QuotaService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.tenant_repository = TenantRepository(db)
        self.knowledge_base_repository = KnowledgeBaseRepository(db)
        self.document_repository = DocumentRepository(db)
        self.limits = ResourceLimits.from_settings()

    async def _assert_tenant_exists(self, tenant_id: str) -> None:
        tenant = await self.tenant_repository.get_by_id(tenant_id)
        if tenant is None:
            raise AppError(
                ErrorCode.NOT_FOUND,
                msg="租户不存在",
                context={"tenant_id": tenant_id},
            )

    async def check_create_kb(self, tenant_id: str) -> None:
        await self._assert_tenant_exists(tenant_id)
        kb_count = await self.knowledge_base_repository.count_by_tenant(tenant_id)
        if kb_count >= self.limits.max_kb:
            raise AppError(
                ErrorCode.QUOTA_EXCEEDED,
                msg=f"知识库数量已达上限（{self.limits.max_kb}）",
                context={
                    "tenant_id": tenant_id,
                    "max_kb": self.limits.max_kb,
                    "current_kb": kb_count,
                },
            )

    async def check_upload_document(self, tenant_id: str, kb_id: str) -> None:
        await self._assert_tenant_exists(tenant_id)
        doc_count = await self.document_repository.count_by_kb_id(kb_id)
        if doc_count >= self.limits.max_documents_per_kb:
            raise AppError(
                ErrorCode.QUOTA_EXCEEDED,
                msg=f"单库文档数已达上限（{self.limits.max_documents_per_kb}）",
                context={
                    "tenant_id": tenant_id,
                    "kb_id": kb_id,
                    "max_documents_per_kb": self.limits.max_documents_per_kb,
                    "current_documents": doc_count,
                },
            )
        await self._check_processing_quota(tenant_id)

    async def check_reindex(self, tenant_id: str) -> None:
        await self._assert_tenant_exists(tenant_id)
        await self._check_processing_quota(tenant_id)

    async def _check_processing_quota(self, tenant_id: str) -> None:
        processing_count = await self.document_repository.count_processing_by_tenant(tenant_id)
        if processing_count >= self.limits.max_processing_documents:
            raise AppError(
                ErrorCode.QUOTA_EXCEEDED,
                msg=f"并发索引任务已达上限（{self.limits.max_processing_documents}）",
                context={
                    "tenant_id": tenant_id,
                    "max_processing_documents": self.limits.max_processing_documents,
                    "current_processing": processing_count,
                },
            )


__all__ = ["QuotaService", "ResourceLimits"]
