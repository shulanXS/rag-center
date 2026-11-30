import json
import sys

import pytest

from eval.core.report import paired_primary_interval
from scripts.run_eval import _exit_code, main


def test_bootstrap_pairs_by_case_and_accounts_for_missing_scores():
    def row(name, score):
        return {"case_id": name, "context_recall": score}

    baseline = [row("a", 0), row("b", 0.5), row("c", 1), row("d", 0)]
    candidate = [row("b", 0.75), row("a", 0.25), row("d", None)]
    result = paired_primary_interval(baseline, candidate, "context_recall")
    assert result["n"] == 2
    assert result["excluded_case_ids"] == ["c", "d"]
    assert result["mean_delta"] == 0.25
    assert result["ci95"] == [0.25, 0.25]
    assert paired_primary_interval(baseline[::-1], candidate, "context_recall") == result
    assert paired_primary_interval(baseline[:1], candidate, "context_recall")["ci95"] is None
    with pytest.raises(ValueError, match="duplicate case_id"):
        paired_primary_interval(baseline * 2, candidate, "context_recall")


@pytest.mark.parametrize(
    "verdict,strict,expected",
    [("regressed", True, 3), ("regressed", False, 0), ("evaluation_failed", True, 2),
     ("evaluation_failed", False, 2), ("no_clear_gain", True, 0)],
)
def test_cli_exit_code(verdict, strict, expected):
    assert _exit_code(verdict, strict) == expected


@pytest.mark.parametrize("verdict,code", [("regressed", 3), ("effective", 0), ("unknown", 1)])
def test_check_archived_run_without_model_or_experiment_snapshot(tmp_path, monkeypatch, verdict, code):
    artifact = tmp_path / "comparison.json"
    original = json.dumps({"verdict": verdict})
    artifact.write_text(original)
    monkeypatch.setattr(sys, "argv", ["run_eval", "check", "--run-dir", str(tmp_path)])
    assert main() == code
    assert artifact.read_text() == original
