"""Compare a concise reader prompt using authenticated, interleaved employee requests."""

import argparse
import json
import time
from contextlib import ExitStack, closing
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

from scripts.knowledge_login import login
from scripts.knowledge_reader_budget import ask, review_card

OUT = Path("eval/results/knowledge/grounding-profile")
CASES = (
    "budget-02",
    "budget-08",
    "budget-09",
    "budget-15",
    "budget-20",
    "budget-21",
    "long-01",
    "long-04",
)
CANDIDATE = " Use compact JSON. Keep topics to short names. Answer each requested part once and omit repeated background. Retain required conditions, exceptions, and actionable steps."


def get_cases():
    fixtures = [
        Path("eval/fixtures/knowledge_reader_budget.json"),
        Path("eval/fixtures/knowledge_reader_budget_long.json"),
    ]
    cases = {c["id"]: c for f in fixtures for c in json.loads(f.read_text())["cases"]}
    return [cases[i] for i in CASES]


def captures(args):
    cases = get_cases()
    urls = [args.url] + ([args.compare] if args.compare else [])
    if len(set(urls)) != len(urls):
        raise ValueError("Comparison needs separate servers")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x") as out, ExitStack() as stack:
        clients = {c["actor"]: None for c in cases}
        headers = []

        def observe(response):
            if response.request.method == "POST" and response.request.url.path == "/api/answers":
                headers.append(response.headers.get("Server-Timing", ""))

        for actor in clients:
            client = stack.enter_context(closing(login(actor)))
            client.timeout = 125
            client.event_hooks["response"].append(observe)
            clients[actor] = client
        for url in urls:
            warm = ask(clients[cases[0]["actor"]], url, cases[0]["question"])
            if warm["http"] != 200 or not warm["receipt"]:
                raise ValueError("Reader warmup failed")
        for repeat in range(args.rounds):
            for pos, c in enumerate(cases):
                for url in urls if (pos + repeat) % 2 == 0 else reversed(urls):
                    headers.clear()
                    start = time.perf_counter()
                    answer = ask(clients[c["actor"]], url, c["question"])
                    elapsed = (time.perf_counter() - start) * 1000
                    if len(headers) != 1 or not headers[0]:
                        raise ValueError("Endpoint did not emit Server-Timing")
                    stages = dict(x.strip().split(";dur=") for x in headers[0].split(","))
                    row = {
                        "id": c["id"],
                        "round": repeat + 1,
                        "arm": "baseline" if url == urls[0] else "candidate",
                        "wall_ms": round(elapsed, 2),
                        "stages_ms": {k: float(v) for k, v in stages.items()},
                        **answer,
                    }
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")
                    out.flush()
                print(c["id"], repeat + 1, flush=True)


def review(path, rounds, make_cards=False):
    rows = [json.loads(s) for s in path.read_text().splitlines()]
    cases = {c["id"]: c for c in get_cases()}
    deck = {}
    pairs = {}
    for r in rows:
        k, card = review_card(cases[r["id"]], r)
        deck[k] = card
        group = pairs.setdefault((r["id"], r["round"]), {})
        if r["arm"] in group:
            raise ValueError("Duplicate response in paired capture")
        group[r["arm"]] = (r, k)
    expected = {(case, repeat) for case in cases for repeat in range(1, rounds + 1)}
    if set(pairs) != expected:
        raise ValueError("Missing or unexpected case/round in paired capture")
    if make_cards:
        with path.with_name("profile-cards.json").open("x") as f:
            json.dump(dict(sorted(deck.items())), f, indent=2)
            f.write("\n")
        return
    if any(set(g) != {"baseline", "candidate"} for g in pairs.values()):
        raise ValueError("Incomplete paired capture")
    votes = json.loads(path.with_name("profile-grades.json").read_text())
    if set(votes) != set(deck):
        raise ValueError("Every distinct response requires a grade")
    arms = {}
    passed = {}
    for arm in ("baseline", "candidate"):
        records = [g[arm] for g in pairs.values()]
        stages = {
            key: round(median(r["stages_ms"][key] for r, k in records if key in r["stages_ms"]), 2)
            for key in sorted(set().union(*(r["stages_ms"] for r, k in records)))
        }
        for r, k in records:
            passed[r["id"], r["round"], arm] = bool(
                r["http"] == 200
                and r["receipt"]
                and r["status"] == cases[r["id"]]["expected_status"]
                and votes[k]["facts_and_gap_complete"]
                and not votes[k]["unsupported"]
            )
        arms[arm] = {
            "requests": len(records),
            "fully_supported": sum(v for key, v in passed.items() if key[-1] == arm),
            "http_or_receipt_errors": sum(r["http"] != 200 or not r["receipt"] for r, k in records),
            "unsupported": sum(votes[k]["unsupported"] for r, k in records),
            "output_tokens": sum(
                u.get("completion_tokens", u.get("eval_count", 0))
                for r, k in records
                for u in r["model_usage"]
            ),
            "wall_median_ms": round(median(r["wall_ms"] for r, k in records), 2),
            "stage_medians_ms": stages,
            "model_wall_share": round(
                sum(r["stages_ms"].get("model", 0) for r, k in records)
                / sum(r["stages_ms"]["total"] for r, k in records),
                4,
            ),
        }
    gain = median(
        1 - g["candidate"][0]["wall_ms"] / g["baseline"][0]["wall_ms"] for g in pairs.values()
    )
    losses = [list(p) for p in pairs if passed[*p, "baseline"] and not passed[*p, "candidate"]]
    wins = [list(p) for p in pairs if not passed[*p, "baseline"] and passed[*p, "candidate"]]
    result = {
        "arms": arms,
        "paired_median_latency_reduction": round(gain, 4),
        "wins": wins,
        "losses": losses,
        "screen_pass": gain >= 0.10
        and not losses
        and arms["candidate"]["unsupported"] <= arms["baseline"]["unsupported"]
        and not arms["candidate"]["http_or_receipt_errors"],
    }
    with path.with_name("profile-summary.json").open("x") as f:
        json.dump(result, f, indent=2)
        f.write("\n")
    print(json.dumps(result, indent=2))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("capture", "candidate", "cards", "report"))
    p.add_argument("--url", default="http://127.0.0.1:19175")
    p.add_argument("--compare")
    p.add_argument("--rounds", type=int, default=2)
    p.add_argument("--out", type=Path, default=OUT / "profile.jsonl")
    a = p.parse_args()
    if any(urlsplit(u).hostname != "127.0.0.1" for u in [a.url, a.compare] if u) or a.rounds < 1:
        p.error("Use loopback endpoints and a positive number of rounds")
    if a.action in ("cards", "report"):
        review(a.out, a.rounds, make_cards=a.action == "cards")
    elif a.action == "candidate":
        import uvicorn

        from app.knowledge import reader

        reader.GUIDE += CANDIDATE
        uvicorn.run(
            "app.knowledge.api:app",
            host="127.0.0.1",
            port=urlsplit(a.url).port,
            access_log=False,
            log_level="warning",
        )
    else:
        captures(a)


if __name__ == "__main__":
    main()
