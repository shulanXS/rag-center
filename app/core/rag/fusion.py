"""The single fusion implementation.

There used to be two RRF implementations:

* ``HybridSearchService.fuse_by_rrf`` — vector × BM25 inside one
  retrieval pass, with ``rrf_k = 60``;
* ``ResearchCandidateFusionService.fuse`` — the merge of several passes
  and their context sources, with its *own* ``RRF_K = 60`` and its own
  de-duplication key.

They disagreed about the de-duplication key and about which RRF
constant was in effect (the Research side overrode the global value
with ``k = 10``), so the two paths could produce different rankings
from the same evidence.

This module has exactly two operations:

* :func:`fuse_within_pass` — vector × BM25 inside one pass;
* :class:`FusionAccumulator` — the incremental merge of several passes
  and their context sources.

Both use the same :data:`RRF_K` constant, and both operate on the
kernel's one candidate type.

The accumulator is *incremental* on purpose: the merged list is the
stable index space of the run. The decider refers to candidates by
their index, so the indexes must not move when a later wave adds more
candidates — otherwise the confirmation of an earlier wave would point
at the wrong candidate.
"""

from __future__ import annotations

from app.core.index_versions import DEFAULT_INDEX_VERSION
from app.core.logging import get_logger
from app.core.rag.candidate import Candidate
from app.utils.markdown_splitter import normalize_content

logger = get_logger(__name__)

#: The one and only RRF constant of the kernel.
#:
#: Both the within-pass fusion and the cross-pass accumulation use it.
#: The Research side used to override it with ``k = 10``; converging on
#: a single value is an intentional behaviour change.
RRF_K = 60


def fuse_within_pass(
    *,
    vector_chunks: list[Candidate],
    bm25_chunks: list[Candidate],
    rrf_k: int = RRF_K,
    top_n: int = 50,
) -> list[Candidate]:
    """Fuse the vector and the keyword branch of one retrieval pass.

    The two branches are ranked lists over the *same* corpus, so the
    fusion is a plain reciprocal-rank fusion over the chunk identity.
    """
    merged: dict[tuple[str, str], Candidate] = {}

    for rank, chunk in enumerate(vector_chunks, start=1):
        key = (chunk.kb_id, chunk.chunk_id)
        merged[key] = chunk.model_copy(
            update={
                "vector_score": chunk.score,
                "bm25_score": None,
                "vector_rank": rank,
                "bm25_rank": None,
            }
        )

    for rank, chunk in enumerate(bm25_chunks, start=1):
        key = (chunk.kb_id, chunk.chunk_id)
        existing = merged.get(key)
        if existing is None:
            merged[key] = chunk.model_copy(
                update={
                    "vector_score": None,
                    "bm25_score": chunk.bm25_score,
                    "vector_rank": None,
                    "bm25_rank": rank,
                }
            )
        else:
            updates: dict = {
                "bm25_score": chunk.bm25_score,
                "bm25_rank": rank,
            }
            for field in (
                "retrieval_text",
                "index_version",
                "section_id",
                "parent_section_id",
                "order_index",
            ):
                if getattr(existing, field) is None and getattr(chunk, field) is not None:
                    updates[field] = getattr(chunk, field)
            if not existing.metadata and chunk.metadata:
                updates["metadata"] = dict(chunk.metadata)
            merged[key] = existing.model_copy(update=updates)

    fused: list[Candidate] = []
    for chunk in merged.values():
        score = 0.0
        if chunk.vector_rank is not None:
            score += 1.0 / (rrf_k + chunk.vector_rank)
        if chunk.bm25_rank is not None:
            score += 1.0 / (rrf_k + chunk.bm25_rank)

        if chunk.vector_rank is not None and chunk.bm25_rank is not None:
            retrieval_source = "hybrid"
        elif chunk.vector_rank is not None:
            retrieval_source = "vector"
        else:
            retrieval_source = "bm25"

        fused.append(
            chunk.model_copy(
                update={"score": score, "retrieval_source": retrieval_source}
            )
        )

    fused.sort(
        key=lambda item: (
            -item.score,
            -int(item.retrieval_source == "hybrid"),
            min(
                rank
                for rank in (item.vector_rank, item.bm25_rank)
                if rank is not None
            ),
            item.kb_id,
            item.chunk_id,
        )
    )
    results = fused[:top_n]
    logger.info(
        "RRF_FUSION_SUCCESS | vector_count=%s | bm25_count=%s | fused_count=%s | "
        "rrf_k=%s | top_n=%s",
        len(vector_chunks),
        len(bm25_chunks),
        len(fused),
        rrf_k,
        top_n,
    )
    return results


class PassOccurrence:
    """The candidates one query produced in one pass."""

    __slots__ = ("aspect_ids", "candidates", "query_id", "round")

    def __init__(
        self,
        *,
        query_id: str,
        aspect_ids: list[str],
        round: int,
        candidates: list[Candidate],
    ) -> None:
        self.query_id = query_id
        self.aspect_ids = aspect_ids
        self.round = round
        self.candidates = candidates


