import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.knowledge import reader, service


def chunk(cid, text, **kwargs):
    return dict(
        id=cid,
        library="a",
        document=cid,
        revision="r1",
        heading="Policy",
        body=text,
        first_line=1,
        first_col=0,
        **kwargs,
    )


@pytest.fixture
def cheap_tokens(monkeypatch):
    monkeypatch.setattr(
        service,
        "tokenizer",
        lambda: SimpleNamespace(encode=lambda text, **kw: SimpleNamespace(ids=text.split())),
    )


def test_pdf_evidence_keeps_table_and_excludes_seen(cheap_tokens):
    span = {
        "text": "Day: 46 | Action: Request payment",
        "bbox": [1, 2, 30, 6],
        "table": {"row": 1, "headers": ["Day", "Action"], "notes": []},
    }
    item = chunk(
        "card",
        span["text"],
        locator={"kind": "pdf", "page": 18, "size": [612, 792], "spans": [span]},
    )
    [(_, cite)] = service.evidence_lines([item, item])
    assert cite["locator"]["table"]["row"] == 1 and cite["locator"]["page"] == 18
    assert cite["quote"] == span["text"] and cite["line"] is None
    assert not service.evidence_lines([item], exclude={cite["evidence_id"]})


def test_invented_and_mixed_ids_report_invalid_output(cheap_tokens, monkeypatch):
    raw = json.dumps(
        {"items": [{"topic": "Who?", "conclusion": "A", "status": "supported", "ids": [1, 75]}]}
    )
    monkeypatch.setattr(service, "infer", AsyncMock(return_value=(raw, {"completion_tokens": 10})))
    inputs = set()
    with pytest.raises(reader.InvalidReaderOutput, match="valid evidence"):
        asyncio.run(
            reader.read_items("actor", "Who?", [chunk("one", "A")], None, 4096, 2000, 360, inputs)
        )
    assert inputs == {"one"}


@pytest.mark.parametrize(
    "outcome", ["success", "same", "timeout", "revoked", "deadline", "disabled", "live"]
)
def test_single_supplement_boundary(cheap_tokens, monkeypatch, outcome):
    from fastapi import HTTPException

    first, second = chunk("one", "First evidence."), chunk("two", "Distinct evidence.")
    ranks = AsyncMock(side_effect=[[first], [first if outcome == "same" else second]])
    monkeypatch.setattr(service, "ranked", ranks)

    @asynccontextmanager
    async def transaction():
        yield object()

    monkeypatch.setattr(reader, "transaction", transaction)
    monkeypatch.setattr(service, "guard", AsyncMock())
    responses = []

    async def inference(subject, client, dependencies, payload):
        responses.append(payload)
        if len(responses) == 1:
            items = [
                {"topic": "first", "status": "supported", "ids": [1], "conclusion": "First."},
                {
                    "topic": "second issue",
                    "status": "missing",
                    "ids": [],
                    "conclusion": "",
                    "lookup": "" if outcome == "live" else "documented second rule",
                },
            ]
        elif outcome == "timeout":
            raise httpx.ReadTimeout("reader")
        elif outcome == "revoked":
            raise HTTPException(409)
        else:
            items = [
                {
                    "topic": "second issue",
                    "status": "supported",
                    "ids": [1],
                    "conclusion": "Second.",
                }
            ]
        return json.dumps({"items": items}), {"completion_tokens": 2}

    monkeypatch.setattr(service, "infer", inference)

    async def exercise():
        return await reader.answer(
            "actor",
            "Two facts?",
            "dense",
            outcome != "disabled",
            None,
            deadline=asyncio.get_running_loop().time() + (0.4 if outcome == "deadline" else 10),
        )

    if outcome == "revoked":
        with pytest.raises(HTTPException) as exc:
            asyncio.run(exercise())
        assert exc.value.status_code == 409
        return
    answer, deps = asyncio.run(exercise())
    assert answer["status"] == ("answer" if outcome == "success" else "partial")
    assert len(responses) == (2 if outcome in ("success", "timeout") else 1)
    assert ranks.await_count == (1 if outcome in ("deadline", "disabled", "live") else 2)
    assert deps == ({"one", "two"} if outcome in ("timeout", "success") else {"one"})
    assert sum(r["max_tokens"] for r in responses) <= (896 if outcome == "disabled" else 580)
    assert answer["supplement_new_evidence"] == (outcome == "success")


@pytest.mark.parametrize(
    "question,topics,expected",
    [
        (
            "Which person approved my expense?",
            ["Expense policy"],
            ["Which person approved my expense?"],
        ),
        (
            "Who approved this, and when was it filed?",
            ["Tickets", "FAQ"],
            ["Who approved this", "when was it filed"],
        ),
        (
            "Give the owner and the deadline",
            ["the owner", "the deadline"],
            ["the owner", "the deadline"],
        ),
    ],
)
def test_unavailable_records_name_the_employee_request(monkeypatch, question, topics, expected):
    monkeypatch.setattr(service, "ranked", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        reader,
        "read_items",
        AsyncMock(return_value=([reader.missing(t) for t in topics], {}, set())),
    )
    result, _ = asyncio.run(reader.answer("employee", question, "dense", False, None))
    assert result["status"] == "insufficient"
    assert [item["topic"] for item in result["items"]] == expected
    assert result["citations"] == []


