"""The compiled specification of a retrieve request.

The three tiers are the whole configuration input. A request picks one
and may not configure the pipeline behind it: there are no option
objects left to disagree with the tier, and the tier itself is a single
declaration (``app/core/rag/tiers.py``) rather than a bag of switches.

These tests assert that mapping — and that the *only* thing a request
can override is the evaluation-only ablation pin.
"""

import pytest

from app.core.exceptions import AppError, ErrorCode
from app.core.rag.config import RetrievalConfig
from app.core.rag.spec import RunSpecBuilder
from app.core.rag.tiers import TIERS
from app.schemas.rag import RetrievalAblation, RetrieveRequest, parse_ablation_header


def _builder() -> RunSpecBuilder:
    return RunSpecBuilder(tenant_id="tenant-1")


def _request(**kwargs) -> RetrieveRequest:
    return RetrieveRequest(kb_id="kb-a", user_id="user", query="test", **kwargs)


def test_multi_kb_retrieve_beyond_the_deployment_limit_is_rejected(monkeypatch):
    """The multi-KB budget is a deployment limit, not a plan field."""
    monkeypatch.setattr("app.schemas.rag.settings.multi_kb_max", 2)
    with pytest.raises(ValueError, match="kb_ids 数量不能超过 2"):
        RetrieveRequest(
            kb_ids=["kb-a", "kb-b", "kb-c"],
            user_id="user",
            query="test",
        )


def test_multi_kb_retrieve_within_the_deployment_limit_is_allowed(monkeypatch):
    monkeypatch.setattr("app.core.rag.spec.settings.multi_kb_max", 3)
    request = RetrieveRequest(
        kb_ids=["kb-a", "kb-b", "kb-c"],
        user_id="user",
        query="test",
        tier="balanced",
    )
    resolution = _builder().resolve_retrieve(request)
    assert resolution.request.kb_ids == ["kb-a", "kb-b", "kb-c"]
    assert resolution.retrieval.kb_count == 3


@pytest.mark.parametrize("tier", ["speed", "balanced", "quality"])
def test_a_tier_resolves_to_its_own_declaration(tier):
    """The config is a projection of the tier — never a second source."""
    declaration = TIERS[tier]
    resolution = _builder().resolve_retrieve(_request(tier=tier))
    config = resolution.spec.config

    assert config == RetrievalConfig.from_tier(declaration)
    assert config.mode == declaration.retrieval
    assert config.top_k == declaration.top_k
    assert config.vector_top_k == declaration.dense_k
    assert config.bm25_top_k == declaration.sparse_k
    assert config.rewrite == declaration.rewrite
    assert config.rerank == declaration.rerank
    assert config.rerank_top_n == declaration.rerank_top_n


def test_the_metadata_reports_the_resolved_stages():
    resolution = _builder().resolve_retrieve(_request(tier="quality"))
    retrieval = resolution.retrieval

    assert retrieval.tier == "quality"
    assert retrieval.mode == "hybrid"
    assert retrieval.dense_k == 20
    assert retrieval.sparse_k == 20
    assert retrieval.rewrite_policy == "on"
    assert retrieval.rerank_policy == "on"
    assert retrieval.evidence_policy == "on"


def test_the_tier_is_required_to_be_one_of_the_three():
    with pytest.raises(Exception):
        RetrieveRequest(kb_id="kb-a", user_id="user", query="test", tier="custom")


def test_an_unknown_tier_is_a_client_error_not_a_fallback():
    """Running a different strategy than the one asked for is a bug.

    A silent fallback would make the tiers untestable: the client would
    think it measured ``quality`` and the server would have run
    ``balanced``.
    """
    from app.core.rag.tiers import resolve_tier

    with pytest.raises(AppError) as exc_info:
        resolve_tier("turbo")
    assert exc_info.value.code == ErrorCode.PARAM_ERROR.code
    assert exc_info.value.data["tier"] == "turbo"


def test_the_rrf_constant_is_fixed_by_the_server():
    """A run's fusion must not depend on who asked."""
    resolution = _builder().resolve_retrieve(_request(tier="balanced"))
    assert resolution.spec.config.rrf_k == 60


def test_the_configured_width_is_the_width_that_runs(monkeypatch):
    """No deployment default may widen a width the tier declared.

    ``hybrid_*_top_k`` is the fallback for a width that was never
    specified — the tier always specifies one.
    """
    monkeypatch.setattr("app.core.rag.spec.settings.hybrid_vector_top_k", 20)
    monkeypatch.setattr("app.core.rag.spec.settings.hybrid_bm25_top_k", 20)

    resolution = _builder().resolve_retrieve(_request(tier="speed"))

    assert resolution.spec.config.vector_top_k == 10
    assert resolution.spec.config.bm25_top_k is None
    assert resolution.spec.config.candidate_k() == 10


def test_the_request_can_no_longer_carry_advanced_options():
    """The four option objects existed only for the ``custom`` tier."""
    for field in (
        "top_k",
        "retrieval_options",
        "rerank_options",
        "evidence_options",
        "query_options",
        "profile",
    ):
        with pytest.raises(Exception):
            _request(**{field: 1})


