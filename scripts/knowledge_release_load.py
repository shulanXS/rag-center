"""Rotate release profiles over fixed, separately authenticated k6 windows on one local GPU."""

import argparse
import os
import platform
import re
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.knowledge import index, service
from app.knowledge.storage import database_dsn
from scripts.knowledge_cross_load import inspect_window
from scripts.knowledge_login import login
from scripts.knowledge_release_eval import PROTOCOL, ROOT, digest, read, write

WORKLOAD = Path("eval/fixtures/knowledge_cross_load.json")


@contextmanager
def serve(url, mode, policy, supplement):
    env = dict(
        os.environ,
        KNOWLEDGE_RETRIEVAL_MODE=mode,
        KNOWLEDGE_EVIDENCE_POLICY=policy,
        KNOWLEDGE_SUPPLEMENT_POLICY="on" if supplement else "off",
        KNOWLEDGE_PUBLIC_URL=url,
        KNOWLEDGE_ANSWER_STYLE="itemized",
    )
    port = urlsplit(url).port
    with httpx.Client(trust_env=False, timeout=2) as client:
        try:
            client.get(url + "/api/me")
        except httpx.ConnectError:
            pass
        else:
            raise RuntimeError(f"A process already owns {url}")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.knowledge.api:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
                "--no-access-log",
            ],
            env=env,
        )
        try:
            for _ in range(180):
                if proc.poll() is not None:
                    raise RuntimeError("Isolated answer server exited during startup")
                try:
                    if client.get(url + "/api/me").status_code == 401:
                        break
                except httpx.ConnectError:
                    pass
                time.sleep(0.5)
            else:
                raise RuntimeError("Isolated answer server did not become ready")
            yield env
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def employee_smoke():
    """Use the same default request body as the portal. Verify receipt and citation ownership."""
    with closing(login("hr")) as reviewer, closing(login("employee")) as employee:
        reviewer.timeout = 125
        response = reviewer.post(
            "/api/answers",
            json={"question": "In HTTPX, what is the default maximum number of connections?"},
        )
        if response.status_code in (502, 504):
            return {"status": response.status_code, "error": response.json()["detail"]}
        response.raise_for_status()
        answer = response.json()
        route = "/api/answers/" + answer["id"]
        if (
            reviewer.get(route).raise_for_status().json() != answer
            or employee.get(route).status_code != 404
        ):
            raise RuntimeError("Receipt reopening or ownership failed")
        verified = []
        for citation in answer["citations"]:
            original = reviewer.get(citation["url"]).raise_for_status().json()
            spans = service.evidence_lines([original], 10**8)
            if not any(c == citation for _, c in spans):
                raise ValueError("Citation did not match its original source")
            status = employee.get(citation["url"]).status_code
            if citation["document"].startswith("httpx/") and status != 404:
                raise RuntimeError("Restricted source visible across identities")
            verified.append(
                {
                    "document": citation["document"],
                    "locator": citation["locator"],
                    "other_employee_source_status": status,
                }
            )
        return {
            "status": response.status_code,
            "answer_status": answer["status"],
            "receipt_matches": True,
            "other_employee_receipt_status": 404,
            "verified_citations": verified,
            "expected_fact_supported": any(
                item["status"] == "supported"
                and re.search(r"\b100\b", item["conclusion"])
                and any(
                    c["document"] == "httpx/resource-limits" and re.search(r"\b100\b", c["quote"])
                    for c in item["citations"]
                )
                for item in answer["items"]
            ),
        }


