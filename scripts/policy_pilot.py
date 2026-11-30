#!/usr/bin/env python3
"""Launch and validate the isolated, synthetic employee policy pilot."""

import argparse
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(os.getenv("POLICY_STATE_DIR", Path.home() / ".local/state/rag-policy-pilot"))
PY = ROOT / ".venv/bin/python"
COMPOSE = ROOT / "ops/policy/compose.yml"


def env(*, live=False):
    inherited = dict(os.environ)
    if not live:
        for key in ("POLICY_ANSWER_ENDPOINT", "POLICY_MODEL_KEY", "POLICY_MODEL_NAME"):
            inherited.pop(key, None)
    return dict(
        inherited,
        POLICY_PROFILE="demo",
        POLICY_LIVE_EVALUATION="1" if live else "0",
        DATABASE_URL="postgresql+psycopg://postgres:synthetic-local-only@127.0.0.1:18767/policy_pilot",
        CELERY_BROKER_URL="redis://127.0.0.1:18768/0",
        ELASTICSEARCH_URL="http://127.0.0.1:18769",
        ELASTICSEARCH_INDEX="policy_pilot_chunks",
        EMBEDDING_DIMENSIONS="1536",
        LANGFUSE_ENABLED="false",
        QUERY_REWRITE_ENABLED="false",
        RERANK_ENABLED="false",
        EVIDENCE_ENABLED="false",
        DB_ECHO="false",
        LOG_REQUEST_BODY="false",
        LOG_RESPONSE_BODY="false",
        MODEL_BASE_URL="http://127.0.0.1:1",
        LLM_BASE_URL="http://127.0.0.1:1",
        MODEL_API_KEY="fixture",
        LLM_API_KEY="fixture",
        NO_PROXY="127.0.0.1,localhost",
        PYTHONPATH=str(ROOT),
    )


def compose_command(*args):
    cmd = shutil.which("docker")
    windows = Path("/mnt/c/Program Files/Docker/Docker/resources/bin/docker.exe")
    if windows.is_file() and (not cmd or "/mnt/c/" in cmd):
        cmd = str(windows)
    path = str(COMPOSE)
    if cmd and cmd.endswith(".exe"):
        path = subprocess.check_output(["wslpath", "-w", path], text=True).strip()
    project = os.environ.get("POLICY_COMPOSE_PROJECT", "rag-policy-pilot")
    return [cmd or "docker", "compose", "-p", project, "-f", path, *args]


def compose(*args):
    subprocess.run(compose_command(*args), cwd=ROOT, check=True)


def run(*args):
    subprocess.run([str(PY), *args], cwd=ROOT, env=env(), check=True)


def ready(url):
    for _ in range(120):
        try:
            with urlopen(url, timeout=2) as r:
                return r.status
        except OSError:
            time.sleep(1)
    raise RuntimeError("service not ready: " + url)


def pilot_pid(name):
    file = STATE / (name + ".pid")
    if not file.exists():
        return None
    pid = int(file.read_text())
    cmd = Path(f"/proc/{pid}/cmdline")
    if not cmd.exists():
        return None
    data = cmd.read_bytes()
    if b"app.policy." not in data or str(PY).encode() not in data:
        return None
    return pid


def start(name, args):
    if pilot_pid(name):
        return
    with (STATE / (name + ".log")).open("ab") as log:
        proc = subprocess.Popen(
            [str(PY), *args],
            cwd=ROOT,
            env=env(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    (STATE / (name + ".pid")).write_text(str(proc.pid))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=["up", "demo", "stop", "env", "evaluate", "drills", "live", "backup", "verify"],
    )
    action = parser.parse_args().action
    if action == "verify":
        for module in ("demo", "evaluation", "drills", "loadtest"):
            run("-m", "app.policy." + module)
        return
    if action == "backup":
        run("-m", "scripts.policy_recovery")
        return
    if action in {"evaluate", "live", "drills"}:
        module = "app.policy.drills" if action == "drills" else "app.policy.evaluation"
        args = ["--live"] if action == "live" else []
        subprocess.run(
            [str(PY), "-m", module, *args], cwd=ROOT, env=env(live=action == "live"), check=True
        )
        return
    if action == "env":
        print(json.dumps({k: v for k, v in env().items() if k not in os.environ}, indent=2))
        return
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if action == "stop":
        for name in ["api", "worker", "beat"]:
            pid = pilot_pid(name)
            if pid:
                os.killpg(pid, signal.SIGTERM)
        compose("stop")
        return
    if action == "up":
        compose("up", "-d", "--wait", "--wait-timeout", "150")
        uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
        subprocess.run(
            [uv, "sync", "--locked", "--inexact", "--extra", "dev", "--extra", "parsers"],
            cwd=ROOT,
            check=True,
        )
        ready("http://127.0.0.1:18769")
        ready("http://127.0.0.1:18766/realms/policy-pilot/.well-known/openid-configuration")
        run("-m", "alembic", "upgrade", "head")
        run("-m", "app.policy.seed")
        start(
            "worker",
            [
                "-m",
                "celery",
                "-A",
                "app.policy.jobs:worker",
                "worker",
                "--pool=solo",
                "--loglevel=WARNING",
                "-Q",
                "policy",
            ],
        )
        start(
            "beat",
            [
                "-m",
                "celery",
                "-A",
                "app.policy.jobs:worker",
                "beat",
                "--schedule",
                str(STATE / "beat.db"),
                "--loglevel=WARNING",
            ],
        )
        start(
            "api",
            [
                "-m",
                "uvicorn",
                "app.policy.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                "18765",
                "--no-access-log",
            ],
        )
        ready("http://127.0.0.1:18765/")
        print("Employee portal: http://127.0.0.1:18765", flush=True)
    run("-m", "app.policy.demo")


if __name__ == "__main__":
    main()
