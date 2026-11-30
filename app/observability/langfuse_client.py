"""Asynchronous Langfuse client and retrieval observability.

The official Langfuse v2 SDK is **synchronous** — it owns a
``httpx.Client`` and its ``flush()`` performs blocking network I/O.
Calling it from the request path would block the event loop on every
retrieval, which is exactly the class of defect the async migration is
meant to remove.

This module therefore speaks the Langfuse public ingestion API
directly over ``httpx.AsyncClient``. The wire format is the same one
the SDK uses, so the traces land in Langfuse exactly as before; only
the transport is different.

The client is intentionally small and best-effort: telemetry failures
must never influence the business result.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import httpx

from app.core.config import settings
from app.core.logging import get_logger
from app.core.rag.candidate import Candidate
from app.utils.id_generator import generate_uuid

logger = get_logger(__name__)


class AsyncLangfuseClient:
    """Minimal async client for the Langfuse public ingestion API."""

    def __init__(
        self,
        *,
        public_key: str,
        secret_key: str,
        host: str,
        timeout: float = 10.0,
    ) -> None:
        self.public_key = public_key
        self.secret_key = secret_key
        self.host = host.rstrip("/")
        self._client = httpx.AsyncClient(trust_env=False, timeout=timeout)
        self._pending: list[tuple[str, dict[str, Any]]] = []

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------
    @property
    def _auth_header(self) -> str:
        raw = f"{self.public_key}:{self.secret_key}".encode()
        return f"Basic {base64.b64encode(raw).decode('ascii')}"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": self._auth_header,
            "Content-Type": "application/json",
        }

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------
    async def trace(
        self,
        *,
        name: str,
        user_id: str | None = None,
        session_id: str | None = None,
        input: Any = None,
        metadata: dict | None = None,
        tags: list[str] | None = None,
        trace_id: str | None = None,
    ) -> AsyncTrace:
        """Create a trace and return a handle that can attach spans."""
        resolved_id = trace_id or generate_uuid()
        payload: dict[str, Any] = {
            "id": resolved_id,
            "name": name,
            "timestamp": _now_iso(),
        }
        if user_id is not None:
            payload["userId"] = user_id
        if session_id is not None:
            payload["sessionId"] = session_id
        if input is not None:
            payload["input"] = input
        if metadata:
            payload["metadata"] = metadata
        if tags:
            payload["tags"] = tags
        await self._post("/api/public/traces", payload)
        return AsyncTrace(client=self, trace_id=resolved_id, name=name)

    async def score(
        self,
        *,
        name: str,
        value: float,
        trace_id: str,
        id: str | None = None,
        comment: str | None = None,
        user_id: str | None = None,
        metadata: dict | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "id": id or generate_uuid(),
            "name": name,
            "value": value,
            "traceId": trace_id,
            "timestamp": _now_iso(),
            "source": "USER",
        }
        if comment:
            payload["comment"] = comment
        if user_id is not None:
            payload["userId"] = user_id
        if metadata:
            payload["metadata"] = metadata
        await self._post("/api/public/scores", payload)

    async def flush(self) -> None:
        """Flush any buffered payloads.

        The async client writes eagerly, so there is nothing buffered;
        the method exists to keep the call sites (and the SDK-compatible
        surface) unchanged.
        """
        self._pending.clear()

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    async def fetch_trace(self, trace_id: str) -> Any:
        """Fetch a trace and return an object with a ``.data.metadata``."""
        response = await self._client.get(
            f"{self.host}/api/public/traces/{trace_id}",
            headers=self._headers(),
        )
        response.raise_for_status()
        return _FetchedTrace(response.json())

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    async def _post(self, path: str, payload: dict[str, Any]) -> None:
        response = await self._client.post(
            f"{self.host}{path}",
            headers=self._headers(),
            json=payload,
        )
        response.raise_for_status()

    async def _put(self, path: str, payload: dict[str, Any]) -> None:
        response = await self._client.put(
            f"{self.host}{path}",
            headers=self._headers(),
            json=payload,
        )
        response.raise_for_status()

    async def create_span(
        self,
        *,
        trace_id: str,
        name: str,
        input: Any = None,
        output: Any = None,
        metadata: dict | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> str:
        span_id = generate_uuid()
        payload: dict[str, Any] = {
            "id": span_id,
            "traceId": trace_id,
            "name": name,
            "timestamp": start_time or _now_iso(),
        }
        if input is not None:
            payload["input"] = input
        if output is not None:
            payload["output"] = output
        if metadata:
            payload["metadata"] = metadata
        if end_time is not None:
            payload["endTime"] = end_time
        await self._post("/api/public/spans", payload)
        return span_id

    async def update_trace(self, trace_id: str, *, output: Any) -> None:
        await self._put(f"/api/public/traces/{trace_id}", {"output": output})


@dataclass(slots=True)
class _FetchedTrace:
    """Shim exposing the ``.data.metadata`` shape used by callers."""

    data: dict[str, Any]

    def __init__(self, payload: dict[str, Any]) -> None:
        self.data = payload


@dataclass(slots=True)
class AsyncTrace:
    """Handle to a created trace. Mirrors the SDK's ``trace`` object."""

    client: AsyncLangfuseClient
    trace_id: str
    name: str
    spans: list[dict[str, Any]] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.trace_id

    async def span(self, *, name: str, input: Any = None, output: Any = None) -> str:
        span_id = await self.client.create_span(
            trace_id=self.trace_id,
            name=name,
            input=input,
            output=output,
        )
        self.spans.append({"name": name, "id": span_id})
        return span_id

    async def update(self, *, output: Any) -> None:
        await self.client.update_trace(self.trace_id, output=output)


