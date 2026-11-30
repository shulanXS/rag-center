"""The zero-cost gates of the ``balanced`` tier.

``balanced`` is the tier that decides *for* the user, so its decisions
must be explainable and free. Both gates here are pure functions over
data the pipeline already holds: no model call, no I/O, no clock.

Why a gate instead of a fixed configuration: a fixed ``balanced`` is
either a cheap ``speed`` with extra cost or an expensive ``quality``
without the budget. The gate makes the tier actually adaptive — it pays
for a stage only when the cheap signal says that stage will change the
answer.

The rewrite gate runs *before* recall, so it may only look at the query
text. The rerank gate runs *after* recall, so it looks at the pool the
fusion produced.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.core.rag.candidate import Candidate

# ---------------------------------------------------------------------------
# The thresholds
#
# All of them live here so that calibrating the gates is one edit, and so
# that a reader can see the whole decision surface at once. They are
# calibrated against the evaluation set, not guessed: see
# ``scripts/run_retrieval_eval.py``.
# ---------------------------------------------------------------------------

#: A query shorter than this carries too little lexical material to
#: retrieve well, so a rewrite is likely to add signal.
MIN_SELF_CONTAINED_CHARS = 6

#: The anaphora a query may contain. A query that refers to something
#: outside itself ("这个", "上面说的") cannot be retrieved verbatim: the
#: embedding has nothing to anchor on.
_ANAPHORA = re.compile(
    r"(它|他|她|这个|那个|这些|那些|该|此|上述|上面|前面|刚才|上次|之前提到|前面说的)"
)

#: Below this pool size there is nothing to reorder: the rerank can only
#: reorder what it is given, and it cannot create candidates.
MIN_POOL_FOR_RERANK = 5

#: The share of candidates that *both* recall branches returned. A low
#: share means the dense and the sparse branch disagree about what is
#: relevant — exactly the case a cross-encoder can arbitrate.
MIN_HYBRID_OVERLAP = 0.30

#: The relative gap between the best fused score and the k-th. A small
#: gap means the cheap rankers have no clear winner, so a cross-encoder
#: has room to change the order.
MIN_SCORE_GAP = 0.15


@dataclass(frozen=True, slots=True)
class GateDecision:
    """Whether a stage runs, and why.

    The reason is part of the outward metadata: a user who sees
    "balanced ran the rerank" must be able to see why, otherwise the
    tier is unpredictable in practice.
    """

    run: bool
    reason: str

    def as_dict(self) -> dict:
        return {"run": self.run, "reason": self.reason}


_CLOSED_OFF = GateDecision(False, "policy_off")
_OPEN_ON = GateDecision(True, "policy_on")


def decide_rewrite(query: str, *, policy: str) -> GateDecision:
    """Whether the query is rewritten before recall.

    ``off`` and ``on`` are the tier's own declaration; only ``adaptive``
    reaches the signal. A rewritten query is a different query, so this
    decision cannot be revisited later in the run.
    """
    if policy == "off":
        return _CLOSED_OFF
    if policy == "on":
        return _OPEN_ON

    text = query.strip()
    if len(text) < MIN_SELF_CONTAINED_CHARS:
        return GateDecision(True, "query_too_short")
    if _ANAPHORA.search(text):
        return GateDecision(True, "query_has_anaphora")
    return GateDecision(False, "query_self_contained")


def decide_rerank(candidates: list[Candidate], *, policy: str, top_k: int) -> GateDecision:
    """Whether the candidate pool is reranked by a cross-encoder.

    ``off`` and ``on`` are the tier's own declaration; only ``adaptive``
    reaches the signals. The pool must be the post-filter pool: the
    candidates the filter dropped cannot influence the answer.
    """
    if policy == "off":
        return _CLOSED_OFF
    if policy == "on":
        return _OPEN_ON

    pool = len(candidates)
    if pool < MIN_POOL_FOR_RERANK:
        return GateDecision(False, "pool_too_small")

    if _hybrid_overlap(candidates) < MIN_HYBRID_OVERLAP:
        return GateDecision(True, "branches_disagree")

    if _relative_score_gap(candidates, top_k) < MIN_SCORE_GAP:
        return GateDecision(True, "no_clear_winner")

    return GateDecision(False, "consensus")


def _hybrid_overlap(candidates: list[Candidate]) -> float:
    """The share of candidates that both recall branches found.

    The fusion already tags every candidate with its provenance
    (``retrieval_source``), so this is a count, not a computation.
    """
    if not candidates:
        return 0.0
    hybrid = sum(1 for candidate in candidates if candidate.retrieval_source == "hybrid")
    return hybrid / len(candidates)


def _relative_score_gap(candidates: list[Candidate], top_k: int) -> float:
    """How much the best candidate leads the k-th, relative to the best.

    The absolute gap is not comparable across runs: an RRF score is a
    sum of reciprocals and its scale depends on the pool width. The
    ratio is.
    """
    if len(candidates) < 2:
        return 1.0
    scores = sorted((candidate.score for candidate in candidates), reverse=True)
    best = scores[0]
    if best <= 0:
        return 0.0
    index = min(top_k, len(scores)) - 1
    return (best - scores[index]) / best


__all__ = [
    "GateDecision",
    "MIN_HYBRID_OVERLAP",
    "MIN_POOL_FOR_RERANK",
    "MIN_SCORE_GAP",
    "MIN_SELF_CONTAINED_CHARS",
    "decide_rerank",
    "decide_rewrite",
]
