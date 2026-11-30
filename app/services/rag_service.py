from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ErrorCode
from app.core.http_clients import ExternalHttpClients
from app.core.logging import get_logger
from app.core.rag.candidate import Candidate
from app.core.rag.kernel import KernelHooks, KernelRequest, RetrievalKernel
from app.core.rag.models import (
    PlanQuery,
    PlanStage,
    RetrievalPlan,
    RetrievalScope,
)
from app.core.rag.pass_service import RetrievalPassService
from app.core.rag.scope import ScopeResolver
from app.core.rag.spec import RunSpecBuilder
from app.db.async_session import SessionFactory, get_session_factory
from app.observability.langfuse_client import RetrieveObservability
from app.providers.embedding.openai_compatible import OpenAICompatibleEmbeddingProvider
from app.providers.llm.openai_compatible import OpenAICompatibleLLMProvider
from app.providers.query.base import QueryProcessResult
from app.providers.query.pipeline import QueryProcessorPipeline
from app.providers.vectorstores.pgvector import PgVectorStore
from app.schemas.rag import (
    QueryProcessingMetadata,
    RetrievalAblation,
    RetrieveData,
    RetrievedChunkData,
    RetrieveMetadata,
    RetrieveRequest,
)
from app.services.evidence_orchestration_service import EvidenceOrchestrationService
from app.services.rate_limit_service import get_rate_limit_service
from app.utils.id_generator import generate_uuid

logger = get_logger(__name__)


