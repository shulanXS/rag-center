import json
from pathlib import Path

import pytest

from app.core.rag.tiers import TIERS
from eval.core.experiment import ExperimentValidationError, load_experiment
from eval.core.models import ExperimentConfig

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXPERIMENT_PATH = PROJECT_ROOT / "eval" / "experiments" / "query_rewrite.json"
HYBRID_EXPERIMENT_PATH = PROJECT_ROOT / "eval" / "experiments" / "hybrid_search.json"
RERANK_EXPERIMENT_PATH = PROJECT_ROOT / "eval" / "experiments" / "rerank_upgrade.json"
RERANK_V2_EXPERIMENT_PATH = (
    PROJECT_ROOT / "eval" / "experiments" / "rerank_upgrade_v2.json"
)
RERANK_EFFECT_V2_EXPERIMENT_PATH = (
    PROJECT_ROOT / "eval" / "experiments" / "rerank_effect_v2.json"
)
CONTEXT_GRAPH_EXPERIMENT_PATH = (
    PROJECT_ROOT / "eval" / "experiments" / "context_graph_upgrade.json"
)
GATE_EFFECT_EXPERIMENT_PATH = (
    PROJECT_ROOT / "eval" / "experiments" / "ablation_balanced_gate.json"
)


def _experiment_payload() -> dict:
    return json.loads(EXPERIMENT_PATH.read_text(encoding="utf-8"))


def test_query_rewrite_experiment_pins_one_stage_of_one_tier():
    """The rewrite is a stage of the ``quality`` tier, so the experiment
    pins it instead of carrying a query-options dictionary."""
    experiment = load_experiment(EXPERIMENT_PATH, project_root=PROJECT_ROOT)

    assert experiment.changed_fields == ["ablate.rewrite"]
    assert experiment.baseline.tier == experiment.candidate.tier == "quality"
    assert experiment.baseline.ablate["rewrite"] is False
    assert experiment.candidate.ablate.get("rewrite") is None
    assert TIERS[experiment.candidate.tier].rewrite == "on"


def test_hybrid_experiment_compares_speed_against_balanced_recall():
    experiment = load_experiment(HYBRID_EXPERIMENT_PATH, project_root=PROJECT_ROOT)

    assert experiment.baseline.tier == "speed"
    assert experiment.candidate.tier == "balanced"
    assert TIERS["speed"].retrieval == "vector"
    assert TIERS["balanced"].retrieval == "hybrid"
    # The gates are pinned closed, so the comparison is about recall only
    # and not about whether a gate happened to open.
    assert experiment.candidate.ablate["rewrite"] is False
    assert experiment.candidate.ablate["rerank"] is False
    assert experiment.changed_fields == ["tier", "ablate.rewrite", "ablate.rerank"]


def test_rerank_experiment_freezes_shared_top20_and_final_top10():
    experiment = load_experiment(RERANK_EXPERIMENT_PATH, project_root=PROJECT_ROOT)

    assert experiment.changed_fields == ["rerank_provider"]
    assert experiment.shared_candidate_top_k == 20
    assert experiment.baseline.rerank_provider == "llm"
    assert experiment.candidate.rerank_provider == "qwen3"
    assert experiment.baseline.top_k == experiment.candidate.top_k == 10
    # The server-side rerank is closed for both: the harness ranks the
    # same pool itself, which is the only way the comparison attributes
    # a difference to the provider.
    for group in (experiment.baseline, experiment.candidate):
        assert TIERS[group.tier].retrieval == "hybrid"
        assert group.ablate["rerank"] is False
        assert group.ablate["rewrite"] is False


def test_v2_rerank_experiment_uses_v2_for_both_groups():
    experiment = load_experiment(RERANK_V2_EXPERIMENT_PATH, project_root=PROJECT_ROOT)

    assert experiment.changed_fields == ["rerank_provider"]
    assert experiment.shared_candidate_top_k == 20
    assert experiment.baseline.index_version == "v2"
    assert experiment.candidate.index_version == "v2"
    assert experiment.baseline.rerank_provider == "llm"
    assert experiment.candidate.rerank_provider == "qwen3"
    assert experiment.baseline.top_k == experiment.candidate.top_k == 10


