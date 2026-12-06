"""Check a real reader release against the frozen employee service on the same index."""

import argparse
import hashlib
import json
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import urlsplit

from scripts.knowledge_login import login

FIXTURE = Path("eval/fixtures/knowledge_reader_budget.json")
LOAD = Path("eval/fixtures/knowledge_cross_load.json")
ROOT = Path("eval/results/knowledge/reader-output-budget")


def read(path):
    return json.loads(path.read_text())


def write(path, data):
    with path.open("x") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def ask(client, url, question):
    r = client.post(url + "/api/answers", json={"question": question}, headers={"Origin": url})
    data = r.json()
    receipt = None
    if r.status_code == 200:
        saved = client.get(url + "/api/answers/" + data["id"])
        receipt = saved.status_code == 200 and saved.json() == data
    return {
        "http": r.status_code,
        "receipt": receipt,
        "detail": data.get("detail"),
        "status": data.get("status"),
        "items": data.get("items", []),
        "model_usage": data.get("model_usage", []),
    }


def review_card(case, answer):
    card = {k: case[k] for k in ("id", "question", "required", "gap", "expected_status")}
    card.update(
        http=answer["http"],
        receipt=answer["receipt"],
        status=answer["status"],
        items=[
            {
                "topic": i["topic"],
                "status": i["status"],
                "conclusion": i["conclusion"],
                "quotes": [c["quote"] for c in i["citations"]],
            }
            for i in answer["items"]
        ],
    )
    key = hashlib.sha256(json.dumps(card, sort_keys=True).encode()).hexdigest()[:16]
    return key, card


def capture(args):
    urls = {"before": args.before_url, "after": args.after_url}
    if args.stage == "paired" and len(set(urls.values())) != 2:
        raise ValueError("The two builds need different endpoints")
    if any(urlsplit(v).hostname != "127.0.0.1" for v in urls.values()):
        raise ValueError("This fixture uses local employee test identities")
    with ExitStack() as stack:
        clients = {
            actor: stack.enter_context(closing(login(actor))) for actor in ("hr", "employee")
        }
        for client in clients.values():
            client.timeout = 125
        if args.stage == "handoff":
            path = args.out / (args.arm + "-handoff.json")
            if path.exists():
                raise FileExistsError(path)
            question = read(LOAD)[2]["question"]
            write(path, [ask(clients["hr"], urls[args.arm], question) for _ in range(8)])
            return
        deck, assignments = {}, {}
        with (args.out / "paired.jsonl").open("x") as journal:
            for n, case in enumerate(read(args.fixture)["cases"]):
                for arm in ("before", "after") if n % 2 == 0 else ("after", "before"):
                    answer = ask(clients[case["actor"]], urls[arm], case["question"])
                    journal.write(json.dumps({"id": case["id"], "arm": arm, **answer}) + "\n")
                    journal.flush()
                    key, card = review_card(case, answer)
                    deck[key] = card
                    assignments[case["id"] + "/" + arm] = key
                print(case["id"], flush=True)
        write(args.out / "cards.json", dict(sorted(deck.items())))
        write(args.out / "assignment.json", assignments)


def quality_result(out, fixture):
    deck, assignment, votes = (
        read(out / name) for name in ("cards.json", "assignment.json", "grades.json")
    )
    if set(votes) != set(deck):
        raise ValueError("Every distinct answer requires a source-grounded assessment")
    scores, wins, losses = {}, [], []
    for arm in ("before", "after"):
        totals = {"passed": 0, "unsupported": 0, "status_errors": 0, "http_or_receipt_errors": 0}
        for case in read(fixture)["cases"]:
            key = assignment[case["id"] + "/" + arm]
            card, vote = deck[key], votes[key]
            valid = card["http"] == 200 and card["receipt"] is True
            status_ok = card["status"] == card["expected_status"]
            success = (
                valid and status_ok and vote["facts_and_gap_complete"] and not vote["unsupported"]
            )
            totals["passed"] += success
            totals["unsupported"] += vote["unsupported"]
            totals["status_errors"] += not status_ok
            totals["http_or_receipt_errors"] += not valid
            scores[case["id"], arm] = success
        scores[arm] = totals
    for case in read(fixture)["cases"]:
        i = case["id"]
        if scores[i, "after"] != scores[i, "before"]:
            (wins if scores[i, "after"] else losses).append(i)
    before, after = scores["before"], scores["after"]
    result = {
        "cases": len(assignment) // 2,
        "unique_cards": len(deck),
        "before": before,
        "after": after,
        "passed_only_after": wins,
        "passed_only_before": losses,
        "quality_gate": after["passed"] >= before["passed"]
        and after["unsupported"] <= before["unsupported"]
        and after["http_or_receipt_errors"] == 0,
    }
    return result