def test_coverage_reaches_tail_and_keeps_table_header(cheap_tokens):
    from app.knowledge.packing import select

    rows = [chunk(str(i), "Generic introduction " * 10) for i in range(12)]
    rows.append(chunk("terms", "| Plan | Fee |\n| --- | --- |\n| Gold | 45 coins |"))
    evidence = select("What fee applies to Gold?", rows, 38)
    quotes = [c["quote"] for _, c in evidence]
    assert "| Gold | 45 coins |" in quotes
    assert quotes.index("| Plan | Fee |") < quotes.index("| Gold | 45 coins |")
    assert "| --- | --- |" not in quotes
    assert [r["id"] for r, _ in evidence] == list(range(1, len(evidence) + 1))


def test_followup_excludes_same_markdown_line_in_overlapping_chunk(cheap_tokens, monkeypatch):
    def make(cid):
        r = chunk(cid, "Shared original line")
        return {**r, "document": "shared"}

    raw = json.dumps(
        {
            "items": [
                {
                    "topic": "shared",
                    "status": "supported",
                    "conclusion": "Shared original line",
                    "ids": [1],
                }
            ]
        }
    )
    infer = AsyncMock(return_value=(raw, {"completion_tokens": 1}))
    monkeypatch.setattr(service, "infer", infer)
    _, _, seen = asyncio.run(
        reader.read_items("actor", "q", [make("a")], None, 4096, 2000, 360, set())
    )
    items, usage, _ = asyncio.run(
        reader.read_items("actor", "q", [make("b")], None, 1536, 750, 220, set(), exclude=seen)
    )
    assert items[0]["status"] == "missing" and not usage
    assert infer.await_count == 1


@pytest.mark.parametrize(
    ("query", "bounded"),
    [
        ("Does the fee apply to my booking?", True),
        ("Did the policy change, and who approved it?", False),
        ("Is the notice required? Explain the deadline.", False),
        ("Can I submit both requests?", False),
        ("Compare the two approval rules.", False),
        ("是否需要提前通知？", False),
    ],
)
def test_single_decision_preserves_composite_requests(query, bounded):
    assert reader.single_decision(query) is bounded


@pytest.mark.parametrize(
    ("error", "status", "detail"),
    [
        (reader.InvalidReaderOutput("invalid"), 502, "invalid_output"),
        (httpx.ReadTimeout("reader"), 504, "model_or_retrieval_timeout"),
    ],
)
def test_reader_faults_do_not_persist_an_insufficient_answer(monkeypatch, error, status, detail):
    from fastapi import HTTPException

    from app.knowledge import api

    monkeypatch.setattr(
        api.auth,
        "principal",
        AsyncMock(return_value=SimpleNamespace(subject="actor", service=False)),
    )
    monkeypatch.setattr(reader, "answer", AsyncMock(side_effect=error))
    monkeypatch.setattr(api, "transaction", lambda: pytest.fail("fault must not create a receipt"))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(client=None)))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.ask(request, api.Question(question="Where is my policy?")))
    assert (exc.value.status_code, exc.value.detail) == (status, detail)


def test_paired_reread_preserves_shared_first_pass(cheap_tokens, monkeypatch):
    first = reader.FirstPass(
        [chunk("second", "A second reference")],
        [reader.missing("second")],
        {"completion_tokens": 4},
        set(),
        {"first"},
        {0: "second reference"},
    )

    @asynccontextmanager
    async def txn():
        yield object()

    monkeypatch.setattr(reader, "transaction", txn)
    monkeypatch.setattr(service, "guard", AsyncMock())
    search = AsyncMock()
    monkeypatch.setattr(service, "ranked", search)
    raw = json.dumps(
        {
            "items": [
                {
                    "topic": "second",
                    "status": "supported",
                    "conclusion": "A second reference",
                    "ids": [1],
                }
            ]
        }
    )
    monkeypatch.setattr(service, "infer", AsyncMock(return_value=(raw, {"completion_tokens": 2})))

    async def experiment():
        finish = lambda branch: reader.finish(
            "actor",
            "question",
            "dense",
            None,
            first,
            followup=branch,
            policy="coverage",
            deadline=asyncio.get_running_loop().time() + 10,
        )
        more, inputs = await finish("reselect")
        stop, original = await finish("stop")
        assert more["status"] == "answer" and inputs == {"first", "second"}
        assert stop["status"] == "insufficient" and original == {"first"}
        assert first.items == [reader.missing("second")]

    asyncio.run(experiment())
    search.assert_not_awaited()


def test_single_decision_bounds_the_model_schema(cheap_tokens, monkeypatch):
    captured = []

    async def respond(subject, client, dependencies, payload):
        captured.append(
            json.loads(payload["messages"][0]["content"].split("\n")[-1])["properties"]["items"]
        )
        return json.dumps(
            {"items": [{"topic": "fee", "status": "supported", "conclusion": "Yes.", "ids": [1]}]}
        ), {}

    monkeypatch.setattr(service, "infer", respond)
    for question in ["Does the fee apply?", "Does the fee apply and who pays?"]:
        items, _, _ = asyncio.run(
            reader.read_items(
                "employee", question, [chunk("one", "A fee applies.")], None, 4096, 2000, 360, set()
            )
        )
        assert (
            items[0]["status"] == "supported"
            and items[0]["citations"][0]["quote"] == "A fee applies."
        )
    assert [schema["maxItems"] for schema in captured] == [1, 8]