def _now_iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


@lru_cache
def get_langfuse_client() -> AsyncLangfuseClient | None:
    """Return the shared async Langfuse client, or ``None`` if disabled."""
    if not settings.langfuse_enabled:
        return None
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        logger.warning("LANGFUSE_ENABLED=true but keys are missing; skipping trace export")
        return None

    try:
        return AsyncLangfuseClient(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=settings.langfuse_host,
        )
    except Exception as exc:  # noqa: BLE001 - observability must never break the request path
        logger.warning(
            "LANGFUSE_INIT_FAILED | error_type=%s | error=%s",
            type(exc).__name__,
            str(exc),
        )
        return None


def _chunks_summary(chunks: list[Candidate]) -> list[dict[str, Any]]:
    return [
        {
            "chunk_id": chunk.chunk_id,
            "document_id": chunk.document_id,
            "title": chunk.title,
            "score": chunk.score,
            "retrieval_source": chunk.retrieval_source,
        }
        for chunk in chunks
    ]


class RetrieveObservability:
    """Async retrieval tracing. Every method is a coroutine."""

    def __init__(self, log_id: str) -> None:
        self.log_id = log_id
        self.trace_id: str | None = None
        self._trace: AsyncTrace | None = None
        self._langfuse: AsyncLangfuseClient | None = None

    async def start(
        self,
        *,
        tenant_id: str,
        kb_ids: list[str],
        user_id: str,
        raw_query: str,
        tier: str,
        mode: str,
        top_k: int,
    ) -> None:
        primary_kb_id = kb_ids[0] if kb_ids else ""
        try:
            langfuse = get_langfuse_client()
            if langfuse is None:
                return

            self._langfuse = langfuse
            trace = await langfuse.trace(
                name="rag_retrieve",
                user_id=user_id,
                input={
                    "query": raw_query,
                    "kb_id": primary_kb_id,
                    "kb_ids": kb_ids,
                    "tier": tier,
                    "mode": mode,
                    "top_k": top_k,
                },
                metadata={
                    "log_id": self.log_id,
                    "tenant_id": tenant_id,
                    "kb_id": primary_kb_id,
                    "kb_ids": kb_ids,
                    "user_id": user_id,
                    "tier": tier,
                    "mode": mode,
                },
            )
            self._trace = trace
            self.trace_id = trace.id
        except Exception as exc:  # noqa: BLE001 - observability must never break the request path
            logger.warning(
                "LANGFUSE_TRACE_START_FAILED | log_id=%s | error_type=%s | error=%s",
                self.log_id,
                type(exc).__name__,
                str(exc),
            )

    async def record_query_processing(
        self, query_processing: dict[str, Any] | None
    ) -> None:
        if self._trace is None:
            return
        try:
            payload = query_processing or {"enabled": False}
            await self._trace.span(
                name="query_processing",
                input={"stage": "query_processing"},
                output=payload,
            )
        except Exception as exc:  # noqa: BLE001 - observability must never break the request path
            logger.warning(
                "LANGFUSE_SPAN_FAILED | span=query_processing | log_id=%s | error=%s",
                self.log_id,
                str(exc),
            )

    async def record_retrieval(
        self, retrieval_metadata: dict[str, Any], *, latency_ms: int
    ) -> None:
        if self._trace is None:
            return
        try:
            await self._trace.span(
                name="retrieval",
                input={"stage": "retrieval"},
                output={**retrieval_metadata, "latency_ms": latency_ms},
            )
        except Exception as exc:  # noqa: BLE001 - observability must never break the request path
            logger.warning(
                "LANGFUSE_SPAN_FAILED | span=retrieval | log_id=%s | error=%s",
                self.log_id,
                str(exc),
            )

    async def record_rerank(self, rerank_metadata: dict[str, Any]) -> None:
        if self._trace is None:
            return
        try:
            await self._trace.span(
                name="rerank",
                input={"stage": "rerank"},
                output=rerank_metadata,
            )
        except Exception as exc:  # noqa: BLE001 - observability must never break the request path
            logger.warning(
                "LANGFUSE_SPAN_FAILED | span=rerank | log_id=%s | error=%s",
                self.log_id,
                str(exc),
            )

    async def finish(self, chunks: list[Candidate], *, latency_ms: int) -> None:
        try:
            if self._trace is not None:
                await self._trace.update(
                    output={
                        "returned_count": len(chunks),
                        "latency_ms": latency_ms,
                        "chunks": _chunks_summary(chunks),
                    }
                )
            if self._langfuse is not None:
                await self._langfuse.flush()
        except Exception as exc:  # noqa: BLE001 - observability must never break the request path
            logger.warning(
                "LANGFUSE_TRACE_FINISH_FAILED | log_id=%s | error_type=%s | error=%s",
                self.log_id,
                type(exc).__name__,
                str(exc),
            )


__all__ = [
    "AsyncLangfuseClient",
    "AsyncTrace",
    "RetrieveObservability",
    "get_langfuse_client",
]
