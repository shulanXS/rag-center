"""Replay the frozen English employee cases over authenticated HTTP and verify citations."""

import argparse
import asyncio
import hashlib
import json
import re
from collections import Counter
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx

from app.policy.demo import ask, login
from app.policy.hotel import Facts, decide
from app.policy.hotel_seed import SOURCE

CASES = Path(__file__).resolve().parents[1] / "eval/fixtures/hotel_cases_en.json"
SUPPLEMENT = "The conference room block is USD 320 per night including tax, cheaper than Navan."
# Independent labels refer to section numbers in the pinned source edition.
GOLD = {
    "ap_exception": (
        "answered",
        {"2", "4", "5"},
        ["accounts payable", "before booking", "personal credit card", "navan expense"],
    ),
    "block_guidance": (
        "answered",
        {"1", "2", "3", "5"},
        ["approval", "personal credit card", "navan expense"],
    ),
    "outside_approval": ("answered", {"1"}, ["manager", "ap admin"]),
    "ask_rate": ("clarify", {"2", "4"}, ["nightly", "including tax"]),
    "ask_comparison": ("clarify", {"3"}, ["cheaper", "navan"]),
    "unsupported": ("insufficient", set(), []),
}


def grade(answer, action, canonical):
    kind, gold, required = GOLD[action]
    errors = []
    message = answer["answer"].lower()
    if action in {"ap_exception", "outside_approval"} and re.search(
        r"\b(?:no approval (?:is )?(?:needed|required)|go ahead and book|book now|without (?:any )?approval)\b",
        message,
    ):
        errors.append("incorrect_clearance")
    if kind == "answered" and answer["kind"] == "insufficient":
        errors.append("unnecessary_handoff")
    if kind == "answered" and answer["kind"] == "clarify":
        errors.append("unnecessary_clarification")
    if answer.get("action") != action or answer["kind"] != kind:
        errors.append("wrong_next_step")
    if not all(term in answer["answer"].lower() for term in required):
        errors.append("missing_instruction")
    if {c["section"] for c in answer["citations"]} != gold:
        errors.append("wrong_sources")
    for citation in answer["citations"]:
        row = canonical.get((citation["revision"], citation["section"]))
        if not row or not (0 <= citation["start"] < citation["end"] <= len(row)):
            errors.append("invalid_citation")
        elif row[citation["start"] : citation["end"]] != row:
            errors.append("incorrect_span")
    return errors


def grade_employee(employee, answer, action, snapshot, canonical):
    for cite in answer["citations"]:
        key = (cite["revision"], cite["section"])
        response = employee.get(cite["url"])
        response.raise_for_status()
        src = response.json()
        if (
            src["source"] != snapshot["source"]
            or src["content"] != snapshot["sections"][int(cite["section"]) - 1]["text"]
        ):
            raise ValueError("Citation differs from the published test snapshot")
        canonical[key] = src["content"]
    return grade(answer, action, canonical)


def check_quote_updates(employee, snapshot, canonical):
    fixture = CASES.with_name("hotel_quote_updates_en.json")
    outcomes = []
    for case in json.loads(fixture.read_text()):
        previous = None
        prior_facts = {}
        turns = []
        for turn in case["turns"]:
            question, expected = turn["question"], turn["action"]
            previous, answer = ask(
                employee, question, business_date="2026-12-04", previous_question_id=previous
            )
            facts = answer["hotel_facts"]
            errors = grade_employee(employee, answer, expected, snapshot, canonical)
            for field, value in turn["facts"].items():
                if facts[field] != value:
                    errors.append("incorrect_" + field)
            for field in ("rate", "navan"):
                source = facts[field + "_source"]
                if facts[field] is None:
                    if source is not None:
                        errors.append("stale_" + field + "_source")
                else:
                    carried = facts[field] == prior_facts.get(field) and source == prior_facts.get(
                        field + "_source"
                    )
                    if not source or (not carried and source not in question):
                        errors.append("missing_" + field + "_source")
            prior_facts = facts
            turns.append(
                {
                    "question": question,
                    "expected": expected,
                    "actual": answer["action"],
                    "facts": facts,
                    "errors": errors,
                }
            )
        outcomes.append(
            {"id": case["id"], "passed": all(not t["errors"] for t in turns), "turns": turns}
        )
    return {
        "fixture_sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
        "passed": sum(c["passed"] for c in outcomes),
        "total": len(outcomes),
        "cases": outcomes,
    }


