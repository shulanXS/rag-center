"""Run and verify a source-anchored DeepSeek smoke panel through authenticated employee routes."""

import argparse
import json
import re
from contextlib import ExitStack, closing
from pathlib import Path

from scripts.knowledge_login import PUBLIC, login
from scripts.knowledge_reader_budget import ask, check_handoff, read, write

FIXTURE = Path("eval/fixtures/deepseek_smoke.json")


def capture(out):
    from app.knowledge import service

    out.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        clients = {
            actor: stack.enter_context(closing(login(actor))) for actor in ("hr", "employee")
        }
        records = []
        for case in read(FIXTURE):
            client = clients[case["actor"]]
            client.timeout = 125
            answer = ask(client, PUBLIC, case["question"])
            valid_sources = True
            for item in answer["items"]:
                for cite in item["citations"]:
                    source = client.get(cite["url"]).raise_for_status().json()
                    valid_sources &= any(
                        c == cite for _, c in service.evidence_lines([source], 10**8)
                    )
            records.append({"id": case["id"], "sources_match": valid_sources, "answer": answer})
        write(out / "questions.json", records)


def passes(case, row):
    answer = row["answer"]
    if answer["http"] != 200 or not answer["receipt"] or not row["sources_match"]:
        return False
    items = answer["items"]
    if not case["document"]:
        return (
            answer["status"] == "insufficient"
            and bool(items)
            and all(i["status"] == "missing" and not i["citations"] for i in items)
        )
    return answer["status"] == "answer" and all(
        any(
            i["status"] == "supported"
            and re.search(fact, i["conclusion"], re.IGNORECASE)
            and any(
                c["document"].endswith(case["document"])
                and re.search(fact, c["quote"], re.IGNORECASE)
                for c in i["citations"]
            )
            for i in items
        )
        for fact in case["facts"]
    )


def verify(out, require_load):
    regression = read(out / "after-handoff.json")
    cases, records = read(FIXTURE), read(out / "questions.json")
    if [r["id"] for r in records] != [c["id"] for c in cases]:
        raise ValueError("Incomplete question panel")
    checks = {c["id"]: passes(c, r) for c, r in zip(cases, records, strict=True)}
    count = sum(check_handoff(a) for a in regression)
    result = {"handoff_pass": count, "handoff_n": len(regression), "questions": checks}
    passed = count == len(regression) == 8 and all(checks.values())
    window = out / "load" / "answers-6pm-1.json"
    if require_load or window.exists():
        metrics = read(window)

        def value(key):
            return (metrics[key] or {}).get("count", 0)

        traces = [
            json.loads(line) for line in window.with_suffix(".jsonl").read_text().splitlines()
        ]
        complete, failed, dropped = (
            value(k) for k in ("completed_tasks", "failed_tasks", "dropped_iterations")
        )
        result["load"] = {
            "complete": complete,
            "failed": failed,
            "dropped": dropped,
            "p95_ms": metrics["final_response_ms"]["p(95)"],
        }
        passed &= (
            30 <= complete <= 31
            and complete == len(traces) == value("iterations")
            and not failed
            and not dropped
            and metrics["per_minute"] == 6
            and metrics["duration"] == "300s"
            and metrics["server_defaults"] is True
            and len({t["id"] for t in traces}) == complete
        )
    print(json.dumps({**result, "passed": passed}, indent=2))
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run", "verify"])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--require-load", action="store_true")
    args = parser.parse_args()
    if args.action == "run":
        capture(args.out)
    else:
        raise SystemExit(0 if verify(args.out, args.require_load) else 1)
