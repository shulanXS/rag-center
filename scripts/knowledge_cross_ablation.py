"""Replay matched development documents under separate generations in the disposable drill DB."""

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from app.knowledge import index, reader, service
from app.knowledge.storage import close_service_pool, database_dsn, open_service_pool
from scripts.knowledge_cross_eval import FIXTURE, SUBJECTS, coverage
from scripts.knowledge_sources import prepare


async def exercise(args):
    if (
        "drill" not in database_dsn().rsplit("/", 1)[-1]
        or "drill" not in index.ES.rsplit("/", 1)[-1]
    ):
        raise ValueError("Choose a disposable drill database and index")
    data = Path(os.environ["KNOWLEDGE_DATA"])
    catalog = json.loads((data / "catalog.json").read_text())
    original = next(d for d in catalog if d.get("document_id") == "gsa/bulletin")
    fixture = json.loads(FIXTURE.read_text())
    dev = fixture["cases"]["dev"]
    results = {"paired_format": [], "reranking": [], "extractive": []}
    await open_service_pool("development-ablation")
    try:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            md = root / "bulletin.md"
            # Keep the entire normalized text and order. Only the format and locators change.
            md.write_text("\n".join(c["text"] for c in original["chunks"]) + "\n")
            sha = hashlib.sha256(md.read_bytes()).hexdigest()
            alternate = {
                **{k: v for k, v in original.items() if k not in {"chunks", "format"}},
                "revision": sha,
                "sha256": sha,
                "local": "bulletin.md",
            }
            manifest = root / "sources.json"
            manifest.write_text(json.dumps([alternate]))
            prepare(root, manifest, args.tokenizer)
            [parsed] = json.loads((root / "catalog.json").read_text())
            async with httpx.AsyncClient(timeout=90, trust_env=False) as client:
                for kind, doc in [("pdf", original), ("markdown", parsed)]:
                    await index.publish([doc if d is original else d for d in catalog])
                    for q in dev[:2]:
                        actor = SUBJECTS[q["actor"]]
                        ranked = await service.ranked(actor, q["question"], "dense", client)
                        packed = []
                        answer, _ = await reader.answer(
                            actor, q["question"], "dense", False, client, first_pack=packed
                        )
                        all_cites = [
                            c for r in ranked for _, c in service.evidence_lines([r], 100000)
                        ]

                        def facts(citations, case=q):
                            return [
                                f
                                for f in case["facts"]
                                if any(
                                    c["document"] == "gsa/" + fixture["facts"][f][0]
                                    and fixture["facts"][f][2].casefold() in c["quote"].casefold()
                                    for c in citations
                                )
                            ]

                        results["paired_format"].append(
                            {
                                "id": q["id"],
                                "format": kind,
                                "expected": q["facts"],
                                "retrieved": facts(all_cites),
                                "packed": facts(packed),
                                "cited": facts(answer["citations"]),
                                "items": answer["items"],
                                "usage": answer["model_usage"],
                            }
                        )
                await index.publish(catalog)
                payload, rankings = [], []
                for q in dev:
                    actor = SUBJECTS[q["actor"]]
                    ranked = await service.ranked(actor, q["question"], "bm25", client)
                    payload.append(
                        [q["question"], [r["heading"] + "\n" + r["body"] for r in ranked]]
                    )
                    rankings.append(ranked)
                    legacy, _ = await service.answer(actor, q["question"], "dense", False, client)
                    results["extractive"].append(
                        {
                            "id": q["id"],
                            "status": legacy["status"],
                            "matched": coverage(legacy["citations"], q["facts"], fixture["facts"]),
                        }
                    )
                orders = await asyncio.to_thread(
                    subprocess.run,
                    [args.reranker_python, "-m", "scripts.knowledge_rerank"],
                    text=True,
                    input="".join(json.dumps(p) + "\n" for p in payload),
                    capture_output=True,
                    check=True,
                    env={**os.environ, "KNOWLEDGE_DATA": str(args.reranker.parent)},
                    timeout=180,
                )
                for q, ranked, order in zip(dev, rankings, orders.stdout.splitlines(), strict=True):
                    reranked = [ranked[i] for i in json.loads(order)]
                    for name, rs in [("bm25", ranked), ("bm25-ce", reranked)]:
                        packed = [c for _, c in service.evidence_lines(rs[:8], 2000)]
                        results["reranking"].append(
                            {
                                "id": q["id"],
                                "arm": name,
                                "expected": q["facts"],
                                "facts_in_evidence_budget": coverage(
                                    packed, q["facts"], fixture["facts"]
                                ),
                            }
                        )
    finally:
        try:
            await index.publish(catalog)
        finally:
            await close_service_pool()
    args.out.write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--tokenizer", type=Path, required=True)
    p.add_argument("--reranker", type=Path, required=True)
    p.add_argument("--reranker-python", required=True)
    asyncio.run(exercise(p.parse_args()))