def test_v2_rerank_effect_experiment_compares_rrf_with_qwen3():
    experiment = load_experiment(
        RERANK_EFFECT_V2_EXPERIMENT_PATH,
        project_root=PROJECT_ROOT,
    )

    assert experiment.changed_fields == ["rerank_provider"]
    assert experiment.shared_candidate_top_k == 20
    assert experiment.baseline.rerank_provider == "noop"
    assert experiment.candidate.rerank_provider == "qwen3"
    assert experiment.baseline.index_version == experiment.candidate.index_version == "v2"


def test_context_graph_experiment_compares_v1_and_v2_without_rerank():
    experiment = load_experiment(CONTEXT_GRAPH_EXPERIMENT_PATH, project_root=PROJECT_ROOT)

    assert experiment.changed_fields == ["index_version"]
    assert experiment.baseline.index_version == "v1"
    assert experiment.candidate.index_version == "v2"
    assert experiment.baseline.top_k == experiment.candidate.top_k == 10
    for group in (experiment.baseline, experiment.candidate):
        assert group.ablate["rerank"] is False
        assert group.ablate["rewrite"] is False
        assert group.ablate["evidence"] is False


def test_gate_experiment_leaves_the_gates_open_only_for_the_candidate():
    """The only experiment that can show the gates earn their latency.

    The baseline is the tier with both adaptive stages pinned closed —
    a fixed hybrid. The candidate leaves them to the gate.
    """
    experiment = load_experiment(GATE_EFFECT_EXPERIMENT_PATH, project_root=PROJECT_ROOT)

    assert experiment.baseline.tier == experiment.candidate.tier == "balanced"
    assert experiment.changed_fields == ["ablate.rewrite", "ablate.rerank"]
    assert experiment.baseline.ablate["rewrite"] is False
    assert experiment.baseline.ablate["rerank"] is False
    assert experiment.candidate.ablate.get("rewrite") is None
    assert experiment.candidate.ablate.get("rerank") is None
    assert TIERS["balanced"].rewrite == "adaptive"
    assert TIERS["balanced"].rerank == "adaptive"


def test_undeclared_group_difference_is_rejected():
    payload = _experiment_payload()
    payload["candidate"]["return_k"] = 8

    with pytest.raises(ValueError, match="未声明差异"):
        ExperimentConfig.model_validate(payload)


def test_declared_but_unchanged_field_is_rejected():
    payload = _experiment_payload()
    payload["candidate"]["ablate"]["rewrite"] = False

    with pytest.raises(ValueError, match="实际没有变化"):
        ExperimentConfig.model_validate(payload)


def test_extra_experiment_group_is_rejected():
    payload = _experiment_payload()
    payload["third_group"] = payload["candidate"]

    with pytest.raises(ValueError, match="Extra inputs"):
        ExperimentConfig.model_validate(payload)


def test_unknown_suite_is_rejected(tmp_path: Path):
    payload = _experiment_payload()
    payload["suite"] = "missing"
    path = tmp_path / "experiment.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ExperimentValidationError, match="不存在于数据集"):
        load_experiment(path, project_root=PROJECT_ROOT)


def test_a_group_cannot_declare_its_own_retrieval_configuration():
    """A group names a tier; it does not re-specify the pipeline.

    The harness used to hold a hand-maintained copy of the product
    configuration, which is how it drifted from it.
    """
    payload = _experiment_payload()
    payload["baseline"]["retrieval_options"] = {"mode": "hybrid"}

    with pytest.raises(ValueError, match="Extra inputs"):
        ExperimentConfig.model_validate(payload)


def test_a_group_cannot_name_an_unknown_tier():
    payload = _experiment_payload()
    payload["baseline"]["tier"] = "custom"

    with pytest.raises(ValueError):
        ExperimentConfig.model_validate(payload)
