"""Launch the isolated knowledge service or run a command in its environment."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from scripts.policy_pilot import ROOT, ready
from scripts.policy_pilot import env as pilot_env


def environment():
    data = Path(os.getenv("KNOWLEDGE_DATA", "/tmp/rag-knowledge")).resolve()
    return dict(
        pilot_env(),
        KNOWLEDGE_DATA=str(data),
        KNOWLEDGE_REALM=str(data / "realm.json"),
        DATABASE_URL="postgresql+psycopg://postgres:synthetic-local-only@127.0.0.1:18967/knowledge",
        POLICY_PUBLIC_URL="http://127.0.0.1:18965",
        POLICY_ISSUER="http://127.0.0.1:18966/realms/policy-pilot",
        ELASTICSEARCH_URL="http://127.0.0.1:18969",
        ELASTICSEARCH_INDEX="knowledge_sections",
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["infra", "init", "import", "serve", "exec"])
    p.add_argument("args", nargs=argparse.REMAINDER)
    args = p.parse_args()
    env = environment()
    root = Path(env["KNOWLEDGE_DATA"])
    root.mkdir(parents=True, exist_ok=True)
    if args.action == "infra":
        realm = json.loads((ROOT / "ops/policy/realm.json").read_text())
        realm["clients"][0].update(
            redirectUris=[env["POLICY_PUBLIC_URL"] + "/auth/callback"],
            webOrigins=[env["POLICY_PUBLIC_URL"]],
        )
        Path(env["KNOWLEDGE_REALM"]).write_text(json.dumps(realm))
        subprocess.run(
            ["docker", "compose", "-f", "ops/knowledge/compose.yml", "up", "-d", "--wait"],
            env=env,
            check=True,
        )
        ready(env["POLICY_ISSUER"] + "/.well-known/openid-configuration")
        return
    if args.action == "init":
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env, check=True)
        cmd = ["-m", "app.knowledge.index", "init"]
    elif args.action == "import":
        cmd = ["-m", "app.knowledge.index", "import", *args.args]
    elif args.action == "serve":
        cmd = [
            "-m",
            "uvicorn",
            "app.knowledge.api:app",
            "--host",
            "127.0.0.1",
            "--port",
            "18965",
            "--no-access-log",
        ]
    else:
        cmd = args.args
    os.execve(sys.executable, [sys.executable, *cmd], env)


if __name__ == "__main__":
    main()
