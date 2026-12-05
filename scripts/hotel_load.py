"""Run k6 arrival experiments against the isolated English employee API."""

import argparse
import json
import os
import shutil
import subprocess
from contextlib import closing
from pathlib import Path
from uuid import uuid4


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--k6", default=shutil.which("k6") or "k6")
    parser.add_argument("--rates", type=int, nargs="+", default=[1, 2, 5])
    parser.add_argument("--workload", choices=("booking", "quote-updates"), default="booking")
    parser.add_argument("--seconds", type=int, default=300)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    from scripts.policy_pilot import env

    os.environ.update(env())
    from app.policy.demo import login

    args.output.mkdir(parents=True, exist_ok=False)
    runs = []
    for rate in args.rates:
        for repeat in range(1, args.repeats + 1):
            dest = args.output / f"{rate}rps-{repeat}.json"
            with closing(login("employee")) as employee:
                cookie = employee.cookies.get("policy_session")
                local = dict(
                    os.environ,
                    HOTEL_SESSION=cookie,
                    HOTEL_WORKLOAD=args.workload,
                    K6_NO_USAGE_REPORT="true",
                    RATE=str(rate),
                    SECONDS=str(args.seconds),
                    RUN_ID=str(uuid4()),
                    SUMMARY=str(dest.resolve()),
                )
                subprocess.run(
                    [args.k6, "run", "--quiet", "scripts/bench/hotel_arrivals.js"],
                    env=local,
                    check=True,
                )
            metrics = json.loads(dest.read_text())

            counts = {key: value.get("count", 0) for key, value in metrics.items()}

            runs.append(
                {
                    "workload": args.workload,
                    "accepted_turns": counts["accept_ms"],
                    "rate": rate,
                    "repeat": repeat,
                    "seconds": args.seconds,
                    "started": counts["cases_started"],
                    "completed": counts["cases_completed"],
                    "errors": counts["case_errors"],
                    "dropped": counts["dropped_iterations"],
                    "rejected": counts["rejected"],
                    "timeouts": counts["timeouts"],
                    "first_p95_ms": metrics["first_guidance_ms"].get("p(95)"),
                    "final_p95_ms": metrics["complete_guidance_ms"].get("p(95)"),
                }
            )
            (args.output / "summary.json").write_text(json.dumps(runs, indent=2) + "\n")
            print(runs[-1], flush=True)
            if counts["cases_started"] != counts["cases_completed"] or counts["dropped_iterations"]:
                raise SystemExit("Stopped at the first incomplete or saturated leg.")


if __name__ == "__main__":
    main()
