from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.index_version import KnowledgeBaseIndexVersion


class IndexVersionRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def create(self, item: KnowledgeBaseIndexVersion) -> KnowledgeBaseIndexVersion:
        self.db.add(item)
        await self.db.flush()
        return item

    async def get(
        self, tenant_id: str, kb_id: str, version: str
    ) -> KnowledgeBaseIndexVersion | None:
        stmt = select(KnowledgeBaseIndexVersion).where(
            KnowledgeBaseIndexVersion.tenant_id == tenant_id,
            KnowledgeBaseIndexVersion.kb_id == kb_id,
            KnowledgeBaseIndexVersion.version == version,
        )
        return await self.db.scalar(stmt)

    async def get_building(
        self, tenant_id: str, kb_id: str
    ) -> KnowledgeBaseIndexVersion | None:
        stmt = select(KnowledgeBaseIndexVersion).where(
            KnowledgeBaseIndexVersion.tenant_id == tenant_id,
            KnowledgeBaseIndexVersion.kb_id == kb_id,
            KnowledgeBaseIndexVersion.status == "building",
        )
        return await self.db.scalar(stmt)

    async def get_for_update(
        self, tenant_id: str, kb_id: str, version: str
    ) -> KnowledgeBaseIndexVersion | None:
        """Load the version row with ``SELECT ... FOR UPDATE``.

        Used by the finalisation step so that exactly one batch task
        wins the race to flip the version to ``ready``.
        """
        stmt = (
            select(KnowledgeBaseIndexVersion)
            .where(
                KnowledgeBaseIndexVersion.tenant_id == tenant_id,
                KnowledgeBaseIndexVersion.kb_id == kb_id,
                KnowledgeBaseIndexVersion.version == version,
            )
            .with_for_update()
        )
        return await self.db.scalar(stmt)

    async def list_building_before(
        self, cutoff: datetime
    ) -> list[KnowledgeBaseIndexVersion]:
        """All versions still in ``building`` that were created before the cutoff."""
        stmt = select(KnowledgeBaseIndexVersion).where(
            KnowledgeBaseIndexVersion.status == "building",
            KnowledgeBaseIndexVersion.created_at < cutoff,
        )
        result = await self.db.scalars(stmt)
        return list(result.all())

    async def list_by_kb(
        self, tenant_id: str, kb_id: str
    ) -> list[KnowledgeBaseIndexVersion]:
        stmt = (
            select(KnowledgeBaseIndexVersion)
            .where(
                KnowledgeBaseIndexVersion.tenant_id == tenant_id,
                KnowledgeBaseIndexVersion.kb_id == kb_id,
            )
            .order_by(KnowledgeBaseIndexVersion.created_at.desc())
        )
        result = await self.db.scalars(stmt)
        return list(result.all())

    async def delete(self, item: KnowledgeBaseIndexVersion) -> None:
        await self.db.delete(item)
        await self.db.flush()
