"""The three tiers are a declaration, not a bag of switches.

The refactor's whole claim is that a tier is *one* thing: a point on the
latency/quality curve. These tests assert the invariants that make that
claim true — that the numbers are internally consistent, that the cost
ladder is monotone, and that a stage policy is three-valued rather than
boolean.
"""

import pytest

from app.core.rag.tiers import (
    DEFAULT_TIER,
    TIERS,
    RetrievalTier,
    resolve_tier,
)


def test_the_three_tiers_are_speed_balanced_quality():
    assert set(TIERS) == {"speed", "balanced", "quality"}


def test_every_numeric_knob_belongs_to_exactly_one_stage():
    """The old contract had three widths that had to be kept in sync.

    They are derived from the stage declarations now, so they cannot
    disagree about what runs.
    """
    for tier in TIERS.values():
        # sparse_k exists iff the sparse branch runs.
        assert (tier.sparse_k is not None) is (tier.retrieval == "hybrid")
        # rerank_top_n exists iff the cross-encoder runs.
        assert (tier.rerank_top_n is not None) is (tier.rerank != "off")
        # The evidence budget exists iff the pack is built.
        assert (tier.evidence_max_items is not None) is (tier.evidence != "off")


def test_every_tier_returns_the_documented_top_k():
    assert {name: tier.top_k for name, tier in TIERS.items()} == {
        "speed": 5,
        "balanced": 5,
        "quality": 5,
    }


def test_the_cost_ladder_is_monotone():
    """0 model calls → 0–2 (gated) → 2 fixed.

    The ladder is the design argument: a client picks a tier by budget,
    so the budget must not jump around between tiers.
    """
    assert TIERS["speed"].uses_model_calls == 0
    # ``adaptive`` stages are counted as zero: they *may* not run.
    assert TIERS["balanced"].uses_model_calls == 0
    assert TIERS["quality"].uses_model_calls == 3

    assert TIERS["speed"].uses_model_calls <= TIERS["balanced"].uses_model_calls
    assert TIERS["balanced"].uses_model_calls <= TIERS["quality"].uses_model_calls

    # And so is the candidate width.
    assert TIERS["speed"].dense_k <= TIERS["balanced"].dense_k <= TIERS["quality"].dense_k


def test_speed_is_the_latency_floor():
    """One embedding, one ANN, no model call."""
    speed = TIERS["speed"]
    assert speed.retrieval == "vector"
    assert speed.rewrite == "off"
    assert speed.rerank == "off"
    assert speed.evidence == "off"


def test_balanced_delegates_both_model_stages_to_a_gate():
    """That delegation *is* the tier, not a missing setting."""
    balanced = TIERS["balanced"]
    assert balanced.rewrite == "adaptive"
    assert balanced.rerank == "adaptive"


def test_quality_pins_both_model_stages_on():
    quality = TIERS["quality"]
    assert quality.rewrite == "on"
    assert quality.rerank == "on"
    assert quality.evidence == "on"


def test_quality_has_the_widest_pool():
    assert TIERS["quality"].dense_k > TIERS["balanced"].dense_k


def test_the_default_tier_is_the_one_that_decides_for_the_user():
    assert DEFAULT_TIER == "balanced"
    assert resolve_tier(None) is TIERS["balanced"]


def test_a_tier_publishes_its_config_as_a_dict():
    payload = TIERS["quality"].as_dict()
    assert payload["tier"] == "quality"
    assert payload["retrieval"] == "hybrid"
    assert payload["rerank"] == "on"
    assert payload["top_k"] == 5


def test_a_tier_renders_its_params_for_the_debug_console():
    params = TIERS["speed"].params()
    assert any("单路稠密" in line for line in params)
    assert any("改写：关" in line for line in params)


def test_a_tier_rejects_an_inconsistent_declaration():
    """The invariants are enforced at declaration time, not at use time."""
    with pytest.raises(ValueError, match="sparse_k"):
        RetrievalTier(
            name="speed",
            label="x",
            summary="x",
            rewrite="off",
            retrieval="hybrid",
            dense_k=10,
            sparse_k=None,
            rerank="off",
            rerank_top_n=None,
            evidence="off",
            evidence_max_items=None,
            top_k=5,
        )

    with pytest.raises(ValueError, match="rerank_top_n"):
        RetrievalTier(
            name="speed",
            label="x",
            summary="x",
            rewrite="off",
            retrieval="vector",
            dense_k=10,
            sparse_k=None,
            rerank="on",
            rerank_top_n=None,
            evidence="off",
            evidence_max_items=None,
            top_k=5,
        )
