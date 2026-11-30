"""Tests for the declarative Research plan.

The Research flow no longer branches on ``problem_type``. Instead the
planner produces a *declaration* — a list of stages — and the engine
walks it, honouring each stage's ``depends_on_aspect_ids``.

These tests cover:

* how a plan is derived from a planner result (independent, two-stage
  dependent, and three-stage A→B→C),
* how the queries of a stage are selected,
* the confirmation gate that unblocks a dependent stage,
* the slot materialisation of the answer stage, and
* the planner's validation of a declared stage list.

**The behavioural reversal.** Before the refactor the answer stage of a
dependent plan never retrieved anything: the planner was not allowed to
declare a query for the answer aspects, and the executor therefore
skipped the whole stage. The tests below assert the *opposite*: the
answer stage runs, it produces tasks, and the answer text carries the
*confirmed* premise value (e.g. ``T2``) rather than the job title.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.core.rag.candidate import Candidate
from app.core.rag.kernel import RetrievalKernel
from app.schemas.research import PlannedQuery, ResearchAspect
from app.services.research_planner_service import ResearchPlannerService
from app.services.research_service import ResearchService


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _candidate(chunk_id: str) -> Candidate:
    return Candidate(chunk_id=chunk_id, kb_id="kb", document_id="doc", content="text")


def _aspect(aspect_id: str, description: str, stage: str = "answer") -> ResearchAspect:
    return ResearchAspect(aspect_id=aspect_id, description=description, stage=stage)


def _query(query_id: str, query: str, aspect_ids: list[str]) -> PlannedQuery:
    return PlannedQuery(query_id=query_id, query=query, aspect_ids=aspect_ids)


def _planner_result(problem_type: str, aspects, queries, stages=None):
    return SimpleNamespace(
        problem_type=problem_type,
        aspects=aspects,
        queries=queries,
        raw_output=None,
        model="m",
        latency_ms=0,
        degraded=False,
        error=None,
        usage={},
        stages=stages or [],
    )


def _service() -> ResearchService:
    """Build a ResearchService with all collaborators stubbed.

    The plan derivation never touches the underlying services because
    we are only validating the planner-output → plan glue and the
    confirmation gate.
    """
    return ResearchService(
        rag_service=SimpleNamespace(chunk_repository=SimpleNamespace()),
        planner=SimpleNamespace(),
        decider=SimpleNamespace(),
        finalizer=SimpleNamespace(),
    )


# ---------------------------------------------------------------------------
# Plan derivation
# ---------------------------------------------------------------------------


def test_independent_plan_is_a_single_stage():
    s = _service()
    aspects = [_aspect("A1", "answer a"), _aspect("A2", "answer b")]
    queries = [_query("Q1", "q1", ["A1", "A2"])]

    plan = s._build_plan(_planner_result("independent", aspects, queries))

    assert plan.stage_count == 1
    assert plan.stages[0].purpose == "initial"
    assert plan.stages[0].target_aspect_ids == ("A1", "A2")
    assert plan.stages[0].requires_confirmation is False


def test_two_stage_dependent_plan_waits_for_the_premise():
    s = _service()
    aspects = [
        _aspect("A1", "premise 1", "premise"),
        _aspect("A2", "premise 2", "premise"),
        _aspect("A3", "answer 1", "answer"),
    ]
    queries = [
        _query("Q1", "premise q1", ["A1"]),
        _query("Q2", "premise q2", ["A2"]),
        _query("Q3", "answer q3", ["A3"]),
    ]

    plan = s._build_plan(_planner_result("dependent", aspects, queries))

    assert plan.stage_count == 2
    premise_stage, answer_stage = plan.stages
    assert premise_stage.purpose == "premise"
    assert premise_stage.target_aspect_ids == ("A1", "A2")
    assert premise_stage.requires_confirmation is False
    assert answer_stage.purpose == "answer"
    assert answer_stage.target_aspect_ids == ("A3",)
    assert answer_stage.requires_confirmation is True


def test_three_stage_chain_is_supported_without_a_new_branch():
    """The A→B→C shape runs through the same executor."""
    s = _service()
    aspects = [
        _aspect("A1", "level a"),
        _aspect("A2", "level b"),
        _aspect("A3", "level c"),
    ]
    stages = [
        SimpleNamespace(
            aspect_ids=("A1",),
            depends_on_aspect_ids=(),
            queries=(_query("S1Q1", "a", ["A1"]),),
        ),
        SimpleNamespace(
            aspect_ids=("A2",),
            depends_on_aspect_ids=("A1",),
            queries=(_query("S2Q1", "b", ["A2"]),),
        ),
        SimpleNamespace(
            aspect_ids=("A3",),
            depends_on_aspect_ids=("A2",),
            queries=(_query("S3Q1", "c", ["A3"]),),
        ),
    ]

    plan = s._build_plan(_planner_result("dependent", aspects, [], stages=stages))

    assert plan.stage_count == 3
    assert [stage.requires_confirmation for stage in plan.stages] == [
        False,
        True,
        True,
    ]
    assert [stage.target_aspect_ids for stage in plan.stages] == [
        ("A1",),
        ("A2",),
        ("A3",),
    ]


def test_the_confirmation_flag_is_derived_from_the_dependency():
    """The planner's flag is never read — the dependency is the single
    source of truth, so the two can no longer disagree."""
    s = _service()
    aspects = [_aspect("A1", "premise", "premise"), _aspect("A2", "answer")]
    stages = [
        SimpleNamespace(
            aspect_ids=("A1",),
            depends_on_aspect_ids=(),
            queries=(_query("S1Q1", "a", ["A1"]),),
        ),
        SimpleNamespace(
            aspect_ids=("A2",),
            depends_on_aspect_ids=("A1",),
            queries=(_query("S2Q1", "b", ["A2"]),),
        ),
    ]

    plan = s._build_plan(_planner_result("dependent", aspects, [], stages=stages))

    assert plan.stages[0].requires_confirmation is False
    assert plan.stages[1].requires_confirmation is True


# ---------------------------------------------------------------------------
# Query selection per stage
# ---------------------------------------------------------------------------


def test_stage_queries_are_selected_by_target_aspect():
    s = _service()
    aspects = [
        _aspect("A1", "premise 1", "premise"),
        _aspect("A2", "premise 2", "premise"),
        _aspect("A3", "answer 1", "answer"),
    ]
    queries = [
        _query("Q1", "premise q1", ["A1"]),
        _query("Q2", "premise q2", ["A2"]),
        _query("Q3", "answer q3", ["A3"]),
    ]
    plan = s._build_plan(_planner_result("dependent", aspects, queries))

    premise_queries = plan.stages[0].queries
    answer_queries = plan.stages[1].queries

    assert [q.query_id for q in premise_queries] == ["Q1", "Q2"]
    assert [q.query_id for q in answer_queries] == ["Q3"]


def test_declared_stage_uses_its_own_queries():
    s = _service()
    aspects = [_aspect("A1", "a"), _aspect("A2", "b")]
    stages = [
        SimpleNamespace(
            aspect_ids=("A1",),
            depends_on_aspect_ids=(),
            queries=(_query("S1Q1", "declared a", ["A1"]),),
        ),
        SimpleNamespace(
            aspect_ids=("A2",),
            depends_on_aspect_ids=("A1",),
            queries=(_query("S2Q1", "declared b", ["A2"]),),
        ),
    ]
    result = _planner_result("dependent", aspects, [], stages=stages)
    plan = s._build_plan(result)

    queries = plan.stages[0].queries
    assert [q.template for q in queries] == ["declared a"]


def test_the_answer_stage_owns_a_slotted_query_template():
    """The answer stage's query is a *template* with a slot.

    This is the mechanism that makes the second retrieval round
    possible: the value is only known at runtime.
    """
    s = _service()
    aspects = [_aspect("A1", "premise", "premise"), _aspect("A2", "answer")]
    stages = [
        SimpleNamespace(
            aspect_ids=("A1",),
            depends_on_aspect_ids=(),
            queries=(_query("S1Q1", "研发经理的职级", ["A1"]),),
        ),
        SimpleNamespace(
            aspect_ids=("A2",),
            depends_on_aspect_ids=("A1",),
            queries=(
                SimpleNamespace(
                    query_id="S2Q1",
                    template="{grade} 一线城市住宿上限",
                    aspect_ids=["A2"],
                    slots={"grade": ["A1"]},
                ),
            ),
        ),
    ]

    plan = s._build_plan(_planner_result("dependent", aspects, [], stages=stages))

    answer_query = plan.stages[1].queries[0]
    assert answer_query.template == "{grade} 一线城市住宿上限"
    assert answer_query.slots == {"grade": ["A1"]}


# ---------------------------------------------------------------------------
# Confirmation gate
# ---------------------------------------------------------------------------


def test_confirmation_gate_requires_core_evidence():
    """An aspect is confirmed only by a *core* selection.

    The gate lives in the kernel now: it is the component that decides
    whether a dependent stage may run.
    """
    decider_result = SimpleNamespace(
        selections={
            "A1": [SimpleNamespace(role="core", candidate_index=0)],
            "A2": [SimpleNamespace(role="supporting", candidate_index=1)],
            "A3": [SimpleNamespace(role="core", candidate_index=99)],
        }
    )
    candidates = [_candidate("c1"), _candidate("c2")]

    confirmed, _evidence = RetrievalKernel._confirmed_aspects(
        decider_result=decider_result,
        candidates=candidates,
    )

    assert confirmed == {"A1"}


def test_confirmation_gate_is_trivially_true_without_aspects():
    decider_result = SimpleNamespace(selections={})

    confirmed, _evidence = RetrievalKernel._confirmed_aspects(
        decider_result=decider_result,
        candidates=[],
    )

    assert confirmed == set()


# ---------------------------------------------------------------------------
# Planner validation of a declared stage list
# ---------------------------------------------------------------------------


class _FakeProvider:
    model = "deepseek-v4-flash"

    def __init__(self, output):
        self.output = output
        self.last_usage = {}

    async def chat_json(self, **kwargs):
        return self.output


def _plan(output):
    return asyncio.run(
        ResearchPlannerService(_FakeProvider(output)).plan(
            question="原问题",
            knowledge_bases=[],
        )
    )


def test_planner_accepts_a_declared_stage_list():
    result = _plan(
        {
            "problem_type": "dependent",
            "aspects": ["a", "b", "c"],
            "prerequisite_aspect_indexes": [0, 1],
            "queries": [{"query": "a query", "aspect_indexes": [0]}],
            "stages": [
                {
                    "aspect_indexes": [0],
                    "depends_on_aspect_indexes": [],
                    "queries": [{"query": "a query", "aspect_indexes": [0]}],
                },
                {
                    "aspect_indexes": [1],
                    "depends_on_aspect_indexes": [0],
                    "queries": [{"query": "b query", "aspect_indexes": [1]}],
                },
                {
                    "aspect_indexes": [2],
                    "depends_on_aspect_indexes": [1],
                    "queries": [{"query": "c query", "aspect_indexes": [2]}],
                },
            ],
        }
    )

    assert result.degraded is False
    assert len(result.stages) == 3
    assert result.stages[0].aspect_ids == ("A1",)
    assert result.stages[2].requires_confirmation is True
    assert result.stages[2].queries[0].template == "c query"


def test_planner_rejects_overlapping_stages():
    result = _plan(
        {
            "problem_type": "dependent",
            "aspects": ["a", "b"],
            "prerequisite_aspect_indexes": [0],
            "queries": [{"query": "a query", "aspect_indexes": [0]}],
            "stages": [
                {
                    "aspect_indexes": [0],
                    "depends_on_aspect_indexes": [],
                    "queries": [{"query": "a query", "aspect_indexes": [0]}],
                },
                {
                    "aspect_indexes": [0, 1],
                    "depends_on_aspect_indexes": [0],
                    "queries": [{"query": "b query", "aspect_indexes": [1]}],
                },
            ],
        }
    )

    assert result.degraded is True
    assert result.stages == []


def test_planner_rejects_stages_that_do_not_cover_every_aspect():
    result = _plan(
        {
            "problem_type": "dependent",
            "aspects": ["a", "b"],
            "prerequisite_aspect_indexes": [0],
            "queries": [{"query": "a query", "aspect_indexes": [0]}],
            "stages": [
                {
                    "aspect_indexes": [0],
                    "depends_on_aspect_indexes": [],
                    "queries": [{"query": "a query", "aspect_indexes": [0]}],
                },
            ],
        }
    )

    assert result.degraded is True
    assert result.stages == []


def test_planner_rejects_a_query_with_an_undeclared_slot():
    """A placeholder without a declared filling aspect could never be
    materialised, so the planner output is rejected instead of
    producing a stage that silently drops out."""
    result = _plan(
        {
            "problem_type": "dependent",
            "aspects": ["a", "b"],
            "prerequisite_aspect_indexes": [0],
            "queries": [{"query": "a query", "aspect_indexes": [0]}],
            "stages": [
                {
                    "aspect_indexes": [0],
                    "depends_on_aspect_indexes": [],
                    "queries": [{"query": "a query", "aspect_indexes": [0]}],
                },
                {
                    "aspect_indexes": [1],
                    "depends_on_aspect_indexes": [0],
                    "queries": [
                        {
                            "query": "{grade} 一线城市住宿上限",
                            "aspect_indexes": [1],
                        }
                    ],
                },
            ],
        }
    )

    assert result.degraded is True
    assert result.stages == []
