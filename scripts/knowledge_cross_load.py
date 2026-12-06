"""Interleave loopback serving profiles at the same offered rates; retain individual windows."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path


def interrupted_window(row, seconds):
    iterations = row.get("iterations") or {}
    return bool(iterations.get("rate") and iterations["count"] / iterations["rate"] > seconds + 135)


def inspect_window(path, seconds, rate, arm, mode):
    if not path.exists():
        return "missing"
    row = json.loads(path.read_text())
    if (
        row["duration"] != f"{seconds}s"
        or row["per_minute"] != rate
        or row["mode"] != mode
        or row["supplement"] != (arm == "targeted")
    ):
        raise ValueError(f"Conflicting load parameters in {path}")
    if interrupted_window(row, seconds):
        return "interrupted"
    return "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--single-url", required=True)
    parser.add_argument("--targeted-url", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--mode", choices=["bm25", "dense", "rrf"], default="dense")
    parser.add_argument("--phase", choices=["search", "answers", "both"], default="both")
    parser.add_argument("--seconds", type=int, default=300)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Continue an identical workload. Preserve clock-interrupted pairs before retesting.",
    )
    args = parser.parse_args()
    if args.single_url == args.targeted_url:
        parser.error(
            "Use two servers with the same reader and opposite server-side supplement settings."
        )
    workload = Path("eval/fixtures/knowledge_cross_load.json")
    checksum = hashlib.sha256(workload.read_bytes()).hexdigest()
    args.out.mkdir(parents=True, exist_ok=True)
    marker = args.out / "workload.sha256"
    if marker.exists() and marker.read_text().strip() != checksum:
        parser.error("The recorded workload checksum differs from the current workload.")
    if args.resume and not marker.exists() and any(args.out.glob("*/*.json")):
        registration = args.out.parent / "load-manifest.json"
        if (
            not registration.exists()
            or json.loads(registration.read_text()).get("workload_sha256") != checksum
        ):
            parser.error("Cannot resume existing windows without a matching workload registration.")
    if not marker.exists():
        marker.write_text(checksum + "\n")
    for phase, rates in [("answers", (6, 15, 30)), ("search", (60, 120, 300))]:
        if args.phase not in ("both", phase):
            continue
        for rate in rates:
            for repeat in range(1, args.rounds + 1):
                arms = [("single", args.single_url)]
                if phase == "answers":
                    arms.append(("targeted", args.targeted_url))
                    if repeat % 2 == 0:
                        arms.reverse()
                name = f"{phase}-{rate}pm-{repeat}.json"
                if args.resume:
                    states = {
                        arm: inspect_window(
                            args.out / arm / name, args.seconds, rate, arm, args.mode
                        )
                        for arm, _ in arms
                    }
                    if "interrupted" in states.values():
                        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
                        archive = args.out.parent / "interrupted-load" / stamp
                        for arm, state in states.items():
                            if state != "missing":
                                destination = archive / arm / name
                                destination.parent.mkdir(parents=True, exist_ok=True)
                                (args.out / arm / name).rename(destination)
                        (archive / "reason.json").write_text(
                            json.dumps(
                                {
                                    "reason": "k6 elapsed time exceeded the configured window plus its 130-second grace and 5 seconds of tolerance. Retest the entire pair.",
                                    "states": states,
                                },
                                indent=2,
                            )
                            + "\n"
                        )
                for arm, url in arms:
                    out = args.out / arm
                    if args.resume and (out / name).exists():
                        continue
                    cmd = [
                        sys.executable,
                        "-m",
                        "scripts.knowledge_load",
                        "--phase",
                        phase,
                        "--per-minute",
                        str(rate),
                        "--first-round",
                        str(repeat),
                        "--rounds",
                        "1",
                        "--seconds",
                        str(args.seconds),
                        "--workload",
                        str(workload),
                        "--mode",
                        args.mode,
                        "--out",
                        str(out),
                    ]
                    if arm == "targeted":
                        cmd.append("--supplement")
                    print(phase, rate, repeat, arm, flush=True)
                    subprocess.run(cmd, env={**os.environ, "KNOWLEDGE_PUBLIC_URL": url}, check=True)


if __name__ == "__main__":
    main()
