"""The three retrieval tiers.

A tier is a **point on the latency/quality curve**, not a bag of
switches. The retrieval pipeline has exactly three stages — query
rewrite, recall, rerank — and a tier says what each stage does:

* ``speed`` runs dense recall only and spends no model call;
* ``balanced`` runs hybrid recall and lets a zero-cost gate decide
  whether the rewrite and the cross-encoder earn their latency;
* ``quality`` runs hybrid recall over a wide pool, always rewrites and
  always reranks.

The distinction between ``off``, ``on`` and ``adaptive`` is the whole
design: a stage policy is not a boolean, because "run it when it pays"
is a third behaviour that a boolean cannot express.

There used to be four retrieve profiles (``speed``, ``balanced``,
``quality``, ``custom``) plus a per-tenant plan that could veto any of
them. ``custom`` was a passthrough for fourteen fields, and the plan
was a billing artefact. Both are gone: an internal deployment has no
tiers of service, and a tier must mean exactly what it says.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

#: The tier names the API accepts.
TierName = Literal["speed", "balanced", "quality"]

#: What a pipeline stage does in a given tier.
#:
#: ``off`` never runs the stage, ``on`` always runs it, and
#: ``adaptive`` lets a zero-cost gate decide per request.
StagePolicy = Literal["off", "on", "adaptive"]

#: Which recall branches a tier runs. It mirrors the kernel's mode
#: names, so no translation layer is needed.
RetrievalMode = Literal["vector", "bm25", "hybrid"]

#: The default tier. ``balanced`` is the one that decides for the user,
#: so it is the only safe default.
DEFAULT_TIER: TierName = "balanced"

#: The stages an evaluation may force on or off. This is **not** a
#: product surface: the ablation baseline of the evaluation protocol
#: ("balanced with the gate off") is the only way to prove the gates
#: earn their latency, and it needs to pin a stage that the tier leaves
#: adaptive.
ABLATABLE_STAGES: tuple[str, ...] = ("rewrite", "rerank", "evidence")


@dataclass(frozen=True, slots=True)
class RetrievalTier:
    """One named point on the latency/quality curve.

    Every numeric knob belongs to exactly one stage, so two fields can
    no longer disagree about what runs (the old contract carried
    ``top_k``, ``vector_top_k`` and ``rerank_top_n`` independently, and
    keeping them mutually consistent was a manual obligation).
    """

    name: TierName
    label: str
    summary: str
    #: Stage 1 — whether the query is rewritten before recall.
    rewrite: StagePolicy
    #: Stage 2 — which recall branches run.
    retrieval: RetrievalMode
    #: The width of the dense branch.
    dense_k: int
    #: The width of the sparse branch. ``None`` iff ``retrieval`` is
    #: not ``hybrid``.
    sparse_k: int | None
    #: Stage 3 — whether the pool is reranked by a cross-encoder.
    rerank: StagePolicy
    #: How many candidates survive the rerank. ``None`` iff ``rerank``
    #: is ``off``.
    rerank_top_n: int | None
    #: Whether the run builds an evidence pack (one extra model call).
    evidence: StagePolicy
    #: How many evidence items the pack may hold. It belongs to the
    #: ``evidence`` stage, so it is ``None`` iff that stage is ``off``.
    evidence_max_items: int | None
    #: How many chunks the run returns.
    top_k: int

    def __post_init__(self) -> None:
        if (self.retrieval == "hybrid") != (self.sparse_k is not None):
            raise ValueError(
                f"tier {self.name}: sparse_k must be set iff retrieval is hybrid"
            )
        if (self.rerank == "off") != (self.rerank_top_n is None):
            raise ValueError(
                f"tier {self.name}: rerank_top_n must be set iff rerank is not off"
            )
        if (self.evidence == "off") != (self.evidence_max_items is None):
            raise ValueError(
                f"tier {self.name}: evidence_max_items must be set iff evidence is not off"
            )
        if self.dense_k < self.top_k:
            raise ValueError(
                f"tier {self.name}: the pool ({self.dense_k}) must be at least top_k ({self.top_k})"
            )

    @property
    def candidate_k(self) -> int:
        """The width of the candidate pool that feeds the fusion."""
        widths = [self.top_k, self.dense_k]
        if self.sparse_k:
            widths.append(self.sparse_k)
        return max(widths)

    @property
    def uses_model_calls(self) -> int:
        """The fixed model calls the tier spends, before any gate.

        ``adaptive`` stages are counted as zero because they may not
        run; the gate's actual spend is reported in the run metadata.
        """
        calls = 0
        if self.rewrite == "on":
            calls += 1
        if self.rerank == "on":
            calls += 1
        if self.evidence == "on":
            calls += 1
        return calls

    def as_dict(self) -> dict:
        """The machine-readable form the API publishes."""
        return {
            "tier": self.name,
            "retrieval": self.retrieval,
            "dense_k": self.dense_k,
            "sparse_k": self.sparse_k,
            "rewrite": self.rewrite,
            "rerank": self.rerank,
            "rerank_top_n": self.rerank_top_n,
            "evidence": self.evidence,
            "top_k": self.top_k,
        }

    def params(self) -> list[str]:
        """The human-readable lines the debug console shows."""
        lines = [f"召回：{_MODE_LABELS[self.retrieval]}"]
        if self.sparse_k is not None:
            lines.append(f"dense_k / sparse_k：{self.dense_k} / {self.sparse_k}")
            lines.append("融合：RRF")
        else:
            lines.append(f"dense_k：{self.dense_k}")
        lines.append(f"返回：Top{self.top_k}")
        lines.append(f"query 改写：{_POLICY_LABELS[self.rewrite]}")
        lines.append(
            "精排：关"
            if self.rerank == "off"
            else f"精排：{_POLICY_LABELS[self.rerank]}（Top{self.rerank_top_n}）"
        )
        return lines


_MODE_LABELS: dict[str, str] = {
    "vector": "单路稠密",
    "bm25": "单路稀疏",
    "hybrid": "稠密 + 稀疏",
}

_POLICY_LABELS: dict[str, str] = {
    "off": "关",
    "on": "开",
    "adaptive": "按需",
}


TIERS: dict[TierName, RetrievalTier] = {
    "speed": RetrievalTier(
        name="speed",
        label="极速",
        summary="单路稠密召回，不调用模型",
        rewrite="off",
        retrieval="vector",
        dense_k=10,
        sparse_k=None,
        rerank="off",
        rerank_top_n=None,
        evidence="off",
        evidence_max_items=None,
        top_k=5,
    ),
    "balanced": RetrievalTier(
        name="balanced",
        label="均衡",
        summary="混合召回，按需改写与精排",
        rewrite="adaptive",
        retrieval="hybrid",
        dense_k=10,
        sparse_k=10,
        rerank="adaptive",
        rerank_top_n=5,
        evidence="off",
        evidence_max_items=None,
        top_k=5,
    ),
    "quality": RetrievalTier(
        name="quality",
        label="高精度",
        summary="混合召回 + 改写 + cross-encoder 精排",
        rewrite="on",
        retrieval="hybrid",
        dense_k=20,
        sparse_k=20,
        rerank="on",
        rerank_top_n=5,
        evidence="on",
        evidence_max_items=10,
        top_k=5,
    ),
}


def resolve_tier(name: str | None) -> RetrievalTier:
    """The tier of a request, or the default one.

    An unknown name is a client error, not a silent fallback: running a
    different strategy than the one that was asked for is exactly the
    kind of silent substitution this module exists to remove.
    """
    from app.core.exceptions import AppError, ErrorCode

    if not name:
        return TIERS[DEFAULT_TIER]
    tier = TIERS.get(name)  # type: ignore[arg-type]
    if tier is None:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            msg=f"未知的检索档位：{name}",
            data={"tier": name, "allowed": sorted(TIERS)},
        )
    return tier


__all__ = [
    "DEFAULT_TIER",
    "TIERS",
    "RetrievalMode",
    "RetrievalTier",
    "StagePolicy",
    "TierName",
    "resolve_tier",
]