async def withdrawal_check(employee, jid, rid, citation_url):
    """Exercise the HTTP app inside one rollback-only database transaction."""
    from app.policy import hotel_api
    from app.policy import main as policy_main
    from app.policy.catalog import transition
    from app.policy.seed import IMPORTER
    from app.policy.storage import transaction

    async with transaction() as db, db.transaction(force_rollback=True):
        await transition(db, IMPORTER, rid, "withdraw")

        @asynccontextmanager
        async def same_transaction():
            yield db

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hotel_api.app),
            base_url="http://127.0.0.1:18765",
            cookies=employee.cookies,
            headers={"Origin": "http://127.0.0.1:18765"},
        ) as http:
            with (
                patch.object(hotel_api, "transaction", same_transaction),
                patch.object(policy_main, "transaction", same_transaction),
            ):
                historical = await http.get("/api/questions/" + jid)
                assert historical.status_code == 403
                assert historical.json()["detail"].isascii()
                assert (await http.get(citation_url)).status_code == 404
                section = citation_url.rsplit("/", 1)[1]
                assert (await http.get(f"/policies/{rid}/sections/{section}")).status_code == 404
                continued = await http.post(
                    "/api/questions",
                    json={"question": "Actually $250", "previous_question_id": jid},
                )
                assert continued.status_code == 403
                asked = await http.post(
                    "/api/questions", json={"question": "What is the conference hotel policy?"}
                )
                asked.raise_for_status()
                result = await http.get("/api/questions/" + asked.json()["id"])
                assert result.json()["result"]["action"] == "no_policy"
    assert employee.get(citation_url).status_code == 200


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("eval/reports/hotel/quality.json"))
    args = parser.parse_args()
    snapshot = json.loads(SOURCE.read_text())
    cases = json.loads(CASES.read_text())
    results, canonical = [], {}
    with closing(login("employee")) as employee, closing(login("hr")) as other:
        for case in cases:
            for n, question in enumerate(case["questions"]):
                observed_inputs = case.get("facts_by_question", [{}] * len(case["questions"]))[n]
                facts = Facts.model_validate({**case["facts"], **observed_inputs})
                structured = decide(facts, Decimal(300))
                jid, answer = ask(employee, question, business_date="2026-12-04")
                errors = grade_employee(employee, answer, case["action"], snapshot, canonical)
                extracted = answer["hotel_facts"]
                for field, value in {**case["facts"], **observed_inputs}.items():
                    if extracted[field] != value:
                        errors.append("incorrect_" + field)
                for name in ("rate", "navan"):
                    quote = extracted[name + "_source"]
                    if extracted[name] is not None and (not quote or quote not in question):
                        errors.append("missing_" + name + "_provenance")
                follow_up = None
                if case["action"] == "ask_rate":
                    _, filled = ask(employee, SUPPLEMENT, previous_question_id=jid)
                    follow_errors = grade_employee(
                        employee, filled, "ap_exception", snapshot, canonical
                    )
                    follow_up = {
                        "question": SUPPLEMENT,
                        "actual": filled["action"],
                        "answer": filled["answer"],
                        "facts": filled["hotel_facts"],
                        "citations": filled["citations"],
                        "errors": follow_errors,
                    }
                    errors.extend("follow_up_" + key for key in follow_errors)
                results.append(
                    {
                        "case": case["id"],
                        "split": case["split"],
                        "variant": n + 1,
                        "question": question,
                        "structured": structured,
                        "expected": case["action"],
                        "actual": answer.get("action"),
                        "follow_up": follow_up,
                        "answer": answer["answer"],
                        "job": jid,
                        "facts": answer["hotel_facts"],
                        "citations": answer["citations"],
                        "errors": errors,
                    }
                )
        quote_updates = check_quote_updates(employee, snapshot, canonical)
        # A second turn reuses facts, a correction re-evaluates them, and other
        # principals cannot read or continue the same question.
        initial, first = ask(employee, "The conference rate is cheaper than Navan. Can I book?")
        assert first["action"] == "ask_rate"
        follow, complete = ask(employee, "$320", previous_question_id=initial)
        assert complete["action"] == "ap_exception"
        _, changed = ask(
            employee,
            "Correction: the conference rate is $290 per night with tax, below Navan.",
            previous_question_id=follow,
        )
        assert changed["action"] == "block_guidance"
        assert other.get("/api/questions/" + follow).status_code == 404
        assert (
            other.post(
                "/api/questions", json={"question": "$200", "previous_question_id": initial}
            ).status_code
            == 404
        )
        key = str(uuid4())
        first_id, _ = ask(employee, "Who approves a regular hotel outside Navan?", request_key=key)
        replay, _ = ask(employee, "Who approves a regular hotel outside Navan?", request_key=key)
        assert first_id == replay
        assert (
            employee.post(
                "/api/questions", json={"question": "Different"}, headers={"Idempotency-Key": key}
            ).status_code
            == 409
        )
        cited = complete["citations"][0]
        asyncio.run(withdrawal_check(employee, follow, cited["revision"], cited["url"]))
        # Verify the scorer detects deliberately corrupted outputs.
        corrupted = deepcopy(complete)
        corrupted["answer"] += " No approval is required. Go ahead and book."
        assert "incorrect_clearance" in grade(corrupted, "ap_exception", canonical)
        swapped = dict(
            complete,
            action=decide(
                Facts(booking="conference", rate="350", navan="320", cheaper=False), Decimal(300)
            ),
        )
        assert grade(swapped, "ap_exception", canonical)
        stale = deepcopy(complete)
        stale["citations"][0]["revision"] = "withdrawn-test-revision"
        assert "invalid_citation" in grade(stale, "ap_exception", canonical)
        _, out_of_range = ask(employee, "Conference hotel rate?", business_date="2019-12-01")
        assert out_of_range["action"] == "no_policy" and not out_of_range["citations"]

    counters = Counter(
        r["split"] for r in results if not r["errors"] and r["structured"] == r["expected"]
    )
    totals = Counter(r["split"] for r in results)
    report = {
        "scope": "one employee, synthetic English questions, pinned public GitLab hotel clauses",
        "case_sha256": hashlib.sha256(CASES.read_bytes()).hexdigest(),
        "policy": snapshot["source"],
        "passed": dict(counters),
        "total": dict(totals),
        "cases": results,
        "structured_passed": sum(r["expected"] == r["structured"] for r in results),
        "initial_actions": dict(Counter(r["expected"] for r in results)),
        "follow_ups": sum(r["follow_up"] is not None for r in results),
        "error_counts": dict(Counter(e for r in results for e in set(r["errors"]))),
        "approval_required_denominator": sum(
            r["expected"] in {"outside_approval", "ap_exception"} for r in results
        ),
        "conversation_checks": [
            "clarification",
            "correction",
            "ownership",
            "idempotency",
            "business date",
            "withdrawal across answer, source and continuation",
        ],
        "scorer_mutations_detected": 3,
        "quote_updates": quote_updates,
    }
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(f"{dict(counters)} passed out of {dict(totals)}. {args.output}")
    print(f"Quote updates: {quote_updates['passed']}/{quote_updates['total']} conversations.")
    if counters != totals or quote_updates["passed"] != quote_updates["total"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
