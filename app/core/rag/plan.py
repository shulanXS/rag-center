"""The plan compiler.

The compiler turns a planner declaration into a
:class:`~app.core.rag.models.RetrievalPlan` and enforces the
invariants that the executor relies on:

* **every aspect belongs to exactly one stage** — an aspect that no
  stage covers would be silently dropped from the plan;
* **the stage count is bounded** by :data:`MAX_PLAN_STAGES` — a deeper
  plan would need more decider calls than the budget allows, which used
  to hard-fail the whole Research run;
* **every stage owns its queries** — the queries are declared *by* the
  stage, not looked up by intersecting aspect ids (which is what made
  the answer stage of a dependent plan come up empty);
* **the dependency is declared once** — ``depends_on_aspect_ids`` is the
  only gate of a stage, and ``requires_confirmation`` is derived from
  it;
* **every slot is declared** — a template may only contain placeholders
  whose filling aspect is declared.

A plan that violates an invariant is *degraded*, not fatal: the
compiler falls back to a single-stage plan that covers every aspect, so
the run still produces an answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.core.logging import get_logger
from app.core.rag.models import (
    MAX_PLAN_STAGES,
    AspectSpec,
    PlanQuery,
    PlanStage,
    RetrievalPlan,
)
from app.core.rag.slots import extract_slots

logger = get_logger(__name__)


@dataclass(slots=True)
class DeclaredQuery:
    """A query the planner declared for a stage."""

    query_id: str
    template: str
    aspect_ids: list[str]
    slots: dict[str, list[str]]


@dataclass(slots=True)
class DeclaredStage:
    """A stage the planner declared."""

    aspect_ids: list[str]
    queries: list[DeclaredQuery]
    depends_on_aspect_ids: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.depends_on_aspect_ids is None:
            self.depends_on_aspect_ids = []


class PlanCompiler:
    """Compiles a planner declaration into a :class:`RetrievalPlan`."""

    def __init__(self, *, max_stages: int = MAX_PLAN_STAGES) -> None:
        self.max_stages = max_stages

    def compile(
        self,
        *,
        aspects: list[AspectSpec],
        stages: list[DeclaredStage] | None = None,
        problem_type: str = "simple",
        top_level_queries: list[DeclaredQuery] | None = None,
    ) -> RetrievalPlan:
        """Compile the plan.

        ``stages`` is the planner's explicit declaration. When it is
        absent the plan is derived from the premise/answer split, which
        reproduces the classic two-stage dependent shape.
        """
        if not aspects:
            return RetrievalPlan(
                aspects=[],
                stages=[],
                problem_type=problem_type,
                degraded=True,
                error="计划没有要点",
            )

        declared = list(stages or [])
        if declared:
            return self._compile_declared(
                aspects=aspects,
                declared=declared,
                problem_type=problem_type,
            )
        return self._compile_derived(
            aspects=aspects,
            top_level_queries=list(top_level_queries or []),
            problem_type=problem_type,
        )

    # ------------------------------------------------------------------
    # Declared plans
    # ------------------------------------------------------------------

    def _compile_declared(
        self,
        *,
        aspects: list[AspectSpec],
        declared: list[DeclaredStage],
        problem_type: str,
    ) -> RetrievalPlan:
        known = {aspect.aspect_id for aspect in aspects}
        assigned: set[str] = set()
        stages: list[PlanStage] = []

        for index, stage in enumerate(declared):
            targets = [item for item in stage.aspect_ids if item in known]
            if not targets:
                continue
            if assigned & set(targets):
                # An aspect may belong to exactly one stage.
                return self._degrade(
                    aspects=aspects,
                    problem_type=problem_type,
                    reason="阶段之间的要点归属重叠",
                )
            assigned |= set(targets)
            depends_on = [
                item for item in stage.depends_on_aspect_ids if item in known
            ]
            queries = self._compile_queries(
                stage.queries,
                allowed_aspect_ids=set(targets),
                known_aspect_ids=known,
            )
            if queries is None:
                return self._degrade(
                    aspects=aspects,
                    problem_type=problem_type,
                    reason="阶段查询的要点归属或槽位声明无效",
                )
            stages.append(
                PlanStage(
                    stage_id=f"stage_{len(stages) + 1}",
                    purpose=_purpose_for(len(stages), len(declared)),
                    target_aspect_ids=tuple(targets),
                    queries=tuple(queries),
                    depends_on_aspect_ids=tuple(depends_on),
                )
            )

        missing = [aspect.aspect_id for aspect in aspects if aspect.aspect_id not in assigned]
        if missing:
            return self._degrade(
                aspects=aspects,
                problem_type=problem_type,
                reason="存在未被任何阶段覆盖的要点",
            )
        if len(stages) > self.max_stages:
            return self._degrade(
                aspects=aspects,
                problem_type=problem_type,
                reason=f"阶段数超过上限 {self.max_stages}",
            )
        return RetrievalPlan(
            aspects=aspects,
            stages=stages,
            problem_type=problem_type,
        )

    def _compile_queries(
        self,
        queries: list[DeclaredQuery],
        *,
        allowed_aspect_ids: set[str],
        known_aspect_ids: set[str],
    ) -> list[PlanQuery] | None:
        compiled: list[PlanQuery] = []
        for query in queries:
            targets = [item for item in query.aspect_ids if item in known_aspect_ids]
            if not targets:
                return None
            if not set(targets).issubset(allowed_aspect_ids):
                # A stage may only retrieve for its own aspects.
                return None
            slots = {
                name: [item for item in aspect_ids if item in known_aspect_ids]
                for name, aspect_ids in (query.slots or {}).items()
            }
            declared_slots = extract_slots(query.template)
            if set(declared_slots) - set(slots):
                # A placeholder without a declared filling aspect cannot
                # be materialised.
                return None
            for aspect_ids in slots.values():
                if not aspect_ids:
                    return None
            compiled.append(
                PlanQuery(
                    query_id=query.query_id,
                    template=query.template,
                    aspect_ids=targets,
                    slots=slots,
                )
            )
        return compiled

    # ------------------------------------------------------------------
    # Derived plans
    # ------------------------------------------------------------------

    def _compile_derived(
        self,
        *,
        aspects: list[AspectSpec],
        top_level_queries: list[DeclaredQuery],
        problem_type: str,
    ) -> RetrievalPlan:
        premise_ids = [aspect.aspect_id for aspect in aspects if aspect.stage == "premise"]
        answer_ids = [aspect.aspect_id for aspect in aspects if aspect.stage != "premise"]

        if not premise_ids:
            # A fully independent plan: one stage that covers
            # everything.
            queries = self._compile_queries(
                top_level_queries,
                allowed_aspect_ids={aspect.aspect_id for aspect in aspects},
                known_aspect_ids={aspect.aspect_id for aspect in aspects},
            )
            if queries is None:
                return self._degrade(
                    aspects=aspects,
                    problem_type=problem_type,
                    reason="查询的要点归属无效",
                )
            return RetrievalPlan(
                aspects=aspects,
                stages=[
                    PlanStage(
                        stage_id="stage_1",
                        purpose="initial",
                        target_aspect_ids=tuple(aspect.aspect_id for aspect in aspects),
                        queries=tuple(queries),
                    )
                ],
                problem_type=problem_type,
            )

        # A dependent plan: the premise stage first, then the answer
        # stage that waits for it.
        premise_queries = [
            query
            for query in top_level_queries
            if set(query.aspect_ids) & set(premise_ids)
        ]
        answer_queries = [
            query
            for query in top_level_queries
            if set(query.aspect_ids) & set(answer_ids)
        ]
        premise_stage = PlanStage(
            stage_id="stage_1",
            purpose="premise",
            target_aspect_ids=tuple(premise_ids),
            queries=tuple(self._compile_queries(
                premise_queries,
                allowed_aspect_ids=set(premise_ids),
                known_aspect_ids={aspect.aspect_id for aspect in aspects},
            ) or []),
        )
        stages = [premise_stage]
        if answer_ids:
            stages.append(
                PlanStage(
                    stage_id="stage_2",
                    purpose="answer",
                    target_aspect_ids=tuple(answer_ids),
                    queries=tuple(self._compile_queries(
                        answer_queries,
                        allowed_aspect_ids=set(answer_ids),
                        known_aspect_ids={aspect.aspect_id for aspect in aspects},
                    ) or []),
                    depends_on_aspect_ids=tuple(premise_ids),
                )
            )
        if len(stages) > self.max_stages:
            return self._degrade(
                aspects=aspects,
                problem_type=problem_type,
                reason=f"阶段数超过上限 {self.max_stages}",
            )
        return RetrievalPlan(
            aspects=aspects,
            stages=stages,
            problem_type=problem_type,
        )

    # ------------------------------------------------------------------

    def _degrade(
        self,
        *,
        aspects: list[AspectSpec],
        problem_type: str,
        reason: str,
    ) -> RetrievalPlan:
        """Fall back to a single-stage plan that covers every aspect.

        The run continues in a degraded mode: the answer stage is still
        produced, and the reason is recorded in the response metadata.
        """
        logger.warning("RETRIEVAL_PLAN_DEGRADED | reason=%s", reason)
        return RetrievalPlan(
            aspects=aspects,
            stages=[
                PlanStage(
                    stage_id="stage_1",
                    purpose="initial",
                    target_aspect_ids=tuple(aspect.aspect_id for aspect in aspects),
                    queries=(),
                )
            ],
            problem_type=problem_type,
            degraded=True,
            error=reason,
        )


def _purpose_for(index: int, total: int) -> str:
    if total == 1:
        return "initial"
    if index == 0:
        return "premise"
    if index == total - 1:
        return "answer"
    return "premise"


def aspect_specs_from_any(aspects: list[Any]) -> list[AspectSpec]:
    """Convert any aspect-like objects into :class:`AspectSpec`."""
    specs: list[AspectSpec] = []
    for aspect in aspects:
        specs.append(
            AspectSpec(
                aspect_id=str(getattr(aspect, "aspect_id", "")),
                description=str(getattr(aspect, "description", "")),
                stage=getattr(aspect, "stage", "answer") or "answer",
            )
        )
    return specs


__all__ = [
    "DeclaredQuery",
    "DeclaredStage",
    "PlanCompiler",
    "aspect_specs_from_any",
]
