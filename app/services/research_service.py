from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ErrorCode
from app.core.http_clients import ExternalHttpClients
from app.core.rag.budget import BudgetLedger
from app.core.rag.candidate import Candidate
from app.core.rag.config import RetrievalConfig
from app.core.rag.evidence import EvidenceBuilder
from app.core.rag.kernel import (
    KernelHooks,
    KernelRequest,
    RetrievalKernel,
)
from app.core.rag.models import (
    MAX_PLAN_STAGES,
    RetrievalPlan,
    RetrievalScope,
)
from app.core.rag.pass_service import RetrievalPassService
from app.core.rag.plan import DeclaredQuery, DeclaredStage, PlanCompiler
from app.core.rag.scope import ScopeResolver
from app.core.rag.spec import RESEARCH_TIER, RunSpecBuilder
from app.core.rag.tiers import TIERS
from app.observability.research_observability import ResearchObservability
from app.providers.llm.role_router import LLMRole, LLMRoleRouter
from app.repositories.tenant_repository import TenantRepository
from app.schemas.rag import (
    EvidencePack,
    RetrieveRequest,
)
from app.schemas.research import (
    ResearchAspect,
    ResearchCandidate,
    ResearchData,
    ResearchMetadata,
    ResearchPlanData,
    ResearchRequest,
    ResearchRound,
    ResearchRoundMetadata,
    ResearchStageUsage,
    ResearchState,
    ResearchTaskMetadata,
    ResearchTaskResult,
)
from app.services.rag_service import RagService
from app.services.rate_limit_service import get_rate_limit_service
from app.services.research_decider_service import DeciderResult, ResearchDeciderService
from app.services.research_finalizer_service import (
    FinalizerResult,
    ResearchFinalizerService,
)
from app.services.research_limits import (
    DEFAULT_RESEARCH_TIMEOUT_SECONDS,
    MAX_RESEARCH_CANDIDATES,
    MAX_RESEARCH_DECIDER_CALLS,
    MAX_RESEARCH_ROUNDS,
    RESEARCH_LLM_STAGE_BUDGETS,
)
from app.services.research_planner_service import PlannerResult, ResearchPlannerService
from app.utils.id_generator import generate_uuid


@dataclass(slots=True)
class ResearchRunResult:
    state: ResearchState
    answer: str | None
    evidence_pack: EvidencePack
    candidates: list[ResearchCandidate]
    planner: PlannerResult
    decider: DeciderResult
    finalizer: FinalizerResult | None


