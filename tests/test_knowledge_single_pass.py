"""Regression checks for archived rankings, model inputs, and item-level citations."""

import pytest

from scripts.knowledge_single_pass import (
    audit,
    check_record,
)


@pytest.fixture
def captured():
    case = {"id": "example", "actor": "employee", "question": "What is required?", "facts": []}
    cites = [
        {
            "chunk": "doc",
            "document": "guide",
            "revision": "1",
            "evidence_id": f"line-{i}",
            "quote": txt,
            "locator": {"kind": "markdown", "line": i},
        }
        for i, txt in enumerate(("Submit the form.", "Wait for approval."), 1)
    ]
    chunks = {
        "doc": {
            "document": "guide",
            "library": "team",
            "revision": "1",
            "heading": "Process",
            "spans": cites,
        }
    }
    manifest = {
        "candidate_limit": 20,
        "visible_documents": {"employee": [["team", "guide", "1"]]},
        "options": {},
        "reader": {"model": "deepseek-flash"},
    }
    record = {
        **case,
        "ranks": ["doc"],
        "inputs": ["doc"],
        "pack": [c["evidence_id"] for c in cites],
        "wire": [
            {
                "question": case["question"],
                "model": "deepseek-flash",
                "options": {},
                "evidence": [
                    {"id": i, "heading": "Process", "text": c["quote"]}
                    for i, c in enumerate(cites, 1)
                ],
            }
        ],
        "answer": {
            "supplement_attempted": False,
            "model_usage": [{}],
            "items": [{"citations": [dict(cites[0])]}],
            "citations": [dict(cites[0])],
        },
    }
    return record, case, chunks, manifest


def test_complete_capture(captured):
    record, case, chunks, manifest = captured
    counts = audit([record], chunks, manifest, {"cases": [case], "facts": {}})
    assert counts["questions"] == counts["model_calls"] == 1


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
