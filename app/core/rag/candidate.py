"""The one and only candidate type of the kernel.

Before the rebuild a candidate travelled through the pipeline in four
different shapes: the bare ``dict`` the vector/keyword stores returned,
the ``RetrievedChunk`` the kernel used, the ``ResearchCandidate`` the
Research path projected, and the ``_PackCandidate`` the evidence
orchestration built. Every conversion between them was a place where a
field could be silently dropped.

:class:`Candidate` is the single type. It carries three kinds of
information at once:

* the **payload** of the chunk (text, metadata, context),
* the **ranking** information of the retrieval pass
  (vector/bm25 scores and ranks, the fused score),
* the **provenance** (which aspects, queries and rounds contributed
  it), which is what makes the evidence traceable.

The providers speak this type too, so the ``dict`` → ``Candidate``
conversion happens exactly once: at the boundary where a store row
becomes a candidate.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.core.index_versions import DEFAULT_INDEX_VERSION


class Candidate(BaseModel):
    """A retrieved chunk, with its ranking and its provenance."""

    # ---- identity ----------------------------------------------------
    chunk_id: str
    kb_id: str = ""
    document_id: str = ""
    index_version: str = DEFAULT_INDEX_VERSION
    kb_name: str | None = None

    # ---- payload ------------------------------------------------------
    title: str = ""
    content: str = ""
    retrieval_text: str | None = None
    heading_path: str | None = None
    section_id: str | None = None
    parent_section_id: str | None = None
    order_index: int | None = None
    metadata: dict = Field(default_factory=dict)
    context: dict | None = None

    # ---- ranking ------------------------------------------------------
    score: float = 0.0
    vector_score: float | None = None
    bm25_score: float | None = None
    vector_rank: int | None = None
    bm25_rank: int | None = None
    rerank_score: float | None = None
    retrieval_source: str = "retrieval"

    # ---- provenance ---------------------------------------------------
    aspect_ids: list[str] = Field(default_factory=list)
    query_ids: list[str] = Field(default_factory=list)
    rounds: list[int] = Field(default_factory=list)
    best_rank: int | None = None
    fusion_score: float = 0.0
    context_relation: str | None = None
    candidate_id: str = ""

    # ---- constructors -------------------------------------------------

    @classmethod
    def from_payload(
        cls,
        payload: dict[str, Any],
        *,
        query_id: str | None = None,
        aspect_ids: list[str] | None = None,
        round: int = 1,
        rank: int | None = None,
        context_relation: str | None = None,
    ) -> Candidate:
        """Build a candidate from a raw store payload.

        This is the **only** place where a plain dictionary becomes a
        candidate. Every provider that speaks the kernel's type builds
        its candidates here.
        """
        metadata = dict(payload.get("metadata") or {})
        content = str(payload.get("content") or "")
        return cls(
            chunk_id=str(payload.get("chunk_id") or ""),
            kb_id=str(payload.get("kb_id") or ""),
            document_id=str(payload.get("document_id") or ""),
            index_version=str(payload.get("index_version") or DEFAULT_INDEX_VERSION),
            kb_name=payload.get("kb_name"),
            title=str(payload.get("title") or ""),
            content=content,
            retrieval_text=payload.get("retrieval_text"),
            heading_path=_heading_path(metadata),
            section_id=payload.get("section_id"),
            parent_section_id=payload.get("parent_section_id"),
            order_index=payload.get("order_index"),
            metadata=metadata,
            score=float(payload.get("score") or 0.0),
            vector_score=payload.get("vector_score"),
            bm25_score=payload.get("bm25_score"),
            vector_rank=payload.get("vector_rank"),
            bm25_rank=payload.get("bm25_rank"),
            rerank_score=payload.get("rerank_score"),
            retrieval_source=str(payload.get("retrieval_source") or "retrieval"),
            context=payload.get("context"),
            aspect_ids=list(aspect_ids or []),
            query_ids=[query_id] if query_id else [],
            rounds=[round] if round else [],
            best_rank=rank,
            context_relation=context_relation,
        )

    # ---- projections -------------------------------------------------

    def evidence_text(self) -> str:
        """The text a model is allowed to read for this candidate."""
        return self.retrieval_text or self.content

    @property
    def source(self) -> str:
        """The retrieval source of the candidate.

        It is an alias of :attr:`retrieval_source` so the candidate
        satisfies the ``source`` field of the outward research
        candidate: the kernel's candidate is a superset of it.
        """
        return self.retrieval_source


def _heading_path(metadata: dict[str, Any]) -> str | None:
    value = metadata.get("heading_path")
    if isinstance(value, list):
        joined = " > ".join(str(item) for item in value)
        return joined or None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


__all__ = ["Candidate"]
