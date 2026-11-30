from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import TenantContext
from app.core.config import settings
from app.core.rag.contracts import TASK_RESEARCH
from app.core.rag.tiers import TIERS, RetrievalTier
from app.repositories.knowledge_base_repository import KnowledgeBaseRepository
from app.repositories.tenant_repository import TenantRepository
from app.schemas.auth import (
    AuthLimits,
    AuthMeData,
    AuthUsage,
    TierDescriptor,
)
from app.services.rate_limit_service import get_rate_limit_service
from app.services.research_limits import MAX_RESEARCH_CANDIDATES, MAX_RESEARCH_ROUNDS


def tier_descriptors() -> dict[str, TierDescriptor]:
    """Describe the three tiers, from the declarations the compiler reads.

    The client renders its tier picker from this object, so the numbers
    it shows and the numbers the server executes come from one source.
    The frontend used to keep a hand-written copy of the same numbers
    (``frontend/src/utils/tenantPlan.ts``), which silently went stale.

    The Research flow is described too, but it is not a tier: it is the
    ``quality`` configuration plus the planner and the multi-round loop.
    """
    descriptors = {name: _descriptor(tier) for name, tier in TIERS.items()}
    quality = TIERS["quality"]
    # The Research flow is the ``quality`` retrieval configuration plus
    # the planning loop. Only the loop's bounds are its own, so only they
    # are added — the retrieval half is *read* from the tier, not
    # restated, so the two cannot drift.
    descriptors[TASK_RESEARCH] = TierDescriptor(
        label="深度研究",
        description="quality 检索配置 + 规划器 / 裁决器 / 多轮",
        params=[
            *quality.params(),
            f"多轮：最多{MAX_RESEARCH_ROUNDS}轮 / 最多{MAX_RESEARCH_CANDIDATES}个候选",
        ],
        config={
            **quality.as_dict(),
            "task": TASK_RESEARCH,
            "max_rounds": MAX_RESEARCH_ROUNDS,
            "max_candidates": MAX_RESEARCH_CANDIDATES,
        },
    )
    return descriptors


def _descriptor(tier: RetrievalTier) -> TierDescriptor:
    return TierDescriptor(
        label=tier.label,
        description=tier.summary,
        params=tier.params(),
        config=tier.as_dict(),
    )


class AuthMeService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.tenant_repository = TenantRepository(db)
        self.knowledge_base_repository = KnowledgeBaseRepository(db)

    async def get_me_data(self, tenant_ctx: TenantContext) -> AuthMeData:
        await self._assert_tenant_exists(tenant_ctx.tenant_id)
        kb_count = await self.knowledge_base_repository.count_by_tenant(tenant_ctx.tenant_id)
        retrieve_daily = await get_rate_limit_service().get_daily_retrieve_count(
            tenant_ctx.tenant_id
        )
        return AuthMeData(
            tenant_id=tenant_ctx.tenant_id,
            tenant_name=tenant_ctx.tenant_name,
            key_prefix=tenant_ctx.key_prefix,
            key_name=tenant_ctx.key_name,
            limits=AuthLimits(
                retrieve_qps=settings.retrieve_qps,
                retrieve_daily=settings.retrieve_daily_limit,
                max_kb=settings.max_kb,
                max_kb_per_retrieve=settings.multi_kb_max,
                max_documents_per_kb=settings.max_documents_per_kb,
                max_processing_documents=settings.max_processing_documents,
            ),
            usage=AuthUsage(
                kb_count=kb_count,
                retrieve_daily=retrieve_daily,
            ),
            tiers=tier_descriptors(),
        )

    async def _assert_tenant_exists(self, tenant_id: str) -> None:
        from app.core.exceptions import AppError, ErrorCode

        tenant = await self.tenant_repository.get_by_id(tenant_id)
        if tenant is None:
            raise AppError(
                ErrorCode.NOT_FOUND,
                msg="租户不存在",
                context={"tenant_id": tenant_id},
            )


__all__ = ["AuthMeService", "tier_descriptors"]
