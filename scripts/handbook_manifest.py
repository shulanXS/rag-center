"""Capture public input checksums, local software versions and benchmark limits."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
from importlib.metadata import version
from pathlib import Path

import httpx
import psycopg

from scripts.handbook_data import MODEL, MODEL_REV
from scripts.handbook_eval import snapshot
from scripts.handbook_layout import store_names
from scripts.handbook_pilot import environment


def checksum(p):
    with Path(p).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def projections(root):
    base = (
        environment(root)["DATABASE_URL"]
        .replace("postgresql+psycopg://", "postgresql://")
        .rsplit("/", 1)[0]
    )
    result = {}
    with psycopg.connect(base + "/postgres") as catalog, httpx.Client(trust_env=False) as http:
        for layout in ("markdown", "bounded"):
            database, index = store_names(layout)
            if not catalog.execute(
                "SELECT 1 FROM pg_database WHERE datname=%s", (database,)
            ).fetchone():
                continue
            with psycopg.connect(base + "/" + database) as conn:
                active = conn.execute(
                    "SELECT active_index_version FROM knowledge_bases WHERE id='handbook-en'"
                ).fetchone()[0]
                chunks = conn.execute(
                    "SELECT count(*) FROM chunks WHERE kb_id='handbook-en' AND index_version=%s",
                    (active,),
                ).fetchone()[0]
                dimension = conn.execute(
                    "SELECT format_type(atttypid,atttypmod) FROM pg_attribute WHERE attrelid='chunks'::regclass AND attname='embedding'"
                ).fetchone()[0]
            mapping = http.get("http://127.0.0.1:18869/" + index + "/_mapping")
            mapping.raise_for_status()
            result[layout] = {
                "active_generation": active,
                "indexed_sections": chunks,
                "embedding_type": dimension,
                "physical_lexical_index": index,
                "analyzer": mapping.json()[index]["mappings"]["properties"]["content"]["analyzer"],
            }
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--encoder-python", required=True)
    p.add_argument("--k6", required=True)
    a = p.parse_args()
    root = Path(os.environ["HANDBOOK_DATA"])
    src = json.loads((root / "sources.json").read_text())
    for item in src["pages"]:
        f = root / "source" / (item["file"] + ".md")
        assert item["sha256"] == checksum(f)
        item["indexed"] = f.stat().st_size >= 300
    model = os.getenv("HANDBOOK_CHAT_MODEL", "qwen2.5:latest")
    with httpx.Client(trust_env=False) as client:
        tags = client.get("http://127.0.0.1:11434/api/tags").json()["models"]
        chat = next(m for m in tags if m["name"] == model)
        ollama = client.get("http://127.0.0.1:11434/api/version").json()["version"]
    files = sorted(
        set(
            list(Path("app/policy").glob("*.py"))
            + list(Path("app/core/rag").glob("*.py"))
            + list(Path("migrations/versions").glob("*.py"))
            + [Path("app/policy/handbook_portal.html")]
            + list(Path("scripts").glob("handbook*.py"))
            + list(Path("eval/fixtures").glob("handbook*"))
            + [
                Path(p)
                for p in (
                    "app/policy/answer.py",
                    "app/policy/runtime.py",
                    "app/providers/vectorstores/pgvector.py",
                    "app/providers/keyword_search/elasticsearch.py",
                    "ops/policy/handbook.compose.yml",
                    "scripts/bench/handbook_arrivals.js",
                    "uv.lock",
                )
            ]
        )
    )
    encode_pkgs = command(
        a.encoder_python,
        "-c",
        "from importlib.metadata import version;import json;print(json.dumps({n:version(n) for n in ('torch','transformers','sentence-transformers','numpy')}))",
    )
    images = {
        name: json.loads(
            command("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", name)
        )
        for name in (
            "pgvector/pgvector:pg16",
            "quay.io/keycloak/keycloak:26.4.7",
            "docker.elastic.co/elasticsearch/elasticsearch:8.17.10",
        )
    }
    report = {
        "source": src,
        "english_catalogs": projections(root),
        "model": {
            "name": MODEL,
            "revision": MODEL_REV,
            "weights": {
                p.relative_to(root / "model").as_posix(): checksum(p)
                for p in sorted((root / "model").rglob("*"))
                if p.is_file()
            },
        },
        "chat_model": {k: chat.get(k) for k in ("name", "digest", "size", "details")},
        "ollama": ollama,
        "encoder_packages": json.loads(encode_pkgs),
        "python": platform.python_version(),
        "service_packages": {
            n: version(n) for n in ("fastapi", "psycopg", "httpx", "SQLAlchemy", "pydantic")
        },
        "cpu": next(
            l.partition(":")[2].strip()
            for l in Path("/proc/cpuinfo").read_text().splitlines()
            if l.startswith("model name")
        ),
        "available_cpu": len(os.sched_getaffinity(0)),
        "mem_total": Path("/proc/meminfo").read_text().splitlines()[0],
        "platform": platform.platform(),
        "gpu": command("nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader")
        if shutil.which("nvidia-smi")
        else None,
        "container_digests": images,
        "k6": command(a.k6, "version"),
        "k6_sha256": checksum(a.k6),
        "repo_head": command("git", "rev-parse", "HEAD"),
        "working_files_sha256": {str(p): checksum(p) for p in files},
    }
    snapshot(Path("eval/results/handbook_en/environment.json"), report)


if __name__ == "__main__":
    main()
