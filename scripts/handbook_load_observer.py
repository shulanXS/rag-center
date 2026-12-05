"""Sample Linux accept queues and Ollama residency alongside an existing local k6 driver."""

import argparse
import json
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

PORTS = {18865: "employee_api", 18870: "encoder", 11434: "ollama"}


def queues():
    result = {}
    sockets = subprocess.check_output(["ss", "-H", "-lnt"], text=True)
    for line in sockets.splitlines():
        _, queued, _, address, *_ = line.split()
        port = int(address.rsplit(":", 1)[1])
        if port in PORTS:
            result[PORTS[port]] = int(queued)
    return result


def pending(folder):
    for phase, levels in (("search", (60, 120, 300)), ("answers", (6, 15, 30))):
        for rate in levels:
            for run in (1, 2, 3):
                cell = f"{phase}-{rate}pm-{run}"
                if not (folder / (cell + ".json")).exists():
                    return cell
    return None


def main():
    import shutil

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--driver-pid", required=True, type=int)
    p.add_argument("--load-dir", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--interval", type=float, default=5)
    a = p.parse_args()
    if a.interval <= 0:
        raise ValueError("Interval must be positive")
    driver = Path("/proc") / str(a.driver_pid)
    if not driver.exists():
        raise RuntimeError("Load driver is not running")
    identity = (driver / "stat").read_text().split(") ", 1)[1].split()[19]
    gpu = shutil.which("nvidia-smi")
    with a.output.open("x") as file, httpx.Client(trust_env=False, timeout=2) as client:
        while driver.exists():
            try:
                current = (driver / "stat").read_text().split(") ", 1)[1].split()[19]
            except FileNotFoundError:
                break
            cell = pending(a.load_dir)
            if current != identity or cell is None:
                break
            sample = {
                "utc": datetime.now(UTC).isoformat(),
                "next_summary": cell,
                "tcp_accept_queue": queues(),
            }
            try:
                ps = client.get("http://127.0.0.1:11434/api/ps")
                ps.raise_for_status()
                sample["resident_models"] = [
                    {k: model[k] for k in ("name", "size_vram")} for model in ps.json()["models"]
                ]
            except (httpx.HTTPError, KeyError) as err:
                sample["residency_error"] = type(err).__name__
            if gpu:
                stats = subprocess.run(
                    [
                        gpu,
                        "--query-gpu=utilization.gpu,memory.used",
                        "--format=csv,noheader,nounits",
                    ],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                if stats.returncode == 0:
                    first = stats.stdout.splitlines()[0].split(",")
                    sample["gpu_util_percent"], sample["gpu_used_mib"] = map(int, first)
            print(json.dumps(sample), file=file, flush=True)
            time.sleep(a.interval)


if __name__ == "__main__":
    main()
