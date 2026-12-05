"""Run the isolated, English handbook pilot and its model-backed evaluation."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from scripts.handbook_layout import store_names
from scripts.policy_pilot import ROOT, ready
from scripts.policy_pilot import env as pilot_env


def environment(root):
    database, index = store_names(os.getenv("HANDBOOK_LAYOUT", "markdown"))
    return dict(
        pilot_env(),
        HANDBOOK_DATA=str(root),
        HANDBOOK_PILOT="1",
        DATABASE_URL=f"postgresql+psycopg://postgres:synthetic-local-only@127.0.0.1:18867/{database}",
        ELASTICSEARCH_URL="http://127.0.0.1:18869",
        ELASTICSEARCH_INDEX=index,
        EMBEDDING_DIMENSIONS="384",
        POLICY_PUBLIC_URL="http://127.0.0.1:18865",
        POLICY_ISSUER="http://127.0.0.1:18866/realms/policy-pilot",
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["infra", "seed", "serve", "eval", "exec"])
    p.add_argument("args", nargs=argparse.REMAINDER)
    a = p.parse_args()
    root = Path(os.environ.get("HANDBOOK_DATA", "/tmp/rag-handbook-en")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    env = environment(root)
    if a.action == "infra":
        realm = json.loads((ROOT / "ops/policy/realm.json").read_text())
        realm["clients"][0].update(
            redirectUris=[env["POLICY_PUBLIC_URL"] + "/auth/callback"],
            webOrigins=[env["POLICY_PUBLIC_URL"]],
        )
        file = root / "realm.json"
        file.write_text(json.dumps(realm))
        subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                "ops/policy/handbook.compose.yml",
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                "150",
            ],
            check=True,
            env=dict(env, HANDBOOK_REALM=str(file)),
        )
        ready(env["POLICY_ISSUER"] + "/.well-known/openid-configuration")
    elif a.action == "seed":
        if os.getenv("HANDBOOK_LAYOUT") == "bounded":
            import psycopg

            dsn = env["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
            with psycopg.connect(dsn.rsplit("/", 1)[0] + "/postgres", autocommit=True) as conn:
                conn.execute("SELECT pg_advisory_lock(667212)")
                if not conn.execute(
                    "SELECT 1 FROM pg_database WHERE datname='policy_pilot_bounded'"
                ).fetchone():
                    conn.execute("CREATE DATABASE policy_pilot_bounded")
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)
        subprocess.run([sys.executable, "-m", "app.policy.handbook_seed"], env=env, check=True)
    elif a.action == "serve":
        os.execve(
            sys.executable,
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.policy.handbook_api:app",
                "--host",
                "127.0.0.1",
                "--port",
                "18865",
                "--no-access-log",
            ],
            env,
        )
    elif a.action == "eval":
        os.execve(sys.executable, [sys.executable, "-m", "scripts.handbook_eval", *a.args], env)
    else:
        os.execve(sys.executable, [sys.executable, *a.args], env)


if __name__ == "__main__":
    main()
