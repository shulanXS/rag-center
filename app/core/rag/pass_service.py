"""One deterministic retrieval pass.

This module replaces two things that used to be split in half:

* ``RetrieveOnceService`` — which called *back* into ``RagService``
  through a ``RetrieveOnceBackend`` Protocol, i.e. the retrieval pass
  reached into the adapter's private methods;
* the private retrieval cluster of ``RagService``
  (``_retrieve_multi_kb``, ``_run_vector_scope_branch``,
  ``_run_bm25_scope_branch``, ``_maybe_rerank``, …).

:class:`RetrievalPassService` **owns** every collaborator it needs —
the embedding provider, the vector store, the keyword provider, the
rerank provider, the graph expansion and the context expansion — so the
    pass is a self-contained unit that both the retrieve path and the
    Research path can drive, and that can be tested without an adapter.

The branches are also **overridable**: ``retrieve_multi_kb`` accepts a
``vector_runner`` and a ``bm25_runner``, so a caller may inject its own
branch implementation without the pass service reaching back into an
adapter.

Every branch speaks the kernel's one candidate type
(:class:`~app.core.rag.candidate.Candidate`), so the retrieval pass
never converts between dictionaries and candidates.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError, ErrorCode
from app.core.http_clients import ExternalHttpClients
from app.core.index_schema import (
    is_contextual_payload,
    is_contextual_schema,
    schema_for_index_version,
)
from app.core.logging import get_logger
from app.core.rag.candidate import Candidate
from app.core.rag.candidate_filter import filter_retrieval_candidates
from app.core.rag.context_expansion import ContextExpansionService
from app.core.rag.fusion import fuse_within_pass
from app.core.rag.gate import GateDecision, decide_rerank
from app.core.rag.graph_expansion import GraphCandidateExpansionService
from app.core.rag.tiers import StagePolicy
from app.db.async_session import SessionFactory, get_session_factory
from app.providers.embedding.openai_compatible import OpenAICompatibleEmbeddingProvider
from app.providers.keyword_search.base import KeywordSearchProvider
from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider
from app.providers.rerank.base import RerankProvider
from app.providers.rerank.qwen3 import Qwen3RerankProvider
from app.providers.vectorstores.pgvector import PgVectorStore
from app.schemas.rag import (
    RetrieveContextMetadata,
    RetrieveGraphInjectionMetadata,
    RetrieveRerankMetadata,
)

logger = get_logger(__name__)


@dataclass(slots=True)
class RetrievalBranchResult:
    """The result of one retrieval branch (vector or keyword)."""

    source: Literal["vector", "bm25"]
    chunks: list[Candidate] = field(default_factory=list)
    latency_ms: float = 0.0
    details: dict = field(default_factory=dict)
    error: Exception | None = None


@dataclass(slots=True)
class PassResult:
    """Everything one retrieval pass produced."""

    query_id: str
    query: str
    aspect_ids: list[str] = field(default_factory=list)
    round: int = 1
    #: The candidates before the rerank — the pool the evidence
    #: orchestration selects from.
    candidate_snapshot: list[Candidate] = field(default_factory=list)
    #: The candidates after the rerank and the context expansion.
    retrieved_chunks: list[Candidate] = field(default_factory=list)
    retrieval_metadata: dict = field(default_factory=dict)
    candidate_filter_metadata: dict = field(default_factory=dict)
    graph_injection_metadata: RetrieveGraphInjectionMetadata = field(
        default_factory=RetrieveGraphInjectionMetadata
    )
    context_metadata: RetrieveContextMetadata = field(default_factory=RetrieveContextMetadata)
    rerank_metadata: RetrieveRerankMetadata = field(
        default_factory=lambda: RetrieveRerankMetadata(enabled=False, provider="none")
    )
    latency_ms: int = 0
    degraded: bool = False
    error: str | None = None

    def candidates(self) -> list[Candidate]:
        """The retrieved chunks as engine candidates.

        The pass already owns candidates; this only attaches the
        provenance of *this* query to them.
        """
        return [
            chunk.model_copy(
                update={
                    "aspect_ids": list(self.aspect_ids),
                    "query_ids": [self.query_id] if self.query_id else [],
                    "rounds": [self.round] if self.round else [],
                    "best_rank": chunk.best_rank or index,
                }
            )
            for index, chunk in enumerate(self.retrieved_chunks, start=1)
        ]


class RetrievalPassService:
    """Runs one deterministic retrieval pass."""

    def __init__(
        self,
        db: AsyncSession | None = None,
        *,
        http_clients: ExternalHttpClients | None = None,
        session_factory: SessionFactory | None = None,
        embedding_provider: Any | None = None,
        vector_store: Any | None = None,
        context_expansion_service: Any | None = None,
        graph_candidate_expansion_service: Any | None = None,
    ) -> None:
        self.db = db
        self.http_clients = http_clients
        self.session_factory = session_factory or get_session_factory()
        model_client = http_clients.model if http_clients else None
        self.embedding_provider = embedding_provider or OpenAICompatibleEmbeddingProvider(
            client=model_client
        )
        # The pass service owns one provider. Reuse vectors across rounds, while
        # each search still resolves the current tenant and index scope in the store.
        self._query_vectors: OrderedDict[tuple[str, str], list[float]] = OrderedDict()
        self.vector_store = vector_store or PgVectorStore(
            db, session_factory=self.session_factory
        )
        self.context_expansion_service = context_expansion_service or ContextExpansionService(
            db, session_factory=self.session_factory
        )
        self.graph_candidate_expansion_service = (
            graph_candidate_expansion_service
            or GraphCandidateExpansionService(db, session_factory=self.session_factory)
        )

    # ------------------------------------------------------------------
    # The pass
    # ------------------------------------------------------------------

    async def execute(
        self,
        *,
        tenant_id: str,
        kb_ids: list[str],
        index_versions: dict[str, str],
        schema_versions: dict[str, str] | None = None,
        search_query: str,
        mode: str,
        top_k: int,
        candidate_k: int,
        rrf_k: int,
        vector_top_k: int | None = None,
        bm25_top_k: int | None = None,
        kb_names: dict[str, str] | None = None,
        rerank: StagePolicy = "off",
        rerank_top_n: int | None = None,
        rerank_query: str | None = None,
        expand_context: bool | None = None,
        graph_injection: bool | None = None,
        query_id: str = "single",
        aspect_ids: list[str] | None = None,
        round: int = 1,
        empty_reason_resolver: Any | None = None,
    ) -> PassResult:
        """Run one pass and return its result."""
        started_at = perf_counter()
        try:
            chunks, retrieval_metadata = await self.retrieve_multi_kb(
                tenant_id=tenant_id,
                kb_ids=kb_ids,
                search_query=search_query,
                mode=mode,
                top_k=candidate_k,
                rrf_k=rrf_k,
                index_versions=index_versions,
                schema_versions=schema_versions,
                kb_names=kb_names,
                vector_top_k=vector_top_k,
                bm25_top_k=bm25_top_k,
            )
            if empty_reason_resolver is not None:
                empty_reason = await empty_reason_resolver(
                    tenant_id,
                    kb_ids,
                    chunks,
                    index_versions=index_versions,
                )
                if empty_reason:
                    retrieval_metadata = {
                        **retrieval_metadata,
                        "empty_reason": empty_reason,
                    }
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                ErrorCode.RETRIEVAL_FAILED,
                internal_msg=f"retrieval failed: {exc}",
                context={"tenant_id": tenant_id, "kb_ids": kb_ids},
            ) from exc

        chunks, candidate_filter_metadata = filter_retrieval_candidates(chunks)

        should_inject_graph = graph_injection
        if should_inject_graph is None:
            should_inject_graph = self._any_contextual(chunks, index_versions)
        if should_inject_graph:
            graph_expansion = (
                await self.graph_candidate_expansion_service.expand_candidates(
                    tenant_id=tenant_id,
                    kb_ids=kb_ids,
                    index_versions=index_versions,
                    seeds=chunks,
                )
            )
            chunks = graph_expansion.candidates
            graph_metadata = graph_expansion.metadata
        else:
            graph_metadata = RetrieveGraphInjectionMetadata(
                executed=False,
                candidate_count=len(chunks),
            )

        candidate_snapshot = list(chunks)

        gate = self._rerank_gate(chunks, policy=rerank, top_k=top_k)
        if gate.run:
            chunks, rerank_metadata = await self.maybe_rerank(
                chunks=chunks,
                top_k=top_k,
                rerank_top_n=rerank_top_n,
                rerank_query=rerank_query or search_query,
                kb_ids=kb_ids,
                gate_reason=gate.reason,
            )
        else:
            # The gate closed: the pool is already in the order the cheap
            # rankers agreed on, and running the cross-encoder over it
            # would only confirm that order at full latency.
            chunks = chunks[:top_k]
            rerank_metadata = RetrieveRerankMetadata(
                enabled=False,
                provider="none",
                candidate_count=len(candidate_snapshot),
                returned_count=len(chunks),
                gate_reason=gate.reason,
            )

        if expand_context is False:
            context_metadata = RetrieveContextMetadata(
                executed=False,
                anchor_count=len(chunks),
            )
        else:
            expansion = await self.context_expansion_service.expand(
                tenant_id=tenant_id,
                kb_ids=kb_ids,
                index_versions=index_versions,
                anchors=chunks,
            )
            chunks = expansion.anchors
            context_metadata = expansion.metadata

        degraded = bool(
            retrieval_metadata.get("degraded")
            or graph_metadata.degraded
            or rerank_metadata.degraded
            or context_metadata.degraded
        )
        return PassResult(
            query_id=query_id,
            query=search_query,
            aspect_ids=list(aspect_ids or []),
            round=round,
            candidate_snapshot=candidate_snapshot,
            retrieved_chunks=chunks,
            retrieval_metadata=retrieval_metadata,
            candidate_filter_metadata=candidate_filter_metadata,
            graph_injection_metadata=graph_metadata,
            context_metadata=context_metadata,
            rerank_metadata=rerank_metadata,
            latency_ms=int((perf_counter() - started_at) * 1000),
            degraded=degraded,
        )

    # ------------------------------------------------------------------
    # The retrieval branches
    # ------------------------------------------------------------------

    async def retrieve_multi_kb(
        self,
        *,
        tenant_id: str,
        kb_ids: list[str],
        search_query: str,
        mode: str,
        top_k: int,
        rrf_k: int,
        index_versions: dict[str, str] | None = None,
        schema_versions: dict[str, str] | None = None,
        kb_names: dict[str, str] | None = None,
        vector_runner: Any | None = None,
        bm25_runner: Any | None = None,
        vector_top_k: int | None = None,
        bm25_top_k: int | None = None,
    ) -> tuple[list[Candidate], dict]:
        """Run the retrieval branches and fuse them.

        ``vector_runner`` and ``bm25_runner`` let the caller inject its
        own branch implementations. The kernel does not use them; a
        caller that wants to drive the branches directly may, so the
        branches stay overridable without the pass service reaching
        back into an adapter.

        ``vector_top_k`` and ``bm25_top_k`` are the **configured**
        widths. When they are ``None`` the deployment default applies;
        they are never silently *widened* to the deployment default —
        the configured width is the width that runs.
        """
        effective_versions = index_versions or {}
        effective_schemas = schema_versions or {
            kb_id: schema_for_index_version(version)
            for kb_id, version in effective_versions.items()
        }
        run_vector = vector_runner or self.run_vector_scope_branch
        run_bm25 = bm25_runner or self.run_bm25_scope_branch
        effective_vector_top_k = (
            vector_top_k
            if vector_top_k is not None
            else self._vector_top_k(top_k)
        )
        effective_bm25_top_k = (
            bm25_top_k
            if bm25_top_k is not None
            else self._bm25_top_k(top_k, mode)
        )
        hybrid_started_at = perf_counter()

        if mode == "vector":
            vector_result = await run_vector(
                tenant_id=tenant_id,
                index_versions=effective_versions,
                search_query=search_query,
                top_k=effective_vector_top_k,
            )
            if vector_result.error is not None:
                self._raise_retrieval_failed(
                    tenant_id=tenant_id,
                    index_versions=effective_versions,
                    errors=[vector_result.error],
                )
            chunks = vector_result.chunks[:top_k]
            return self._tag_scope_chunks(chunks, kb_names), self._scope_metadata(
                mode=mode,
                chunks=chunks,
                index_versions=effective_versions,
                vector_top_k=effective_vector_top_k,
                bm25_top_k=None,
                vector_result=vector_result,
                bm25_result=None,
                rrf_k=None,
                hybrid_started_at=hybrid_started_at,
            )

        if mode == "bm25":
            bm25_result = await run_bm25(
                tenant_id=tenant_id,
                index_versions=effective_versions,
                search_query=search_query,
                top_k=effective_bm25_top_k,
                schema_versions=effective_schemas,
            )
            if bm25_result.error is not None:
                self._raise_retrieval_failed(
                    tenant_id=tenant_id,
                    index_versions=effective_versions,
                    errors=[bm25_result.error],
                )
            chunks = bm25_result.chunks[:top_k]
            return self._tag_scope_chunks(chunks, kb_names), self._scope_metadata(
                mode=mode,
                chunks=chunks,
                index_versions=effective_versions,
                vector_top_k=None,
                bm25_top_k=effective_bm25_top_k,
                vector_result=None,
                bm25_result=bm25_result,
                rrf_k=None,
                hybrid_started_at=hybrid_started_at,
            )

        if mode != "hybrid":
            raise AppError(
                ErrorCode.PARAM_ERROR,
                internal_msg=f"unsupported retrieval mode: {mode}",
                context={"mode": mode},
            )

        vector_result, bm25_result = await asyncio.gather(
            run_vector(
                tenant_id=tenant_id,
                index_versions=effective_versions,
                search_query=search_query,
                top_k=effective_vector_top_k,
            ),
            run_bm25(
                tenant_id=tenant_id,
                index_versions=effective_versions,
                search_query=search_query,
                top_k=effective_bm25_top_k,
                schema_versions=effective_schemas,
            ),
        )
        if vector_result.error is not None and bm25_result.error is not None:
            self._raise_retrieval_failed(
                tenant_id=tenant_id,
                index_versions=effective_versions,
                errors=[vector_result.error, bm25_result.error],
            )
        if vector_result.error is not None:
            chunks = bm25_result.chunks[:top_k]
        elif bm25_result.error is not None:
            chunks = vector_result.chunks[:top_k]
        else:
            chunks = fuse_within_pass(
                vector_chunks=vector_result.chunks,
                bm25_chunks=bm25_result.chunks,
                rrf_k=rrf_k,
                top_n=top_k,
            )
        tagged = self._tag_scope_chunks(chunks, kb_names)
        return tagged, self._scope_metadata(
            mode=mode,
            chunks=tagged,
            index_versions=effective_versions,
            vector_top_k=effective_vector_top_k,
            bm25_top_k=effective_bm25_top_k,
            vector_result=vector_result,
            bm25_result=bm25_result,
            rrf_k=rrf_k,
            hybrid_started_at=hybrid_started_at,
        )

    async def run_vector_scope_branch(
        self,
        *,
        tenant_id: str,
        index_versions: dict[str, str],
        search_query: str,
        top_k: int,
    ) -> RetrievalBranchResult:
        started_at = perf_counter()
        details = {
            "embedding_request_count": 1,
            "vector_request_count": 0,
            "embedding_latency_ms": 0.0,
            "vector_store_latency_ms": 0.0,
        }
        try:
            embedding_started_at = perf_counter()
            key = (tenant_id, search_query)
            query_vector = self._query_vectors.get(key)
            if query_vector is None:
                query_vector = await self.embedding_provider.embed_query(search_query)
                self._query_vectors[key] = query_vector
                if len(self._query_vectors) > 64:
                    self._query_vectors.popitem(last=False)
            else:
                self._query_vectors.move_to_end(key)
                details["embedding_request_count"] = 0
            details["embedding_latency_ms"] = round(
                (perf_counter() - embedding_started_at) * 1000,
                2,
            )
            vector_store_started_at = perf_counter()
            details["vector_request_count"] = 1
            chunks = await self.vector_store.similarity_search_scope(
                query_vector,
                tenant_id=tenant_id,
                index_versions=index_versions,
                top_k=top_k,
            )
            details["vector_store_latency_ms"] = round(
                (perf_counter() - vector_store_started_at) * 1000,
                2,
            )
            return RetrievalBranchResult(
                source="vector",
                chunks=chunks,
                latency_ms=round((perf_counter() - started_at) * 1000, 2),
                details=details,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "VECTOR_SCOPE_SEARCH_FAILED | tenant_id=%s | kb_ids=%s | "
                "error_type=%s | error=%s",
                tenant_id,
                sorted(index_versions),
                type(exc).__name__,
                str(exc),
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            return RetrievalBranchResult(
                source="vector",
                latency_ms=round((perf_counter() - started_at) * 1000, 2),
                details=details,
                error=exc,
            )

    async def run_bm25_scope_branch(
        self,
        *,
        tenant_id: str,
        index_versions: dict[str, str],
        search_query: str,
        top_k: int,
        schema_versions: dict[str, str] | None = None,
        keyword_provider: KeywordSearchProvider | None = None,
    ) -> RetrievalBranchResult:
        started_at = perf_counter()
        details = {"bm25_request_count": 0}
        try:
            provider = keyword_provider or self.build_keyword_search_provider()
            details["bm25_request_count"] = 1
            chunks = await provider.keyword_search_scope(
                query=search_query,
                tenant_id=tenant_id,
                index_versions=index_versions,
                top_k=top_k,
                schema_versions=schema_versions,
            )
            return RetrievalBranchResult(
                source="bm25",
                chunks=chunks,
                latency_ms=round((perf_counter() - started_at) * 1000, 2),
                details=details,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "BM25_SCOPE_SEARCH_FAILED | tenant_id=%s | kb_ids=%s | "
                "error_type=%s | error=%s",
                tenant_id,
                sorted(index_versions),
                type(exc).__name__,
                str(exc),
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            return RetrievalBranchResult(
                source="bm25",
                latency_ms=round((perf_counter() - started_at) * 1000, 2),
                details=details,
                error=exc,
            )

    # ------------------------------------------------------------------
    # Rerank
    # ------------------------------------------------------------------

    async def maybe_rerank(
        self,
        *,
        chunks: list[Candidate],
        top_k: int,
        rerank_top_n: int | None = None,
        rerank_query: str,
        kb_ids: list[str] | None = None,
        rerank_provider: RerankProvider | None = None,
        gate_reason: str | None = None,
    ) -> tuple[list[Candidate], RetrieveRerankMetadata]:
        """Rerank the head of the candidate pool.

        The caller has already decided that the rerank runs — the gate
        in :mod:`app.core.rag.gate` owns that decision. Running this
        function with a closed gate would spend the cross-encoder's
        latency to confirm an order the cheap rankers already agreed on.

        The rerank is a critical part of the retrieval quality, so a
        failure is surfaced explicitly instead of silently returning the
        unordered candidates.
        """
        provider = rerank_provider or self.build_rerank_provider()
        candidate_count = min(len(chunks), provider.max_candidates)
        requested_top_n = rerank_top_n or top_k
        top_n = min(requested_top_n, top_k, len(chunks)) if chunks else 0
        rerank_started_at = perf_counter()
        try:
            reranked = await provider.rerank(
                query=rerank_query,
                chunks=chunks,
                top_n=top_n,
            )
            return reranked, RetrieveRerankMetadata(
                enabled=True,
                provider=provider.name,
                model=provider.model,
                top_n=top_n,
                candidate_count=candidate_count,
                returned_count=len(reranked),
                latency_ms=int((perf_counter() - rerank_started_at) * 1000),
                gate_reason=gate_reason,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "BUSINESS_NODE | rerank_failed | kb_ids=%s | candidate_count=%s | "
                "error_type=%s | error=%s",
                kb_ids or [],
                candidate_count,
                type(exc).__name__,
                str(exc),
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            raise AppError(
                ErrorCode.RERANK_FAILED,
                msg="Rerank 调用失败",
                internal_msg=str(exc),
                context={
                    "provider": provider.name,
                    "model": provider.model,
                    "candidate_count": candidate_count,
                    "top_n": top_n,
                },
            ) from exc

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def build_rerank_provider(self) -> RerankProvider:
        return Qwen3RerankProvider(
            client=self.http_clients.model if self.http_clients else None
        )

    def _rerank_gate(
        self,
        candidates: list[Candidate],
        *,
        policy: StagePolicy,
        top_k: int,
    ) -> GateDecision:
        """Resolve the tier's rerank policy against this deployment.

        A deployment with no usable rerank endpoint cannot perform a
        rerank. Asking it to would fail the whole retrieval instead of
        returning the fused order, so that is a deployment limit applied
        before the gate — not a tier decision.
        """
        if policy != "off" and not (settings.rerank_enabled and settings.rerank_configured):
            return GateDecision(False, "disabled_by_deployment")
        return decide_rerank(candidates, policy=policy, top_k=top_k)

    def build_keyword_search_provider(self) -> KeywordSearchProvider:
        if settings.keyword_search_provider == "elasticsearch":
            return ElasticsearchKeywordSearchProvider(
                client=self.http_clients.elasticsearch if self.http_clients else None
            )
        raise ValueError(f"unsupported keyword search provider: {settings.keyword_search_provider}")

    @staticmethod
    def _vector_top_k(fallback: int) -> int:
        return settings.hybrid_vector_top_k or fallback

    @staticmethod
    def _bm25_top_k(fallback: int, mode: str) -> int:
        if mode == "bm25":
            return fallback
        return settings.hybrid_bm25_top_k or fallback

    @staticmethod
    def _any_contextual(
        chunks: list[Candidate],
        index_versions: dict[str, str],
    ) -> bool:
        """True when the retrieval scope contains a contextual index.

        The decision is made on the chunk's ``schema_version`` when the
        chunk carries one, and falls back to the build generation name
        for chunks that predate the schema split. It never asks "is
        the version called v1?" — that confuses the *format* with the
        *generation*.
        """
        for chunk in chunks:
            if is_contextual_payload(chunk):
                return True
        return any(
            is_contextual_schema(schema_for_index_version(version))
            for version in index_versions.values()
        )

    @staticmethod
    def _tag_scope_chunks(
        chunks: list[Candidate],
        kb_names: dict[str, str] | None,
    ) -> list[Candidate]:
        if not kb_names:
            return chunks
        return [
            chunk.model_copy(update={"kb_name": kb_names.get(chunk.kb_id)})
            for chunk in chunks
        ]

    def _scope_metadata(
        self,
        *,
        mode: str,
        chunks: list[Candidate],
        index_versions: dict[str, str],
        vector_top_k: int | None,
        bm25_top_k: int | None,
        vector_result: RetrievalBranchResult | None,
        bm25_result: RetrievalBranchResult | None,
        rrf_k: int | None,
        hybrid_started_at: float,
    ) -> dict:
        degraded_sources = [
            result.source
            for result in (vector_result, bm25_result)
            if result is not None and result.error is not None
        ]
        source_distribution: dict[str, int] = {}
        for chunk in chunks:
            kb_id = chunk.kb_id
            source_distribution[kb_id] = source_distribution.get(kb_id, 0) + 1
        vector_details = vector_result.details if vector_result else {}
        bm25_details = bm25_result.details if bm25_result else {}
        hybrid_latency_ms = round((perf_counter() - hybrid_started_at) * 1000, 2)
        return {
            "mode": mode,
            "fusion": "rrf" if mode == "hybrid" else None,
            "fusion_scope": "global",
            "rrf_k": rrf_k,
            "vector_store": self.vector_store.name,
            "keyword_search": settings.keyword_search_provider if bm25_result else None,
            "vector_top_k": vector_top_k,
            "bm25_top_k": bm25_top_k,
            "vector_count": len(vector_result.chunks) if vector_result else 0,
            "bm25_count": len(bm25_result.chunks) if bm25_result else 0,
            "fused_count": len(chunks),
            "embedding_request_count": int(
                vector_details.get("embedding_request_count") or 0
            ),
            "vector_request_count": int(vector_details.get("vector_request_count") or 0),
            "bm25_request_count": int(bm25_details.get("bm25_request_count") or 0),
            "embedding_latency_ms": vector_details.get("embedding_latency_ms"),
            "vector_store_latency_ms": vector_details.get("vector_store_latency_ms"),
            "vector_latency_ms": vector_result.latency_ms if vector_result else None,
            "bm25_latency_ms": bm25_result.latency_ms if bm25_result else None,
            "hybrid_latency_ms": hybrid_latency_ms if mode == "hybrid" else None,
            "cost_ms": hybrid_latency_ms,
            "degraded": bool(degraded_sources),
            "degraded_reason": (
                "; ".join(f"{source} search failed" for source in degraded_sources)
                if degraded_sources
                else None
            ),
            "multi_kb": len(index_versions) > 1,
            "kb_count": len(index_versions),
            "kb_ids": sorted(index_versions),
            "index_versions": dict(sorted(index_versions.items())),
            "source_distribution": dict(sorted(source_distribution.items())),
            "empty_reason": None,
        }

    @staticmethod
    def _raise_retrieval_failed(
        *,
        tenant_id: str,
        index_versions: dict[str, str],
        errors: list[Exception | None],
    ) -> None:
        first_error = next((error for error in errors if error is not None), None)
        raise AppError(
            ErrorCode.RETRIEVAL_FAILED,
            internal_msg="retrieval scope failed",
            context={
                "tenant_id": tenant_id,
                "kb_ids": sorted(index_versions),
            },
        ) from first_error


__all__ = ["PassResult", "RetrievalBranchResult", "RetrievalPassService"]