class FusionAccumulator:
    """Accumulates the candidates of several passes.

    A chunk that several queries retrieved is merged into **one**
    candidate: its provenance (aspect ids, query ids, rounds) is the
    union of the occurrences, and its fusion score is the sum of the
    reciprocal ranks it earned.

    The selection is *fair*: every aspect is guaranteed a slot before
    the globally best candidates are added, so a high-frequency aspect
    cannot starve a low-frequency but necessary one.
    """

    def __init__(self) -> None:
        self.merged: list[Candidate] = []
        self._by_primary_key: dict[tuple[str, str, str], int] = {}
        self._by_content_key: dict[tuple[str, str, str], int] = {}
        self._contribution_keys: set[tuple[int, str]] = set()

    # ------------------------------------------------------------------

    def add(self, occurrence: PassOccurrence) -> None:
        """Add the candidates of one query."""
        for candidate in occurrence.candidates:
            self._merge(
                candidate=candidate,
                query_id=occurrence.query_id,
                aspect_ids=occurrence.aspect_ids,
                round=occurrence.round,
            )
            for context_candidate in _context_candidates(candidate):
                self._merge(
                    candidate=context_candidate,
                    query_id=occurrence.query_id,
                    aspect_ids=occurrence.aspect_ids,
                    round=occurrence.round,
                )

    def _merge(
        self,
        *,
        candidate: Candidate,
        query_id: str,
        aspect_ids: list[str],
        round: int,
    ) -> None:
        kb_id = candidate.kb_id
        index_version = candidate.index_version or DEFAULT_INDEX_VERSION
        chunk_id = candidate.chunk_id
        content = candidate.content
        primary_key = (kb_id, index_version, chunk_id)
        content_key = (kb_id, index_version, normalize_content(content))

        existing_index = self._by_primary_key.get(primary_key) if chunk_id else None
        if existing_index is None and content_key[2]:
            existing_index = self._by_content_key.get(content_key)

        if existing_index is None:
            candidate.aspect_ids = list(dict.fromkeys(aspect_ids))
            candidate.query_ids = [query_id] if query_id else []
            candidate.rounds = [round] if round else []
            candidate.best_rank = candidate.best_rank or 1
            self.merged.append(candidate)
            existing_index = len(self.merged) - 1
            if chunk_id:
                self._by_primary_key[primary_key] = existing_index
            if content_key[2]:
                self._by_content_key[content_key] = existing_index
        else:
            target = self.merged[existing_index]
            target.aspect_ids = list(dict.fromkeys([*target.aspect_ids, *aspect_ids]))
            target.query_ids = list(dict.fromkeys([*target.query_ids, query_id]))
            target.rounds = sorted({*target.rounds, round})
            rank = candidate.best_rank
            if rank is not None:
                target.best_rank = rank if target.best_rank is None else min(target.best_rank, rank)

        contribution_key = (existing_index, query_id)
        if contribution_key not in self._contribution_keys:
            rank = self.merged[existing_index].best_rank or 1
            self.merged[existing_index].fusion_score += 1.0 / (RRF_K + rank)
            self._contribution_keys.add(contribution_key)

    # ------------------------------------------------------------------

    def select(
        self,
        *,
        max_candidates: int,
        aspect_ids: list[str] | None = None,
    ) -> list[Candidate]:
        """The fair selection of the accumulated candidates."""
        return _fair_select(
            self.merged,
            aspect_ids=aspect_ids or [],
            max_candidates=max_candidates,
        )


def _context_candidates(candidate: Candidate) -> list[Candidate]:
    """The context sources of a candidate, as candidates of their own.

    A chunk that was expanded carries the sections and reference
    targets around it. Those are real evidence, so they are tracked
    separately: they have their own relation, their own anchor and
    their own rank.
    """
    context = candidate.context or {}
    sources = context.get("sources") or []
    if not sources:
        return []
    anchor_chunk_id = candidate.chunk_id
    produced: list[Candidate] = []
    for source in sources:
        relation = str(source.get("relation") or "")
        if relation == "anchor" or not source.get("content"):
            continue
        metadata = dict(source.get("metadata") or {})
        metadata["sources"] = [f"context:{relation}"]
        metadata["anchor_chunk_ids"] = [anchor_chunk_id]
        produced.append(
            Candidate(
                chunk_id=str(source.get("chunk_id") or ""),
                kb_id=candidate.kb_id,
                document_id=str(source.get("document_id") or candidate.document_id),
                index_version=candidate.index_version or DEFAULT_INDEX_VERSION,
                title=str(source.get("title") or candidate.title),
                content=str(source.get("content") or ""),
                retrieval_text=None,
                heading_path=candidate.heading_path,
                metadata=metadata,
                score=0.0,
                retrieval_source=f"context:{relation}",
                context_relation=relation,
                best_rank=candidate.best_rank,
            )
        )
    return produced


def _fair_select(
    candidates: list[Candidate],
    *,
    aspect_ids: list[str],
    max_candidates: int,
) -> list[Candidate]:
    if not candidates or max_candidates <= 0:
        return []
    ranked = sorted(
        enumerate(candidates),
        key=lambda item: (-item[1].fusion_score, item[1].best_rank or 10**9, item[0]),
    )
    per_aspect = {
        aspect_id: [item for _, item in ranked if aspect_id in item.aspect_ids]
        for aspect_id in aspect_ids
    }
    selected: list[Candidate] = []
    selected_keys: set[tuple[str, str, str]] = set()

    def add(candidate: Candidate) -> None:
        key = (
            candidate.kb_id,
            candidate.index_version,
            candidate.chunk_id or candidate.content,
        )
        if key not in selected_keys and len(selected) < max_candidates:
            selected.append(candidate)
            selected_keys.add(key)

    for target_count in (1, 2):
        for aspect_id in aspect_ids:
            options = per_aspect.get(aspect_id) or []
            if len(options) >= target_count:
                add(options[target_count - 1])
    for _, candidate in ranked:
        if len(candidate.aspect_ids) > 1:
            add(candidate)
    for _, candidate in ranked:
        add(candidate)
    return selected


__all__ = [
    "RRF_K",
    "FusionAccumulator",
    "PassOccurrence",
    "fuse_within_pass",
]