class ResearchService:
    """Executes the bounded Planner → Retrieve → Decide → Supplement → Finalize flow.

    The service is an **adapter**: it resolves the tenant and the
    contract, assembles the plan and calls the unified kernel.
    It no longer implements a retrieval pipeline of its own — the
    kernel does, and the same kernel serves the plain retrieve path.
    """

    def __init__(
        self,
        db: AsyncSession | None = None,
        *,
        rag_service: RagService | None = None,
        planner: ResearchPlannerService | None = None,
        decider: ResearchDeciderService | None = None,
        finalizer: ResearchFinalizerService | None = None,
        http_clients: ExternalHttpClients | None = None,
        scope_resolver: ScopeResolver | None = None,
        pass_service: RetrievalPassService | None = None,
        kernel: RetrievalKernel | None = None,
    ) -> None:
        if rag_service is None:
            if db is None:
                raise ValueError("db or rag_service is required")
            rag_service = RagService(db, http_clients=http_clients)
        self.rag_service = rag_service
        self.scope_resolver = scope_resolver or ScopeResolver(
            getattr(rag_service, "db", None),
            session_factory=getattr(rag_service, "session_factory", None),
        )
        # The scope resolver is the **single owner** of the chunk
        # repository: the tenant → knowledge base → index version
        # chain and the chunks it points at are one concern.
        repository = self.scope_resolver.chunk_repository
        pack_builder = EvidenceBuilder(repository)
        model_client = http_clients.model if http_clients else None
        self.planner = planner or ResearchPlannerService(
            LLMRoleRouter.provider_for(LLMRole.FAST, client=model_client)
        )
        self.decider = decider or ResearchDeciderService(
            pack_builder,
            LLMRoleRouter.provider_for(LLMRole.FAST, client=model_client),
        )
        self.finalizer = finalizer or ResearchFinalizerService(
            pack_builder,
            LLMRoleRouter.provider_for(LLMRole.STRONG, client=model_client),
        )
        self.pass_service = pass_service or getattr(
            rag_service, "pass_service", None
        ) or RetrievalPassService(
            getattr(rag_service, "db", None),
            http_clients=http_clients,
            session_factory=getattr(rag_service, "session_factory", None),
        )
        self.compiler = PlanCompiler(max_stages=MAX_PLAN_STAGES)
        self.kernel = kernel or RetrievalKernel(
            pass_service=self.pass_service,
            chunk_repository=repository,
            hooks=KernelHooks(
                decider=self.decider,
                finalizer=self.finalizer,
            ),
        )

    # ------------------------------------------------------------------
    # The entry point
    # ------------------------------------------------------------------

    async def research(
        self,
        tenant_id: str,
        request: ResearchRequest,
        *,
        allow_supplement: bool = True,
    ) -> ResearchData:
        tenant = await TenantRepository(self.rag_service.db).get_by_id(tenant_id)
        if tenant is None:
            raise AppError(
                ErrorCode.NOT_FOUND,
                msg="租户不存在",
                context={"tenant_id": tenant_id},
            )

        retrieve_request = RetrieveRequest(
            **request.model_dump(),
        )
        resolution = RunSpecBuilder(tenant_id=tenant_id).resolve_research(retrieve_request)
        resolved_request = resolution.request
        retrieval = resolution.retrieval
        spec = resolution.spec
        kb_ids = resolved_request.kb_ids or []
        scope = await self.scope_resolver.resolve(
            tenant_id=tenant_id,
            kb_ids=kb_ids,
            requested_version=resolved_request.index_version,
            index_version_overrides=None,
        )

        await get_rate_limit_service().check_retrieve(tenant_id)
        research_id = generate_uuid()
        log_id = generate_uuid()
        observability = ResearchObservability(research_id=research_id, log_id=log_id)
        await observability.start(
            tenant_id=tenant_id,
            user_id=resolved_request.user_id,
            query=resolved_request.query,
            kb_ids=kb_ids,
            tier=retrieval.tier,
            index_versions=scope.index_versions,
        )
        state = ResearchState(
            research_id=research_id,
            original_query=resolved_request.query,
            tenant_id=tenant_id,
            kb_ids=kb_ids,
            index_versions=scope.index_versions,
            schema_versions=scope.schema_versions,
        )
        run = await self.run(
            state=state,
            request=resolved_request,
            knowledge_bases=list(scope.knowledge_bases),
            allow_supplement=allow_supplement,
            scope=scope,
            config=spec.config,
        )
        stop_reason = run.state.stop_reason or "degraded"
        if run.state.stop_reason is None:
            run.state.stop_reason = stop_reason
            self._mark_degraded(run.state, "research stopped without an explicit reason")

        await observability.record_planner(run.planner)
        # Record every round: a declarative plan may run more than two
        # of them (the A→B→C chain runs three).
        for round_item in run.state.rounds:
            await observability.record_round(round_item)
        await observability.record_decider(run.decider, candidate_count=len(run.candidates))
        await observability.record_finalizer(run.finalizer)
        await observability.finish(
            status=run.evidence_pack.status,
            evidence_chunk_ids=[item.chunk_id for item in run.evidence_pack.items],
            evidence_count=len(run.evidence_pack.items),
            round_count=run.state.round_count,
            retrieval_task_count=run.state.retrieval_task_count,
            llm_call_count=run.state.llm_call_count,
            input_tokens=run.state.input_tokens,
            output_tokens=run.state.output_tokens,
            stop_reason=stop_reason,
            latency_ms=run.state.elapsed_ms,
            degraded=run.state.degraded,
        )

        stages = [
            self._stage_usage(
                stage="planner",
                role="fast",
                model=run.planner.model,
                latency_ms=run.planner.latency_ms,
                usage=run.planner.usage,
                degraded=run.planner.degraded,
            ),
            self._stage_usage(
                stage="decider",
                role="fast",
                model=run.decider.model,
                latency_ms=run.decider.latency_ms,
                usage=run.decider.usage,
                degraded=run.decider.degraded,
            ),
        ]
        if run.finalizer is not None:
            stages.append(
                self._stage_usage(
                    stage="finalizer",
                    role="strong",
                    model=run.finalizer.model,
                    latency_ms=run.finalizer.latency_ms,
                    usage=run.finalizer.usage,
                    degraded=run.finalizer.degraded,
                )
            )
        return ResearchData(
            query=resolved_request.query,
            kb_id=kb_ids[0],
            kb_ids=kb_ids,
            answer=run.answer,
            evidence_pack=run.evidence_pack,
            plan=ResearchPlanData(
                problem_type=run.planner.problem_type,
                aspects=run.planner.aspects,
                initial_queries=run.planner.queries,
                degraded=run.planner.degraded,
                error=run.planner.error,
            ),
            rounds=[self._round_metadata(item) for item in run.state.rounds],
            metadata=ResearchMetadata(
                research_id=research_id,
                log_id=log_id,
                trace_id=observability.trace_id,
                retrieval=retrieval,
                index_versions=scope.index_versions,
                round_count=run.state.round_count,
                retrieval_task_count=run.state.retrieval_task_count,
                llm_call_count=run.state.llm_call_count,
                input_tokens=run.state.input_tokens,
                output_tokens=run.state.output_tokens,
                latency_ms=run.state.elapsed_ms,
                initial_evidence_status=run.decider.pack.status,
                stop_reason=stop_reason,
                degraded=run.state.degraded,
                errors=run.state.errors,
                stages=stages,
                plan_stages=list(run.state.plan_stages),
            ),
        )

    # ------------------------------------------------------------------
    # The run
    # ------------------------------------------------------------------

    async def run(
        self,
        *,
        state: ResearchState,
        request: RetrieveRequest,
        knowledge_bases: list[Any],
        allow_supplement: bool = True,
        scope: RetrievalScope | None = None,
        config: RetrievalConfig | None = None,
    ) -> ResearchRunResult:
        started_at = perf_counter()

        state.stage = "planning"
        planner_result = await self.planner.plan(
            question=state.original_query,
            knowledge_bases=knowledge_bases,
        )
        state.problem_type = planner_result.problem_type
        state.aspects = planner_result.aspects
        state.initial_queries = planner_result.queries
        if planner_result.degraded:
            self._mark_degraded(state, planner_result.error)

        plan = self._build_plan(planner_result)
        state.plan_stages = [stage.stage_id for stage in plan.stages]

        effective_scope = scope or RetrievalScope(
            tenant_id=state.tenant_id,
            kb_ids=tuple(state.kb_ids),
            knowledge_bases=tuple(knowledge_bases),
            index_versions=dict(state.index_versions),
            schema_versions=dict(state.schema_versions),
        )
        # The configuration is the compiled one when the caller has a
        # spec; otherwise the ``quality`` tier's configuration, which is
        # what Research runs.
        effective_config = config or RetrievalConfig.from_tier(TIERS[RESEARCH_TIER])

        # One ledger for the whole run: the planner, the deciders and
        # the finalizer all reserve from it, so the reported call
        # count is the real one.
        budget = BudgetLedger.from_limits(self._budget_limits(plan))
        budget.try_reserve("planner")

        kernel_result = await self.kernel.run(
            KernelRequest(
                scope=effective_scope,
                config=effective_config,
                plan=plan,
                query=request.query,
                allow_supplement=allow_supplement,
                max_candidates=MAX_RESEARCH_CANDIDATES,
                max_queries_per_wave=MAX_RESEARCH_ROUNDS,
                max_rounds=MAX_RESEARCH_ROUNDS,
                timeout_seconds=DEFAULT_RESEARCH_TIMEOUT_SECONDS,
                budget=budget,
                state=state,
                kb_names=self._kb_names(effective_scope),
            )
        )

        candidates = self._to_candidates(kernel_result.candidates)
        self._apply_state(state, kernel_result)

        decider_result = self._last_decider(kernel_result)
        if decider_result is None:
            decider_result = await self._decide_without_candidates(
                state=state,
                candidates=[],
                budget=budget,
            )

        finalizer_result, answer, pack = await self._finalize(
            state=state,
            candidates=candidates,
            decider_result=decider_result,
            budget=budget,
        )

        # The finalizer reserved its slot after the kernel returned, so
        # the call count is refreshed here.
        state.llm_call_count = budget.total_calls
        state.llm_calls_by_stage = dict(budget.snapshot())

        state.stage = "completed"
        state.elapsed_ms = int((perf_counter() - started_at) * 1000)
        state.candidate_chunk_ids = [
            candidate.chunk_id for candidate in candidates if candidate.chunk_id
        ]
        return ResearchRunResult(
            state=state,
            answer=answer,
            evidence_pack=pack,
            candidates=candidates,
            planner=planner_result,
            decider=decider_result,
            finalizer=finalizer_result,
        )

    # ------------------------------------------------------------------
    # The plan
    # ------------------------------------------------------------------

    def _build_plan(self, planner_result: PlannerResult) -> RetrievalPlan:
        """Turn the planner's output into a compiled plan.

        The planner may declare its stages explicitly (needed for the
        deeper A→B→C shapes and for the slotted answer queries). When
        it does not, the plan is derived from the premise/answer split,
        which reproduces the historical two-stage dependent behaviour.
        """
        aspects = [
            ResearchAspect(
                aspect_id=aspect.aspect_id,
                description=aspect.description,
                stage=aspect.stage,
            )
            for aspect in planner_result.aspects
        ]
        from app.core.rag.plan import aspect_specs_from_any

        specs = aspect_specs_from_any(aspects)
        declared_stages = [
            DeclaredStage(
                aspect_ids=list(stage.aspect_ids),
                queries=[self._as_declared_query(query) for query in stage.queries],
                depends_on_aspect_ids=list(stage.depends_on_aspect_ids),
            )
            for stage in (getattr(planner_result, "stages", None) or [])
        ]
        top_level_queries = [
            DeclaredQuery(
                query_id=query.query_id,
                template=query.query,
                aspect_ids=list(query.aspect_ids),
                slots={},
            )
            for query in planner_result.queries
        ]
        return self.compiler.compile(
            aspects=specs,
            stages=declared_stages,
            problem_type=planner_result.problem_type,
            top_level_queries=top_level_queries,
        )

    @staticmethod
    def _as_declared_query(query: Any) -> DeclaredQuery:
        """Normalise a planner query into a declared query.

        The planner emits :class:`DeclaredQuery` objects, but a
        declaration may also arrive as a plain query object; both are
        accepted, and the slot declaration is read from either.
        """
        if isinstance(query, DeclaredQuery):
            return query
        template = getattr(query, "template", None) or getattr(query, "query", "")
        return DeclaredQuery(
            query_id=str(getattr(query, "query_id", "")),
            template=str(template),
            aspect_ids=list(getattr(query, "aspect_ids", []) or []),
            slots=dict(getattr(query, "slots", {}) or {}),
        )

    def _budget_limits(self, plan: RetrievalPlan) -> dict[str, int]:
        """The per-stage LLM budget of the run.

        The decider budget scales with the depth of the plan (one call
        per wave) but is capped, so a deep plan cannot spend an
        unbounded number of LLM calls. The finalizer keeps its own
        reserved slot and is therefore always executed.
        """
        limits = dict(RESEARCH_LLM_STAGE_BUDGETS)
        decider_budget = min(
            max(plan.stage_count, limits.get("decider", 0)),
            MAX_RESEARCH_DECIDER_CALLS,
        )
        limits["decider"] = decider_budget
        return limits

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _kb_names(scope: RetrievalScope) -> dict[str, str]:
        """The names of the knowledge bases, used to tag the candidates."""
        return {
            str(getattr(kb, "id", "")): str(getattr(kb, "name", "") or "")
            for kb in scope.knowledge_bases
        }

    @staticmethod
    def _last_decider(kernel_result: Any) -> DeciderResult | None:
        results = getattr(kernel_result, "decider_results", None) or []
        if not results:
            return None
        return results[-1]

    async def _decide_without_candidates(
        self,
        *,
        state: ResearchState,
        candidates: list[Any],
        budget: BudgetLedger,
    ) -> DeciderResult:
        """Run the decider on an empty candidate pool.

        Used when the plan produced no usable stage — for example when
        every stage was skipped. The finalizer still needs a decision
        to work with, and an empty pack is the honest answer: no
        evidence was found.
        """
        state.stage = "deciding"
        budget.try_reserve("decider")
        decider_result = await self.decider.decide(state=state, candidates=candidates)
        state.record_usage(decider_result.usage)
        if decider_result.degraded:
            self._mark_degraded(state, decider_result.error)
        return decider_result

    async def _finalize(
        self,
        *,
        state: ResearchState,
        candidates: list[ResearchCandidate],
        decider_result: DeciderResult,
        budget: BudgetLedger,
    ) -> tuple[FinalizerResult | None, str | None, EvidencePack]:
        """Run the finalizer.

        The finalizer owns a reserved budget slot, so it always runs:
        a dependent flow used to lose its answer because the deciders
        had eaten the whole LLM budget.
        """
        fallback_pack = decider_result.pack
        if self._timed_out(state):
            state.stop_reason = "timeout"
            self._mark_degraded(state, "research timeout before finalizer")
            return None, None, fallback_pack

        state.stage = "finalizing"
        budget.try_reserve("finalizer")
        finalizer_result = await self.finalizer.finalize(
            state=state,
            candidates=candidates,
            fallback_pack=fallback_pack,
        )
        state.record_usage(finalizer_result.usage)
        if finalizer_result.degraded:
            self._mark_degraded(state, finalizer_result.error)
        return finalizer_result, finalizer_result.answer, finalizer_result.pack

    def _apply_state(self, state: ResearchState, kernel_result: Any) -> None:
        """Copy the kernel's bookkeeping into the Research state."""
        state.round_count = len(kernel_result.rounds)
        state.retrieval_task_count = sum(len(item.tasks) for item in kernel_result.rounds)
        state.llm_call_count = kernel_result.llm_call_count
        state.llm_calls_by_stage = dict(kernel_result.llm_calls_by_stage)
        state.input_tokens = kernel_result.input_tokens
        state.output_tokens = kernel_result.output_tokens
        state.degraded = state.degraded or kernel_result.degraded
        for error in kernel_result.errors:
            self._mark_degraded(state, error)
        for round_item in kernel_result.rounds:
            state.rounds.append(
                ResearchRound(
                    round=round_item.round,
                    purpose=round_item.purpose,
                    tasks=[
                        ResearchTaskResult(
                            query_id=task.query_id,
                            query=task.query,
                            aspect_ids=task.aspect_ids,
                            round=task.round,
                            success=task.success,
                            latency_ms=task.latency_ms,
                            chunk_ids=list(task.chunk_ids),
                            new_chunk_count=task.new_chunk_count,
                            degraded=task.degraded,
                            error=task.error,
                        )
                        for task in round_item.tasks
                    ],
                    candidate_chunk_ids=list(round_item.candidate_chunk_ids),
                    candidate_count=round_item.candidate_count,
                    new_chunk_count=round_item.new_chunk_count,
                    latency_ms=round_item.latency_ms,
                )
            )
        if state.stop_reason is None:
            state.stop_reason = kernel_result.stop_reason
        if state.missing_aspect_ids == [] and kernel_result.decider_results:
            last = kernel_result.decider_results[-1]
            state.missing_aspect_ids = list(getattr(last, "missing_aspect_ids", []) or [])

    @staticmethod
    def _to_candidates(chunks: list[Candidate]) -> list[ResearchCandidate]:
        """Project the kernel candidates onto the research candidates.

        The kernel's :class:`Candidate` is a superset of the research
        candidate, so the mapping is a plain projection.
        """
        candidates: list[ResearchCandidate] = []
        for index, chunk in enumerate(chunks):
            candidates.append(
                ResearchCandidate(
                    candidate_id=chunk.candidate_id or f"C{index + 1}",
                    chunk_id=chunk.chunk_id,
                    kb_id=chunk.kb_id,
                    document_id=chunk.document_id,
                    index_version=chunk.index_version,
                    title=chunk.title,
                    heading_path=chunk.heading_path,
                    content=chunk.content,
                    retrieval_text=chunk.retrieval_text,
                    source=chunk.retrieval_source,
                    aspect_ids=list(chunk.aspect_ids),
                    query_ids=list(chunk.query_ids),
                    rounds=list(chunk.rounds),
                    best_rank=chunk.best_rank,
                    fusion_score=chunk.fusion_score,
                    context_relation=chunk.context_relation,
                    metadata=dict(chunk.metadata),
                )
            )
        return candidates

    @staticmethod
    def _mark_degraded(state: ResearchState, error: str | None) -> None:
        state.degraded = True
        if error and error not in state.errors:
            state.errors.append(error[:300])

    @staticmethod
    def _timed_out(state: ResearchState) -> bool:
        return state.elapsed_ms >= DEFAULT_RESEARCH_TIMEOUT_SECONDS * 1000

    @staticmethod
    def _round_metadata(value: ResearchRound) -> ResearchRoundMetadata:
        return ResearchRoundMetadata(
            round=value.round,
            purpose=value.purpose,
            tasks=[
                ResearchTaskMetadata(
                    query_id=task.query_id,
                    query=task.query,
                    aspect_ids=task.aspect_ids,
                    success=task.success,
                    chunk_count=len(task.chunk_ids),
                    chunk_ids=task.chunk_ids,
                    new_chunk_count=task.new_chunk_count,
                    latency_ms=task.latency_ms,
                    degraded=task.degraded,
                    error=task.error,
                )
                for task in value.tasks
            ],
            candidate_chunk_ids=value.candidate_chunk_ids,
            candidate_count=value.candidate_count,
            new_chunk_count=value.new_chunk_count,
            latency_ms=value.latency_ms,
        )

    @staticmethod
    def _stage_usage(
        *,
        stage: str,
        role: str,
        model: str,
        latency_ms: int,
        usage: dict | None,
        degraded: bool,
    ) -> ResearchStageUsage:
        value = usage or {}
        return ResearchStageUsage(
            stage=stage,
            role=role,
            model=model,
            latency_ms=latency_ms,
            input_tokens=int(value.get("prompt_tokens", 0) or 0),
            output_tokens=int(value.get("completion_tokens", 0) or 0),
            degraded=degraded,
        )
