import json

import pytest

from scripts.knowledge_cross_load import inspect_window
from scripts.knowledge_cross_results import load_windows


def window(arm):
    return {
        "duration": "300s",
        "per_minute": 6,
        "mode": "dense",
        "supplement": arm == "targeted",
        "iterations": {"count": 30, "rate": 0.1},
        "completed_tasks": {"count": 30},
        "single_question_ms": {"p(95)": 1200},
        "multi_question_ms": {"p(95)": 2000},
        "supplement_attempts": {"count": 5 if arm == "targeted" else 0},
        "supplement_with_new_evidence": {"count": 5 if arm == "targeted" else 0},
    }


def test_release_requires_observed_retry_and_complete_matrix(tmp_path):
    for arm in ["single", "targeted"]:
        out = tmp_path / "load" / arm
        out.mkdir(parents=True)
        for repeat in (1, 2, 3):
            (out / f"answers-6pm-{repeat}.json").write_text(json.dumps(window(arm)))
    result = load_windows(tmp_path)
    assert result["answers"][0]["pass"] and not result["passed"]
    for path in (tmp_path / "load" / "targeted").iterdir():
        row = json.loads(path.read_text())
        row["supplement_attempts"] = None
        row["supplement_with_new_evidence"] = None
        path.write_text(json.dumps(row))
    assert not load_windows(tmp_path)["answers"][0]["pass"]


def test_resume_distinguishes_clock_interruptions_from_real_drops(tmp_path):
    path = tmp_path / "sample.json"
    row = window("single")
    row["dropped_iterations"] = {"count": 12}
    path.write_text(json.dumps(row))
    assert inspect_window(path, 300, 6, "single", "dense") == "complete"
    row["iterations"]["rate"] = 0.004
    path.write_text(json.dumps(row))
    assert inspect_window(path, 300, 6, "single", "dense") == "interrupted"
    with pytest.raises(ValueError, match="Conflicting"):
        inspect_window(path, 300, 15, "single", "dense")
