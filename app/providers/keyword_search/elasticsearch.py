from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import perf_counter
from typing import Any

import httpx

from app.core.config import settings
from app.core.exceptions import AppError, ErrorCode
from app.core.index_schema import (
    is_contextual_schema,
    normalize_schema_version,
    schema_for_index_version,
)
from app.core.index_versions import DEFAULT_INDEX_VERSION
from app.core.logging import get_logger, safe_json
from app.core.rag.candidate import Candidate
from app.providers.keyword_search.base import KeywordSearchProvider

logger = get_logger(__name__)

# RRF k parameter — must match the vector-side RRF k
RRF_K = 60


class ElasticsearchKeywordSearchProvider(KeywordSearchProvider):
    name = "elasticsearch"

    def __init__(
        self,
        *,
        base_url: str = settings.elasticsearch_url,
        index_name: str = settings.elasticsearch_index,
        timeout: float = settings.elasticsearch_timeout_seconds,
        client: httpx.AsyncClient | None = None,
        document_ids: list[str] | None = None,
        english: bool = False,
        minimum_should_match: str | None = None,
    ) -> None:
        self.index_analyzer = "english" if english else "ik_max_word"
        self.search_analyzer = "english" if english else "ik_smart"
        self.document_ids = document_ids
        self.minimum_should_match = minimum_should_match
        self.base_url = base_url.rstrip("/")
        self.index_name = index_name
        self.timeout = timeout
        self.client = client

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[httpx.AsyncClient]:
        if self.client is not None:
            yield self.client
            return
        headers = {}
        if os.environ.get(
            "POLICY_PROFILE"
        ) == "enterprise" and self.base_url == settings.elasticsearch_url.rstrip("/"):
            headers = {"Authorization": "ApiKey " + os.environ["POLICY_SEARCH_KEY"]}
        async with httpx.AsyncClient(
            timeout=self.timeout, trust_env=False, headers=headers
        ) as client:
            yield client

    async def add_chunks(self, chunks: list[dict]) -> None:
        if not chunks:
            return

        started_at = perf_counter()
        await self.ensure_index()
        bulk_lines: list[str] = []
        now = datetime.now(UTC).isoformat()

        for chunk in chunks:
            doc_id = chunk["chunk_id"]
            source = {
                "tenant_id": chunk["tenant_id"],
                "kb_id": chunk["kb_id"],
                "document_id": chunk["document_id"],
                "chunk_id": chunk["chunk_id"],
                "title": chunk["title"],
                "content": chunk["content"],
                "retrieval_text": chunk.get("retrieval_text"),
                "index_version": chunk.get("index_version", DEFAULT_INDEX_VERSION),
                "schema_version": chunk.get("schema_version"),
                "build_id": chunk.get("build_id"),
                "section_id": chunk.get("section_id"),
                "parent_section_id": chunk.get("parent_section_id"),
                "order_index": chunk.get("order_index"),
                "metadata": chunk.get("metadata", {}),
                "created_at": now,
            }
            bulk_lines.append(
                json.dumps(
                    {"index": {"_index": self.index_name, "_id": doc_id}},
                    ensure_ascii=False,
                )
            )
            bulk_lines.append(json.dumps(source, ensure_ascii=False, default=str))

        payload = "\n".join(bulk_lines) + "\n"
        try:
            async with self._client() as client:
                response = await client.post(
                    f"{self.base_url}/_bulk",
                    content=payload,
                    headers={"Content-Type": "application/x-ndjson"},
                    timeout=self.timeout,
                )
                response.raise_for_status()
                body = response.json()
        except httpx.HTTPError as exc:
            error_body = _response_text(exc)
            logger.error(
                "KEYWORD_INDEX_FAILED | provider=%s | index=%s | chunk_count=%s | "
                "error=%s | response_body=%s",
                self.name,
                self.index_name,
                len(chunks),
                str(exc),
                error_body,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            raise AppError(
                ErrorCode.KEYWORD_SEARCH_ERROR,
                internal_msg=f"elasticsearch bulk index failed: {exc}; response_body={error_body}",
                context={"index": self.index_name, "chunk_count": len(chunks)},
            ) from exc

        if body.get("errors"):
            logger.error(
                "KEYWORD_INDEX_FAILED | provider=%s | index=%s | chunk_count=%s | response=%s",
                self.name,
                self.index_name,
                len(chunks),
                safe_json(body),
            )
            raise AppError(
                ErrorCode.KEYWORD_SEARCH_ERROR,
                internal_msg="elasticsearch bulk index returned item errors",
                context={"index": self.index_name, "chunk_count": len(chunks), "response": body},
            )

        cost_ms = (perf_counter() - started_at) * 1000
        logger.info(
            "KEYWORD_INDEX_SUCCESS | provider=%s | index=%s | chunk_count=%s | cost_ms=%.2f",
            self.name,
            self.index_name,
            len(chunks),
            cost_ms,
        )

    async def keyword_search(
        self,
        *,
        query: str,
        tenant_id: str,
        kb_id: str,
        index_version: str | None = None,
        top_k: int = 20,
    ) -> list[Candidate]:
        return await self.keyword_search_scope(
            query=query,
            tenant_id=tenant_id,
            index_versions={kb_id: index_version or DEFAULT_INDEX_VERSION},
            top_k=top_k,
        )

    async def keyword_search_scope(
        self,
        *,
        query: str,
        tenant_id: str,
        index_versions: dict[str, str],
        top_k: int = 20,
        schema_versions: dict[str, str] | None = None,
    ) -> list[Candidate]:
        """
        Search each knowledge base in parallel, then apply RRF fusion at the Python
        level so that large KBs cannot monopolise the result set.

        The returned candidates carry their keyword rank and score.

        ``schema_versions`` maps a knowledge base to the *format* of the
        index that is being queried. It decides which fields are
        searched; ``index_versions`` (the build generation) only scopes
        the filter.
        """
        if not index_versions:
            return []
        started_at = perf_counter()

        # Fire one search per KB concurrently
        kb_ids_sorted = sorted(index_versions.items())  # deterministic order
        kb_results = await asyncio.gather(
            *[
                self._search_single_kb(
                    query=query,
                    tenant_id=tenant_id,
                    kb_id=kb_id,
                    index_version=index_version,
                    top_k=top_k,
                    schema_version=(schema_versions or {}).get(kb_id),
                )
                for kb_id, index_version in kb_ids_sorted
            ],
            return_exceptions=True,
        )

        # Collect hits with per-KB rank information
        all_hits: list[tuple[str, int, dict]] = []  # (kb_id, kb_rank_1based, hit_dict)
        failed_kbs: list[tuple[str, str]] = []  # (kb_id, error_message)
        for idx, kb_result in enumerate(kb_results):
            kb_id, _ = kb_ids_sorted[idx]
            if isinstance(kb_result, Exception):
                logger.warning(
                    "BM25_KB_SEARCH_FAILED | provider=%s | index=%s | tenant_id=%s | "
                    "kb_id=%s | error_type=%s | error=%s",
                    self.name,
                    self.index_name,
                    tenant_id,
                    kb_id,
                    type(kb_result).__name__,
                    str(kb_result),
                    exc_info=(
                        type(kb_result),
                        kb_result,
                        kb_result.__traceback__,
                    ),
                )
                failed_kbs.append((kb_id, str(kb_result)))
                continue
            for rank_1based, hit in enumerate(kb_result, start=1):
                all_hits.append((kb_id, rank_1based, hit))

        # RRF fusion across KBs (Python level, k=60)
        fused = _rrf_fuse_hits(all_hits, top_k=top_k)

        cost_ms = (perf_counter() - started_at) * 1000
        logger.info(
            "BM25_SEARCH_SUCCESS | provider=%s | index=%s | tenant_id=%s | kb_count=%s | "
            "total_hits=%s | returned=%s | failed_kbs=%s | cost_ms=%.2f",
            self.name,
            self.index_name,
            tenant_id,
            len(index_versions),
            len(all_hits),
            len(fused),
            [kb for kb, _ in failed_kbs],
            cost_ms,
        )
        return [
            Candidate(
                chunk_id=str(hit.get("chunk_id") or ""),
                kb_id=str(hit.get("kb_id") or ""),
                document_id=str(hit.get("document_id") or ""),
                index_version=str(hit.get("index_version") or DEFAULT_INDEX_VERSION),
                title=str(hit.get("title") or ""),
                content=str(hit.get("content") or ""),
                retrieval_text=hit.get("retrieval_text"),
                section_id=hit.get("section_id"),
                parent_section_id=hit.get("parent_section_id"),
                order_index=hit.get("order_index"),
                metadata=dict(hit.get("metadata") or {}),
                score=float(hit.get("score") or 0.0),
                bm25_score=hit.get("bm25_score"),
                bm25_rank=hit.get("bm25_rank"),
                retrieval_source="bm25",
                best_rank=hit.get("bm25_rank"),
            )
            for hit in fused
        ]

    async def _search_single_kb(
        self,
        *,
        query: str,
        tenant_id: str,
        kb_id: str,
        index_version: str,
        top_k: int,
        schema_version: str | None = None,
    ) -> list[dict]:
        """
        Execute one BM25 search for a single knowledge base.
        Returns raw hits with bm25_score in the same format as before,
        plus an internal _kb_rank field for RRF.
        """
        payload = _build_single_kb_payload(
            query=query,
            tenant_id=tenant_id,
            kb_id=kb_id,
            index_version=index_version,
            top_k=top_k,
            schema_version=schema_version,
        )
        if self.minimum_should_match is not None:
            payload["query"]["bool"]["must"][0]["multi_match"]["minimum_should_match"] = self.minimum_should_match
        if self.document_ids is not None:
            payload["query"]["bool"]["filter"].append({"terms": {"document_id": self.document_ids}})
        try:
            async with self._client() as client:
                response = await client.post(
                    f"{self.base_url}/{self.index_name}/_search",
                    json=payload,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                body = response.json()
        except httpx.HTTPError as exc:
            error_body = _response_text(exc)
            logger.error(
                "BM25_KB_SEARCH_FAILED | provider=%s | index=%s | tenant_id=%s | "
                "kb_id=%s | index_version=%s | error=%s | response_body=%s",
                self.name,
                self.index_name,
                tenant_id,
                kb_id,
                index_version,
                str(exc),
                error_body,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            raise AppError(
                ErrorCode.KEYWORD_SEARCH_ERROR,
                internal_msg=f"elasticsearch bm25 search failed for kb {kb_id}: {exc}",
                context={
                    "index": self.index_name,
                    "tenant_id": tenant_id,
                    "kb_id": kb_id,
                    "index_version": index_version,
                    "response_body": error_body,
                },
            ) from exc

        results: list[dict] = []
        for hit in body.get("hits", {}).get("hits", []):
            source = hit.get("_source", {})
            results.append(
                {
                    "kb_id": source.get("kb_id"),
                    "document_id": source.get("document_id"),
                    "chunk_id": source.get("chunk_id"),
                    "title": source.get("title", ""),
                    "content": source.get("content", ""),
                    "retrieval_text": source.get("retrieval_text"),
                    "index_version": source.get("index_version", DEFAULT_INDEX_VERSION),
                    "schema_version": source.get("schema_version"),
                    "build_id": source.get("build_id"),
                    "section_id": source.get("section_id"),
                    "parent_section_id": source.get("parent_section_id"),
                    "order_index": source.get("order_index"),
                    "bm25_score": float(hit.get("_score") or 0.0),
                    "metadata": source.get("metadata", {}),
                }
            )
        return results

    async def delete_by_document_id(
        self, document_id: str, *, index_version: str | None = None
    ) -> None:
        filters: list[dict[str, Any]] = [{"term": {"document_id": document_id}}]
        if index_version is not None:
            filters.append({"term": {"index_version": index_version}})
        payload = {"query": {"bool": {"filter": filters}}}
        try:
            async with self._client() as client:
                response = await client.post(
                    f"{self.base_url}/{self.index_name}/_delete_by_query",
                    json=payload,
                    timeout=self.timeout,
                )
                response.raise_for_status()
        except httpx.HTTPError as exc:
            error_body = _response_text(exc)
            logger.error(
                "KEYWORD_DELETE_FAILED | provider=%s | index=%s | document_id=%s | "
                "error=%s | response_body=%s",
                self.name,
                self.index_name,
                document_id,
                str(exc),
                error_body,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            raise AppError(
                ErrorCode.KEYWORD_SEARCH_ERROR,
                internal_msg=f"elasticsearch delete failed: {exc}",
                context={"index": self.index_name, "document_id": document_id},
            ) from exc

    async def delete_by_kb_version(self, *, tenant_id: str, kb_id: str, index_version: str) -> None:
        payload = {
            "query": {
                "bool": {
                    "filter": [
                        {"term": {"tenant_id": tenant_id}},
                        {"term": {"kb_id": kb_id}},
                        {"term": {"index_version": index_version}},
                    ]
                }
            }
        }
        async with self._client() as client:
            response = await client.post(
                f"{self.base_url}/{self.index_name}/_delete_by_query?refresh=true&conflicts=proceed",
                json=payload,
                timeout=self.timeout,
            )
            response.raise_for_status()

    async def delete_by_kb_id(self, *, tenant_id: str, kb_id: str) -> None:
        """Remove every chunk of one knowledge base, across all index versions."""
        payload = {
            "query": {
                "bool": {
                    "filter": [
                        {"term": {"tenant_id": tenant_id}},
                        {"term": {"kb_id": kb_id}},
                    ]
                }
            }
        }
        async with self._client() as client:
            response = await client.post(
                f"{self.base_url}/{self.index_name}/_delete_by_query?refresh=true&conflicts=proceed",
                json=payload,
                timeout=self.timeout,
            )
            response.raise_for_status()

    async def ensure_index(self) -> None:
        try:
            async with self._client() as client:
                response = await client.head(
                    f"{self.base_url}/{self.index_name}", timeout=self.timeout
                )
                if response.status_code == 200:
                    await self._ensure_mapping(client)
                    return
                if response.status_code != 404:
                    response.raise_for_status()

                create_response = await client.put(
                    f"{self.base_url}/{self.index_name}",
                    json=self._index_body(),
                    timeout=self.timeout,
                )
                create_response.raise_for_status()
        except httpx.HTTPError as exc:
            error_body = _response_text(exc)
            logger.error(
                "KEYWORD_INDEX_INIT_FAILED | provider=%s | index=%s | error=%s | response_body=%s",
                self.name,
                self.index_name,
                str(exc),
                error_body,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            raise AppError(
                ErrorCode.KEYWORD_SEARCH_ERROR,
                internal_msg=f"elasticsearch index init failed: {exc}",
                context={"index": self.index_name},
            ) from exc

    def _index_body(self) -> dict[str, Any]:
        return {
            "settings": {
                "analysis": {
                    "analyzer": {
                        "default": {
                            "type": self.search_analyzer,
                        }
                    }
                }
            },
            "mappings": {
                "properties": {
                    "tenant_id": {"type": "keyword"},
                    "kb_id": {"type": "keyword"},
                    "document_id": {"type": "keyword"},
                    "chunk_id": {"type": "keyword"},
                    "index_version": {"type": "keyword"},
                    "section_id": {"type": "keyword"},
                    "parent_section_id": {"type": "keyword"},
                    "order_index": {"type": "integer"},
                    "title": {
                        "type": "text",
                        "analyzer": self.index_analyzer,
                        "search_analyzer": self.search_analyzer,
                    },
                    "content": {
                        "type": "text",
                        "analyzer": self.index_analyzer,
                        "search_analyzer": self.search_analyzer,
                    },
                    "retrieval_text": {
                        "type": "text",
                        "analyzer": self.index_analyzer,
                        "search_analyzer": self.search_analyzer,
                    },
                    "metadata": {"type": "object", "enabled": False},
                    "created_at": {"type": "date"},
                }
            },
        }

    async def _ensure_mapping(self, client: httpx.AsyncClient) -> None:
        response = await client.put(
            f"{self.base_url}/{self.index_name}/_mapping",
            json={
                "properties": {
                    "index_version": {"type": "keyword"},
                    "retrieval_text": {
                        "type": "text",
                        "analyzer": self.index_analyzer,
                        "search_analyzer": self.search_analyzer,
                    },
                    "section_id": {"type": "keyword"},
                    "parent_section_id": {"type": "keyword"},
                    "order_index": {"type": "integer"},
                }
            },
            timeout=self.timeout,
        )
        response.raise_for_status()

    async def backfill_v1_index_version(self) -> dict[str, int]:
        await self.ensure_index()
        payload = {
            "script": {
                "source": "if (ctx._source.index_version == null) { ctx._source.index_version = 'v1' }",
                "lang": "painless",
            },
            "query": {"bool": {"must_not": {"exists": {"field": "index_version"}}}},
        }
        async with self._client() as client:
            response = await client.post(
                f"{self.base_url}/{self.index_name}/_update_by_query?refresh=true&conflicts=proceed",
                json=payload,
                timeout=self.timeout,
            )
            response.raise_for_status()
            body = response.json()
        return {
            "total": int(body.get("total") or 0),
            "updated": int(body.get("updated") or 0),
            "version_conflicts": int(body.get("version_conflicts") or 0),
        }

    async def refresh(self) -> None:
        """Force a refresh so the latest writes become visible to queries.

        Elasticsearch only makes documents searchable during its
        periodic refresh interval (1 second by default). The
        consistency check runs right after a projection, so without an
        explicit refresh it would compare PG against a stale index and
        report a phantom divergence.
        """
        async with self._client() as client:
            response = await client.post(
                f"{self.base_url}/{self.index_name}/_refresh",
                timeout=self.timeout,
            )
            response.raise_for_status()

    async def count_by_version(
        self, *, tenant_id: str, kb_id: str, index_version: str | None
    ) -> int:
        filters: list[dict[str, Any]] = [
            {"term": {"tenant_id": tenant_id}},
            {"term": {"kb_id": kb_id}},
        ]
        if index_version is None:
            filters.append({"bool": {"must_not": {"exists": {"field": "index_version"}}}})
        else:
            filters.append({"term": {"index_version": index_version}})
        async with self._client() as client:
            response = await client.post(
                f"{self.base_url}/{self.index_name}/_count",
                json={"query": {"bool": {"filter": filters}}},
                timeout=self.timeout,
            )
            response.raise_for_status()
            return int(response.json().get("count") or 0)

    async def list_chunk_ids(
        self, *, tenant_id: str, kb_id: str, index_version: str | None
    ) -> list[str]:
        """Return the chunk ids currently stored for one build.

        Used by the consistency check to *diagnose* a divergence: which
        chunks are missing on which side. It is not on the happy path
        because it can return a large number of ids.
        """
        filters: list[dict[str, Any]] = [
            {"term": {"tenant_id": tenant_id}},
            {"term": {"kb_id": kb_id}},
        ]
        if index_version is None:
            filters.append({"bool": {"must_not": {"exists": {"field": "index_version"}}}})
        else:
            filters.append({"term": {"index_version": index_version}})
        async with self._client() as client:
            response = await client.post(
                f"{self.base_url}/{self.index_name}/_search",
                json={
                    "query": {"bool": {"filter": filters}},
                    "_source": ["chunk_id"],
                    "size": 10000,
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
            body = response.json()
        ids: list[str] = []
        for hit in body.get("hits", {}).get("hits", []):
            chunk_id = (hit.get("_source") or {}).get("chunk_id")
            if chunk_id:
                ids.append(str(chunk_id))
        return ids


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _build_single_kb_payload(
    *,
    query: str,
    tenant_id: str,
    kb_id: str,
    index_version: str,
    top_k: int,
    schema_version: str | None = None,
) -> dict[str, Any]:
    """
    Build ES query payload for a single knowledge base.
    Returns top_k hits with scores sorted by bm25 score.

    The searched fields depend on the index *format*, not on the name
    of the build generation. ``schema_version`` is authoritative;
    ``index_version`` is only the fallback for documents that predate
    the schema split.
    """
    is_legacy_index = not is_contextual_schema(
        normalize_schema_version(schema_version or schema_for_index_version(index_version))
    )
    fields = (
        ["metadata.heading_path^2", "content^2", "title"] if is_legacy_index else ["retrieval_text"]
    )
    multi_match: dict[str, Any] = {"query": query, "fields": fields}
    if is_legacy_index:
        multi_match.update(
            {
                "type": "cross_fields",
                "minimum_should_match": "50%",
            }
        )
    return {
        "query": {
            "bool": {
                "filter": [
                    {"term": {"tenant_id": tenant_id}},
                    {"term": {"kb_id": kb_id}},
                    {"term": {"index_version": index_version}},
                ],
                "must": [{"multi_match": multi_match}],
            }
        },
        "size": top_k,
        "sort": [
            {"_score": {"order": "desc"}},
            {"chunk_id": {"order": "asc"}},
        ],
    }


def _rrf_fuse_hits(
    hits: list[tuple[str, int, dict]],
    *,
    top_k: int,
) -> list[dict]:
    """
    Apply Reciprocal Rank Fusion across per-KB BM25 results.

    hits: list of (kb_id, kb_rank_1based, hit_dict)
    Returns: top_k fused hits in the same dict format as before
    """
    if not hits:
        return []

    # Deduplicate by (kb_id, chunk_id), keeping the first occurrence (best rank)
    seen: dict[tuple[str, str], int] = {}  # (kb_id, chunk_id) -> first kb_rank
    deduped: list[tuple[str, int, dict]] = []  # (kb_id, kb_rank, hit)

    for kb_id, kb_rank, hit in hits:
        key = (kb_id, str(hit.get("chunk_id") or ""))
        if key not in seen:
            seen[key] = kb_rank
            deduped.append((kb_id, kb_rank, hit))

    # Compute RRF score per unique hit
    scored: list[tuple[float, int, tuple[str, int, dict]]] = []  # (rrf_score, tiebreak, original)
    for tiebreak, (kb_id, kb_rank, hit) in enumerate(deduped, start=0):
        rrf_score = 1.0 / (RRF_K + kb_rank)
        scored.append((rrf_score, tiebreak, (kb_id, kb_rank, hit)))

    # Sort: highest RRF score first, then by tiebreak (stable)
    scored.sort(key=lambda x: (-x[0], x[1]))

    fused: list[dict] = []
    for rrf_score, _, (kb_id, kb_rank, hit) in scored[:top_k]:
        # Preserve the raw bm25_score from the original ES hit
        fused.append(
            {
                **hit,
                "score": rrf_score,
                "bm25_rank": kb_rank,
            }
        )
    return fused


def _response_text(exc: httpx.HTTPError) -> str | None:
    response = getattr(exc, "response", None)
    return response.text if response is not None else None
