import asyncio
import json

import pytest

from app.knowledge import timing
from scripts.knowledge_grounding import audit_items, summarize, validate


def test_request_timing_isolation_and_error_reset():
    async def run(name):
        with timing.capture() as metrics:
            with pytest.raises(ValueError), timing.stage(name):
                await asyncio.sleep(0)
                timing.first_content()
                first = metrics["first_content"]
                timing.first_content()
                raise ValueError()
            timing.model_stats({"eval_duration": 17_000_000})
        timing.model_stats({"eval_duration": 50_000_000})
        assert metrics["first_content"] == first and metrics["decode"] == 17
        assert set(metrics) == {name, "first_content", "decode"}

    async def together():
        await asyncio.gather(run("one"), run("two"))

    asyncio.run(together())


@pytest.mark.parametrize(
    "label,ids",
    [("supported", []), ("supported", [2]), ("contradicted", [1, 1]), ("insufficient", [1])],
)
def test_evaluator_rejects_invalid_evidence(label, ids):
    with pytest.raises(ValueError):
        validate(json.dumps({"label": label, "evidence_ids": ids, "reason": "check"}), 1)


def test_evidence_audit_keeps_soft_wraps_and_separates_list_items():
    answer = {
        "items": [
            {
                "topic": "action",
                "status": "supported",
                "conclusion": "The client waits until\na slot is available.\n1. Open it.\n2. Save it.",
                "citations": [],
            }
        ]
    }
    rows = list(audit_items(answer))
    assert [r["claim"] for r in rows] == [
        "The client waits until\na slot is available.",
        "1. Open it.",
        "2. Save it.",
    ]


def test_audit_uses_only_own_citations_and_keeps_ungraded_denominator():
    items = [
        {
            "topic": "a",
            "status": "supported",
            "conclusion": "First. Second.",
            "citations": [{"quote": "a", "evidence_id": "one"}],
        },
        {"topic": "b", "status": "missing", "conclusion": "", "citations": []},
        {
            "topic": "c",
            "status": "supported",
            "conclusion": "Third.",
            "citations": [{"quote": "c", "evidence_id": "three"}],
        },
    ]
    assert [(r["item"], r["claim"], r["quotes"]) for r in audit_items({"items": items})] == [
        (0, "First.", ["a"]),
        (0, "Second.", ["a"]),
        (2, "Third.", ["c"]),
    ]
    report = summarize(
        [
            {"reference": "insufficient", "label": "contradicted"},
            {"reference": "contradicted", "error": "timeout"},
            {"reference": "supported", "label": "insufficient"},
            {"reference": "supported", "label": "supported"},
        ]
    )
    assert (
        report["unsupported_precision"]
        == report["unsupported_recall"]
        == report["supported_false_rejection_rate"]
        == 0.5
    )
    assert report["ungraded"] == 1 and report["three_way_accuracy"] == 0.25