# ---------------------------------------------------------------------------
# The ablation pin
#
# It is the only thing a request may override, and it exists because the
# evaluation protocol must be able to compare a tier against itself.
# ---------------------------------------------------------------------------


def _ablation(**kwargs) -> RetrievalAblation:
    return RetrievalAblation(**kwargs)


def test_ablation_closes_the_adaptive_stages_of_balanced():
    resolution = _builder().resolve_retrieve(
        _request(tier="balanced"),
        ablation=_ablation(rewrite=False, rerank=False),
    )
    config = resolution.spec.config

    assert config.rewrite == "off"
    assert config.rerank == "off"


def test_ablation_opens_the_adaptive_stages_of_balanced():
    resolution = _builder().resolve_retrieve(
        _request(tier="balanced"),
        ablation=_ablation(rewrite=True, rerank=True),
    )
    config = resolution.spec.config

    assert config.rewrite == "on"
    assert config.rerank == "on"


def test_ablation_can_close_a_declared_stage():
    resolution = _builder().resolve_retrieve(
        _request(tier="quality"),
        ablation=_ablation(rerank=False),
    )
    assert resolution.spec.config.rerank == "off"
    assert resolution.retrieval.rerank_policy == "off"


def test_ablation_cannot_change_the_recall_strategy():
    """A pin may force the stages around recall, never the recall itself.

    Otherwise an ablation group would be a fourth configuration language,
    and a "balanced" run could quietly become a single-branch one.
    """
    resolution = _builder().resolve_retrieve(
        _request(tier="balanced"),
        ablation=_ablation(evidence=False),
    )
    assert resolution.spec.config.mode == "hybrid"
    assert resolution.spec.config.vector_top_k == TIERS["balanced"].dense_k
    assert resolution.spec.config.bm25_top_k == TIERS["balanced"].sparse_k


def test_ablation_pool_k_only_widens_the_returned_pool():
    resolution = _builder().resolve_retrieve(
        _request(tier="quality"), ablation=_ablation(pool_k=10)
    )
    assert resolution.spec.config.top_k == 10
    assert resolution.spec.config.vector_top_k == TIERS["quality"].dense_k


def test_ablation_pool_k_cannot_narrow_below_the_tier():
    with pytest.raises(AppError) as exc_info:
        _builder().resolve_retrieve(
            _request(tier="quality"), ablation=_ablation(pool_k=2)
        )
    assert exc_info.value.code == ErrorCode.PARAM_ERROR.code


def test_ablation_cannot_open_the_evidence_stage_of_speed():
    resolution = _builder().resolve_retrieve(
        _request(tier="speed"),
        ablation=_ablation(evidence=False),
    )
    assert resolution.spec.evidence_enabled is False


def test_ablation_cannot_open_a_stage_the_tier_declares_off():
    """The floor rule, enforced.

    A pin that may open a stage the tier declares ``off`` would make
    the tier meaningless: a "speed" run could quietly become a
    "quality" one, and the whole point of the three tiers is that a
    tier means exactly what it says.
    """
    with pytest.raises(AppError) as exc_info:
        _builder().resolve_retrieve(
            _request(tier="speed"),
            ablation=_ablation(rerank=True, rewrite=True, evidence=True),
        )
    assert exc_info.value.code == ErrorCode.PARAM_ERROR.code


def test_a_request_cannot_carry_the_ablation_pin():
    """The pin is not a request field, so a product client cannot use it.

    It travels in the evaluation-only header; the body of a retrieve
    request is exactly "which tier, which scope, which query".
    """
    with pytest.raises(Exception):
        _request(tier="speed", ablate={"rerank": True})


def test_the_ablation_header_is_parsed_into_a_pin():
    parsed = parse_ablation_header('{"rewrite": false, "rerank": false}')

    assert parsed is not None
    assert parsed.rewrite is False
    assert parsed.rerank is False


def test_an_absent_ablation_header_means_no_pin():
    assert parse_ablation_header(None) is None
    assert parse_ablation_header("  ") is None


def test_a_malformed_ablation_header_is_an_error():
    """A harness that believes it pinned a stage and did not would report
    a comparison that never happened."""
    with pytest.raises(ValueError):
        parse_ablation_header("{not json")
    with pytest.raises(ValueError):
        parse_ablation_header('{"rerank": "maybe"}')


# ---------------------------------------------------------------------------
# The dead fields of the spec
#
# The spec used to carry six fields that nothing read: the index
# versions (the scope resolver owns them), the synonym switch (the
# knowledge base owns it), and the round/candidate bounds (they belong
# to the *kernel request*, not to the compiled product configuration).
# They are removed, and this test is the receipt.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        "index_versions",
        "schema_versions",
        "synonym_enabled",
        "max_rounds",
        "max_candidates",
    ],
)
def test_the_spec_carries_no_dead_field(field):
    """A field nobody reads is a second source of truth waiting to drift."""
    assert not hasattr(RunSpecBuilder().resolve_retrieve(_request()).spec, field)
