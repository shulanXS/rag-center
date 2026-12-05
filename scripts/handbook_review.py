"""Mask context condition for review, then aggregate checked answer and support labels."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from scripts.handbook_eval import snapshot


def cards(result):
    pool, assign = {}, {}
    for r in result["records"]:
        for arm in ("actual", "gold", "empty"):
            a = r[arm]
            row = {k: a[k] for k in ("kind", "answer", "sources")}
            row.update(task=r["id"], question=r["question"], expected=r["expected"])
            code = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:10]
            pool[code] = row
            assign[(r["id"], arm)] = code
    return pool, assign


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["mask", "score"])
    p.add_argument("root", type=Path)
    a = p.parse_args()
    data = json.loads((a.root / "test_answers.json").read_text())
    if not data["complete"]:
        raise ValueError("Incomplete answer run")
    pool, assign = cards(data)
    if a.action == "mask":
        snapshot(a.root / "blind_cards.json", {k: pool[k] for k in sorted(pool)})
        return
    grades = json.loads((a.root / "review_labels.json").read_text())
    if set(grades) != set(pool):
        raise ValueError("One grade required per unique card")
    summary = {}
    for arm in ("actual", "gold", "empty"):
        counts = Counter()
        for r in data["records"]:
            key = assign[r["id"], arm]
            card = pool[key]
            grade = grades[key]
            correct, supported = grade["complete"], grade["supported_claims"]
            if supported > len(card["sources"]):
                raise ValueError(key)
            counts["tasks"] += 1
            counts["claims"] += len(card["sources"])
            counts["supported_claims"] += supported
            if r["gold_ranges"]:
                counts["answerable"] += 1
                counts["complete_supported"] += bool(correct and supported == len(card["sources"]))
                counts["false_abstain"] += card["kind"] == "insufficient"
            else:
                counts["unanswerable"] += 1
                counts["correct_abstain"] += card["kind"] == "insufficient"
        summary[arm] = dict(counts)
    snapshot(a.root / "review_summary.json", summary)
    print(summary)


if __name__ == "__main__":
    main()
