"""Record local hardware, exact inputs and software identities without recording login sessions."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

import httpx

from app.knowledge import MODEL, MODEL_REV
from scripts.knowledge_assets import READER_SHA, RERANK_MODEL, RERANK_SHA


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", required=True, type=Path)
    a = p.parse_args()
    root = Path(os.environ["KNOWLEDGE_DATA"])
    catalog = json.loads((root / "catalog.json").read_text())
    k6 = os.environ.get("K6", "k6")
    files = [
        Path(f)
        for f in [
            "ops/knowledge/sources.json",
            "ops/knowledge/sources.sha256.json",
            "eval/fixtures/knowledge_load.json",
            "eval/fixtures/knowledge_dev.tsv",
            "eval/fixtures/knowledge_holdout.tsv",
            "eval/fixtures/knowledge_protocol.md",
        ]
    ]
    files.extend(sorted(Path("app/knowledge").glob("*.py")))
    files.extend(
        [
            Path("scripts/knowledge_eval.py"),
            Path("scripts/knowledge_sources.py"),
            Path("scripts/knowledge_load.py"),
            Path("scripts/bench/knowledge_arrivals.js"),
        ]
    )
    if any(d.get("format") == "pdf" for d in catalog):
        files.extend(sorted(Path("ops/knowledge/finance").glob("*")))
        files.extend(sorted(Path("scripts").glob("knowledge_cross*.py")))
        files.extend(sorted(Path("eval/fixtures").glob("knowledge_cross*")))
        files.extend(
            map(Path, ["scripts/knowledge_pdf.py", "uv.lock", "app/knowledge/portal.html"])
        )
    with httpx.Client(trust_env=False) as client:
        tag = os.environ.get("KNOWLEDGE_READER", "qwen2.5:latest")
        reader = next(
            m
            for m in client.get(
                os.getenv("KNOWLEDGE_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
                + "/api/tags"
            ).json()["models"]
            if m["name"] == tag
        )
    result = {
        "os": platform.platform(),
        "python": platform.python_version(),
        "cpu": next(
            l.split(":", 1)[1].strip()
            for l in Path("/proc/cpuinfo").read_text().splitlines()
            if l.startswith("model name")
        ),
        "available_cpus": len(os.sched_getaffinity(0)),
        "memory": Path("/proc/meminfo").read_text().splitlines()[0],
        "gpu": output(
            "nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"
        )
        if shutil.which("nvidia-smi")
        else None,
        "encoder": {"id": MODEL, "revision": MODEL_REV, "device": "CPU", "threads": 4},
        "reader": {
            "tag": tag,
            "digest": reader["digest"],
            "quantization": reader["details"]["quantization_level"],
            "tokenizer": READER_SHA,
            "tokenizer_sha256": hashlib.sha256(
                (root / "reader-tokenizer.json").read_bytes()
            ).hexdigest(),
        },
        "optional_reranker": {"id": RERANK_MODEL, "revision": RERANK_SHA},
        "k6": output(k6, "version"),
        "docker_images": {
            name: output(
                "docker",
                "inspect",
                "--format",
                "{{.Image}}",
                f"{os.getenv('COMPOSE_PROJECT_NAME', 'rag-knowledge')}-{name}-1",
            )
            for name in ("postgres", "elastic", "keycloak")
        },
        "document_count": len(catalog),
        "chunks": sum(len(d["chunks"]) for d in catalog),
        "public_source_revisions": {
            (d.get("document_id") or d["project"]): d["revision"] for d in catalog
        },
        "base_commit": output("git", "rev-parse", "HEAD"),
        "generation": hashlib.sha256(
            (MODEL_REV + json.dumps(catalog, sort_keys=True)).encode()
        ).hexdigest(),
        "hashes": {str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in files},
    }
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
