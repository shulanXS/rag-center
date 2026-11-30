"""The robustness of the retrieval branches.

These tests were rewritten when the retrieval branches moved into the
kernel's pass service. They assert the same guarantees as before — a
hybrid run degrades to the branch that works, fails only when *both*
branches fail, starts both branches concurrently, and embeds the query
exactly once — but they drive the pass service directly, because the
pass service is the component that owns the branches.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.exceptions import AppError, ErrorCode
from app.core.rag.candidate import Candidate
from app.core.rag.pass_service import RetrievalBranchResult, RetrievalPassService
from app.core.rag.scope import ScopeResolver


def _vector_chunk(chunk_id: str = "chunk-1", kb_id: str = "kb-a") -> Candidate:
    return Candidate(
        kb_id=kb_id,
        document_id="doc-1",
        chunk_id=chunk_id,
        title="title",
        content="content",
        score=0.9,
        metadata={},
    )


def _bm25_chunk(chunk_id: str = "chunk-2", kb_id: str = "kb-b") -> Candidate:
    return Candidate(
        kb_id=kb_id,
        document_id="doc-2",
        chunk_id=chunk_id,
        title="title",
        content="content",
        bm25_score=1.2,
        metadata={},
    )


@pytest.fixture
def pass_service() -> RetrievalPassService:
    return RetrievalPassService(MagicMock())


def _scope() -> tuple[list[MagicMock], dict[str, str]]:
    knowledge_bases = [
        MagicMock(id="kb-a", name="A"),
        MagicMock(id="kb-b", name="B"),
    ]
    return knowledge_bases, {"kb-a": "v1", "kb-b": "v2"}


def test_global_hybrid_degrades_to_bm25_when_vector_fails(pass_service):
    _, versions = _scope()
    pass_service.run_vector_scope_branch = AsyncMock(
        return_value=RetrievalBranchResult(source="vector", error=RuntimeError("down"))
    )
    pass_service.run_bm25_scope_branch = AsyncMock(
        return_value=RetrievalBranchResult(
            source="bm25",
            chunks=[_bm25_chunk()],
            details={"bm25_request_count": 1},
        )
    )

    chunks, metadata = asyncio.run(
        pass_service.retrieve_multi_kb(
            tenant_id="tenant-a",
            kb_ids=["kb-a", "kb-b"],
            search_query="query",
            mode="hybrid",
            top_k=10,
            rrf_k=60,
            index_versions=versions,
        )
    )

    assert [item.chunk_id for item in chunks] == ["chunk-2"]
    assert metadata["degraded"] is True
    assert metadata["degraded_reason"] == "vector search failed"
    assert metadata["fusion_scope"] == "global"


def test_global_hybrid_degrades_to_vector_when_bm25_fails(pass_service):
    _, versions = _scope()
    pass_service.run_vector_scope_branch = AsyncMock(
        return_value=RetrievalBranchResult(
            source="vector",
            chunks=[_vector_chunk()],
            details={"embedding_request_count": 1, "vector_request_count": 1},
        )
    )
    pass_service.run_bm25_scope_branch = AsyncMock(
        return_value=RetrievalBranchResult(source="bm25", error=RuntimeError("down"))
    )

    chunks, metadata = asyncio.run(
        pass_service.retrieve_multi_kb(
            tenant_id="tenant-a",
            kb_ids=["kb-a", "kb-b"],
            search_query="query",
            mode="hybrid",
            top_k=10,
            rrf_k=60,
            index_versions=versions,
        )
    )

    assert [item.chunk_id for item in chunks] == ["chunk-1"]
    assert metadata["degraded_reason"] == "bm25 search failed"
    assert metadata["embedding_request_count"] == 1
    assert metadata["vector_request_count"] == 1


def test_global_hybrid_raises_when_both_branches_fail(pass_service):
    _, versions = _scope()
    pass_service.run_vector_scope_branch = AsyncMock(
        return_value=RetrievalBranchResult(source="vector", error=RuntimeError("down"))
    )
    pass_service.run_bm25_scope_branch = AsyncMock(
        return_value=RetrievalBranchResult(source="bm25", error=RuntimeError("down"))
    )

    with pytest.raises(AppError) as exc_info:
        asyncio.run(
            pass_service.retrieve_multi_kb(
                tenant_id="tenant-a",
                kb_ids=["kb-a", "kb-b"],
                search_query="query",
                mode="hybrid",
                top_k=10,
                rrf_k=60,
                index_versions=versions,
            )
        )

    assert exc_info.value.code == ErrorCode.RETRIEVAL_FAILED.code


def test_global_hybrid_starts_both_branches_before_either_finishes(pass_service):
    _, versions = _scope()
    started: set[str] = set()
    release = asyncio.Event()

    async def vector(**_kwargs):
        started.add("vector")
        if started == {"vector", "bm25"}:
            release.set()
        await release.wait()
        return RetrievalBranchResult(source="vector", chunks=[_vector_chunk()])

    async def bm25(**_kwargs):
        started.add("bm25")
        if started == {"vector", "bm25"}:
            release.set()
        await release.wait()
        return RetrievalBranchResult(source="bm25", chunks=[_bm25_chunk()])

    pass_service.run_vector_scope_branch = vector
    pass_service.run_bm25_scope_branch = bm25

    asyncio.run(
        pass_service.retrieve_multi_kb(
            tenant_id="tenant-a",
            kb_ids=["kb-a", "kb-b"],
            search_query="query",
            mode="hybrid",
            top_k=10,
            rrf_k=60,
            index_versions=versions,
        )
    )

    assert started == {"vector", "bm25"}


def test_vector_scope_embeds_once_and_queries_all_kbs_once(pass_service):
    pass_service.embedding_provider.embed_query = AsyncMock(return_value=[0.1, 0.2])
    pass_service.vector_store.similarity_search_scope = AsyncMock(
        return_value=[_vector_chunk()]
    )
    _, versions = _scope()

    result = asyncio.run(
        pass_service.run_vector_scope_branch(
            tenant_id="tenant-a",
            index_versions=versions,
            search_query="query",
            top_k=20,
        )
    )

    pass_service.embedding_provider.embed_query.assert_awaited_once_with("query")
    pass_service.vector_store.similarity_search_scope.assert_awaited_once_with(
        [0.1, 0.2],
        tenant_id="tenant-a",
        index_versions=versions,
        top_k=20,
    )
    assert result.details["embedding_request_count"] == 1
    assert result.details["vector_request_count"] == 1


def test_bm25_scope_queries_all_kbs_once(pass_service):
    provider = MagicMock()
    provider.keyword_search_scope = AsyncMock(return_value=[_bm25_chunk()])
    pass_service.build_keyword_search_provider = MagicMock(return_value=provider)
    _, versions = _scope()

    result = asyncio.run(
        pass_service.run_bm25_scope_branch(
            tenant_id="tenant-a",
            index_versions=versions,
            search_query="query",
            top_k=20,
        )
    )

    provider.keyword_search_scope.assert_awaited_once_with(
        query="query",
        tenant_id="tenant-a",
        index_versions=versions,
        top_k=20,
        schema_versions=None,
    )
    assert result.details["bm25_request_count"] == 1


def test_resolve_empty_reason_no_indexed_chunks():
    resolver = ScopeResolver(MagicMock())
    resolver.chunk_repository.count_by_kb_id = AsyncMock(return_value=0)
    assert (
        asyncio.run(resolver.resolve_empty_reason("tenant-a", ["kb-a"], []))
        == "no_indexed_chunks"
    )


def test_resolve_empty_reason_no_chunks_matched():
    resolver = ScopeResolver(MagicMock())
    resolver.chunk_repository.count_by_kb_id = AsyncMock(return_value=3)
    assert (
        asyncio.run(resolver.resolve_empty_reason("tenant-a", ["kb-a"], []))
        == "no_chunks_matched"
    )
