import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.knowledge import reader, service


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(
        service,
        "tokenizer",
        lambda: SimpleNamespace(encode=lambda text, **kw: SimpleNamespace(ids=text.split())),
    )
    ranks = AsyncMock(
        return_value=[
            {
                "id": "doc",
                "library": "a",
                "document": "d",
                "revision": "v1",
                "heading": "Instructions",
                "body": "Choose the primary.\nRecord the change.",
                "first_line": 1,
                "first_col": 0,
            }
        ]
    )
    monkeypatch.setattr(service, "ranked", ranks)
    return ranks


CLIPPED = ('{"items":[{"topic":"step', {"finish_reason": "length", "completion_tokens": 896})


def exercise(responses, monkeypatch, *, reserve=False):
    calls = []

    async def infer(subject, client, inputs, payload):
        calls.append((set(inputs), copy.deepcopy(payload)))
        value = responses[len(calls) - 1]
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(service, "infer", infer)

    async def run():
        return await reader.answer("employee", "How should I do the work?", "dense", reserve, None)

    return run, calls


def test_truncated_reader_selects_exact_evidence_once(monkeypatch, model):
    selection = json.dumps(
        {"items": [{"topic": "procedure", "status": "supported", "ids": [1, 2, 1]}]}
    )
    second = {"finish_reason": "stop", "completion_tokens": 42}
    run, calls = exercise([CLIPPED, (selection, second)], monkeypatch)
    ans, deps = asyncio.run(run())
    assert model.await_count == 1 and len(calls) == 2 and deps == {"doc"}
    (inputs, a), (retry_inputs, b) = calls
    assert inputs == retry_inputs == deps and a["messages"][1] == b["messages"][1]
    assert a["response_format"] == b["response_format"] == {"type": "json_object"}
    assert a["max_tokens"] == 896 < b["max_tokens"] <= 1536
    assert ans["model_usage"] == [CLIPPED[1], second] and not ans["supplement_attempted"]
    (item,) = ans["items"]
    assert [c["quote"] for c in item["citations"]] == ["Choose the primary.", "Record the change."]
    assert item["conclusion"] == "Choose the primary.\nRecord the change."


@pytest.mark.parametrize(
    "bad",
    [
        ('{"items":[', {"finish_reason": "stop"}),
        ("{}", {"finish_reason": "length"}),
        ("NOT JSON", {"finish_reason": "length"}),
        (
            json.dumps(
                {"items": [{"topic": "t", "status": "supported", "ids": [99], "conclusion": "x"}]}
            ),
            {"finish_reason": "length"},
        ),
    ],
)
def test_nontruncation_errors_stay_visible(monkeypatch, model, bad):
    run, calls = exercise([bad], monkeypatch)
    with pytest.raises(reader.InvalidReaderOutput):
        asyncio.run(run())
    assert len(calls) == 1


@pytest.mark.parametrize(
    "failure",
    [
        CLIPPED,
        (
            json.dumps({"items": [{"topic": "step", "status": "supported", "ids": [1, 78]}]}),
            {"finish_reason": "stop"},
        ),
        HTTPException(409),
    ],
)
def test_recovery_still_validates_and_propagates_revocation(monkeypatch, model, failure):
    run, calls = exercise([CLIPPED, failure], monkeypatch)
    with pytest.raises(
        HTTPException if isinstance(failure, HTTPException) else reader.InvalidReaderOutput
    ):
        asyncio.run(run())
    assert len(calls) == 2 and model.await_count == 1


@pytest.mark.parametrize("tokens,render_steps", [(895, False), (896, True)])
def test_complete_response_at_budget_preserves_cited_procedure(
    tokens, render_steps, model, monkeypatch
):
    model.return_value[0]["body"] = "1. Sign in.\n2. Open the record.\n3. Save the change."
    raw = json.dumps(
        {
            "items": [
                {
                    "topic": "Procedure",
                    "status": "supported",
                    "conclusion": "Follow the procedure.",
                    "ids": [1, 2],
                }
            ]
        }
    )
    run, calls = exercise(
        [(raw, {"completion_tokens": tokens, "finish_reason": "stop"})], monkeypatch
    )
    result, _ = asyncio.run(run())
    assert len(calls) == 1
    (item,) = result["items"]
    assert ("3. Save the change." in item["conclusion"]) is render_steps
    assert len(item["citations"]) == (3 if render_steps else 2)


def test_extractive_steps_do_not_cross_source_gaps_or_numbered_lists():
    def line(cid, number, text):
        return {"line": number, "quote": text, "evidence_id": f"{cid}:{number}", "chunk": cid}

    a = line("a", 10, "1. Open the form.")
    b = line("a", 11, "2. Record the owner.")
    c = line("a", 12, "3. Submit the form.")
    gap = line("a", 15, "1. Separate list after an omitted line.")
    different = line("b", 16, "2. Different source.")
    page = line("pdf", None, "1. Different page region.")
    entries = [(None, x) for x in (a, b, c, gap, different, page)]
    assert reader.include_numbered_steps([b, c, page], entries) == [a, b, c, page]
    assert reader.include_numbered_steps([gap], entries) == [gap]


def test_reserved_profile_never_borrows_the_followup_budget(monkeypatch, model):
    run, calls = exercise([CLIPPED], monkeypatch, reserve=True)
    with pytest.raises(reader.InvalidReaderOutput):
        asyncio.run(run())
    assert len(calls) == 1
