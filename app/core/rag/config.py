"""The *technical* configuration of a retrieval run.

:class:`RetrievalConfig` is the projection of a
:class:`~app.core.rag.tiers.RetrievalTier` onto the fields the kernel
executes. Every field it has is **actually consumed**.

The two stage policies (``rewrite`` and ``rerank``) are three-valued,
not boolean: ``adaptive`` means "let the gate decide", and collapsing it
to a boolean here would lose the only thing that makes the ``balanced``
tier different from the other two. The gate resolves the policy into a
concrete decision at the moment the stage would run.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.rag.contracts import FIXED_RRF_K
from app.core.rag.tiers import RetrievalTier, StagePolicy


@dataclass(frozen=True, slots=True)
class RetrievalConfig:
    """The configuration the kernel actually executes."""

    mode: str = "vector"
    top_k: int = 5
    vector_top_k: int | None = None
    bm25_top_k: int | None = None
    rrf_k: int = FIXED_RRF_K
    rewrite: StagePolicy = "off"
    rerank: StagePolicy = "off"
    rerank_top_n: int | None = None

    def candidate_k(self) -> int:
        """The width of the candidate pool that feeds the fusion.

        A width that was never specified does not widen the pool: the
        deployment default applies to it inside the pass service, and
        the pool is at least as wide as ``top_k``.
        """
        widths = [self.top_k]
        if self.vector_top_k:
            widths.append(self.vector_top_k)
        if self.bm25_top_k:
            widths.append(self.bm25_top_k)
        return max(widths)

    @classmethod
    def from_tier(cls, tier: RetrievalTier) -> RetrievalConfig:
        """Project a tier onto the fields the kernel reads.

        This is the **only** translation from a product declaration to
        an executable configuration, so a tier cannot drift from what
        actually runs.
        """
        return cls(
            mode=tier.retrieval,
            top_k=tier.top_k,
            vector_top_k=tier.dense_k,
            bm25_top_k=tier.sparse_k,
            rewrite=tier.rewrite,
            rerank=tier.rerank,
            rerank_top_n=tier.rerank_top_n,
        )


__all__ = ["RetrievalConfig"]
