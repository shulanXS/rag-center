from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.knowledge import service
from app.knowledge.api import Question
from scripts.knowledge_eval import cases, coverage
from scripts.knowledge_sources import bounded_sections, markdown_sections


def test_short_nested_sections_and_code_fence(tmp_path):
    path = tmp_path / "opaque-hash.md"
    path.write_text(
        "---\ntitle: Ignore\n---\n# Calls\n## Discovery\n### Duration\n15–30 minutes\n~~~\n# not a heading\n~~~\n"
    )
    pieces = list(
        bounded_sections(
            path, "calls", len, 300, sections_fn=lambda f: markdown_sections(f, "calls")
        )
    )
    item = next(c for c in pieces if "15–30" in c["text"])
    assert item["heading"] == "Calls / Discovery / Duration"
    assert item["first"] == 6 and item["last"] == 10
    assert "# not a heading" in item["text"]


def test_later_evidence_survives_oversized_line_and_retains_context(monkeypatch):
    monkeypatch.setattr(
        service,
        "tokenizer",
        lambda: SimpleNamespace(encode=lambda t, **_: SimpleNamespace(ids=list(t))),
    )
    row = {
        "id": "x",
        "document": "one",
        "revision": "r1",
        "heading": "Calls",
        "body": "x" * 1801 + "\n15–30",
        "first_line": 7,
        "first_col": 8,
        "context": [{"line": 4, "text": "Condition"}],
    }
    items = service.evidence_lines([row, row], budget=145)
    assert [(c["line"], c["quote"]) for _, c in items] == [(4, "Condition"), (8, "15–30")]
    assert items[-1][1]["end"] == 5


def test_split_lines_retain_column():
    row = {
        "id": "x",
        "document": "one",
        "revision": "r",
        "heading": "",
        "body": "tail",
        "first_line": 7,
        "first_col": 23,
    }
    from unittest.mock import patch

    counter = SimpleNamespace(encode=lambda *a, **kw: SimpleNamespace(ids=[1]))
    with patch.object(service, "tokenizer", return_value=counter):
        [(record, cite)] = service.evidence_lines([row])
    assert (record["text"], cite["start"], cite["end"]) == ("tail", 23, 27)


def test_explicit_parts_and_partial_result():
    p = service.question_parts("Who owns a ticket, and where do we look?")
    assert p == ["Who owns a ticket", "where do we look"]
    assert len(service.question_parts("Tell me about support and reliability.")) == 1
    selected = service.combine(
        [
            service.Selection(status="answer", ids=[3], missing=""),
            service.Selection(status="insufficient", ids=[], missing=""),
        ],
        p,
    )
    assert selected.status == "partial" and selected.ids == [3] and selected.missing == p[1]


def test_empty_input_and_split_isolation():
    with pytest.raises(ValidationError):
        Question(question="   ")
    dev = list(cases("dev"))
    hold = list(cases("holdout"))
    assert (len(dev), len(hold)) == (32, 48)

    def sources(rows):
        return {d for *_, facts in rows for g in facts for alt in g for d, _ in alt}

    assert not sources(dev) & sources(hold)
    for _, kind, _, facts in hold:
        if kind == "cross":
            assert len({d for g in facts for alt in g for d, _ in alt}) >= 2
    assert coverage([[[("a", 1), ("a", 2)], [("b", 2)]]], {("a", 1)}) == 0
    assert coverage([[[("a", 1), ("a", 2)], [("b", 2)]]], {("b", 2)}) == 1


def test_merge_keeps_the_evidence_for_both_questions():
    parts = [
        service.Selection(status="answer", ids=list(range(1, 9)), missing=""),
        service.Selection(status="answer", ids=[9, 10], missing=""),
    ]
    answer = service.combine(parts, ["Which command?", "Who owns the handoff?"])
    assert answer.status == "answer"
    assert answer.ids == list(range(1, 11))


def test_unpaired_horizontal_rule_is_markdown(tmp_path):
    file = tmp_path / "guide.md"
    file.write_text("---\nShort source note.\n")
    [section] = markdown_sections(file, "guide.md")
    assert (section["first"], section["last"], section["text"]) == (1, 2, "---\nShort source note.")


def test_reciprocal_rank_fusion_preserves_order_and_limit():
    def chunk(library, cid):
        return {"library": library, "id": cid}

    a, b, c = chunk("support", "a"), chunk("engineering", "b"), chunk("support", "c")
    assert service.reciprocal_rank_fusion([a, c], [b, c], 3) == ["c", "b", "a"]
    assert service.reciprocal_rank_fusion([c, a], [], 1) == ["c"]
    assert service.reciprocal_rank_fusion([], [], 20) == []