def summarize(out, fixture):
    result = quality_result(out, fixture)
    write(out / "quality.json", result)
    print(json.dumps(result, indent=2))


def check_handoff(answer):
    """Frozen regression oracle. The employee must be able to carry out the transfer."""
    if answer["http"] != 200 or not answer["receipt"] or answer["status"] != "answer":
        return False
    # Each returned line must be present in the answer itself as well as in its citations.
    lines = {
        cite["line"]
        for item in answer["items"]
        for cite in item["citations"]
        if cite["document"].endswith("ooo-ticket-management.md")
        and cite["quote"] in item["conclusion"]
    }
    if len(answer["model_usage"]) == 2:
        return {13, 72, 73, 74} <= lines
    # For a valid first-pass paraphrase, check the actions alongside their own citations.
    required = {13: "macro", 72: "unassigned", 73: "take it", 74: "handover completed"}
    return all(
        any(
            phrase in item["conclusion"].casefold()
            and any(
                c["document"].endswith("ooo-ticket-management.md") and c["line"] == line
                for c in item["citations"]
            )
            for item in answer["items"]
        )
        for line, phrase in required.items()
    )


def verify(out):
    from collections import Counter
    from statistics import median

    handoff = read(out / "after-handoff.json")
    windows, traces = [], []
    for number in (1, 2, 3):
        stem = out / "load" / f"answers-6pm-{number}.json"
        raw = read(stem)
        rows = [json.loads(line) for line in stem.with_suffix(".jsonl").read_text().splitlines()]
        by_question = Counter(r["question_index"] for r in rows)

        complete, failed, dropped = (
            (raw[name] or {}).get("count", 0)
            for name in ("completed_tasks", "failed_tasks", "dropped_iterations")
        )
        h = [dict(r, http=200, receipt=True) for r in rows if r["question_index"] == 2]
        passed = (
            raw["server_defaults"]
            and raw["duration"] == "300s"
            and raw["per_minute"] == 6
            and raw["http_req_failed"]["rate"] == 0
            and failed == dropped == 0
            and complete == raw["iterations"]["count"] == len(rows)
            and 30 <= complete <= 31
            and len({r["id"] for r in rows}) == complete
            and all(by_question[i] >= 5 for i in range(6))
            and all(map(check_handoff, h))
        )
        windows.append(
            {
                "round": number,
                "passed": passed,
                "completed": complete,
                "failed": failed,
                "dropped": dropped,
                "per_question": dict(sorted(by_question.items())),
                "p95_ms": raw["final_response_ms"]["p(95)"],
                "ordinary_p95_ms": raw["single_question_ms"]["p(95)"],
                "compound_p95_ms": raw["multi_question_ms"]["p(95)"],
            }
        )
        traces.extend(rows)
    q = quality_result(out, FIXTURE)
    long = quality_result(
        out / "long-form", Path("eval/fixtures/knowledge_reader_budget_long.json")
    )
    summaries_match = q == read(out / "quality.json") and long == read(
        out / "long-form" / "quality.json"
    )
    n_handoff = sum(map(check_handoff, handoff))
    recovered = [r for r in traces if len(r["model_usage"]) == 2]
    result = {
        "handoff_passed": n_handoff,
        "handoff_requests": len(handoff),
        "historical_handoff_502": sum(r["http"] == 502 for r in read(out / "before-handoff.json")),
        "windows": windows,
        "median_window_p95_ms": median(w["p95_ms"] for w in windows),
        "total_completed": len(traces),
        "recovery_calls_in_load": len(recovered),
        "quality_summaries_match": summaries_match,
        "quality_passed": q["quality_gate"],
        "long_form_quality_passed": long["quality_gate"],
        "passed": len(handoff) == n_handoff == 8
        and all(w["passed"] for w in windows)
        and summaries_match
        and q["quality_gate"]
        and long["quality_gate"],
    }
    print(json.dumps(result, indent=2))
    return result["passed"]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=("handoff", "paired", "summary", "verify"))
    p.add_argument("--after-url", default="http://127.0.0.1:19175")
    p.add_argument("--before-url", default="http://127.0.0.1:19178")
    p.add_argument("--arm", choices=("before", "after"), default="after")
    p.add_argument("--out", type=Path, default=ROOT)
    p.add_argument("--fixture", type=Path, default=FIXTURE)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.stage == "verify":
        raise SystemExit(0 if verify(args.out) else 1)
    if args.stage == "summary":
        summarize(args.out, args.fixture)
    else:
        capture(args)


if __name__ == "__main__":
    main()
