"""The data model of the retrieval kernel.

Everything the kernel exchanges is defined here, and there is exactly
**one** candidate type: :class:`~app.core.rag.candidate.Candidate`. It
replaces the four representations that used to coexist — the bare
``dict`` produced by the vector/keyword stores, the kernel's own
``RetrievedChunk``, the ``ResearchCandidate`` produced by the Research
fusion, and the ``_PackCandidate`` built by the evidence
orchestration. The adapters therefore map it exactly once, at the
boundary.

The plan model is the second pillar of this module. A stage *owns* its
queries (they are not looked up by intersecting aspect ids) and the
dependency between stages is expressed by exactly one field,
``depends_on_aspect_ids``. ``requires_confirmation`` is derived from it,
which removes the double write that used to silently override the
planner's declaration.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.core.rag.candidate import Candidate

#: The purposes a plan stage can have. The value ends up in the round
#: metadata, so it is part of the public Research response contract.
StagePurpose = Literal["initial", "premise", "answer", "supplement"]

#: The hard upper bound on the number of stages one plan may declare.
#:
#: The kernel runs **one decider call per wave** and a wave never runs
#: more than one stage, so the number of decider calls is bounded by the
#: number of stages. Four stages therefore keep the decider inside
#: ``MAX_RESEARCH_DECIDER_CALLS``. A plan that declares more is invalid:
#: the compiler degrades it instead of letting it blow the budget.
MAX_PLAN_STAGES = 4

# ---------------------------------------------------------------------------
# Aspects
# ---------------------------------------------------------------------------


class AspectSpec(BaseModel):
    """One necessary point of the question.

    ``stage`` records whether the aspect is a *premise* (a condition
    that must be confirmed before the answer rules can be looked up) or
    an *answer* (the rule the user actually asked for).
    """

    aspect_id: str
    description: str
    stage: Literal["premise", "answer"] = "answer"


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------


class PlanQuery(BaseModel):
    """One query of a stage.

    ``template`` may contain ``{slot}`` placeholders. A slot is filled
    at *runtime* with a value that the decider confirmed from the
    evidence — which is the only way to express "T2 一线城市住宿上限"
    at planning time, when ``T2`` is not yet known.
    """

    query_id: str
    template: str
    aspect_ids: list[str] = Field(default_factory=list)
    #: slot name -> the aspect ids whose confirmed value fills it.
    slots: dict[str, list[str]] = Field(default_factory=dict)


class PlanStage(BaseModel):
    """One stage of a retrieval plan.

    ``depends_on_aspect_ids`` is the **only** gate of the stage: the
    stage may run once every listed aspect has been confirmed by the
    decider. ``requires_confirmation`` is derived from it, so the
    planner's declaration and the executor's understanding can no
    longer disagree.
    """

    stage_id: str
    purpose: StagePurpose = "initial"
    target_aspect_ids: tuple[str, ...] = ()
    queries: tuple[PlanQuery, ...] = ()
    depends_on_aspect_ids: tuple[str, ...] = ()

    @property
    def requires_confirmation(self) -> bool:
        """Derived: a stage waits when it declares a precondition."""
        return bool(self.depends_on_aspect_ids)


class RetrievalPlan(BaseModel):
    """A compiled plan: the aspects plus the stages that cover them."""

    aspects: list[AspectSpec] = Field(default_factory=list)
    stages: list[PlanStage] = Field(default_factory=list)
    problem_type: str = "simple"
    #: True when the compiler had to degrade the planner's declaration.
    degraded: bool = False
    error: str | None = None

    @property
    def stage_count(self) -> int:
        return len(self.stages)


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RetrievalScope:
    """The *data* a retrieval run may touch."""

    tenant_id: str
    kb_ids: tuple[str, ...] = ()
    knowledge_bases: tuple[Any, ...] = ()
    index_versions: dict[str, str] = field(default_factory=dict)
    schema_versions: dict[str, str] = field(default_factory=dict)
    query_context: Any | None = None


# ---------------------------------------------------------------------------
# Engine level records
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TaskRecord:
    """One retrieval task: a single query inside a wave."""

    query_id: str
    query: str
    aspect_ids: list[str] = field(default_factory=list)
    round: int = 1
    success: bool = False
    latency_ms: int = 0
    chunk_ids: list[str] = field(default_factory=list)
    new_chunk_count: int = 0
    degraded: bool = False
    error: str | None = None


@dataclass(slots=True)
class RoundRecord:
    """One wave of the plan."""

    round: int
    purpose: StagePurpose = "initial"
    tasks: list[TaskRecord] = field(default_factory=list)
    candidate_chunk_ids: list[str] = field(default_factory=list)
    candidate_count: int = 0
    new_chunk_count: int = 0
    latency_ms: int = 0
    stage_ids: list[str] = field(default_factory=list)


@dataclass(slots=True)
class KernelResult:
    """What the kernel returns to its adapter."""

    candidates: list[Candidate] = field(default_factory=list)
    rounds: list[RoundRecord] = field(default_factory=list)
    passes: list[Any] = field(default_factory=list)
    stop_reason: str = "evidence_complete"
    degraded: bool = False
    errors: list[str] = field(default_factory=list)
    llm_call_count: int = 0
    llm_calls_by_stage: dict[str, int] = field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0
    decider_results: list[Any] = field(default_factory=list)


__all__ = [
    "MAX_PLAN_STAGES",
    "AspectSpec",
    "Candidate",
    "KernelResult",
    "PlanQuery",
    "PlanStage",
    "RetrievalPlan",
    "RetrievalScope",
    "RoundRecord",
    "StagePurpose",
    "TaskRecord",
]
