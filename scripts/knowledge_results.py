"""Create blinded evaluation cards and aggregate replayable metrics from JSONL and k6."""

import argparse
import hashlib
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median

from scripts.knowledge_eval import cases, raw_lines


def read(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def blind(root, out):
    source = raw_lines()
    labels = {key: (kind, q, f) for key, kind, q, f in cases("holdout")}
    answers = read(root / "holdout-reader.jsonl")
    if len(answers) != 4 * len(labels):
        raise ValueError("Incomplete holdout evaluation")
    cards = {}
    for r in answers:
        if r["arm"] not in ("dense", "dense+1"):
            continue
        key = r["id"]
        kind, question, facts = labels[key]
        quotes = [c["quote"] for c in r["citations"]]
        payload = json.dumps([key, r["status"], r["clarification"], quotes])
        cid = hashlib.sha256(payload.encode()).hexdigest()[:10]
        card = cards.setdefault(
            cid,
            {
                "card": cid,
                "id": key,
                "question": question,
                "status": r["status"],
                "clarification": r["clarification"],
                "quotes": quotes,
                "expected_status": {"partial": "partial", "none": "insufficient"}.get(
                    kind, "answer"
                ),
                "reference": [
                    [[source[tuple(p)] for p in alternative] for alternative in group]
                    for group in facts
                ],
            },
        )
        if card["quotes"] != quotes:
            raise ValueError("Card hash collision")
        r["card"] = cid
    cards = list(cards.values())
    random.Random(381).shuffle(cards)
    out.mkdir(parents=True, exist_ok=True)
    (out / "cards.jsonl").write_text("".join(json.dumps(r) + "\n" for r in cards))
    (out / "key.json").write_text(
        json.dumps({r["id"] + ":" + r["arm"]: r["card"] for r in answers if "card" in r}, indent=2)
        + "\n"
    )


def aggregate(root):
    report = {}
    for split in ("dev", "holdout"):
        data = read(root / f"{split}-rank.jsonl")
        ranked = {}
        for mode in ("bm25", "dense", "rrf"):
            labeled = [r for r in data if r["facts"]]
            ranked[mode] = {
                "labeled_questions": len(labeled),
                "facts": sum(r["facts"] for r in labeled),
                "found20": sum(r[mode]["found"] for r in labeled),
                "packed": sum(r[mode]["packed"] for r in labeled),
                "macro_fact_recall20": round(
                    mean(r[mode]["found"] / r["facts"] for r in labeled), 4
                ),
                "ndcg10": round(mean(r[mode]["ndcg10"] for r in labeled), 4),
            }
        report[split + "_retrieval"] = ranked
    data = read(root / "holdout-reader.jsonl")
    scored = defaultdict(list)
    for row in data:
        scored[row["arm"]].append(row)
    report["holdout_reader"] = {}
    for arm, rows in scored.items():
        ok = [r for r in rows if r["status_match"] and r["supported_facts"] == r["facts"]]
        report["holdout_reader"][arm] = {
            "n": len(rows),
            "exact_anchors_and_status": len(ok),
            "matched_status": sum(r["status_match"] for r in rows),
            "found_facts": sum(r["supported_facts"] for r in rows),
            "packed_facts": sum(r["packed"] for r in rows),
            "expected_facts": sum(r["facts"] for r in rows),
            "anchor_pass_by_kind": dict(Counter(r["kind"] for r in ok)),
            "exact_passes_with_additional_lines": sum(r["extra_lines"] > 0 for r in ok),
        }
    review = root / "blind" / "review.json"
    if review.exists():
        mapping = json.loads((root / "blind" / "key.json").read_text())
        verdict = json.loads(review.read_text())
        if set(verdict["verdicts"]) != set(mapping.values()):
            raise ValueError("Missing or unmatched blinded judgments")
        judges = {}
        for arm in ("dense", "dense+1"):
            passed = {
                key.split(":")[0]
                for key, cid in mapping.items()
                if key.endswith(":" + arm) and verdict["verdicts"][cid] == "pass"
            }
            judges[arm] = passed
        report["blinded"] = {
            "reviewer": verdict["reviewer"],
            "n": len(scored["dense"]),
            "passes": {arm: len(keys) for arm, keys in judges.items()},
            "repaired": sorted(judges["dense+1"] - judges["dense"]),
            "regressed": sorted(judges["dense"] - judges["dense+1"]),
        }
        groups = defaultdict(set)
        for key, kind, _, facts in cases("holdout"):
            groups[kind].add(key)
            for doc in {doc for group in facts for option in group for doc, _ in option}:
                groups[doc].add(key)
        report["blinded"]["paired_groups"] = {
            group: {
                "n": len(keys),
                "dense": len(judges["dense"] & keys),
                "bounded": len(judges["dense+1"] & keys),
                "repairs": len((judges["dense+1"] - judges["dense"]) & keys),
                "regressions": len((judges["dense"] - judges["dense+1"]) & keys),
            }
            for group, keys in sorted(groups.items())
        }
    for folder in sorted(root.glob("load-*")):
        load = []
        for file in sorted(folder.glob("*.json")):
            row = json.loads(file.read_text())

            def get(k, field, default=0, row=row):
                return (row.get(k) or {}).get(field, default)

            load.append(
                {
                    "cell": file.stem,
                    "duration": row["duration"],
                    "done": get("completed_tasks", "count"),
                    "errors": get("failed_tasks", "count"),
                    "dropped": get("dropped_iterations", "count"),
                    "p95_ms": get("final_response_ms", "p(95)", None),
                    "single_p95_ms": get("single_question_ms", "p(95)", None),
                    "multi_p95_ms": get("multi_question_ms", "p(95)", None),
                }
            )
        report[folder.name] = load
    baseline = {r["cell"]: r for r in report.get("load-dense", [])}
    candidate = {r["cell"]: r for r in report.get("load-bounded", [])}
    ratios = {}
    for rate in (6, 15, 30):
        names = [f"answers-{rate}pm-{n}" for n in (1, 2, 3)]
        if not all(n in baseline and n in candidate for n in names):
            continue
        clean = all(
            not (rows[n]["errors"] or rows[n]["dropped"]) and rows[n]["duration"] == "300s"
            for n in names
            for rows in (baseline, candidate)
        )
        ratios[str(rate)] = {"clean": clean}
        for category in ("single", "multi"):
            metric = category + "_p95_ms"
            denominator = median(baseline[n][metric] for n in names)
            numerator = median(candidate[n][metric] for n in names)
            ratios[str(rate)][category] = numerator / denominator
    quality = report.get("blinded", {}).get("passes", {})
    measured = all(str(rate) in ratios for rate in (6, 15, 30))
    performance = all(
        r["clean"] and r["single"] <= 1.2 and r["multi"] <= 2.0 for r in ratios.values()
    )
    drill_file = root / "drills.json"
    acl_ok = False
    if drill_file.exists():
        access = json.loads(drill_file.read_text())["access"]
        acl_ok = (
            access.get("revoke_before_input_model_calls") == 0
            and access.get("revoke_after_accept_publish") == 409
            and access.get("uncited_input_withdrawal_blocks_history") is True
        )
    report["release_gate"] = {
        "p95_ratios": ratios,
        "all_matched_cells": measured,
        "authorization_passed": acl_ok,
        "rule": "Median of the three per-round p95s for each query type at matched arrival rate. Require no failed or dropped tasks, single <=1.2x, compound <=2.0x, positive blinded quality delta and passing access drills.",
        "eligible": bool(
            measured
            and quality
            and performance
            and acl_ok
            and quality["dense+1"] > quality["dense"]
        ),
    }
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["blind", "summary"])
    p.add_argument("root", type=Path)
    p.add_argument("--out", type=Path, help="Save the aggregate JSON to this path.")
    a = p.parse_args()
    if a.action == "blind":
        blind(a.root, a.root / "blind")
    else:
        serialized = json.dumps(aggregate(a.root), indent=2) + "\n"
        if a.out:
            a.out.write_text(serialized)
        else:
            print(serialized, end="")
