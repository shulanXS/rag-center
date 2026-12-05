"""Check raw job IDs and summarize replicated dispatch runs using the median of per-run percentiles."""

import argparse
import gzip
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median


def summarize(directory):
    report = json.loads((directory / "load.json").read_text())
    grouped = defaultdict(list)
    ids = set()
    for run in report["runs"]:
        with gzip.open(directory / (run["run_id"] + ".jsonl.gz"), "rt") as stream:
            jobs = [json.loads(line) for line in stream]
        new = {row["id"] for row in jobs}
        if len(new) != len(jobs) or ids.intersection(new):
            raise ValueError(f"Duplicate accepted ID in {run['run_id']}")
        ids.update(new)
        states = Counter(row["state"] for row in jobs)
        expected = (
            len(jobs),
            states["completed"],
            states["failed"],
            states["pending"] + states["running"],
        )
        if expected != tuple(run[k] for k in ("accepted", "completed", "failed", "unfinished")):
            raise ValueError(f"Terminal reconciliation failed for {run['run_id']}")
        for field in ("queue_ms", "server_ms"):
            values = sorted(
                row[field] for row in jobs if row["state"] == "completed" and row[field] is not None
            )
            for key, quantile in (("p50", 0.5), ("p95", 0.95)):
                value = values[math.ceil(quantile * len(values)) - 1] if values else None
                if run[field][key] != value:
                    raise ValueError(f"Raw {field} differs from report for {run['run_id']}")
        grouped[run["rate"], run["mode"]].append(run)
    summary = []
    for rate in sorted({key[0] for key in grouped}):
        for mode in ("periodic", "fast"):
            runs = grouped[rate, mode]
            if sorted(run["repeat"] for run in runs) != list(range(1, report["repeats"] + 1)):
                raise ValueError(f"Incomplete or duplicate repeats for {rate} {mode}")
            fields = {}
            for name, q50, q95 in (
                ("submit_ms", "med", "p(95)"),
                ("queue_ms", "p50", "p95"),
                ("server_ms", "p50", "p95"),
                ("observed_ms", "med", "p(95)"),
            ):
                tails = [r[name][q95] for r in runs if r[name].get(q95) is not None]
                mids = [r[name][q50] for r in runs if r[name].get(q50) is not None]
                fields[name] = {
                    "median_p50": median(mids) if mids else None,
                    "median_p95": median(tails) if tails else None,
                    "per_run_p95": tails,
                }
            counts = {
                k: sum(r[k] for r in runs)
                for k in (
                    "planned",
                    "actual_posts",
                    "dropped_iterations",
                    "accepted",
                    "http_429",
                    "client_errors",
                    "completed",
                    "failed",
                    "unfinished",
                    "extra_attempts",
                )
            }
            counts["http_202"] = sum(r.get("http_202", r["accepted"]) for r in runs)
            counts["other_submit_outcomes"] = (
                counts["actual_posts"] - counts["http_202"] - counts["http_429"]
            )
            counts["observed_completions"] = sum(
                int(r["observed_ms"].get("count", 0)) for r in runs
            )
            after_drain = {
                k: sum(r.get("post_drain", r)[k] for r in runs)
                for k in ("completed", "failed", "unfinished", "extra_attempts")
            }
            if (
                sum(after_drain[k] for k in ("completed", "failed", "unfinished"))
                != counts["accepted"]
            ):
                raise ValueError("Durable states do not reconcile after drain")
            wall = sum(r["wall_seconds_including_drain"] for r in runs)
            summary.append(
                {
                    "rate": rate,
                    "mode": mode,
                    "repeat_count": len(runs),
                    "counts": counts,
                    "after_drain": after_drain,
                    "completion_per_s_including_drain": counts["completed"] / wall,
                    "actual_posts_per_s": counts["actual_posts"] / (len(runs) * report["seconds"]),
                    "max_sampled_pending": max(r["peak_sampled"]["pending"] for r in runs),
                    "k6_cpu_seconds": sum(r["k6_cpu_s"] for r in runs),
                    **fields,
                }
            )
    return {
        "seconds_per_leg": report["seconds"],
        "unique_accepted_job_ids": len(ids),
        "percentile_method": "median of within-run percentiles, with each repeat listed",
        "runs": summary,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(summarize(args.directory), indent=2) + "\n")
