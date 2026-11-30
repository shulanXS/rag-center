"""The Research flow's retrieval configuration.

Research is not a fourth tier. It runs the ``quality`` tier's retrieval
configuration and adds the planner, the decider and the multi-round loop
on top. These tests assert that the two cannot drift: the spec Research
compiles is the ``quality`` tier's, and there is no second declaration
to disagree with it.
"""

from types import SimpleNamespace

import pytest

from app.core.exceptions import AppError, ErrorCode
from app.core.rag.spec import RESEARCH_TIER, RunSpecBuilder
from app.core.rag.tiers import TIERS
from app.schemas.rag import EvidenceItem, EvidencePack, RetrieveRequest
from app.schemas.research import ResearchAspect, ResearchRequest
from app.services.research_decider_service import DeciderResult
from app.services.research_finalizer_service import FinalizerResult
from app.services.research_planner_service import PlannerResult
from app.services.research_service import ResearchRunResult, ResearchService


def test_research_runs_the_quality_tier():
    assert RESEARCH_TIER == "quality"
    assert TIERS[RESEARCH_TIER].retrieval == "hybrid"


def test_research_does_not_declare_a_second_configuration():
    """The three synonyms are gone: one flow name, one tier reference."""
    import app.core.rag.contracts as contracts

    for removed in (
        "RESEARCH_CONTRACT",
        "RESEARCH_PROFILE",
        "RESEARCH_METADATA_PROFILE",
        "RESEARCH_PROFILE_NAME",
        "research_config",
        "RESEARCH_TOP_K",
        "RESEARCH_INDEX_VERSION",
    ):
        assert not hasattr(contracts, removed), f"{removed} should be gone"


def test_research_checks_rate_once_without_local_retrieval_log_write(monkeypatch):
    class FakeTenantRepository:
        def __init__(self, db):
            pass

        async def get_by_id(self, tenant_id):
            return SimpleNamespace(id=tenant_id)

    class FakeRateLimit:
        def __init__(self):
            self.checks = 0

        async def check_retrieve(self, *args, **kwargs):
            self.checks += 1

    class FakeDb:
        def __init__(self):
            self.commits = 0

        async def commit(self):
            self.commits += 1

    class FakeObservability:
        def __init__(self, **kwargs):
            self.trace_id = "trace-1"

        async def start(self, **kwargs):
            self.tier = kwargs["tier"]

        async def record_planner(self, value):
            pass

        async def record_round(self, value):
            pass

        async def record_decider(self, value, **kwargs):
            pass

        async def record_finalizer(self, value):
            pass

        async def finish(self, **kwargs):
            self.stop_reason = kwargs["stop_reason"]

    db = FakeDb()

    rag = SimpleNamespace(
        db=db,
        chunk_repository=SimpleNamespace(),
        pass_service=SimpleNamespace(),
        vector_store=SimpleNamespace(name="pgvector"),
    )
    rate_limit = FakeRateLimit()
    monkeypatch.setattr("app.services.research_service.TenantRepository", FakeTenantRepository)
    monkeypatch.setattr(
        "app.services.research_service.get_rate_limit_service",
        lambda: rate_limit,
    )
    monkeypatch.setattr(
        "app.services.research_service.ResearchObservability",
        FakeObservability,
    )
    service = ResearchService(rag_service=rag)

    from app.core.rag.models import RetrievalScope

    async def _resolve_scope(**_kwargs):
        return RetrievalScope(
            tenant_id="tenant",
            kb_ids=("kb",),
            knowledge_bases=(
                SimpleNamespace(
                    id="kb",
                    name="规则库",
                    description="规则",
                    active_index_version="v2",
                ),
            ),
            index_versions={"kb": "v2"},
            schema_versions={"kb": "v2"},
        )

    service.scope_resolver.resolve = _resolve_scope

    evidence_pack = EvidencePack(
        status="complete",
        groups=[],
        items=[
            EvidenceItem(
                evidence_id="E1",
                chunk_id="chunk-1",
                kb_id="kb",
                document_id="doc-1",
                title="规则",
                index_version="v2",
                content="真实证据",
                source="hybrid",
            )
        ],
    )

    async def fake_run(
        *,
        state,
        request,
        knowledge_bases,
        allow_supplement=True,
        scope=None,
        config=None,
    ):
        assert allow_supplement is True
        # The compiled configuration is the one the kernel executes.
        assert config is not None
        quality = TIERS[RESEARCH_TIER]
        assert config.mode == quality.retrieval
        assert config.top_k == quality.top_k
        assert config.vector_top_k == quality.dense_k
        assert config.bm25_top_k == quality.sparse_k
        assert config.rrf_k == 60
        assert config.rerank == quality.rerank
        assert config.rewrite == "off"

        aspect = ResearchAspect(aspect_id="A1", description="规则")
        state.aspects = [aspect]
        state.stop_reason = "evidence_complete"
        state.round_count = 1
        state.retrieval_task_count = 1
        state.llm_call_count = 3
        state.input_tokens = 30
        state.output_tokens = 10
        state.elapsed_ms = 12
        planner = PlannerResult(
            aspects=[aspect],
            queries=[],
            raw_output={},
            model="fast",
            latency_ms=1,
        )
        decider = DeciderResult(
            pack=evidence_pack,
            selections={},
            next_queries=[],
            missing_aspect_ids=[],
            raw_output={},
            model="fast",
            latency_ms=1,
        )
        finalizer = FinalizerResult(
            answer="回答[E1]",
            pack=evidence_pack,
            raw_output={},
            model="strong",
            latency_ms=1,
        )
        return ResearchRunResult(
            state=state,
            answer="回答[E1]",
            evidence_pack=evidence_pack,
            candidates=[],
            planner=planner,
            decider=decider,
            finalizer=finalizer,
        )

    service.run = fake_run
    import asyncio

    data = asyncio.run(
        service.research(
            "tenant",
            ResearchRequest(kb_id="kb", user_id="u", query="问题"),
        )
    )
    assert rate_limit.checks == 1
    assert db.commits == 0
    assert data.metadata.stop_reason == "evidence_complete"
    # The runtime tier is reported as a tier, not as a plan or a name.
    assert data.metadata.retrieval.tier == RESEARCH_TIER
    assert data.metadata.retrieval.task == "research"
    assert data.metadata.trace_id == "trace-1"


