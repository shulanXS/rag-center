"""The one execution pipeline of the kernel.

The kernel executes a :class:`~app.core.rag.models.RetrievalPlan` as a
sequence of **dynamically computed waves**:

.. code-block:: python

    while pending:
        ready = [s for s in pending if confirmed(s.depends_on_aspect_ids)]
        if not ready:
            record_error("前置条件未确认，后续阶段跳过")
            break
        run(ready)                      # the stages of the wave run concurrently
        decision = decide(all_aspects)  # ONE decider call per wave
        confirmed = aspects_with_core_evidence(decision)

Four properties of this loop are the point of the whole refactor:

* **there is exactly one execution path.** The retrieve path is the
  Research path with a one-stage plan and no decider; the supplement
  is *a stage of the plan*, not a second code path. The kernel used to
  have two copies of the same "run the queries concurrently, collect the
  errors, assemble the record" logic — one for the wave and one for the
  supplement — and they drifted apart.
* **the answer stage actually runs.** The stages own their queries and
  the answer stage's queries are *templates* whose slots are filled
  with the values the decider confirmed. The plan is not a branch on
  the problem type any more, so a dependent question really performs a
  second retrieval round.
* **one decider call per wave.** The decider used to run once per
  stage and only the *last* verdict was kept, which threw away the
  decisions of the earlier stages.
* **the budget never raises.** :meth:`BudgetLedger.try_reserve` returns
  ``False``; the affected stage is skipped and the run degrades. The
  finalizer owns a reserved slot, so the answer is always produced.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from time import perf_counter
from typing import Any, Protocol

from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.core.rag.budget import BudgetLedger
from app.core.rag.candidate import Candidate
from app.core.rag.config import RetrievalConfig
from app.core.rag.fusion import FusionAccumulator, PassOccurrence
from app.core.rag.models import (
    KernelResult,
    PlanStage,
    RetrievalPlan,
    RetrievalScope,
    RoundRecord,
    TaskRecord,
)
from app.core.rag.slots import resolve_slots

logger = get_logger(__name__)

#: The purpose of a wave that runs a stage.
_STAGE_STAGE_NAMES: dict[str, str] = {
    "initial": "retrieving",
    "premise": "premise_retrieving",
    "answer": "answer_retrieving",
    "supplement": "supplementing",
}

#: The purpose of a wave that runs the decider.
_DECIDING_STAGE_NAMES: dict[str, str] = {
    "initial": "deciding",
    "premise": "premise_deciding",
    "answer": "deciding",
    "supplement": "deciding",
}


def _describe_retrieval_failure(outcome: BaseException) -> str:
    """Describe a failed retrieval task in one human-readable line.

    The bare exception *type* is not enough to diagnose a failure: an
    ``AppError`` says "something went wrong" but not whether the rerank
    provider got a TLS error, the embedding model timed out, or the
    quota was exceeded. The error name is kept as a prefix so the
    category stays machine-readable, and the message of an
    :class:`~app.core.exceptions.AppError` is surfaced because it is
    the part that actually identifies the fault.
    """
    name = type(outcome).__name__
    if isinstance(outcome, AppError):
        # An AppError carries the machine-readable error name of the
        # fault (e.g. ``RERANK_FAILED``), which identifies the failing
        # subsystem far better than its class name.
        name = outcome.error_name
        detail = outcome.internal_msg or outcome.msg
    else:
        detail = str(outcome)
    detail = detail.strip()
    if not detail:
        return name[:100]
    return f"{name}: {detail}"[:200]


class DeciderLike(Protocol):
    """The part of the decider the kernel relies on."""

    async def decide(self, *, state: Any, candidates: list[Any]) -> Any: ...


@dataclass(slots=True)
class KernelHooks:
    """The optional collaborators of the kernel.

    The retrieve path uses none of them (it has no decider and no
    finalizer); the Research path uses the decider and the finalizer.
    """

    decider: Any | None = None
    finalizer: Any | None = None


@dataclass(slots=True)
class KernelRequest:
    """The input of one kernel run."""

    scope: RetrievalScope
    config: RetrievalConfig
    plan: RetrievalPlan
    #: The raw user query. The rerank uses it when the query was not
    #: rewritten.
    query: str = ""
    #: Whether the kernel may run a supplement round.
    allow_supplement: bool = False
    #: The maximum number of candidates handed to the decider.
    max_candidates: int = 24
    #: The maximum number of queries one wave may run.
    max_queries_per_wave: int = 3
    #: The maximum number of waves (stages plus one supplement).
    max_rounds: int = 4
    #: The wall-clock budget of the run.
    timeout_seconds: float = 90.0
    #: The per-stage LLM budget.
    budget_limits: dict[str, int] = field(default_factory=dict)
    #: The ledger of the run. The adapter may create it and reserve
    #: the slots of the stages it owns (the planner, the finalizer);
    #: the kernel reserves the decider's slots. One ledger means one
    #: honest count of the LLM calls.
    budget: Any | None = None
    #: The state object the decider and the finalizer receive.
    state: Any | None = None
    #: Whether the context expansion may run. ``None`` means "decide".
    expand_context: bool | None = None
    #: Whether the graph injection may run. ``None`` means "decide".
    graph_injection: bool | None = None
    #: The names of the knowledge bases, used to tag the candidates.
    kb_names: dict[str, str] | None = None
    #: The query the rerank uses. ``None`` means "use the raw query".
    rerank_query: str | None = None


class RetrievalKernel:
    """Executes a retrieval plan as a sequence of waves.

    The kernel is the **only** component that executes retrieval. It
    knows nothing about HTTP, Celery or the outward schemas: it reads a
    :class:`KernelRequest` and it produces the kernel's own models.

    The request carries the *kernel's* half of a run — the scope, the
    plan, the budget and the loop bounds. The *product* half — the
    tier's projection onto the configuration — arrives in the
    request's ``config`` field, compiled by
    :class:`~app.core.rag.spec.RunSpecBuilder`.
    """

    def __init__(
        self,
        *,
        pass_service: Any,
        chunk_repository: Any | None = None,
        hooks: KernelHooks | None = None,
    ) -> None:
        self.pass_service = pass_service
        #: The repository the kernel asks "why was this retrieval
        #: empty?". It is an **explicit dependency**: the kernel used to
        #: reach back into the pass service for an attribute the pass
        #: service does not have, which turned a legitimately empty
        #: result into a failed task.
        self.chunk_repository = chunk_repository
        self.hooks = hooks or KernelHooks()

    # ------------------------------------------------------------------
    # The run
    # ------------------------------------------------------------------

    async def run(
        self,
        request: KernelRequest,
        **overrides: Any,
    ) -> KernelResult:
        """Execute the plan and return the result.

        ``overrides`` lets an adapter adjust the run's knobs (the
        context expansion, the graph injection) without rebuilding the
        request.
        """
        if overrides:
            request = replace(request, **overrides)
        started_at = perf_counter()
        result = KernelResult()
        budget = request.budget or BudgetLedger.from_limits(
            request.budget_limits or self._default_budget(request.plan)
        )
        accumulator = FusionAccumulator()
        confirmed: set[str] = set()
        resolved_values: dict[str, str] = {}
        evidence_by_aspect: dict[str, list[Candidate]] = {}

        pending: list[PlanStage] = list(request.plan.stages)
        if request.plan.degraded and request.plan.error:
            result.errors.append(request.plan.error)
            result.degraded = True

        wave = 0
        while pending:
            if self._timed_out(started_at, request.timeout_seconds):
                result.stop_reason = "timeout"
                result.degraded = True
                result.errors.append("research timeout before stage execution")
                break

            ready = [
                stage
                for stage in pending
                if self._preconditions_met(stage, confirmed)
            ]
            if not ready:
                # No stage can run: the remaining ones would have to
                # guess a value that was never confirmed.
                result.stop_reason = "degraded"
                result.degraded = True
                result.errors.append("前置条件未确认，后续阶段跳过")
                break

            wave += 1
            if wave > request.max_rounds:
                result.stop_reason = "max_rounds"
                result.degraded = True
                result.errors.append("检索轮次超过上限")
                break

            stage_record = await self._execute_stage(
                request=request,
                stages=ready,
                wave=wave,
                accumulator=accumulator,
                resolved_values=resolved_values,
                evidence_by_aspect=evidence_by_aspect,
                result=result,
            )
            pending = [stage for stage in pending if stage not in ready]

            if not self.hooks.decider:
                # Without a decider there is no confirmation and no
                # supplement: the retrieve path ends after the first
                # wave.
                result.stop_reason = "evidence_complete"
                break

            if stage_record is None:
                # The wave produced no executable query — every stage
                # of it was skipped because a slot could not be
                # verified. The stages that wait for them are blocked
                # as well, and a decider call would have nothing new
                # to look at.
                result.stop_reason = "degraded"
                result.degraded = True
                result.errors.append("没有可执行的检索查询，后续阶段跳过")
                break

            if not budget.try_reserve("decider"):
                result.stop_reason = "budget_exhausted"
                result.degraded = True
                result.errors.append("research LLM call budget exhausted for stage decider")
                break

            await self._set_stage(request, _DECIDING_STAGE_NAMES.get(ready[0].purpose, "deciding"))
            candidates = accumulator.select(
                max_candidates=request.max_candidates,
                aspect_ids=[aspect.aspect_id for aspect in request.plan.aspects],
            )

            decider_result = await self.hooks.decider.decide(
                state=request.state,
                candidates=candidates,
            )
            result.decider_results.append(decider_result)
            self._record_usage(request, result, decider_result)
            if getattr(decider_result, "degraded", False):
                result.degraded = True
                error = getattr(decider_result, "error", None)
                if error:
                    result.errors.append(str(error)[:300])

            newly_confirmed, aspect_evidence = self._confirmed_aspects(
                decider_result=decider_result,
                candidates=candidates,
            )
            confirmed |= newly_confirmed
            evidence_by_aspect = aspect_evidence

            # The decider returns the confirmed *value* of each aspect
            # in the same call, so the slot materialisation does not
            # cost an extra LLM call.
            resolved_values.update(self._resolved_values(decider_result))

            if stage_record is not None:
                result.rounds.append(stage_record)

            if self._should_stop(result=result, decider_result=decider_result):
                break
            if not pending:
                # Every stage ran, but the evidence is still incomplete:
                # the supplement may still add something.
                result.stop_reason = "max_rounds"
                break

        # ------------------------------------------------------------------
        # The supplement: it is a *stage* of the plan, not a special
        # case. It runs only when the evidence is still incomplete.
        # ------------------------------------------------------------------
        if (
            request.allow_supplement
            and self.hooks.decider
            and result.stop_reason not in {"evidence_complete", "timeout"}
        ):
            await self._run_supplement(
                request=request,
                accumulator=accumulator,
                result=result,
                budget=budget,
            )

        result.candidates = accumulator.select(
            max_candidates=request.max_candidates,
            aspect_ids=[aspect.aspect_id for aspect in request.plan.aspects],
        )
        result.llm_call_count = budget.total_calls
        result.llm_calls_by_stage = budget.snapshot()
        return result

    # ------------------------------------------------------------------
    # A stage
    # ------------------------------------------------------------------

    async def _execute_stage(
        self,
        *,
        request: KernelRequest,
        stages: list[PlanStage],
        wave: int,
        accumulator: FusionAccumulator,
        resolved_values: dict[str, str],
        evidence_by_aspect: dict[str, list[Candidate]],
        result: KernelResult,
        queries: list[_SupplementQuery] | None = None,
    ) -> RoundRecord | None:
        """Run the stages of one wave concurrently.

        This is the **only** place where queries are executed. The
        supplement used to have a second, near-identical copy of this
        logic; it now declares itself as a stage and comes through
        here, so the error handling, the concurrency limit and the
        record assembly cannot drift apart any more.

        ``queries`` carries the *already materialised* queries of the
        supplement. Every other stage derives its queries from its
        templates, because only a template can hold a slot.
        """
        purpose = stages[0].purpose
        await self._set_stage(request, _STAGE_STAGE_NAMES.get(purpose, "retrieving"))

        tasks: list[TaskRecord] = []
        occurrences: list[PassOccurrence] = []
        stage_ids = [stage.stage_id for stage in stages]
        started_at = perf_counter()

        # Every stage of the wave contributes its own queries. A stage
        # whose slots cannot be resolved does not contribute any.
        if queries is not None:
            for query in queries:
                tasks.append(
                    TaskRecord(
                        query_id=query.query_id,
                        query=query.query,
                        aspect_ids=list(query.aspect_ids),
                        round=wave,
                    )
                )
        else:
            for stage in stages:
                rendered = self._render_stage(
                    stage, resolved_values, evidence_by_aspect, result
                )
                if not rendered:
                    continue
                for query_id, query, aspect_ids in rendered:
                    tasks.append(
                        TaskRecord(
                            query_id=query_id,
                            query=query,
                            aspect_ids=list(aspect_ids),
                            round=wave,
                        )
                    )

        if not tasks:
            return None

        self._mark_visited(request, [task.query for task in tasks])

        selected = tasks[: request.max_queries_per_wave]
        semaphore = asyncio.Semaphore(request.max_queries_per_wave)

        async def run_query(task: TaskRecord) -> Any:
            async with semaphore:
                return await self.pass_service.execute(
                    tenant_id=request.scope.tenant_id,
                    kb_ids=list(request.scope.kb_ids),
                    index_versions=dict(request.scope.index_versions),
                    schema_versions=dict(request.scope.schema_versions),
                    search_query=task.query,
                    mode=request.config.mode,
                    top_k=request.config.top_k,
                    candidate_k=request.config.candidate_k(),
                    rrf_k=request.config.rrf_k,
                    vector_top_k=request.config.vector_top_k,
                    bm25_top_k=request.config.bm25_top_k,
                    kb_names=request.kb_names,
                    rerank=request.config.rerank,
                    rerank_top_n=request.config.rerank_top_n,
                    rerank_query=request.rerank_query or request.query,
                    expand_context=request.expand_context,
                    graph_injection=request.graph_injection,
                    query_id=task.query_id,
                    aspect_ids=list(task.aspect_ids),
                    round=wave,
                    empty_reason_resolver=self._empty_reason_resolver(request),
                )

        raw_results = await asyncio.gather(
            *(run_query(task) for task in selected),
            return_exceptions=True,
        )

        latency_ms = int((perf_counter() - started_at) * 1000)
        candidate_chunk_ids: list[str] = []
        for task, outcome in zip(selected, raw_results, strict=True):
            if isinstance(outcome, BaseException):
                task.success = False
                task.degraded = True
                task.error = _describe_retrieval_failure(outcome)
                result.degraded = True
                result.errors.append(
                    f"检索任务 {task.query_id} 失败: {task.error}"
                )
                continue
            task.success = True
            task.latency_ms = outcome.latency_ms
            task.degraded = outcome.degraded
            task.error = outcome.error
            result.passes.append(outcome)
            chunk_ids = [
                chunk.chunk_id
                for chunk in outcome.retrieved_chunks
                if chunk.chunk_id
            ]
            task.chunk_ids = chunk_ids
            task.new_chunk_count = len(set(chunk_ids))
            candidate_chunk_ids.extend(chunk_ids)
            if outcome.degraded:
                result.degraded = True
            occurrence = PassOccurrence(
                query_id=task.query_id,
                aspect_ids=list(task.aspect_ids),
                round=wave,
                candidates=outcome.candidates(),
            )
            occurrences.append(occurrence)
            accumulator.add(occurrence)

        record = RoundRecord(
            round=wave,
            purpose=purpose,
            tasks=tasks,
            candidate_chunk_ids=list(dict.fromkeys(candidate_chunk_ids)),
            candidate_count=len(accumulator.merged),
            new_chunk_count=len(accumulator.merged),
            latency_ms=latency_ms,
            stage_ids=stage_ids,
        )
        return record

    def _render_stage(
        self,
        stage: PlanStage,
        resolved_values: dict[str, str],
        evidence_by_aspect: dict[str, list[Candidate]],
        result: KernelResult,
    ) -> list[tuple[str, str, list[str]]]:
        """The executable queries of a stage.

        A query whose slots cannot be verified is dropped, and the
        reason is recorded. The stage then contributes nothing and the
        wave has no work for it.
        """
        if not stage.queries:
            return []
        templates = [
            (query.query_id, query.template, dict(query.slots)) for query in stage.queries
        ]
        resolution = resolve_slots(
            templates=templates,
            resolved_values=resolved_values,
            evidence_by_aspect=evidence_by_aspect,
        )
        for reason in resolution.unresolved.values():
            result.degraded = True
            message = f"阶段 {stage.stage_id} 的{reason}"
            if message not in result.errors:
                result.errors.append(message[:300])
        rendered: list[tuple[str, str, list[str]]] = []
        for query in stage.queries:
            materialised = resolution.queries.get(query.query_id)
            if not materialised:
                continue
            rendered.append((query.query_id, materialised, list(query.aspect_ids)))
        return rendered

    # ------------------------------------------------------------------
    # The supplement
    # ------------------------------------------------------------------

    async def _run_supplement(
        self,
        *,
        request: KernelRequest,
        accumulator: FusionAccumulator,
        result: KernelResult,
        budget: BudgetLedger,
    ) -> None:
        """Run the supplement round.

        The supplement is the last stage of the plan: it uses the
        queries the decider proposed for the still-missing aspects. It
        is executed by the *same* stage executor as every other wave,
        so there is no second retrieval code path in the kernel.
        """
        decider_result = result.decider_results[-1] if result.decider_results else None
        if decider_result is None:
            return
        next_queries = list(getattr(decider_result, "next_queries", []) or [])
        if not next_queries:
            if result.stop_reason not in {"evidence_complete"}:
                result.stop_reason = "degraded"
                result.degraded = True
                result.errors.append("no valid supplement query for missing evidence")
            return

        if getattr(decider_result, "degraded", False):
            result.stop_reason = "degraded"
            return
        if getattr(decider_result, "all_next_queries_duplicate", False):
            result.stop_reason = "duplicate_query"
            return
        if len(result.rounds) >= request.max_rounds:
            result.stop_reason = "max_rounds"
            return

        wave = len(result.rounds) + 1
        candidate_count_before = len(accumulator.merged)
        existing = {
            (candidate.kb_id, candidate.index_version, candidate.chunk_id)
            for candidate in accumulator.merged
        }

        # The supplement declares itself as a stage, so the *same*
        # executor runs it: one implementation of "run the queries,
        # collect the errors, assemble the record".
        stage = PlanStage(
            stage_id="supplement",
            purpose="supplement",
            queries=(),
        )
        record = await self._execute_stage(
            request=request,
            stages=[stage],
            wave=wave,
            accumulator=accumulator,
            resolved_values={},
            evidence_by_aspect={},
            result=result,
            queries=[
                _SupplementQuery(
                    query_id=query.query_id,
                    query=query.query,
                    aspect_ids=list(query.aspect_ids),
                )
                for query in next_queries[: request.max_queries_per_wave]
            ],
        )
        if record is None:
            result.stop_reason = "degraded"
            result.degraded = True
            result.errors.append("没有可执行的补充检索查询")
            return

        # "New evidence" means a chunk the earlier rounds did not
        # already contribute. A supplement that repeats what the first
        # round found has added nothing, and the run stops there.
        new_chunk_count = len(accumulator.merged) - candidate_count_before
        if new_chunk_count == 0:
            new_chunk_count = sum(
                1
                for candidate in accumulator.merged
                if (candidate.kb_id, candidate.index_version, candidate.chunk_id) not in existing
            )
        record.new_chunk_count = new_chunk_count
        result.rounds.append(record)

        if new_chunk_count == 0:
            result.stop_reason = "no_new_evidence"
        else:
            result.stop_reason = "max_rounds"

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _default_budget(plan: RetrievalPlan) -> dict[str, int]:
        """The default LLM budget of a run without an explicit ledger.

        The decider runs **once per wave**, so the number of waves is
        the number of decider calls. The budget therefore scales with
        the depth of the plan — a deeper plan gets more decider
        calls — but it is never unbounded.
        """
        return {
            "decider": max(1, plan.stage_count),
            "finalizer": 1,
        }

    @staticmethod
    def _preconditions_met(stage: PlanStage, confirmed: set[str]) -> bool:
        """True when every precondition of the stage is confirmed."""
        return all(item in confirmed for item in stage.depends_on_aspect_ids)

    @staticmethod
    def _confirmed_aspects(
        *,
        decider_result: Any,
        candidates: list[Candidate],
    ) -> tuple[set[str], dict[str, list[Candidate]]]:
        """The aspects the decider confirmed, and their core evidence."""
        selections = getattr(decider_result, "selections", {}) or {}
        confirmed: set[str] = set()
        evidence: dict[str, list[Candidate]] = {}
        for aspect_id, references in selections.items():
            core = [
                reference
                for reference in references
                if getattr(reference, "role", "") == "core"
            ]
            if not core:
                continue
            matched = [
                candidates[index]
                for index in range(len(candidates))
                if any(
                    getattr(reference, "candidate_index", -1) == index
                    for reference in core
                )
            ]
            if matched:
                confirmed.add(aspect_id)
                evidence[aspect_id] = matched
        return confirmed, evidence

    @staticmethod
    def _resolved_values(decider_result: Any) -> dict[str, str]:
        """The confirmed values the decider returned.

        A value the decider marked as *not* verified is discarded
        here: it never reaches a slot, so the stage that needs it is
        skipped instead of guessing.
        """
        values: dict[str, str] = {}
        for item in getattr(decider_result, "resolved_values", []) or []:
            aspect_id = str(getattr(item, "aspect_id", "") or "")
            value = str(getattr(item, "value", "") or "").strip()
            if not aspect_id or not value:
                continue
            if getattr(item, "verified", True) is False:
                continue
            values[aspect_id] = value
        return values

    def _should_stop(self, *, result: KernelResult, decider_result: Any) -> bool:
        """True when the run must not continue with the next wave."""
        status = getattr(getattr(decider_result, "pack", None), "status", None)
        if status == "complete":
            result.stop_reason = "evidence_complete"
            return True
        return False

    async def _set_stage(self, request: KernelRequest, stage: str) -> None:
        state = request.state
        if state is not None and hasattr(state, "stage"):
            state.stage = stage

    @staticmethod
    def _mark_visited(request: KernelRequest, queries: list[str]) -> None:
        """Record the executed queries on the state.

        The decider uses the visited queries to reject a supplement
        query that repeats one that already ran, so the kernel — the
        only component that executes queries — owns the bookkeeping.
        """
        state = request.state
        if state is None:
            return
        mark_visited = getattr(state, "mark_visited", None)
        if mark_visited is None:
            return
        for query in queries:
            mark_visited(query)

    @staticmethod
    def _record_usage(
        request: KernelRequest,
        result: KernelResult,
        decider_result: Any,
    ) -> None:
        usage = getattr(decider_result, "usage", None) or {}
        result.input_tokens += int(usage.get("prompt_tokens", 0) or 0)
        result.output_tokens += int(usage.get("completion_tokens", 0) or 0)

    def _empty_reason_resolver(self, request: KernelRequest) -> Any | None:
        """Resolve *why* a retrieval returned nothing.

        The resolver is a **closure over the injected repository**: the
        kernel asks its own dependency, never the pass service's. The
        distinction matters — an empty result is a normal answer
        (``no_chunks_matched``), not an infrastructure fault, and it
        must never be reported as a failed task.
        """
        scope = request.scope
        repository = self.chunk_repository
        if not scope.kb_ids or repository is None:
            return None

        async def resolve(
            tenant_id: str,
            kb_ids: list[str],
            chunks: list[Any],
            *,
            index_versions: dict[str, str] | None = None,
        ) -> str | None:
            if chunks:
                return None
            total = 0
            for kb_id in kb_ids:
                total += await repository.count_by_kb_id(
                    tenant_id,
                    kb_id,
                    index_version=(index_versions or {}).get(kb_id),
                )
            return "no_indexed_chunks" if total == 0 else "no_chunks_matched"

        return resolve

    @staticmethod
    def _timed_out(started_at: float, timeout_seconds: float) -> bool:
        if timeout_seconds <= 0:
            return False
        return perf_counter() - started_at >= timeout_seconds


@dataclass(slots=True)
class _SupplementQuery:
    """A query the decider proposed for the still-missing aspects."""

    query_id: str
    query: str
    aspect_ids: list[str] = field(default_factory=list)


__all__ = [
    "KernelHooks",
    "KernelRequest",
    "RetrievalKernel",
]
