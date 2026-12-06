"""Launch the isolated knowledge service or run a command in its environment."""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]


def ready(url):
    for _ in range(120):
        try:
            with urlopen(url, timeout=2) as r:
                return r.status
        except OSError:
            time.sleep(1)
    raise RuntimeError("service not ready: " + url)


def environment():
    data = Path(os.getenv("KNOWLEDGE_DATA", "/tmp/rag-knowledge")).resolve()
    public = os.getenv("KNOWLEDGE_PUBLIC_URL") or os.getenv(
        "POLICY_PUBLIC_URL", "http://127.0.0.1:18965"
    )
    idp_port = os.getenv("KNOWLEDGE_IDP_PORT", "18966")
    pg_port = os.getenv("KNOWLEDGE_PG_PORT", "18967")
    es_port = os.getenv("KNOWLEDGE_ES_PORT", "18969")
    return {
        "DATABASE_URL": f"postgresql+psycopg://postgres:synthetic-local-only@127.0.0.1:{pg_port}/knowledge",
        "ELASTICSEARCH_URL": f"http://127.0.0.1:{es_port}",
        "KNOWLEDGE_ENCODER": f"http://127.0.0.1:{os.getenv('KNOWLEDGE_ENCODER_PORT', '18870')}/embeddings",
        **os.environ,
        "KNOWLEDGE_DATA": str(data),
        "KNOWLEDGE_REALM": str(data / "realm.json"),
        "KNOWLEDGE_PUBLIC_URL": public,
        "KNOWLEDGE_ISSUER": os.getenv("KNOWLEDGE_ISSUER")
        or os.getenv("POLICY_ISSUER", f"http://127.0.0.1:{idp_port}/realms/policy-pilot"),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["infra", "init", "import", "serve", "smoke", "exec"])
    p.add_argument("args", nargs=argparse.REMAINDER)
    args = p.parse_args()
    env = environment()
    root = Path(env["KNOWLEDGE_DATA"])
    root.mkdir(parents=True, exist_ok=True)
    if args.action == "infra":
        realm = json.loads((ROOT / "ops/knowledge/realm.json").read_text())
        origins = [env["KNOWLEDGE_PUBLIC_URL"]]
        if evaluation_url := env.get("KNOWLEDGE_EVAL_URL"):
            origins.append(evaluation_url.rstrip("/"))
        realm["clients"][0].update(
            redirectUris=[url + "/auth/callback" for url in origins], webOrigins=origins
        )
        Path(env["KNOWLEDGE_REALM"]).write_text(json.dumps(realm))
        subprocess.run(
            ["docker", "compose", "-f", "ops/knowledge/compose.yml", "up", "-d", "--wait"],
            env=env,
            check=True,
        )
        ready(env["KNOWLEDGE_ISSUER"] + "/.well-known/openid-configuration")
        return
    if args.action == "smoke":
        os.environ.update(env)
        from scripts.knowledge_release_load import employee_smoke

        result = employee_smoke()
        print(json.dumps(result, indent=2))
        if result.get("answer_status") != "answer" or not result.get("expected_fact_supported"):
            raise SystemExit(1)
        return
    if args.action == "init":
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
            str(urlsplit(env["KNOWLEDGE_PUBLIC_URL"]).port or 18965),
            "--no-access-log",
        ]
    else:
        cmd = args.args
    os.execve(sys.executable, [sys.executable, *cmd], env)


if __name__ == "__main__":
    main()
