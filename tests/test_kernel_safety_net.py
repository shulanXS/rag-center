"""The safety net of the kernel rebuild.

Three defects motivated the rebuild. Each of them had **no test**,
which is why they survived: the suite passed while the production path
was broken.

1. **Zero recall was reported as a retrieval failure.** A query that
   matched nothing had to answer ``empty_reason="no_chunks_matched"``,
   but the engine resolved the reason by reaching *back* into the pass
   service for a ``chunk_repository`` attribute that does not exist.
   The ``AttributeError`` was swallowed by the exception collector, the
   whole task was marked failed, and the run degraded instead of
   returning an honest empty result.

2. **The profile's candidate width was silently discarded.** The pass
   service widened every profile to ``max(top_k, settings.hybrid_*_top_k)``,
   so the ``speed`` profile (10 candidates) actually retrieved 20 and
   the ``balanced`` profile (10 candidates) actually retrieved 20. The
   profile no longer described the run.

3. **The frontend and the backend disagreed about the round limit.**
   The client hard-coded "at most two retrieval rounds" while the
   server's own limit was four. A backend change would have made the
   UI lie silently.

These tests are the executable form of the three guarantees. They are
written against the *public behaviour* of the run, not against an
implementation detail, so they keep holding after the modules move.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from app.core.rag.candidate import Candidate
from app.core.rag.config import RetrievalConfig
from app.core.rag.kernel import (
    KernelRequest,
    RetrievalKernel,
)
from app.core.rag.models import (
    PlanQuery,
    PlanStage,
    RetrievalPlan,
    RetrievalScope,
)
from app.core.rag.pass_service import PassResult

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _scope() -> RetrievalScope:
    return RetrievalScope(
        tenant_id="tenant-1",
        kb_ids=("kb-1",),
        index_versions={"kb-1": "v1"},
        schema_versions={"kb-1": "v1"},
    )


def _single_stage_plan(query: str = "q") -> RetrievalPlan:
    return RetrievalPlan(
        aspects=[],
        stages=[
            PlanStage(
                stage_id="stage_1",
                purpose="initial",
                target_aspect_ids=(),
                queries=(PlanQuery(query_id="single", template=query, aspect_ids=[]),),
            )
        ],
    )


class _FakePassService:
    """A pass service that records its calls and returns no chunks."""

    def __init__(self, chunks: list[dict] | None = None) -> None:
        self.chunks = chunks or []
        self.calls: list[dict] = []

    async def execute(self, **kwargs) -> PassResult:
        self.calls.append(kwargs)
        chunks = [Candidate(**item) for item in self.chunks]
        retrieval_metadata: dict = {}
        resolver = kwargs.get("empty_reason_resolver")
        if resolver is not None:
            empty_reason = await resolver(
                kwargs.get("tenant_id", ""),
                list(kwargs.get("kb_ids") or []),
                chunks,
                index_versions=kwargs.get("index_versions"),
            )
            if empty_reason:
                retrieval_metadata = {"empty_reason": empty_reason}
        return PassResult(
            query_id=kwargs.get("query_id", "q"),
            query=kwargs.get("search_query", ""),
            aspect_ids=list(kwargs.get("aspect_ids") or []),
            round=kwargs.get("round", 1),
            retrieved_chunks=chunks,
            retrieval_metadata=retrieval_metadata,
            latency_ms=1,
        )


class _CountingChunkRepository:
    """A chunk repository that counts the indexed chunks of a knowledge base."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.calls: list[tuple[str, str]] = []

    async def count_by_kb_id(
        self,
        tenant_id: str,
        kb_id: str,
        *,
        index_version: str | None = None,
    ) -> int:
        self.calls.append((tenant_id, kb_id))
        return self.count


# ---------------------------------------------------------------------------
# Defect A — zero recall must not be reported as a retrieval failure
# ---------------------------------------------------------------------------


def test_zero_recall_is_not_reported_as_a_retrieval_failure():
    """A query that matched nothing must not fail the retrieval task.

    Before the rebuild the engine resolved the empty reason through
    ``pass_service.chunk_repository``, which does not exist. The
    ``AttributeError`` was caught by the exception collector, the task
    was marked failed, and the run degraded — so a *legitimately empty*
    answer looked like an infrastructure fault.
    """
    pass_service = _FakePassService(chunks=[])
    repository = _CountingChunkRepository(count=7)

    result = asyncio.run(
        RetrievalKernel(
            pass_service=pass_service,
            chunk_repository=repository,
        ).run(
            KernelRequest(
                scope=_scope(),
                config=RetrievalConfig(mode="vector", top_k=5),
                plan=_single_stage_plan(),
                query="q",
            )
        )
    )

    assert result.degraded is False
    assert result.errors == []
    assert result.stop_reason == "evidence_complete"
    # The reason was resolved through the injected repository.
    assert repository.calls == [("tenant-1", "kb-1")]


