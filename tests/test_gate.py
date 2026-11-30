"""The zero-cost gates of the ``balanced`` tier.

An ``adaptive`` stage is only defensible if its decision is free,
explainable and measurable. These tests pin the three properties: the
gates are pure functions, they return a reason, and they fire in the
cases where the cheap signal says the expensive stage would change the
answer.
"""

from app.core.rag.candidate import Candidate
from app.core.rag.gate import (
    MIN_HYBRID_OVERLAP,
    MIN_POOL_FOR_RERANK,
    MIN_SCORE_GAP,
    MIN_SELF_CONTAINED_CHARS,
    decide_rerank,
    decide_rewrite,
)


def _candidate(
    chunk_id: str,
    *,
    score: float = 1.0,
    source: str = "hybrid",
) -> Candidate:
    return Candidate(chunk_id=chunk_id, content=chunk_id, score=score, retrieval_source=source)


def _pool(size: int, *, source: str = "hybrid", scores: list[float] | None = None) -> list[Candidate]:
    return [
        _candidate(
            f"c{index}",
            score=(scores[index] if scores else 1.0 - index * 0.01),
            source=source,
        )
        for index in range(size)
    ]


# ---------------------------------------------------------------------------
# The policy is the tier's declaration
# ---------------------------------------------------------------------------


def test_off_never_runs_the_stage():
    assert decide_rewrite("这个怎么处理", policy="off").run is False
    assert decide_rewrite("这个怎么处理", policy="off").reason == "policy_off"
    assert decide_rerank(_pool(20), policy="off", top_k=5).run is False


def test_on_always_runs_the_stage():
    """``on`` does not consult the signal at all."""
    assert decide_rewrite("退款多久到账", policy="on").run is True
    assert decide_rewrite("退款多久到账", policy="on").reason == "policy_on"
    assert decide_rerank(_pool(20), policy="on", top_k=5).run is True


# ---------------------------------------------------------------------------
# The rewrite gate
# ---------------------------------------------------------------------------


def test_a_self_contained_query_skips_the_rewrite():
    decision = decide_rewrite("现货订单付款后多久发货", policy="adaptive")
    assert decision.run is False
    assert decision.reason == "query_self_contained"


def test_a_query_with_anaphora_is_rewritten():
    """The embedding has nothing to anchor on when the query refers out."""
    decision = decide_rewrite("这个要怎么处理", policy="adaptive")
    assert decision.run is True
    assert decision.reason == "query_has_anaphora"


def test_a_very_short_query_is_rewritten():
    decision = decide_rewrite("退款", policy="adaptive")
    assert decision.run is True
    assert decision.reason == "query_too_short"
    assert len("退款") < MIN_SELF_CONTAINED_CHARS


# ---------------------------------------------------------------------------
# The rerank gate
# ---------------------------------------------------------------------------


def test_a_pool_too_small_to_reorder_skips_the_rerank():
    """The cross-encoder reorders what it is given; it cannot create."""
    decision = decide_rerank(_pool(MIN_POOL_FOR_RERANK - 1), policy="adaptive", top_k=5)
    assert decision.run is False
    assert decision.reason == "pool_too_small"


def test_disagreeing_branches_open_the_rerank():
    """Neither branch found most of the pool: they disagree about relevance.

    That is exactly the case a cross-encoder can arbitrate, and exactly
    the case a fixed pipeline gets wrong.
    """
    pool = _pool(10)
    # Fewer than the threshold share came from both branches.
    for candidate in pool[:8]:
        candidate.retrieval_source = "vector"
    decision = decide_rerank(pool, policy="adaptive", top_k=5)
    assert decision.run is True
    assert decision.reason == "branches_disagree"


def test_a_flat_score_distribution_opens_the_rerank():
    """No clear winner: the cheap rankers are guessing, so let it arbitrate."""
    pool = _pool(10, scores=[1.0] * 10)
    decision = decide_rerank(pool, policy="adaptive", top_k=5)
    assert decision.run is True
    assert decision.reason == "no_clear_winner"


def test_agreement_closes_the_rerank():
    """Both branches agree *and* the leader is clear: the pool is settled."""
    scores = [1.0, 0.5, 0.4, 0.3, 0.2, 0.1, 0.05, 0.04, 0.03, 0.02]
    decision = decide_rerank(_pool(10, scores=scores), policy="adaptive", top_k=5)
    assert decision.run is False
    assert decision.reason == "consensus"


def test_every_decision_carries_a_reason():
    """A tier is only predictable if the client can see why it acted."""
    for policy in ("off", "on", "adaptive"):
        for decision in (
            decide_rewrite("退款多久到账", policy=policy),
            decide_rerank(_pool(10), policy=policy, top_k=5),
        ):
            assert decision.reason
            assert decision.as_dict() == {"run": decision.run, "reason": decision.reason}


def test_the_gate_does_not_mutate_the_pool():
    """The gate is a pure function over data the pipeline already holds."""
    pool = _pool(10, scores=[1.0] * 10)
    before = [(c.chunk_id, c.score, c.retrieval_source) for c in pool]
    decide_rerank(pool, policy="adaptive", top_k=5)
    assert [(c.chunk_id, c.score, c.retrieval_source) for c in pool] == before


def test_the_thresholds_are_the_documented_ones():
    assert MIN_POOL_FOR_RERANK == 5
    assert MIN_HYBRID_OVERLAP == 0.30
    assert MIN_SCORE_GAP == 0.15
