"""Regression checks for archived rankings, model inputs, and item-level citations."""

import pytest

from scripts.knowledge_single_pass import (
    ARCHIVE,
    FIXTURE,
    audit,
    check_record,
    inspect_run,
    json_lines,
    read,
)

BASELINE = ARCHIVE / "single-pass-baseline"


def test_frozen_confirmation_replays_offline():
    summary = inspect_run(BASELINE)
    assert summary["questions"] == summary["model_calls"] == 32
    case = inspect_run(BASELINE, "confirm-11")
    assert case["matched_anchors"]["candidates"] == ["ip", "probes"]
    assert case["matched_anchors"]["model_input"] == ["ip"]
    assert case["model_input"][0]["prompt_id"] == 1


@pytest.fixture
def captured():
    case = read(FIXTURE)["cases"][0]
    record = json_lines(BASELINE / "questions.jsonl")[0]
    return record, case, read(BASELINE / "chunks.json"), read(BASELINE / "manifest.json")


def test_wire_text_must_equal_the_source_even_for_uncited_evidence(captured):
    record, case, chunks, manifest = captured
    cited = {c["evidence_id"] for c in record["answer"]["citations"]}
    slot = next(i for i, eid in enumerate(record["pack"]) if eid not in cited)
    record["wire"][0]["evidence"][slot]["text"] += " changed"
    with pytest.raises(ValueError, match="transmitted evidence"):
        check_record(record, case, chunks, manifest)


def test_item_citation_must_match_frozen_locator(captured):
    record, case, chunks, manifest = captured
    cite = next(c for item in record["answer"]["items"] for c in item["citations"])
    cite["locator"] = {"kind": "markdown", "line": -1}
    with pytest.raises(ValueError, match="citation provenance"):
        check_record(record, case, chunks, manifest)


def test_ranked_document_must_be_visible_to_recorded_actor(captured):
    record, case, chunks, manifest = captured
    manifest["visible_documents"][case["actor"]] = []
    with pytest.raises(ValueError, match="outside frozen scope"):
        check_record(record, case, chunks, manifest)


def test_missing_question_invalidates_run(captured):
    record, case, chunks, manifest = captured
    other = dict(case, id="other")
    with pytest.raises(ValueError, match="Incomplete"):
        audit([record], chunks, manifest, {"cases": [case, other]})
