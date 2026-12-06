import hashlib
import json
from collections import Counter

from scripts.knowledge_release_eval import TEST
from scripts.knowledge_release_review import make_cards, render


def test_frozen_holdout_matches_originals_and_separates_sources():
    root = TEST.parent
    sources = {s["document_id"]: s for s in json.loads((root / "sources.json").read_text())}
    fixture = json.loads(TEST.read_text())
    assert (
        len({q["question"] for q in fixture["cases"]})
        == len({q["id"] for q in fixture["cases"]})
        == 48
    )
    assert Counter(q["kind"] for q in fixture["cases"]) == {
        "single": 12,
        "cross": 16,
        "conditional": 8,
        "partial": 6,
        "absent": 6,
    }
    for source in sources.values():
        assert hashlib.sha256((root / source["local"]).read_bytes()).hexdigest() == source["sha256"]
    for q in fixture["cases"]:
        docs = set()
        for fact in q["facts"]:
            document, line, quote, _ = fixture["facts"][fact]
            docs.add(document)
            source = sources[document]
            assert source["library"] == "support" or q["actor"] == "hr"
            original = (root / source["local"]).read_text().splitlines()
            assert quote.casefold() in original[int(line[1:]) - 1].casefold()
        if q["kind"] == "cross":
            assert len(docs) >= 2


def test_release_does_not_credit_a_shared_first_pass_as_a_search_win(monkeypatch, tmp_path):
    from scripts import knowledge_release_results as results

    def score(passed, unsupported):
        return {"complete_supported": passed, "unsupported": unsupported}

    monkeypatch.setattr(
        results,
        "quality",
        lambda _: {
            "arms": {"baseline": score(20, 4), "dense": score(19, 5), "search": score(21, 3)},
            "pairs": {"reselect->search": {"wins_with_new_chunk_cited": []}},
        },
    )
    monkeypatch.setattr(
        results,
        "load_summary",
        lambda _: {
            arm: {"6": {"passes_target": True}} for arm in ("baseline", "single", "targeted")
        },
    )
    monkeypatch.setattr(
        results, "review_comparison", lambda *args: {"status": "reviewed", "selected": 12}
    )
    (tmp_path / "audit-results.json").write_text(
        '{"unauthorized_inputs":0,"citation_mismatches":0}'
    )
    (tmp_path / "dev-summary.json").write_text('{"candidate":"dense"}')
    d = results.decision(tmp_path)
    assert d["control_met_target_load"]
    assert d["single"]["outcome"] == "rejected"
    assert d["targeted"]["reference"] == "baseline"
    assert d["targeted"]["failed_checks"] == ["paired_win_with_newly_retrieved_citation"]


def test_blind_cards_deduplicate_policies_without_showing_them():
    fixture = {
        "cases": [
            {
                "id": "q",
                "question": "Is the record available?",
                "kind": "absent",
                "facts": [],
                "gap": "record",
            }
        ],
        "facts": {},
    }
    output = {
        "status": "insufficient",
        "items": [{"status": "missing", "topic": "record", "conclusion": "", "citations": []}],
    }
    profiles = ["baseline", "dense", "stop", "reselect", "search"]
    logs = [{"id": "q", "arm": name, "answer": output} for name in profiles]
    deck, key = make_cards(fixture, logs)
    assert len(deck) == 1 and len(key) == 5 and len(set(key.values())) == 1
    [card] = deck.values()
    form = {
        "id": "Q01",
        "question": "<script>",
        "required": [],
        "expected_status": "insufficient",
        "expected_gap": "record",
        "references": [],
        "A": card,
        "B": card,
    }
    page = render([form])
    assert "&lt;script&gt;" in page
    assert not any(name in card for name in ("arm", "profile", "grade"))
    assert "baseline" not in page and "reselect" not in page