def run(out):
    import psycopg

    protocol = read(PROTOCOL)
    with psycopg.connect(database_dsn()) as db:
        generation = db.execute("SELECT active FROM knowledge.state WHERE singleton").fetchone()[0]
    if generation != protocol["generation"]["holdout"]:
        raise ValueError("Wrong generation for load test")
    url = os.environ["KNOWLEDGE_PUBLIC_URL"]
    if urlsplit(url).hostname != "127.0.0.1" or not urlsplit(url).port:
        raise ValueError("Benchmark needs an isolated loopback port")
    winner = read(out / "dev-summary.json")["candidate"]
    profiles = {
        "baseline": ("dense", "ranked", False),
        "single": (winner, "coverage", False),
        "targeted": (winner, "coverage", True),
    }
    work = out / "load"
    work.mkdir(parents=True, exist_ok=True)
    paths = [
        WORKLOAD,
        PROTOCOL,
        Path(__file__),
        Path("scripts/knowledge_load.py"),
        Path("scripts/bench/knowledge_arrivals.js"),
        Path("app/knowledge/api.py"),
        Path("app/knowledge/reader.py"),
        Path("app/knowledge/packing.py"),
        Path("app/knowledge/service.py"),
    ]
    host = os.getenv("KNOWLEDGE_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    tag = os.getenv("KNOWLEDGE_READER", "qwen2.5:latest")
    with httpx.Client(trust_env=False) as client:
        tags = client.get(host + "/api/tags").raise_for_status().json()["models"]
    if not any(m["name"] == tag and m["digest"] == protocol["reader_digest"] for m in tags):
        raise ValueError("Load reader digest changed")
    if (
        digest(Path(os.environ["KNOWLEDGE_DATA"]) / "reader-tokenizer.json")
        != protocol["tokenizer_sha256"]
    ):
        raise ValueError("Load tokenizer digest changed")
    manifest = {
        "generation": generation,
        "index": index.ES,
        "profiles": {k: list(v) for k, v in profiles.items()},
        "registration": {str(p): digest(p) for p in paths},
        "url": url,
        "issuer": os.environ["KNOWLEDGE_ISSUER"],
        "k6": subprocess.check_output([os.getenv("K6") or "k6", "version"], text=True).strip(),
        "python": sys.version,
        "kernel": platform.release(),
        "reader_digest": protocol["reader_digest"],
    }
    marker = work / "manifest.json"
    if marker.exists():
        if read(marker) != manifest:
            raise ValueError("Run configuration changed")
    else:
        write(marker, manifest)
    for rate in protocol["load"]["per_minute"]:
        for rep in range(protocol["load"]["windows"]):
            names = list(profiles)
            names = names[rep % len(names) :] + names[: rep % len(names)]
            filename = f"answers-{rate}pm-{rep + 1}.json"
            seconds = protocol["load"]["seconds"]
            states = {
                name: inspect_window(work / name / filename, seconds, rate, name, profiles[name][0])
                for name in names
            }
            if "interrupted" in states.values():
                archive = out / "interrupted-load" / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
                for name in names:
                    if states[name] != "missing":
                        (archive / name).mkdir(parents=True)
                        (work / name / filename).rename(archive / name / filename)
                write(
                    archive / "reason.json",
                    {"reason": "Wall time exceeded the k6 duration and grace", "states": states},
                )
            for name in names:
                if (work / name / filename).exists():
                    continue
                mode, policy, supplement = profiles[name]
                print("window", rate, rep + 1, name, flush=True)
                command = [
                    sys.executable,
                    "-m",
                    "scripts.knowledge_load",
                    "--phase",
                    "answers",
                    "--rounds",
                    "1",
                    "--first-round",
                    str(rep + 1),
                    "--seconds",
                    str(seconds),
                    "--per-minute",
                    str(rate),
                    "--mode",
                    mode,
                    "--workload",
                    str(WORKLOAD),
                    "--out",
                    str(work / name),
                    "--allow-reader-errors-in-warmup",
                ]
                if supplement:
                    command.append("--supplement")
                with serve(url, mode, policy, supplement) as env:
                    smoke = work / (name + "-portal.json")
                    if not smoke.exists():
                        write(smoke, employee_smoke())
                    subprocess.run(command, env=env, check=True)
                if inspect_window(work / name / filename, seconds, rate, name, mode) != "complete":
                    raise RuntimeError(
                        "Interrupted clock window; resume to repeat this complete block"
                    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT)
    run(parser.parse_args().out)