def test_research_is_available_to_every_deployment():
    """Research is a capability of the stack, not of a purchased plan.

    It used to be gated on ``pro``; an internal deployment has no plans,
    so the gate went with them.
    """
    import app.services.research_service as module

    assert not hasattr(module, "PlanResolver")
    module_source = __import__("pathlib").Path(module.__file__).read_text(encoding="utf-8")
    assert "FEATURE_NOT_ALLOWED" not in module_source


def test_a_missing_tenant_is_still_rejected():
    import asyncio

    class FakeTenantRepository:
        def __init__(self, db):
            pass

        async def get_by_id(self, tenant_id):
            return None

    import app.services.research_service as module

    original = module.TenantRepository
    module.TenantRepository = FakeTenantRepository
    try:
        service = ResearchService(
            rag_service=SimpleNamespace(
                db=SimpleNamespace(),
                chunk_repository=SimpleNamespace(),
                pass_service=SimpleNamespace(),
            )
        )
        with pytest.raises(AppError) as exc_info:
            asyncio.run(
                service.research(
                    "tenant",
                    ResearchRequest(kb_id="kb", user_id="u", query="问题"),
                )
            )
        assert exc_info.value.code == ErrorCode.NOT_FOUND.code
    finally:
        module.TenantRepository = original


def test_the_research_spec_reuses_the_quality_tier():
    """The spec Research compiles reads the tier — it does not restate it."""
    builder = RunSpecBuilder(tenant_id="tenant-1")
    resolution = builder.resolve_research(
        RetrieveRequest(kb_id="kb", user_id="u", query="问题"),
    )

    quality = TIERS[RESEARCH_TIER]
    spec = resolution.spec
    assert spec.config.mode == quality.retrieval
    assert spec.config.top_k == quality.top_k
    assert spec.config.vector_top_k == quality.dense_k
    assert spec.config.bm25_top_k == quality.sparse_k
    assert spec.rewrite == "off"
    assert spec.evidence_enabled is False
    assert spec.allow_supplement is True
    assert resolution.retrieval.tier == RESEARCH_TIER
    assert resolution.retrieval.task == "research"


def test_the_retrieval_failure_surfaces_the_underlying_message():
    """A failed retrieval task must name the actual fault.

    The engine used to record only the exception *type*, so an
    ``AppError`` was reported as "检索任务 Q1 失败: AppError" — which
    identifies neither the failing provider nor the reason.
    """
    from app.core.exceptions import AppError, ErrorCode
    from app.core.rag.kernel import _describe_retrieval_failure

    described = _describe_retrieval_failure(
        AppError(ErrorCode.RERANK_FAILED, msg="Rerank 调用失败", internal_msg="TLS failed")
    )

    assert "RERANK_FAILED" in described
    assert "TLS failed" in described
