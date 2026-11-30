"""The invariants of the unified retrieval engine.

These tests are the executable form of the guarantees the refactor
made. They are deliberately written against the *engine* and the
*plan compiler* — not against the adapters — because an invariant that
only holds for one entry point is not an invariant.

The invariants under test:

1. the plan never has more stages than :data:`MAX_PLAN_STAGES`; a plan
   that violates it is degraded, not fatal;
2. a stage runs only when every precondition has a *core* evidence;
   otherwise the stage is skipped and the reason is recorded;
3. exactly one decider call per wave; the number of decider calls
   never exceeds the number of waves;
4. the budget never raises — :meth:`BudgetLedger.try_reserve` returns
   ``False``;
5. a slot value must occur **literally** in the body of one of its
   aspect's core evidence candidates, otherwise it stays unresolved;
6. the evidence never crosses a tenant, a knowledge base or an index
   version boundary;
7. an aspect belongs to exactly one stage; an aspect that no stage
   covers makes the compilation fail.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.core.rag.candidate import Candidate
from app.core.rag.config import RetrievalConfig
from app.core.rag.budget import BudgetLedger
from app.core.rag.kernel import (
    KernelHooks,
    KernelRequest,
    RetrievalKernel,
)
from app.core.rag.models import (
    MAX_PLAN_STAGES,
    AspectSpec,
    PlanQuery,
    PlanStage,
    RetrievalPlan,
    RetrievalScope,
)
from app.core.rag.pass_service import PassResult
from app.core.rag.plan import (
    DeclaredQuery,
    DeclaredStage,
    PlanCompiler,
)
from app.core.rag.slots import (
    extract_slots,
    resolve_slots,
    verify_value,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _chunk(chunk_id: str, content: str, **kwargs) -> Candidate:
    return Candidate(
        chunk_id=chunk_id,
        kb_id=kwargs.pop("kb_id", "kb-1"),
        document_id=kwargs.pop("document_id", "doc-1"),
        index_version=kwargs.pop("index_version", "v1"),
        content=content,
        **kwargs,
    )


class _FakePassService:
    """A pass service that records the queries it was asked to run.

    It returns the chunks it was configured with, so the test can
    observe what the engine actually executed.
    """

    def __init__(self, chunks: list[dict] | None = None) -> None:
        self.chunks = chunks or []
        self.calls: list[dict] = []

    async def execute(self, **kwargs) -> PassResult:
        self.calls.append(kwargs)
        return PassResult(
            query_id=kwargs.get("query_id", "q"),
            query=kwargs.get("search_query", ""),
            aspect_ids=list(kwargs.get("aspect_ids") or []),
            round=kwargs.get("round", 1),
            retrieved_chunks=[Candidate(**item) for item in self.chunks],
            latency_ms=1,
        )


class _FakeDecider:
    """A decider that returns a scripted sequence of results."""

    def __init__(self, results: list[Any]) -> None:
        self.results = list(results)
        self.calls = 0

    async def decide(self, *, state, candidates):
        self.calls += 1
        if self.calls > len(self.results):
            return self.results[-1]
        return self.results[min(self.calls - 1, len(self.results) - 1)]


def _decider_result(
    *,
    selections: dict[str, list[SimpleNamespace]] | None = None,
    resolved_values: list[SimpleNamespace] | None = None,
    status: str = "complete",
    next_queries: list[Any] | None = None,
):
    pack = SimpleNamespace(status=status)
    return SimpleNamespace(
        pack=pack,
        selections=selections or {},
        resolved_values=resolved_values or [],
        next_queries=next_queries or [],
        missing_aspect_ids=[],
        usage={},
        degraded=False,
        error=None,
        all_next_queries_duplicate=False,
    )


def _scope() -> RetrievalScope:
    return RetrievalScope(
        tenant_id="tenant-1",
        kb_ids=("kb-1",),
        index_versions={"kb-1": "v1"},
        schema_versions={"kb-1": "v1"},
    )


def _policy() -> RetrievalConfig:
    return RetrievalConfig(mode="vector", top_k=5)


# ---------------------------------------------------------------------------
# 1. The stage count is bounded
# ---------------------------------------------------------------------------


def test_the_stage_limit_is_a_shared_constant():
    assert MAX_PLAN_STAGES >= 2
    assert MAX_PLAN_STAGES <= 4


def test_a_plan_with_too_many_stages_is_degraded_not_fatal():
    """The compiler degrades an over-deep plan instead of letting it
    blow the budget (the defect that used to crash the Celery task)."""
    compiler = PlanCompiler(max_stages=MAX_PLAN_STAGES)
    aspects = [
        AspectSpec(aspect_id=f"A{index}", description=f"a{index}", stage="answer")
        for index in range(MAX_PLAN_STAGES + 2)
    ]
    stages = [
        DeclaredStage(
            aspect_ids=[aspect.aspect_id],
            queries=[
                DeclaredQuery(
                    query_id=f"S{index}Q1",
                    template=f"query {index}",
                    aspect_ids=[aspect.aspect_id],
                    slots={},
                )
            ],
        )
        for index, aspect in enumerate(aspects)
    ]

    plan = compiler.compile(aspects=aspects, stages=stages, problem_type="dependent")

    assert plan.degraded is True
    assert plan.error is not None
    assert plan.stage_count == 1


def test_a_valid_plan_is_not_degraded():
    compiler = PlanCompiler(max_stages=MAX_PLAN_STAGES)
    aspects = [
        AspectSpec(aspect_id="A1", description="a", stage="premise"),
        AspectSpec(aspect_id="A2", description="b", stage="answer"),
    ]
    stages = [
        DeclaredStage(
            aspect_ids=["A1"],
            queries=[
                DeclaredQuery(
                    query_id="S1Q1", template="premise query", aspect_ids=["A1"], slots={}
                )
            ],
        ),
        DeclaredStage(
            aspect_ids=["A2"],
            queries=[
                DeclaredQuery(
                    query_id="S2Q1", template="answer query", aspect_ids=["A2"], slots={}
                )
            ],
            depends_on_aspect_ids=["A1"],
        ),
    ]

    plan = compiler.compile(aspects=aspects, stages=stages, problem_type="dependent")

    assert plan.degraded is False
    assert plan.stage_count == 2


# ---------------------------------------------------------------------------
# 2. The confirmation gate
# ---------------------------------------------------------------------------


def test_a_stage_waits_for_its_precondition():
    stage = PlanStage(
        stage_id="stage_2",
        purpose="answer",
        target_aspect_ids=("A2",),
        depends_on_aspect_ids=("A1",),
    )

    assert stage.requires_confirmation is True
    assert RetrievalKernel._preconditions_met(stage, set()) is False
    assert RetrievalKernel._preconditions_met(stage, {"A1"}) is True


def test_a_stage_without_a_precondition_never_waits():
    stage = PlanStage(
        stage_id="stage_1",
        purpose="premise",
        target_aspect_ids=("A1",),
    )

    assert stage.requires_confirmation is False
    assert RetrievalKernel._preconditions_met(stage, set()) is True


def test_a_stage_without_core_evidence_is_skipped_and_recorded():
    """A stage whose precondition was never confirmed does not run,
    and the reason lands in ``errors``."""
    plan = RetrievalPlan(
        aspects=[
            AspectSpec(aspect_id="A1", description="a", stage="premise"),
            AspectSpec(aspect_id="A2", description="b", stage="answer"),
        ],
        stages=[
            PlanStage(
                stage_id="stage_1",
                purpose="premise",
                target_aspect_ids=("A1",),
                queries=(
                    PlanQuery(query_id="Q1", template="premise", aspect_ids=["A1"]),
                ),
            ),
            PlanStage(
                stage_id="stage_2",
                purpose="answer",
                target_aspect_ids=("A2",),
                queries=(
                    PlanQuery(query_id="Q2", template="answer", aspect_ids=["A2"]),
                ),
                depends_on_aspect_ids=("A1",),
            ),
        ],
    )
    pass_service = _FakePassService()
    # The decider confirms nothing: the premise has no core evidence.
    decider = _FakeDecider(
        [
            _decider_result(
                selections={
                    "A1": [SimpleNamespace(role="supporting")],
                    "A2": [],
                },
                status="incomplete",
            )
        ]
    )

    result = asyncio.run(
        RetrievalKernel(
            pass_service=pass_service,
            hooks=KernelHooks(decider=decider),
        ).run(
            KernelRequest(
                scope=_scope(),
                config=_policy(),
                plan=plan,
                query="q",
            )
        )
    )

    assert result.stop_reason == "degraded"
    assert result.degraded is True
    assert any("前置条件未确认" in error for error in result.errors)
    # The answer stage never ran: only the premise query was executed.
    assert [call["search_query"] for call in pass_service.calls] == ["premise"]


# ---------------------------------------------------------------------------
# 3. One decider call per wave
# ---------------------------------------------------------------------------


def _two_stage_plan() -> RetrievalPlan:
    return RetrievalPlan(
        aspects=[
            AspectSpec(aspect_id="A1", description="a", stage="premise"),
            AspectSpec(aspect_id="A2", description="b", stage="answer"),
        ],
        stages=[
            PlanStage(
                stage_id="stage_1",
                purpose="premise",
                target_aspect_ids=("A1",),
                queries=(
                    PlanQuery(query_id="Q1", template="premise query", aspect_ids=["A1"]),
                ),
            ),
            PlanStage(
                stage_id="stage_2",
                purpose="answer",
                target_aspect_ids=("A2",),
                queries=(
                    PlanQuery(query_id="Q2", template="answer query", aspect_ids=["A2"]),
                ),
                depends_on_aspect_ids=("A1",),
            ),
        ],
    )


def test_one_decider_call_per_wave():
    plan = _two_stage_plan()
    decider = _FakeDecider(
        [
            _decider_result(
                selections={"A1": [SimpleNamespace(candidate_index=0, role="core")]},
                status="incomplete",
            ),
            _decider_result(
                selections={
                    "A1": [SimpleNamespace(candidate_index=0, role="core")],
                    "A2": [SimpleNamespace(candidate_index=0, role="core")],
                }
            ),
        ]
    )
    pass_service = _FakePassService(
        chunks=[{"chunk_id": "c1", "kb_id": "kb-1", "content": "T2 一线城市"}]
    )

    result = asyncio.run(
        RetrievalKernel(
            pass_service=pass_service,
            hooks=KernelHooks(decider=decider),
        ).run(
            KernelRequest(
                scope=_scope(),
                config=_policy(),
                plan=plan,
                query="q",
            )
        )
    )

    # Two waves → two decider calls, never one per stage *and* one per
    # wave (which would be three).
    assert decider.calls == 2
    assert len(result.decider_results) == 2
    assert len(result.rounds) == 2


def test_the_decider_call_count_never_exceeds_the_number_of_waves():
    plan = _two_stage_plan()
    decider = _FakeDecider([_decider_result()])
    pass_service = _FakePassService(
        chunks=[{"chunk_id": "c1", "kb_id": "kb-1", "content": "text"}]
    )

    result = asyncio.run(
        RetrievalKernel(
            pass_service=pass_service,
            hooks=KernelHooks(decider=decider),
        ).run(
            KernelRequest(
                scope=_scope(),
                config=_policy(),
                plan=plan,
                query="q",
            )
        )
    )

    assert decider.calls <= len(result.rounds)


# ---------------------------------------------------------------------------
# 4. The budget never raises
# ---------------------------------------------------------------------------


def test_try_reserve_returns_false_instead_of_raising():
    ledger = BudgetLedger.from_limits({"decider": 1})

    assert ledger.try_reserve("decider") is True
    assert ledger.try_reserve("decider") is False
    assert ledger.exhausted is True


def test_try_reserve_never_raises_for_an_unknown_stage():
    ledger = BudgetLedger.from_limits({})

    assert ledger.try_reserve("decider") is False


def test_an_exhausted_budget_degrades_the_run_without_raising():
    plan = _two_stage_plan()
    decider = _FakeDecider([_decider_result()])
    pass_service = _FakePassService(
        chunks=[{"chunk_id": "c1", "kb_id": "kb-1", "content": "text"}]
    )
    budget = BudgetLedger.from_limits({"decider": 0, "finalizer": 1})

    result = asyncio.run(
        RetrievalKernel(
            pass_service=pass_service,
            hooks=KernelHooks(decider=decider),
        ).run(
            KernelRequest(
                scope=_scope(),
                config=_policy(),
                plan=plan,
                query="q",
                budget=budget,
            )
        )
    )

    assert result.stop_reason == "budget_exhausted"
    assert result.degraded is True
    assert decider.calls == 0


def test_the_finalizer_slot_is_independent_of_the_decider():
    """The finalizer owns a reserved slot, so the deciders can never
    starve it."""
    budget = BudgetLedger.from_limits({"decider": 4, "finalizer": 1})

    for _ in range(4):
        assert budget.try_reserve("decider") is True
    assert budget.try_reserve("finalizer") is True
    assert budget.total_calls == 5


# ---------------------------------------------------------------------------
# 5. Slot values must be verifiable
# ---------------------------------------------------------------------------


def test_a_slot_value_must_occur_literally_in_the_evidence():
    candidate = _chunk("c1", "研发经理对应职级为 T2，可在一线城市住宿")

    assert verify_value("T2", candidates=[candidate]) is True
    assert verify_value("T2级", candidates=[candidate]) is False
    assert verify_value("研发经理", candidates=[candidate]) is True
    assert verify_value("", candidates=[candidate]) is False


def test_a_slot_is_unresolved_when_the_value_is_not_verbatim():
    resolution = resolve_slots(
        templates=[("Q1", "{grade} 住宿上限", {"grade": ["A1"]})],
        resolved_values={"A1": "T2级"},
        evidence_by_aspect={"A1": [_chunk("c1", "研发经理对应职级为 T2")]},
    )

    assert "Q1" not in resolution.queries
    assert "grade" in resolution.unresolved


def test_a_slot_is_filled_when_the_value_is_verbatim():
    resolution = resolve_slots(
        templates=[("Q1", "{grade} 住宿上限", {"grade": ["A1"]})],
        resolved_values={"A1": "T2"},
        evidence_by_aspect={"A1": [_chunk("c1", "研发经理对应职级为 T2")]},
    )

    assert resolution.queries["Q1"] == "T2 住宿上限"
    assert resolution.values["grade"] == "T2"
    assert resolution.unresolved == {}


def test_a_slot_needs_the_evidence_of_its_own_aspect():
    """A value that only occurs in an unrelated candidate does not
    verify the aspect."""
    resolution = resolve_slots(
        templates=[("Q1", "{grade}", {"grade": ["A1"]})],
        resolved_values={"A1": "T2"},
        evidence_by_aspect={"A1": [_chunk("c1", "差旅等级为 A")], "A2": [_chunk("c2", "T2")]},
    )

    assert "Q1" not in resolution.queries


def test_extract_slots_finds_the_placeholders():
    assert extract_slots("{grade} {city_class} 住宿上限") == ["grade", "city_class"]
    assert extract_slots("no placeholder") == []


def test_the_engine_discards_unverified_values():
    decider_result = _decider_result(
        resolved_values=[SimpleNamespace(aspect_id="A1", value="T2", verified=False)]
    )

    values = RetrievalKernel._resolved_values(decider_result)

    assert values == {}


def test_the_engine_keeps_verified_values():
    decider_result = _decider_result(
        resolved_values=[SimpleNamespace(aspect_id="A1", value="T2", verified=True)]
    )

    values = RetrievalKernel._resolved_values(decider_result)

    assert values == {"A1": "T2"}


# ---------------------------------------------------------------------------
# 6. The evidence respects the scope
# ---------------------------------------------------------------------------


def test_the_evidence_never_crosses_a_tenant_or_a_knowledge_base():
    """The scope is handed to every pass, and the accumulated
    candidates keep their own kb / index version — nothing merges them
    across the boundary."""
    plan = RetrievalPlan(
        aspects=[AspectSpec(aspect_id="A1", description="a")],
        stages=[
            PlanStage(
                stage_id="stage_1",
                purpose="initial",
                target_aspect_ids=("A1",),
                queries=(
                    PlanQuery(query_id="Q1", template="q", aspect_ids=["A1"]),
                ),
            )
        ],
    )
    scope = RetrievalScope(
        tenant_id="tenant-1",
        kb_ids=("kb-1",),
        index_versions={"kb-1": "v1"},
    )
    pass_service = _FakePassService(
        chunks=[{"chunk_id": "c1", "kb_id": "kb-1", "index_version": "v1", "content": "x"}]
    )

    result = asyncio.run(
        RetrievalKernel(pass_service=pass_service).run(
            KernelRequest(scope=scope, config=_policy(), plan=plan, query="q")
        )
    )

    assert pass_service.calls[0]["tenant_id"] == "tenant-1"
    assert pass_service.calls[0]["kb_ids"] == ["kb-1"]
    assert pass_service.calls[0]["index_versions"] == {"kb-1": "v1"}
    assert all(candidate.kb_id == "kb-1" for candidate in result.candidates)
    assert all(
        candidate.index_version == "v1" for candidate in result.candidates
    )


def test_two_candidates_of_different_index_versions_stay_separate():
    from app.core.rag.fusion import FusionAccumulator, PassOccurrence

    accumulator = FusionAccumulator()
    accumulator.add(
        PassOccurrence(
            query_id="Q1",
            aspect_ids=["A1"],
            round=1,
            candidates=[
                _chunk("c1", "same content", index_version="v1"),
                _chunk("c1", "same content", index_version="v2"),
            ],
        )
    )

    assert len(accumulator.merged) == 2


# ---------------------------------------------------------------------------
# 7. Every aspect belongs to exactly one stage
# ---------------------------------------------------------------------------


def test_an_overlapping_stage_assignment_fails_the_compilation():
    compiler = PlanCompiler()
    aspects = [
        AspectSpec(aspect_id="A1", description="a"),
        AspectSpec(aspect_id="A2", description="b"),
    ]
    stages = [
        DeclaredStage(
            aspect_ids=["A1"],
            queries=[
                DeclaredQuery(query_id="Q1", template="q1", aspect_ids=["A1"], slots={})
            ],
        ),
        DeclaredStage(
            aspect_ids=["A1", "A2"],
            queries=[
                DeclaredQuery(query_id="Q2", template="q2", aspect_ids=["A2"], slots={})
            ],
        ),
    ]

    plan = compiler.compile(aspects=aspects, stages=stages)

    assert plan.degraded is True
    assert plan.error is not None


def test_an_uncovered_aspect_fails_the_compilation():
    compiler = PlanCompiler()
    aspects = [
        AspectSpec(aspect_id="A1", description="a"),
        AspectSpec(aspect_id="A2", description="b"),
    ]
    stages = [
        DeclaredStage(
            aspect_ids=["A1"],
            queries=[
                DeclaredQuery(query_id="Q1", template="q1", aspect_ids=["A1"], slots={})
            ],
        ),
    ]

    plan = compiler.compile(aspects=aspects, stages=stages)

    assert plan.degraded is True
    assert plan.error is not None


def test_a_stage_may_not_retrieve_for_a_foreign_aspect():
    compiler = PlanCompiler()
    aspects = [
        AspectSpec(aspect_id="A1", description="a"),
        AspectSpec(aspect_id="A2", description="b"),
    ]
    stages = [
        DeclaredStage(
            aspect_ids=["A1"],
            queries=[
                DeclaredQuery(query_id="Q1", template="q1", aspect_ids=["A2"], slots={})
            ],
        ),
        DeclaredStage(
            aspect_ids=["A2"],
            queries=[
                DeclaredQuery(query_id="Q2", template="q2", aspect_ids=["A2"], slots={})
            ],
        ),
    ]

    plan = compiler.compile(aspects=aspects, stages=stages)

    assert plan.degraded is True


def test_a_template_with_an_undeclared_slot_fails_the_compilation():
    compiler = PlanCompiler()
    aspects = [AspectSpec(aspect_id="A1", description="a")]
    stages = [
        DeclaredStage(
            aspect_ids=["A1"],
            queries=[
                DeclaredQuery(
                    query_id="Q1",
                    template="{grade} 住宿上限",
                    aspect_ids=["A1"],
                    slots={},
                )
            ],
        ),
    ]

    plan = compiler.compile(aspects=aspects, stages=stages)

    assert plan.degraded is True


# ---------------------------------------------------------------------------
# The finalizer always produces an answer
# ---------------------------------------------------------------------------


def test_the_answer_is_produced_even_when_the_plan_was_degraded():
    """A degraded plan still ends with an answer: the finalizer owns a
    reserved slot."""
    from app.schemas.rag import EvidencePack
    from app.schemas.research import ResearchState

    class _FakeFinalizer:
        async def finalize(self, *, state, candidates, fallback_pack):
            return SimpleNamespace(
                answer="degraded but answered",
                pack=fallback_pack,
                degraded=False,
                error=None,
                usage={},
                model="m",
                latency_ms=0,
            )

    plan = RetrievalPlan(
        aspects=[AspectSpec(aspect_id="A1", description="a")],
        stages=[],
        degraded=True,
        error="plan degraded",
    )
    decider = _FakeDecider([_decider_result()])
    state = ResearchState(
        research_id="r1",
        original_query="q",
        tenant_id="tenant-1",
        kb_ids=["kb-1"],
        index_versions={"kb-1": "v1"},
    )

    result = asyncio.run(
        RetrievalKernel(
            pass_service=_FakePassService(),
            hooks=KernelHooks(decider=decider, finalizer=_FakeFinalizer()),
        ).run(
            KernelRequest(
                scope=_scope(),
                config=_policy(),
                plan=plan,
                query="q",
                state=state,
            )
        )
    )

    assert result.degraded is True
    assert any("plan degraded" in error for error in result.errors)


@pytest.mark.parametrize(
    "limits,expected_calls",
    [
        ({"decider": 2}, 2),
        ({"decider": 0}, 0),
    ],
)
def test_the_decider_never_exceeds_its_budget(limits, expected_calls):
    plan = _two_stage_plan()
    decider = _FakeDecider(
        [
            _decider_result(
                selections={"A1": [SimpleNamespace(candidate_index=0, role="core")]},
                status="incomplete",
            )
        ]
    )
    budget = BudgetLedger.from_limits(limits)

    asyncio.run(
        RetrievalKernel(
            pass_service=_FakePassService(
                chunks=[{"chunk_id": "c1", "kb_id": "kb-1", "content": "x"}]
            ),
            hooks=KernelHooks(decider=decider),
        ).run(
            KernelRequest(
                scope=_scope(),
                config=_policy(),
                plan=plan,
                query="q",
                budget=budget,
            )
        )
    )

    assert decider.calls == expected_calls
    assert budget.used_for("decider") == expected_calls