class RagService:
    """The retrieve adapter.

    The service resolves the tenant, the policy and the scope, runs the
    unified retrieval engine and maps the result onto the response
    model. It no longer implements a retrieval pipeline of its own: the
    same engine serves the Research path.
    """

    def __init__(
        self,
        db: AsyncSession | None = None,
        *,
        http_clients: ExternalHttpClients | None = None,
        session_factory: SessionFactory | None = None,
        scope_resolver: ScopeResolver | None = None,
        pass_service: RetrievalPassService | None = None,
        kernel: RetrievalKernel | None = None,
    ) -> None:
        self.db = db
        self.http_clients = http_clients
        # Every read that can run inside a concurrent retrieval branch
        # goes through the session factory, so no two branches ever
        # share a SQLAlchemy session.
        self.session_factory = session_factory or get_session_factory()
        self.scope_resolver = scope_resolver or ScopeResolver(
            db, session_factory=self.session_factory
        )
        model_client = http_clients.model if http_clients else None
        self.embedding_provider = OpenAICompatibleEmbeddingProvider(client=model_client)
        self.vector_store = PgVectorStore(db, session_factory=self.session_factory)
        self.query_processor = QueryProcessorPipeline(
            llm_provider=OpenAICompatibleLLMProvider(client=model_client)
        )
        self.evidence_orchestration_service = EvidenceOrchestrationService(
            db,
            llm_provider=OpenAICompatibleLLMProvider(client=model_client),
        )
        self.pass_service = pass_service or RetrievalPassService(
            db,
            http_clients=http_clients,
            session_factory=self.session_factory,
            embedding_provider=self.embedding_provider,
            vector_store=self.vector_store,
        )
        self.kernel = kernel or RetrievalKernel(
            pass_service=self.pass_service,
            chunk_repository=self.scope_resolver.chunk_repository,
            hooks=KernelHooks(),
        )

    # ------------------------------------------------------------------
    # The repositories
    #
    # They live in the scope resolver — the single owner of the
    # tenant → knowledge base → index version chain. The adapter does
    # not forward them: a second path to the same object is a second
    # way for the two to disagree.
    # ------------------------------------------------------------------

    async def retrieve(
        self,
        tenant_id: str,
        request: RetrieveRequest,
        *,
        index_version_overrides: dict[str, str] | None = None,
        expand_context: bool | None = None,
        graph_injection: bool | None = None,
        ablation: RetrievalAblation | None = None,
    ) -> RetrieveData:
        tenant = await self.scope_resolver.tenant_repository.get_by_id(tenant_id)
        if tenant is None:
            raise AppError(
                ErrorCode.NOT_FOUND,
                msg="租户不存在",
                context={"tenant_id": tenant_id},
            )

        resolution = RunSpecBuilder(tenant_id=tenant_id).resolve_retrieve(
            request, ablation=ablation
        )
        resolved_request = resolution.request
        retrieval = resolution.retrieval
        spec = resolution.spec
        kb_ids = resolved_request.kb_ids or []
        tier = resolved_request.tier

        await get_rate_limit_service().check_retrieve(tenant_id)

        policy = spec.config
        retrieval_mode = policy.mode
        top_k = policy.top_k

        logger.info(
            "BUSINESS_NODE | rag_retrieve_start | tenant_id=%s | kb_ids=%s | user_id=%s | "
            "tier=%s | mode=%s | top_k=%s | dense_k=%s | sparse_k=%s | "
            "rewrite=%s | rerank=%s | index_versions=%s",
            tenant_id,
            kb_ids,
            resolved_request.user_id,
            tier,
            retrieval_mode,
            top_k,
            policy.vector_top_k,
            policy.bm25_top_k,
            policy.rewrite,
            policy.rerank,
            "pending",
        )

        log_id = generate_uuid()
        observability = RetrieveObservability(log_id)
        if resolved_request.observability_enabled is not False:
            await observability.start(
                tenant_id=tenant_id,
                kb_ids=kb_ids,
                user_id=resolved_request.user_id,
                raw_query=resolved_request.query,
                tier=tier,
                mode=retrieval_mode,
                top_k=top_k,
            )

        scope = await self.scope_resolver.resolve(
            tenant_id=tenant_id,
            kb_ids=kb_ids,
            requested_version=resolved_request.index_version,
            index_version_overrides=index_version_overrides,
        )

        query_result, rewrite_gate = await self.query_processor.process(
            resolved_request.query,
            kb=scope.query_context,
            rewrite=policy.rewrite,
        )
        search_query = query_result.search_query
        query_processing = self._build_query_processing_metadata(query_result)
        await observability.record_query_processing(
            query_processing.model_dump() if query_processing else None
        )

        kernel_result = await self.kernel.run(
            KernelRequest(
                scope=scope,
                config=policy,
                plan=self._single_query_plan(search_query),
                query=resolved_request.query,
                allow_supplement=False,
                max_queries_per_wave=1,
                max_rounds=1,
                timeout_seconds=0.0,
                budget_limits={},
                kb_names=self._kb_names(scope),
                rerank_query=(
                    search_query
                    if query_result.strategy == "rewrite"
                    else resolved_request.query
                ),
            ),
            expand_context=expand_context,
            graph_injection=graph_injection,
        )
        pass_result = kernel_result.passes[0] if kernel_result.passes else None
        if pass_result is None:
            raise AppError(
                ErrorCode.RETRIEVAL_FAILED,
                internal_msg="retrieval produced no pass",
                context={"tenant_id": tenant_id, "kb_ids": kb_ids},
            )
        chunks = pass_result.retrieved_chunks
        candidate_snapshot = pass_result.candidate_snapshot
        retrieval_metadata = pass_result.retrieval_metadata
        candidate_filter_metadata = pass_result.candidate_filter_metadata
        graph_injection_metadata = pass_result.graph_injection_metadata
        context_metadata = pass_result.context_metadata
        rerank_metadata = pass_result.rerank_metadata

        evidence_result = await self.evidence_orchestration_service.orchestrate(
            query=resolved_request.query,
            tenant_id=tenant_id,
            kb_ids=kb_ids,
            index_versions=scope.index_versions,
            candidates=candidate_snapshot,
            retrieved_chunks=chunks,
            enabled=spec.evidence_enabled,
            max_items=spec.evidence_max_items,
            rerank_enabled=rerank_metadata.enabled,
        )
        latency_ms = pass_result.latency_ms
        await observability.record_retrieval(retrieval_metadata, latency_ms=latency_ms)
        await observability.record_rerank(rerank_metadata.model_dump())
        await observability.finish(chunks, latency_ms=latency_ms)

        primary_kb_id = kb_ids[0]

        logger.info(
            "BUSINESS_NODE | rag_retrieve_success | kb_ids=%s | tier=%s | mode=%s | "
            "returned_count=%s | latency_ms=%s | retrieval=%s | rerank=%s | "
            "query_processing=%s",
            kb_ids,
            tier,
            retrieval_mode,
            len(chunks),
            latency_ms,
            retrieval_metadata,
            rerank_metadata.model_dump(),
            query_processing.model_dump() if query_processing else None,
        )
        return RetrieveData(
            query=resolved_request.query,
            kb_id=primary_kb_id,
            kb_ids=kb_ids,
            retrieved_chunks=[_to_chunk_data(chunk) for chunk in chunks],
            evidence_pack=evidence_result.pack,
            metadata=RetrieveMetadata(
                log_id=log_id,
                trace_id=observability.trace_id,
                top_k=top_k,
                vector_store=self.vector_store.name,
                latency_ms=latency_ms,
                retrieval=retrieval.model_copy(
                    update={
                        "rewrite_gate_reason": rewrite_gate.reason,
                        "rerank_gate_reason": rerank_metadata.gate_reason,
                    }
                ),
                retrieval_stats=retrieval_metadata,
                candidate_filter=candidate_filter_metadata,
                graph_injection=graph_injection_metadata,
                context=context_metadata,
                evidence=evidence_result.metadata,
                rerank=rerank_metadata,
                query_processing=query_processing,
            ),
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _single_query_plan(search_query: str) -> RetrievalPlan:
        """The one-stage plan of the retrieve path.

        The retrieve path has no planner, so it declares its single
        stage directly. The engine treats it exactly like any other
        plan — there is no separate "retrieve pipeline" left.
        """
        return RetrievalPlan(
            aspects=[],
            stages=[
                PlanStage(
                    stage_id="stage_1",
                    purpose="initial",
                    target_aspect_ids=(),
                    queries=(
                        PlanQuery(
                            query_id="single",
                            template=search_query,
                            aspect_ids=[],
                        ),
                    ),
                )
            ],
        )

    @staticmethod
    def _kb_names(scope: RetrievalScope) -> dict[str, str]:
        return {
            str(getattr(kb, "id", "")): str(getattr(kb, "name", "") or "")
            for kb in scope.knowledge_bases
        }

    @staticmethod
    def _build_query_processing_metadata(
        query_result: QueryProcessResult,
    ) -> QueryProcessingMetadata | None:
        if not query_result.should_expose_metadata():
            return None

        return QueryProcessingMetadata(
            enabled=query_result.rewrite_attempted,
            strategy=query_result.strategy,
            raw_query=query_result.raw_query,
            effective_query=query_result.effective_query,
            search_query=query_result.search_query,
            latency_ms=query_result.latency_ms,
            synonym_expansions=query_result.synonym_expansions,
            synonym_enabled=query_result.synonym_enabled,
            synonym_applied=query_result.synonym_applied,
            degraded=query_result.degraded,
            degraded_reason=query_result.degraded_reason,
            gate_reason=query_result.gate_reason,
        )

def _to_chunk_data(chunk: Candidate) -> RetrievedChunkData:
    """Project a kernel candidate onto the outward chunk schema.

    The kernel's candidate is a superset of the outward chunk, so this
    is a plain projection — and it happens exactly once, at the
    boundary.
    """
    return RetrievedChunkData(
        kb_id=chunk.kb_id,
        kb_name=chunk.kb_name,
        document_id=chunk.document_id,
        chunk_id=chunk.chunk_id,
        title=chunk.title,
        content=chunk.content,
        retrieval_text=chunk.retrieval_text,
        index_version=chunk.index_version,
        section_id=chunk.section_id,
        parent_section_id=chunk.parent_section_id,
        order_index=chunk.order_index,
        score=chunk.score,
        vector_score=chunk.vector_score,
        bm25_score=chunk.bm25_score,
        vector_rank=chunk.vector_rank,
        bm25_rank=chunk.bm25_rank,
        retrieval_source=chunk.retrieval_source,
        rerank_score=chunk.rerank_score,
        metadata=dict(chunk.metadata),
        context=chunk.context,
    )


__all__ = ["RagService"]
