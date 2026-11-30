"""The behavioural regression of the dependent chain.

This is the test the plan calls for in section 5.2. Before the
refactor the *answer stage of a two-level dependent question never
retrieved anything*: the planner was forbidden from declaring a query
for the answer aspects, the executor therefore found no query for the
stage and skipped it — silently, without an error. The dependent chain
had never actually run its second round.

The assertions below are the **reversal** of the old ones:

* ``rounds`` contains a round whose ``purpose == "answer"`` and that
  round has at least one successful task;
* the executed answer query contains the *confirmed* premise value
  (``T2``), not the job title the user typed;
* the run does not stop as ``degraded`` because a stage was skipped.

The scenario is the one from the plan: 研发经理 → 职级/差旅等级 →
城市类别 → 住宿与交通标准.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.core.rag.candidate import Candidate
from app.schemas.rag import (
    RetrieveContextMetadata,
    RetrieveGraphInjectionMetadata,
    RetrieveRequest,
    RetrieveRerankMetadata,
)
from app.schemas.research import ResearchState
from app.core.rag.evidence import EvidenceBuilder
from app.services.research_decider_service import ResearchDeciderService
from app.services.research_finalizer_service import ResearchFinalizerService
from app.services.research_planner_service import ResearchPlannerService
from app.services.research_service import ResearchService
from app.core.rag.pass_service import PassResult

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeProvider:
    """A provider that returns a scripted output per call."""

    model = "deepseek-v4-flash"

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.call_index = 0
        self.calls = []
        self.last_usage = {"prompt_tokens": 10, "completion_tokens": 5}

    async def chat_json(self, **kwargs):
        self.calls.append(kwargs)
        output = self.outputs[min(self.call_index, len(self.outputs) - 1)]
        self.call_index += 1
        if isinstance(output, Exception):
            raise output
        return output


class FakeRepository:
    def __init__(self, chunks):
        self.chunks = {chunk.id: chunk for chunk in chunks}

    async def get_by_ids_in_versioned_scope(self, chunk_ids, *, tenant_id, index_versions):
        return [
            chunk
            for chunk_id in chunk_ids
            if (chunk := self.chunks.get(chunk_id))
            and chunk.tenant_id == tenant_id
            and index_versions.get(chunk.kb_id) == chunk.index_version
        ]


class FakePassService:
    """Retrieves a chunk per query and records what was executed."""

    def __init__(self, by_query):
        self.by_query = by_query
        self.calls = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        query = kwargs["search_query"]
        chunk = self.by_query.get(query)
        retrieved = [] if chunk is None else [chunk]
        return PassResult(
            query_id=kwargs["query_id"],
            query=query,
            aspect_ids=list(kwargs.get("aspect_ids") or []),
            round=kwargs["round"],
            candidate_snapshot=list(retrieved),
            retrieved_chunks=list(retrieved),
            retrieval_metadata={},
            candidate_filter_metadata={},
            graph_injection_metadata=RetrieveGraphInjectionMetadata(),
            context_metadata=RetrieveContextMetadata(),
            rerank_metadata=RetrieveRerankMetadata(enabled=False, provider="none"),
            latency_ms=2,
        )


def _db_chunk(chunk_id, content):
    return SimpleNamespace(
        id=chunk_id,
        tenant_id="tenant",
        kb_id="kb",
        document_id=f"doc-{chunk_id}",
        title="差旅标准",
        content=content,
        index_version="v2",
        metadata_={},
    )


def _retrieved_chunk(chunk_id, content):
    return Candidate(
        chunk_id=chunk_id,
        kb_id="kb",
        document_id=f"doc-{chunk_id}",
        index_version="v2",
        title="差旅标准",
        content=content,
        retrieval_source="hybrid",
        metadata={},
    )


def _state():
    return ResearchState(
        research_id="research-dependent",
        original_query="研发经理去一线城市出差，住宿和交通标准是什么？",
        tenant_id="tenant",
        kb_ids=["kb"],
        index_versions={"kb": "v2"},
    )


# ---------------------------------------------------------------------------
# The scenario
# ---------------------------------------------------------------------------

PREMISE_QUERY = "研发经理对应的职级与差旅等级"
CITY_QUERY = "出差城市属于哪一类城市"
ANSWER_TEMPLATE = "{grade} {city_class} 住宿与交通标准上限"

PREMISE_CONTENT = "研发经理对应职级为 T2，差旅等级为 A 级"
CITY_CONTENT = "一线城市属于 A 类城市"
ANSWER_CONTENT = "T2 A 类城市住宿上限为每晚 800 元，交通标准为高铁二等座"


def _build_service(*, finalizer_evidence_index: int = 2):
    """A service whose planner declares the dependent two-stage plan.

    The answer stage's query is a **template**: the grade and the city
    class are only known after the premise stage has been retrieved and
    confirmed.
    """
    repository = FakeRepository(
        [
            _db_chunk("c1", PREMISE_CONTENT),
            _db_chunk("c2", CITY_CONTENT),
            _db_chunk("c3", ANSWER_CONTENT),
        ]
    )
    pass_service = FakePassService(
        {
            PREMISE_QUERY: _retrieved_chunk("c1", PREMISE_CONTENT),
            CITY_QUERY: _retrieved_chunk("c2", CITY_CONTENT),
            "T2 A 类城市 住宿与交通标准上限": _retrieved_chunk("c3", ANSWER_CONTENT),
        }
    )
    rag = SimpleNamespace(
        pass_service=pass_service,
        chunk_repository=repository,
        db=None,
        session_factory=None,
    )
    planner_provider = FakeProvider(
        [
            {
                "problem_type": "dependent",
                "aspects": [
                    "研发经理对应的职级与差旅等级",
                    "出差城市属于哪一类城市",
                    "该职级与城市类别对应的住宿和交通标准",
                ],
                "prerequisite_aspect_indexes": [0, 1],
                "queries": [
                    {"query": PREMISE_QUERY, "aspect_indexes": [0]},
                    {"query": CITY_QUERY, "aspect_indexes": [1]},
                ],
                "stages": [
                    {
                        "aspect_indexes": [0, 1],
                        "depends_on_aspect_indexes": [],
                        "queries": [
                            {"query": PREMISE_QUERY, "aspect_indexes": [0]},
                            {"query": CITY_QUERY, "aspect_indexes": [1]},
                        ],
                    },
                    {
                        "aspect_indexes": [2],
                        "depends_on_aspect_indexes": [0, 1],
                        "queries": [
                            {
                                "query": ANSWER_TEMPLATE,
                                "aspect_indexes": [2],
                                "slots": {"grade": [0], "city_class": [1]},
                            }
                        ],
                    },
                ],
            }
        ]
    )
    # One decider call per wave. The first wave confirms the two
    # premise aspects and resolves their values; the second wave
    # confirms the answer aspect.
    decider_provider = FakeProvider(
        [
            {
                "aspects": [
                    {
                        "aspect_index": 0,
                        "evidence": [{"candidate_index": 0, "role": "core"}],
                    },
                    {
                        "aspect_index": 1,
                        "evidence": [{"candidate_index": 1, "role": "core"}],
                    },
                    {"aspect_index": 2, "evidence": []},
                ],
                "resolved_values": [
                    {"aspect_index": 0, "value": "T2"},
                    {"aspect_index": 1, "value": "A 类城市"},
                ],
                "decision": "stop",
            },
            {
                "aspects": [
                    {
                        "aspect_index": 0,
                        "evidence": [{"candidate_index": 0, "role": "core"}],
                    },
                    {
                        "aspect_index": 1,
                        "evidence": [{"candidate_index": 1, "role": "core"}],
                    },
                    {
                        "aspect_index": 2,
                        "evidence": [{"candidate_index": 2, "role": "core"}],
                    },
                ],
                "resolved_values": [],
                "decision": "stop",
            },
        ]
    )
    finalizer_provider = FakeProvider(
        [
            {
                "aspects": [
                    {
                        "aspect_index": 0,
                        "evidence": [{"candidate_index": 0, "role": "core"}],
                    },
                    {
                        "aspect_index": 1,
                        "evidence": [{"candidate_index": 1, "role": "core"}],
                    },
                    {
                        "aspect_index": 2,
                        "evidence": [
                            {"candidate_index": finalizer_evidence_index, "role": "core"}
                        ],
                    },
                ],
                "answer_blocks": [
                    {
                        "text": "T2 级在一线城市的住宿上限为每晚 800 元，交通标准为高铁二等座。",
                        "evidence_indexes": [finalizer_evidence_index],
                        "kind": "supported",
                    }
                ],
            }
        ]
    )
    finalizer_provider.model = "deepseek-v4-pro"
    builder = EvidenceBuilder(repository)
    service = ResearchService(
        rag_service=rag,
        planner=ResearchPlannerService(planner_provider),
        decider=ResearchDeciderService(builder, decider_provider),
        finalizer=ResearchFinalizerService(builder, finalizer_provider),
        pass_service=pass_service,
    )
    return service, pass_service


def _run():
    service, pass_service = _build_service()
    result = asyncio.run(
        service.run(
            state=_state(),
            request=RetrieveRequest(kb_id="kb", user_id="u", query=_state().original_query),
            knowledge_bases=[],
        )
    )
    return result, pass_service


# ---------------------------------------------------------------------------
# The assertions — the reversal of the old behaviour
# ---------------------------------------------------------------------------


def test_the_answer_stage_runs_and_produces_a_successful_task():
    """The heart of the fix: the answer round exists and it worked."""
    result, pass_service = _run()

    answer_rounds = [item for item in result.state.rounds if item.purpose == "answer"]
    assert answer_rounds, "the dependent plan produced no answer round"
    assert any(task.success for task in answer_rounds[0].tasks)


def test_the_answer_query_carries_the_confirmed_value():
    """The executed query contains ``T2`` — the value confirmed from
    the evidence — and not the job title the user typed."""
    result, pass_service = _run()

    executed = [call["search_query"] for call in pass_service.calls]
    answer_queries = [
        call["search_query"]
        for call in pass_service.calls
        if call["round"] == 2
    ]
    assert answer_queries, "the answer stage did not retrieve anything"
    assert any("T2" in query for query in answer_queries)
    assert not any("研发经理" in query for query in answer_queries)


def test_the_run_does_not_stop_as_degraded():
    """The stop reason is not ``degraded`` caused by a skipped stage."""
    result, pass_service = _run()

    assert result.state.stop_reason != "degraded"
    assert result.state.degraded is False
    assert result.state.errors == []


def test_the_answer_text_contains_the_confirmed_value():
    result, pass_service = _run()

    assert result.answer is not None
    assert "T2" in result.answer


def test_the_evidence_pack_is_complete_and_traceable():
    result, pass_service = _run()

    assert result.evidence_pack.status == "complete"
    assert result.evidence_pack.items


def test_the_llm_call_count_stays_within_the_budget():
    """planner(1) + decider(one per wave) + finalizer(1)."""
    result, pass_service = _run()

    assert result.state.llm_call_count == 4
    assert result.state.llm_calls_by_stage["decider"] == 2
    assert result.state.llm_calls_by_stage["finalizer"] == 1


def test_an_unverifiable_value_skips_the_answer_stage_instead_of_guessing():
    """When the premise value cannot be found literally in the
    evidence, the slot stays unresolved and the answer stage is
    skipped — the run degrades, but it never invents a grade."""
    from dataclasses import replace

    service, pass_service = _build_service(finalizer_evidence_index=0)
    original_decide = service.decider.decide

    async def decide(*, state, candidates):
        result = await original_decide(state=state, candidates=candidates)
        # Rewrite the resolved values to something the evidence does
        # not contain.
        result.resolved_values = [
            replace(item, value="P9", verified=False)
            for item in result.resolved_values
        ]
        return result

    service.decider.decide = decide

    result = asyncio.run(
        service.run(
            state=_state(),
            request=RetrieveRequest(kb_id="kb", user_id="u", query=_state().original_query),
            knowledge_bases=[],
        )
    )

    assert [call["search_query"] for call in pass_service.calls] == [
        PREMISE_QUERY,
        CITY_QUERY,
    ]
    assert result.state.degraded is True
    assert any("槽位" in error for error in result.state.errors)
    assert result.answer is not None
