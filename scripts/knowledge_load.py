"""Run k6 on isolated loopback with fresh OIDC login for each cell. Never persist sessions."""

import argparse
import json
import os
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

from scripts.knowledge_login import login


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--seconds", type=int, default=300)
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--phase", choices=["search", "answers", "both"], default="both")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--per-minute", type=int, help="Run one named rate from the selected phase.")
    p.add_argument("--mode", choices=["bm25", "dense", "rrf"], default="dense")
    p.add_argument("--supplement", action="store_true")
    a = p.parse_args()
    if a.per_minute is not None:
        levels = {"search": (60, 120, 300), "answers": (6, 15, 30)}
        if a.phase not in levels or a.per_minute not in levels[a.phase]:
            p.error("--per-minute requires one phase and a rate from its benchmark matrix")
    if a.seconds < 1 or a.rounds < 1:
        raise ValueError("positive duration and rounds required")
    k6 = os.environ.get("K6") or shutil.which("k6")
    if not k6:
        raise SystemExit("Set K6 to the local k6 executable.")
    a.out.mkdir(parents=True, exist_ok=True)
    for phase, rates in (("search", (60, 120, 300)), ("answers", (6, 15, 30))):
        if a.phase not in ("both", phase):
            continue
        for rate in rates:
            if a.per_minute is not None and rate != a.per_minute:
                continue
            for repeat in range(1, a.rounds + 1):
                with closing(login("hr")) as client:
                    client.timeout = 120
                    for question in json.loads(
                        Path("eval/fixtures/knowledge_load.json").read_text()
                    )[:2]:
                        warm = client.post(
                            "/api/search" if phase == "search" else "/api/answers",
                            json={"question": question, "mode": a.mode, "supplement": a.supplement},
                        )
                        warm.raise_for_status()
                out = a.out / f"{phase}-{rate}pm-{repeat}.json"
                if out.exists():
                    raise FileExistsError(out)
                with closing(login("hr")) as client:
                    token = client.cookies.get("knowledge_session")
                    if not token:
                        raise RuntimeError("No employee session")
                    env = dict(
                        os.environ,
                        KNOWLEDGE_SESSION="knowledge_session=" + token,
                        KNOWLEDGE_PHASE=phase,
                        KNOWLEDGE_MODE=a.mode,
                        KNOWLEDGE_SUPPLEMENT=str(int(a.supplement)),
                        KNOWLEDGE_PER_MINUTE=str(rate),
                        KNOWLEDGE_DURATION=f"{a.seconds}s",
                        KNOWLEDGE_OUT=str(out),
                    )
                    subprocess.run(
                        [k6, "run", "--quiet", "scripts/bench/knowledge_arrivals.js"],
                        env=env,
                        check=True,
                    )
                values = json.loads(out.read_text())
                failed = (values["failed_tasks"] or {}).get("count", 0)
                dropped = (values["dropped_iterations"] or {}).get("count", 0)
                print(
                    out, values["completed_tasks"], "failed", failed, "dropped", dropped, flush=True
                )


if __name__ == "__main__":
    main()