def test_zero_recall_reports_the_empty_reason_on_the_pass():
    """The pass result carries the *reason* the retrieval was empty."""
    pass_service = _FakePassService(chunks=[])
    repository = _CountingChunkRepository(count=7)

    result = asyncio.run(
        RetrievalKernel(
            pass_service=pass_service,
            chunk_repository=repository,
        ).run(
            KernelRequest(
                scope=_scope(),
                config=RetrievalConfig(mode="vector", top_k=5),
                plan=_single_stage_plan(),
                query="q",
            )
        )
    )

    assert result.passes
    assert result.passes[0].retrieval_metadata.get("empty_reason") == "no_chunks_matched"


def test_zero_recall_with_an_empty_index_reports_no_indexed_chunks():
    """An empty index and a non-matching query are different failures."""
    pass_service = _FakePassService(chunks=[])
    repository = _CountingChunkRepository(count=0)

    result = asyncio.run(
        RetrievalKernel(
            pass_service=pass_service,
            chunk_repository=repository,
        ).run(
            KernelRequest(
                scope=_scope(),
                config=RetrievalConfig(mode="vector", top_k=5),
                plan=_single_stage_plan(),
                query="q",
            )
        )
    )

    assert result.degraded is False
    assert result.passes[0].retrieval_metadata.get("empty_reason") == "no_indexed_chunks"


def test_a_non_empty_result_does_not_count_the_index():
    """The index is only counted when the retrieval came up empty."""
    pass_service = _FakePassService(chunks=[{"chunk_id": "c1", "kb_id": "kb-1", "content": "x"}])
    repository = _CountingChunkRepository(count=7)

    result = asyncio.run(
        RetrievalKernel(
            pass_service=pass_service,
            chunk_repository=repository,
        ).run(
            KernelRequest(
                scope=_scope(),
                config=RetrievalConfig(mode="vector", top_k=5),
                plan=_single_stage_plan(),
                query="q",
            )
        )
    )

    assert repository.calls == []
    assert result.degraded is False


# ---------------------------------------------------------------------------
# Defect B — the profile's candidate width must survive
# ---------------------------------------------------------------------------


def test_the_profile_candidate_width_is_not_widened_by_the_settings():
    """The configured width is the width that is used.

    The pass service used to widen every request to
    ``max(top_k, settings.hybrid_*_top_k)``. With the default settings
    (``hybrid_*_top_k = 20``) the ``speed`` profile — which declares a
    width of 10 — actually retrieved 20 candidates, so the profile no
    longer described the run.
    """
    from app.core.rag.pass_service import RetrievalPassService

    service = RetrievalPassService.__new__(RetrievalPassService)
    service.vector_store = SimpleNamespace(name="pgvector")
    recorded: dict = {}

    async def fake_vector(**kwargs):
        recorded.update(kwargs)
        return SimpleNamespace(source="vector", chunks=[], details={}, error=None, latency_ms=1.0)

    async def fake_bm25(**kwargs):
        recorded.update(kwargs)
        return SimpleNamespace(source="bm25", chunks=[], details={}, error=None, latency_ms=1.0)

    asyncio.run(
        service.retrieve_multi_kb(
            tenant_id="tenant-1",
            kb_ids=["kb-1"],
            search_query="q",
            mode="vector",
            top_k=10,
            rrf_k=60,
            index_versions={"kb-1": "v1"},
            vector_runner=fake_vector,
            bm25_runner=fake_bm25,
            vector_top_k=10,
            bm25_top_k=10,
        )
    )

    assert recorded["top_k"] == 10


def test_the_engine_passes_the_configured_width_to_the_pass():
    """The engine hands the *configured* width to the pass service."""
    pass_service = _FakePassService()

    asyncio.run(
        RetrievalKernel(pass_service=pass_service).run(
            KernelRequest(
                scope=_scope(),
                config=RetrievalConfig(
                    mode="vector",
                    top_k=5,
                    vector_top_k=10,
                    bm25_top_k=10,
                ),
                plan=_single_stage_plan(),
                query="q",
            )
        )
    )

    assert pass_service.calls[0]["top_k"] == 5
    assert pass_service.calls[0]["candidate_k"] == 10


# ---------------------------------------------------------------------------
# Defect C — the frontend and the backend must agree on the round limit
# ---------------------------------------------------------------------------


def test_employee_portal_uses_server_owned_retrieval_policy():
    from app.policy.main import Question

    portal = (REPO_ROOT / "app/policy/portal.html").read_text()
    for field in ("max_rounds", "rerank_top_n", "dense_k", "sparse_k", "index_version"):
        assert field not in Question.model_fields
        assert field not in portal
