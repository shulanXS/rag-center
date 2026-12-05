"""Score pinned clause-retrieval labels using the pilot's BM25, pgvector and RRF."""

import argparse
import asyncio
import hashlib
import json
import os
import random
from collections import defaultdict
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import httpx
import numpy as np


def interval(rows, method, other):
    families = defaultdict(list)
    for row in rows:
        if not row["gold"]:
            continue
        families[row["family"]].append(row[method]["recall5"] - row[other]["recall5"])
    rng = random.Random(20261203)
    groups = list(families.values())
    samples = []
    for _ in range(2000):
        values = [v for group in rng.choices(groups, k=len(groups)) for v in group]
        samples.append(sum(values) / len(values))
    return np.percentile(samples, [2.5, 97.5]).tolist()


async def run(work, output):
    from app.core.config import settings
    from app.core.rag.candidate import Candidate
    from app.core.rag.fusion import fuse_within_pass
    from app.policy import runtime
    from app.policy.storage import one, transaction
    from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider

    runtime.check_config()
    if not runtime.demo() or settings.elasticsearch_url.rstrip("/") != "http://127.0.0.1:18769":
        raise RuntimeError("Use the dedicated local policy pilot")
    docs = json.loads((work / "corpus.json").read_text())
    cases = json.loads((work / "questions.json").read_text())
    enc = json.loads((work / "encoder.json").read_text())
    vectors = np.load(work / "corpus.npy")
    queries = np.load(work / "queries.npy")
    if vectors.shape != (len(docs), enc["dim"]) or queries.shape != (len(cases), enc["dim"]):
        raise ValueError("Vector manifest mismatch")
    index = "policy-retrieval-bench-" + uuid4().hex
    rows = []
    async with (
        transaction() as db,
        httpx.AsyncClient(base_url=settings.elasticsearch_url, timeout=60) as client,
    ):
        if (await one(db, "SELECT current_database() AS name"))["name"] != "policy_pilot":
            raise RuntimeError("Expected isolated policy_pilot database")
        store = ElasticsearchKeywordSearchProvider(index_name=index, client=client)
        await store.ensure_index()
        try:
            for start in range(0, len(docs), 256):
                chunks = [
                    {
                        "chunk_id": str(d["id"]),
                        "tenant_id": "bench",
                        "kb_id": "laws",
                        "document_id": str(d["id"]),
                        "title": d["name"],
                        "content": d["content"],
                        "index_version": "v1",
                        "schema_version": "v1",
                        "section_id": "1",
                    }
                    for d in docs[start : start + 256]
                ]
                await store.add_chunks(chunks)
            await store.refresh()
            await db.execute(
                f"CREATE TEMP TABLE bench_vector(id text PRIMARY KEY, embedding vector({int(enc['dim'])}))"
            )
            async with (
                db.cursor() as cur,
                cur.copy("COPY bench_vector (id,embedding) FROM STDIN") as cp,
            ):
                for doc, vec in zip(docs, vectors, strict=True):
                    await cp.write_row((str(doc["id"]), json.dumps(vec.tolist())))
            await db.execute("ANALYZE bench_vector")
            pg_bytes = (await one(db, "SELECT pg_total_relation_size('bench_vector') AS n"))["n"]
            es_usage = await client.get(f"/{index}/_stats/store")
            es_usage.raise_for_status()
            es_bytes = es_usage.json()["_all"]["primaries"]["store"]["size_in_bytes"]

            for n, (case, vec) in enumerate(zip(cases, queries, strict=True)):
                query_vector = json.dumps(vec.tolist())
                t = perf_counter()
                scoped = ElasticsearchKeywordSearchProvider(
                    index_name=index, client=client, document_ids=case.get("allowed")
                )
                bm = await scoped.keyword_search_scope(
                    query=case["query"],
                    tenant_id="bench",
                    index_versions={"laws": "v1"},
                    schema_versions={"laws": "v1"},
                    top_k=50,
                )
                bm_ms = (perf_counter() - t) * 1000
                t = perf_counter()
                where, args = "", [query_vector]
                if "allowed" in case:
                    where, args = "WHERE id=ANY(%s)", [query_vector, case["allowed"]]
                result = await db.execute(
                    "SELECT id,embedding <=> %s::vector AS dist FROM bench_vector "
                    + where
                    + " ORDER BY dist,id LIMIT 50",
                    args,
                )
                dense = [
                    Candidate(chunk_id=r["id"], kb_id="laws", score=1 - float(r["dist"]))
                    for r in await result.fetchall()
                ]
                dense_ms = (perf_counter() - t) * 1000
                t = perf_counter()
                fused = fuse_within_pass(vector_chunks=dense, bm25_chunks=bm, top_n=50)
                fusion_ms = (perf_counter() - t) * 1000
                record = {
                    "id": case["id"],
                    "family": case["primary_statute"],
                    "gold": case["gold"],
                    "bm25_ms": bm_ms,
                    "exact_vector_ms": dense_ms,
                    "fusion_ms": fusion_ms,
                    "encoding_ms": enc["query_ms"][n],
                }
                for name, ranked in (("bm25", bm), ("dense", dense), ("rrf", fused)):
                    ids = [c.chunk_id for c in ranked[:5]]
                    gold = set(case["gold"])
                    record[name] = {
                        "top5": ids,
                        "recall5": len(gold.intersection(ids)) / len(gold) if gold else None,
                    }
                    if "allowed" in case and not set(ids) <= set(case["allowed"]):
                        raise AssertionError("A ranked passage was outside the allowed scope")
                rows.append(record)
            scored = [row for row in rows if row["gold"]]
            summary = {
                m: sum(r[m]["recall5"] for r in scored) / len(scored)
                for m in ("bm25", "dense", "rrf")
            }
            dataset = enc.get("dataset", {})
            report = {
                "scope": dataset.get("scope")
                or (
                    "public LeCoQA test subset; gold documents plus deterministic distractors"
                    if enc["data_revision"]
                    else "policy pilot, current role and business date"
                ),
                "source": dataset.get("source")
                or (
                    "https://github.com/oneal2000/LeCoQA"
                    if enc["data_revision"]
                    else "policy_cases_v1 + policy_acceptance_v2"
                ),
                "queries_with_first_hop_gold": len(scored),
                "documents": len(docs),
                "questions": len(rows),
                "statute_families": len({r["family"] for r in rows}),
                "corpus_sha256": hashlib.sha256((work / "corpus.json").read_bytes()).hexdigest(),
                "queries_sha256": hashlib.sha256(
                    (work / "questions.json").read_bytes()
                ).hexdigest(),
                "encoder": {k: v for k, v in enc.items() if k != "query_ms"},
                "bytes_on_disk": {"postgres_exact": pg_bytes, "elasticsearch": es_bytes},
                "recall_at_5": summary,
                "hit_at_1": {
                    m: sum(bool(r[m]["top5"]) and r[m]["top5"][0] in r["gold"] for r in scored)
                    / len(scored)
                    for m in ("bm25", "dense", "rrf")
                },
                "rrf_minus_bm25_ci95": interval(rows, "rrf", "bm25"),
                "rrf_minus_dense_ci95": interval(rows, "rrf", "dense"),
                "timings_ms": {
                    k: {
                        "p50": float(np.percentile([r[k] for r in rows], 50)),
                        "p95": float(np.percentile([r[k] for r in rows], 95)),
                    }
                    for k in ("bm25_ms", "exact_vector_ms", "fusion_ms", "encoding_ms")
                },
                "cases": rows,
            }
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            print(json.dumps(summary))
        finally:
            response = await client.delete("/" + index)
            response.raise_for_status()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    from scripts.policy_pilot import env

    os.environ.update(env())
    asyncio.run(run(args.work, args.output))
