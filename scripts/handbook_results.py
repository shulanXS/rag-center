"""Recompute paired retrieval metrics, grounded-answer outcomes and k6 summaries."""

import argparse
import collections
import hashlib
import json
import math
import random
import statistics
from pathlib import Path

import numpy as np

from scripts.handbook_data import evidence_coverage
from scripts.handbook_eval import FIXTURE, metrics, snapshot

ROOT = Path("eval/results/handbook_en")


def data(name):
    return json.loads((ROOT / name).read_text())


def paired(rows, left, right):
    eligible = [r for r in rows if r["gold"]]
    families = collections.defaultdict(list)
    for r in eligible:
        families[r["family"]].append(r[left]["ndcg10"] - r[right]["ndcg10"])
    rng = random.Random(5904)
    groups = list(families.values())
    samples = [
        statistics.mean(v for g in rng.choices(groups, k=len(groups)) for v in g)
        for _ in range(2000)
    ]
    return {
        "families": len(groups),
        "questions": len(eligible),
        "mean": statistics.mean(v for g in groups for v in g),
        "paired_cluster_ci95": np.percentile(samples, [2.5, 97.5]).tolist(),
    }


def resources():
    path = ROOT / "load_resources.jsonl"
    if not path.exists():
        return {}
    samples = [json.loads(line) for line in path.read_text().splitlines()]
    stats = {}
    for phase in ("search", "answers"):
        group = [s for s in samples if s["next_summary"].startswith(phase + "-")]
        if not group:
            continue
        stats[phase] = {
            "samples": len(group),
            "first_sample_utc": group[0]["utc"],
            "last_sample_utc": group[-1]["utc"],
            "max_sampled_tcp_accept_queue": {
                name: max(s["tcp_accept_queue"].get(name, 0) for s in group)
                for name in ("employee_api", "encoder", "ollama")
            },
            "max_gpu_used_mib": max(
                (s["gpu_used_mib"] for s in group if "gpu_used_mib" in s), default=None
            ),
            "max_sampled_ollama_vram_bytes": max(
                (m["size_vram"] for s in group for m in s.get("resident_models", [])), default=None
            ),
        }
    return stats


def summary():
    ranked = data("test_rank.json")
    fixture = [json.loads(line) for line in FIXTURE.read_text().splitlines()]
    fixture_sha = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    for run in (ranked, data("test_answers.json"), data("dev_tuned.json")):
        if run["fixture_sha256"] != fixture_sha:
            raise ValueError("The benchmark fixture differs from the one used for measurement")
    sources = {
        split: {source for q in fixture if q["split"] == split for source, _ in q["gold"]}
        for split in ("dev", "test")
    }
    if sources["dev"] & sources["test"]:
        raise ValueError("Development and test share labeled source documents")
    tasks = {q["id"]: q for q in fixture if q["gold"]}
    anchor_scores = collections.defaultdict(list)
    for c in ranked["records"]:
        if c["gold"]:
            for mode in ["bm25", "vector", "hybrid"]:
                task = tasks[c["id"]]
                groups = task.get("evidence_groups", [[point] for point in task["gold"]])
                anchor_scores[mode].append(evidence_coverage(groups, c[mode]["ranked"], 20))
                for k, v in metrics(c["gold"], c[mode]["ranked"]).items():
                    assert math.isclose(v, c[mode][k]), (c["id"], mode, k)
    follow = data("followon_rank.json")["cases"]
    follow_review = data("followon_review.json")["cases"]
    fresh_fixture = [
        json.loads(line)
        for line in Path("eval/fixtures/handbook_followon_en.jsonl").read_text().splitlines()
    ]
    fresh_answers = data("followon.json")["cases"]
    if len(fresh_answers) != len(fresh_fixture) or any(
        {k: row[k] for k in expected} != expected
        for row, expected in zip(fresh_answers, fresh_fixture, strict=True)
    ):
        raise ValueError("The follow-on answer archive differs from its questions or rubric")
    counts = data("review_summary.json")
    files = sorted((ROOT / "load").glob("*.json"))
    groups = collections.defaultdict(list)
    for f in files:
        phase, rate, _ = f.stem.split("-")
        if phase not in {"search", "answers"}:
            continue
        d = json.loads(f.read_text())
        groups[(phase, int(rate.removesuffix("pm")))].append(d)
    cells = []
    for (phase, perminute), runs in sorted(groups.items()):

        def count(m, runs=runs):
            return sum((r[m] or {}).get("count", 0) for r in runs)

        cells.append(
            {
                "phase": phase,
                "offered_per_second": perminute / 60,
                "rounds": len(runs),
                "completed": count("completed_tasks"),
                "failed": count("failed_tasks"),
                "dropped": count("dropped_iterations"),
                "per_run_p50_ms": [
                    r["final_response_ms"]["med"] for r in runs if r["final_response_ms"]
                ],
                "per_run_p95_ms": [
                    r["final_response_ms"]["p(95)"] for r in runs if r["final_response_ms"]
                ],
            }
        )
    return {
        "v1_employee": ranked["summary"],
        "v1_macro_source_line_recall_at_20": {
            m: statistics.mean(v) for m, v in anchor_scores.items()
        },
        "rrf_minus_dense": paired(ranked["records"], "hybrid", "vector"),
        "dense_minus_bm25": paired(ranked["records"], "vector", "bm25"),
        "first_reader": counts,
        "followon": {
            "answered_completely": sum(x["passed"] for x in follow_review.values()),
            "total": len(follow_review),
            "required_evidence_in_reader_context": sum(
                r["all_required_in_reader_context"] is True for r in follow
            ),
            "with_evidence": sum(bool(r["gold"]) for r in follow),
            "all_gold_lines_in_serialized_request": sum(
                r["all_gold_lines_in_serialized_request"] is True for r in follow
            ),
            "single_query_ndcg10": {
                m: statistics.mean(r[m]["ndcg10"] for r in follow if r["gold"])
                for m in ("bm25", "vector", "hybrid")
            },
        },
        "scifact": data("scifact.json")["metrics"],
        "access": data("access.json")["passed"],
        "load_cells": cells,
        "resource_sampling": resources(),
        "postfix_peak_answer_run": data("postfix_load/answers-30pm-1.json")
        if (ROOT / "postfix_load/answers-30pm-1.json").is_file()
        else None,
        "postfix_validation": data("postfix_validation.json")
        if (ROOT / "postfix_validation.json").is_file()
        else None,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--output", type=Path)
    a = p.parse_args()
    ROOT = a.root
    result = summary()
    if a.output:
        snapshot(a.output, result)
    else:
        print(json.dumps(result, indent=2))
