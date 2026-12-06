"""Recompute the mixed-format decision from blind grades, API drills and complete k6 windows."""

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import median

from scripts.knowledge_cross_load import interrupted_window


def jsonl(path):
    return [json.loads(s) for s in path.read_text().splitlines()]


def quality(root):
    keys = json.loads((root / "blind/key.json").read_text())
    review = json.loads((root / "blind/review.json").read_text())
    assert set(keys.values()) == set(review["cards"])
    details = {}
    counts = {}
    passed = {}
    for arm in ("single", "targeted"):
        logs = [r for r in jsonl(root / "holdout.jsonl") if r["arm"] == arm]
        by_kind = {}
        agg = Counter()
        correct = set()
        for r in logs:
            key = keys["/".join([r["id"], r["mode"], arm])]
            grade = review["cards"][key]
            passed_card = grade["grade"] == "pass"
            if passed_card:
                correct.add(r["id"])
            k = by_kind.setdefault(r["kind"], [0, 0])
            k[0] += int(passed_card)
            k[1] += 1
            agg["facts"] += len(r["expected"])
            for field in ["golds_at20", "golds_in_first_pack", "golds_cited"]:
                agg[field] += len(r[field])
            a = r["answer"]
            agg["attempts"] += int(a["supplement_attempted"])
            agg["new_evidence"] += int(a["supplement_new_evidence"])
            agg["unsupported_answers"] += int("unsupported" in grade.get("flags", []))
            agg["supported_status_items"] += sum(i["status"] == "supported" for i in a["items"])
            agg["unsupported_items"] += len(grade.get("unsupported_item_indices", []))
            agg["incorrect_refusals"] += int("refusal" in grade.get("flags", []))
            for u in a["model_usage"]:
                agg["prompt_tokens"] += u.get("prompt_tokens", u.get("prompt_eval_count", 0))
                agg["output_tokens"] += u.get("completion_tokens", u.get("eval_count", 0))
            details.setdefault(r["id"], {})[arm] = grade
        if len(logs) != 32 or len({r["id"] for r in logs}) != 32:
            raise ValueError("Incomplete paired holdout")
        passed[arm] = correct
        counts[arm] = {**agg, "correct": len(correct), "questions": len(logs), "by_kind": by_kind}
    delta = len(passed["targeted"]) - len(passed["single"])
    tokens = sum(
        counts["targeted"][k] - counts["single"][k] for k in ["prompt_tokens", "output_tokens"]
    )
    return {
        "profiles": counts,
        "fixes": sorted(passed["targeted"] - passed["single"]),
        "regressions": sorted(passed["single"] - passed["targeted"]),
        "net_correct": delta,
        "delta_tokens": tokens,
        "tokens_per_net_gain": tokens / delta if delta > 0 else None,
        "assessor": review["assessor"],
        "by_question": details,
    }


def load_windows(root):
    answer_gates = []
    comparisons = []
    search = []
    missing, interrupted = [], []
    for phase, rates in [("answers", (6, 15, 30)), ("search", (60, 120, 300))]:
        for rate in rates:
            groups = {}
            for arm in ("single", "targeted") if phase == "answers" else ("single",):
                windows = []
                for rep in (1, 2, 3):
                    path = root / "load" / arm / f"{phase}-{rate}pm-{rep}.json"
                    if not path.is_file():
                        missing.append(str(path.relative_to(root)))
                        continue
                    w = json.loads(path.read_text())
                    if w["duration"] != "300s" or w["per_minute"] != rate:
                        raise ValueError("Unexpected measurement window " + str(path))
                    if interrupted_window(w, 300):
                        interrupted.append(str(path.relative_to(root)))
                        continue
                    windows.append(w)
                if len(windows) != 3:
                    continue

                def count(key, windows=windows):
                    return sum(int((w.get(key) or {}).get("count", 0)) for w in windows)

                def p95(key, windows=windows):
                    p = [w[key]["p(95)"] for w in windows if w.get(key) and "p(95)" in w[key]]
                    return round(median(p), 2) if len(p) == 3 else None

                groups[arm] = {
                    "completed": count("completed_tasks"),
                    "failed": count("failed_tasks"),
                    "dropped": count("dropped_iterations"),
                    "p95_ms": p95("final_response_ms"),
                    "simple_p95_ms": p95("single_question_ms"),
                    "compound_p95_ms": p95("multi_question_ms"),
                    "attempts": count("supplement_attempts"),
                    "novel": count("supplement_with_new_evidence"),
                    "triggered_p95_ms": p95("supplement_ms"),
                }
            if phase == "search" and groups:
                search.append({"per_minute": rate, **groups["single"]})
            if phase == "answers" and len(groups) == 2:
                s, t = groups["single"], groups["targeted"]
                ratios = {}
                clean = all(
                    not v["failed"] and not v["dropped"] and v["completed"] > 0
                    for v in groups.values()
                )
                clean = clean and t["attempts"] > 0 and t["novel"] > 0
                for field, limit in [("simple_p95_ms", 1.2), ("compound_p95_ms", 2.0)]:
                    ratio = t[field] / s[field] if s[field] and t[field] else None
                    clean = clean and ratio is not None and ratio <= limit
                    ratios[field] = round(ratio, 4) if ratio is not None else None
                answer_gates.append(clean)
                comparisons.append(
                    {
                        "per_minute": rate,
                        "profiles": groups,
                        "targeted_over_single": ratios,
                        "pass": clean,
                    }
                )
    return {
        "answers": comparisons,
        "search": search,
        "missing": missing,
        "interrupted": interrupted,
        "passed": not missing and not interrupted and all(answer_gates),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--out", type=Path)
    a = p.parse_args()
    q = quality(a.root)
    perf = load_windows(a.root)
    drills = json.loads((a.root / "drills.json").read_text())
    good = (
        drills["unauthorized_inputs"] == 0
        and drills["receipt_after_restrict"] == 409
        and drills["document_acl_survives_revision_and_rename"]
        and drills["model_calls_after_prior_revoke"] == 0
        and drills.get("library_move_intersects_old_and_destination_acl", False)
        and drills.get("reintroduction_after_deletion_preserves_restriction", False)
        and drills.get("revoke_second_round_only_input", {}).get("status") == 409
    )
    result = {
        "quality": q,
        "load": perf,
        "document_access_passed": good,
        "enable_targeted": bool(q["net_correct"] > 0 and good and perf["passed"]),
    }
    report = json.dumps(result, indent=2) + "\n"
    if a.out:
        a.out.write_text(report)
    else:
        print(report, end="")


if __name__ == "__main__":
    main()
