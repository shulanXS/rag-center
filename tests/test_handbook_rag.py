from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from app.policy.handbook_reader import parts, read_part, sentences
from app.policy.storage import effective_bounds
from scripts.handbook_data import evidence_coverage, sections
from scripts.handbook_eval import metrics
from scripts.handbook_layout import bounded_sections, retrieval_text


def row(text):
    return {
        "content": text,
        "heading": "Expense status [L2-L2]",
        "section_id": "1",
        "revision_id": "r",
        "effective_from": date(2026, 12, 2),
        "title": "Policy",
    }


def test_heading_and_line_numbers_survive_rechunk(tmp_path):
    p = tmp_path / "p.md"
    p.write_text(
        "---\ntitle: local\n---\n## Eligibility\nA short rule for all employees.\nA different rule for contractors.\n"
    )
    for size in (2, 145):
        chunks = list(sections(p, size))
        assert all(c["heading"] == "Eligibility" for c in chunks)
        for c in chunks:
            assert c["text"] == "\n".join(p.read_text().splitlines()[c["first"] - 1 : c["last"]])
    assert len(list(sections(p, 2))) == 2


def test_bounded_index_windows_preserve_long_lines_and_table_headers(tmp_path):
    path = tmp_path / "equipment.md"
    table = "| Item | Allowed |\n| --- | --- |\n" + "\n".join(
        f"| Monitor stand number {i} | Allowed with approval |" for i in range(14)
    )
    paragraph = "Eligible employees can file claims. " * 25
    path.write_text("## Rules\n" + table + "\n## Filing\n" + paragraph + "\n")
    chunks = list(bounded_sections(path, "it/equipment", len, budget=150))
    assert all(len(retrieval_text("it/equipment", c)) <= 150 for c in chunks)
    table_parts = [c for c in chunks if c["heading"] == "Rules"]
    assert len(table_parts) > 1
    assert all(c["prefix"] == "| Item | Allowed |" for c in table_parts[1:])
    fragments = [c for c in chunks if c["heading"] == "Filing"]
    assert len(fragments) > 1 and "".join(c["text"] for c in fragments) == paragraph
    for c in fragments:
        assert paragraph[c["first_col"] : c["last_col"]] == c["text"]


def test_evidence_coverage_recognizes_alternatives_and_duplicate_hits():
    labels = [[("doc", 3), ("other", 15)], [("doc", 22)]]
    rank = [("other", 14, 17), ("other", 14, 17), ("doc", 20, 23)]
    assert evidence_coverage(labels, rank, 2) == 0.5
    assert evidence_coverage(labels, rank, 3) == 1


def test_handbook_dates_require_current_and_requested_visibility(monkeypatch):
    today = datetime.now(UTC).date()
    past, future = today - timedelta(days=1), today + timedelta(days=1)
    monkeypatch.setenv("POLICY_PROFILE", "demo")
    monkeypatch.setenv("HANDBOOK_PILOT", "1")
    assert effective_bounds(past) == (past, today)
    assert effective_bounds(future) == (today, future)
    assert effective_bounds(today) == (today, today)
    monkeypatch.delenv("HANDBOOK_PILOT")
    assert effective_bounds(past) == (past, past)


def test_followup_is_preserved_for_each_explicit_question():
    q = "Which form do I need, and when is it due?\nAdditional employee detail: I work in Canada."
    result = parts(q)
    assert len(result) == 2
    assert all(r.endswith("I work in Canada.") for r in result)
    assert parts("What forms and receipts do I need?") == ["What forms and receipts do I need?"]


def test_eligibility_qualifier_and_abbreviation_preserved():
    text = " - Employees of Example Inc. and Example Ltd. can apply.\n - Contractors cannot apply."
    spans = sentences([row(text)])
    assert len(spans) == 2
    for _, start, quote in spans:
        assert text[start : start + len(quote)] == quote
    assert spans[0][2].endswith("can apply.")


@pytest.mark.parametrize(
    "kind,ids", [("supported", [88]), ("personal_record", [1]), ("insufficient", [])]
)
def test_unavailable_record_and_invalid_sentence_never_emit_citation(kind, ids):
    import asyncio
    import json

    decision = {"disposition": kind, "sentence_ids": ids, "missing_detail": ""}
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"message": {"content": json.dumps(decision)}})
    )

    async def check():
        async with httpx.AsyncClient(transport=transport) as client:
            assert await read_part(
                "Has my claim been approved?", [row("Claims require a receipt.")], client, "model"
            ) == ([], None)

    asyncio.run(check())


def test_ranking_scores_multiple_distinct_source_chunks():
    a, b, c = ("a", 1, 2), ("b", 3, 4), ("c", 7, 9)
    ranked = [a, c, b]
    result = metrics([a, b], ranked)
    assert result["recall20"] == 1 and result["all5"] == 1
    assert 0 < result["ndcg10"] < 1
    assert metrics([a], [a, a, a])["ndcg10"] == 1
