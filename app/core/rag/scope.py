"""The single scope resolver.

Before this module there were two ways to answer "which knowledge bases,
which index version, which schema version does this request touch?":

* the three private methods of the retrieve adapter
  (``_load_knowledge_bases``, ``_resolve_index_versions`` and
  ``_resolve_schema_versions``), and
* the Research adapter, which reached *back* into those private methods
  to resolve its own scope.

The second arrangement is the classic "child reaches into the parent's
privates" anti-pattern: it made the Research path depend on the
*implementation* of the retrieve path rather than on a contract, and it
made the scope rules impossible to test in isolation.

:class:`ScopeResolver` is now the only implementation. It is also the
single owner of the chunk repository, so the tenant → knowledge base →
index version chain and the chunks it points at are one concern. Both
adapters build one and hand it to the kernel.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ErrorCode
from app.core.index_schema import schema_for_index_version
from app.core.logging import get_logger
from app.core.rag.models import RetrievalScope
from app.db.async_session import SessionFactory, get_session_factory
from app.providers.query.base import KnowledgeBaseQueryContext
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.index_version_repository import IndexVersionRepository
from app.repositories.knowledge_base_repository import KnowledgeBaseRepository
from app.repositories.tenant_repository import TenantRepository

logger = get_logger(__name__)

#: The index versions a request may be served from.
QUERYABLE_INDEX_STATUSES = frozenset({"active", "ready", "archived"})


class ScopeResolver:
    """Resolves the tenant → knowledge base → index version chain."""

    def __init__(
        self,
        db: AsyncSession | None = None,
        *,
        session_factory: SessionFactory | None = None,
        knowledge_base_repository: Any | None = None,
        index_version_repository: Any | None = None,
        chunk_repository: Any | None = None,
        tenant_repository: Any | None = None,
    ) -> None:
        self.db = db
        self.session_factory = session_factory or get_session_factory()
        self.knowledge_base_repository = (
            knowledge_base_repository or KnowledgeBaseRepository(db)
        )
        self.index_version_repository = (
            index_version_repository or IndexVersionRepository(db)
        )
        self.chunk_repository = chunk_repository or ChunkRepository(
            db, session_factory=self.session_factory
        )
        self.tenant_repository = tenant_repository or TenantRepository(db)

    async def resolve_tenant(self, tenant_id: str) -> Any:
        """Load the tenant or fail with ``NOT_FOUND``."""
        tenant = await self.tenant_repository.get_by_id(tenant_id)
        if tenant is None:
            raise AppError(
                ErrorCode.NOT_FOUND,
                msg="租户不存在",
                context={"tenant_id": tenant_id},
            )
        return tenant

    async def resolve(
        self,
        *,
        tenant_id: str,
        kb_ids: list[str],
        requested_version: str | None = None,
        index_version_overrides: dict[str, str] | None = None,
    ) -> RetrievalScope:
        """Resolve the full scope of one retrieval run."""
        knowledge_bases = await self.load_knowledge_bases(tenant_id, kb_ids)
        index_versions = await self.resolve_index_versions(
            tenant_id,
            knowledge_bases,
            requested_version=requested_version,
            index_version_overrides=index_version_overrides,
        )
        schema_versions = await self.resolve_schema_versions(
            tenant_id,
            knowledge_bases,
            index_versions=index_versions,
        )
        return RetrievalScope(
            tenant_id=tenant_id,
            kb_ids=tuple(str(kb.id) for kb in knowledge_bases),
            knowledge_bases=tuple(knowledge_bases),
            index_versions=index_versions,
            schema_versions=schema_versions,
            query_context=self.build_query_context(knowledge_bases),
        )

    async def load_knowledge_bases(
        self,
        tenant_id: str,
        kb_ids: list[str],
    ) -> list[Any]:
        """Load every requested knowledge base, scoped to the tenant."""
        knowledge_bases: list[Any] = []
        for kb_id in kb_ids:
            knowledge_base = await self.knowledge_base_repository.get_by_id_and_tenant(
                kb_id, tenant_id
            )
            if knowledge_base is None:
                raise AppError(
                    ErrorCode.KNOWLEDGE_BASE_NOT_FOUND,
                    context={
                        "tenant_id": tenant_id,
                        "kb_id": kb_id,
                        "missing_kb_id": kb_id,
                    },
                )
            knowledge_bases.append(knowledge_base)
        return knowledge_bases

    async def resolve_index_versions(
        self,
        tenant_id: str,
        knowledge_bases: list[Any],
        *,
        requested_version: str | None,
        index_version_overrides: dict[str, str] | None,
    ) -> dict[str, str]:
        """Resolve the build generation every knowledge base is served from."""
        resolved: dict[str, str] = {}
        for knowledge_base in knowledge_bases:
            if index_version_overrides and knowledge_base.id in index_version_overrides:
                version = index_version_overrides[knowledge_base.id]
            elif requested_version:
                version = requested_version
            else:
                version = knowledge_base.active_index_version
            item = await self.index_version_repository.get(tenant_id, knowledge_base.id, version)
            if item is None or item.status not in QUERYABLE_INDEX_STATUSES:
                raise AppError(
                    ErrorCode.NOT_FOUND,
                    msg="索引版本不存在或不可查询",
                    context={
                        "tenant_id": tenant_id,
                        "kb_id": knowledge_base.id,
                        "index_version": version,
                        "status": item.status if item else None,
                    },
                )
            resolved[knowledge_base.id] = version
        return resolved

    async def resolve_schema_versions(
        self,
        tenant_id: str,
        knowledge_bases: list[Any],
        *,
        index_versions: dict[str, str],
    ) -> dict[str, str]:
        """Resolve the index *format* of every queried knowledge base.

        The format is a property of the build, not of its name, so it
        is read from the index version row. The generation name is only
        a fallback for rows that predate the schema split.
        """
        resolved: dict[str, str] = {}
        for knowledge_base in knowledge_bases:
            version = index_versions.get(knowledge_base.id)
            if not version:
                continue
            item = await self.index_version_repository.get(
                tenant_id, knowledge_base.id, version
            )
            if item is not None and item.schema_version:
                resolved[knowledge_base.id] = item.schema_version
            else:
                resolved[knowledge_base.id] = schema_for_index_version(version)
        return resolved

    async def resolve_empty_reason(
        self,
        tenant_id: str,
        kb_ids: list[str],
        chunks: list[dict],
        index_versions: dict[str, str] | None = None,
    ) -> str | None:
        """Explain *why* a retrieval returned nothing."""
        if chunks:
            return None
        indexed = await self.count_indexed_chunks(tenant_id, kb_ids, index_versions=index_versions)
        if indexed == 0:
            return "no_indexed_chunks"
        return "no_chunks_matched"

    async def count_indexed_chunks(
        self,
        tenant_id: str,
        kb_ids: list[str],
        index_versions: dict[str, str] | None = None,
    ) -> int:
        total = 0
        for kb_id in kb_ids:
            total += await self.chunk_repository.count_by_kb_id(
                tenant_id,
                kb_id,
                index_version=index_versions.get(kb_id) if index_versions else None,
            )
        return total

    @staticmethod
    def build_query_context(knowledge_bases: list[Any]) -> KnowledgeBaseQueryContext:
        """Build the query-processing context of the knowledge bases."""
        if not knowledge_bases:
            return KnowledgeBaseQueryContext(name="", description=None, settings={})
        primary = knowledge_bases[0]
        if len(knowledge_bases) == 1:
            return KnowledgeBaseQueryContext(
                name=primary.name,
                description=primary.description,
                settings=primary.settings or {},
            )

        names = "、".join(kb.name for kb in knowledge_bases)
        descriptions = [kb.description for kb in knowledge_bases if kb.description]
        merged_description = "\n".join(descriptions) if descriptions else f"联合检索知识库：{names}"
        return KnowledgeBaseQueryContext(
            name=names,
            description=merged_description,
            settings=primary.settings or {},
        )


__all__ = ["QUERYABLE_INDEX_STATUSES", "ScopeResolver"]
