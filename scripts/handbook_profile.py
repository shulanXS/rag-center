"""Record phase timings and local model residency without changing service state."""

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

import httpx

from app.core.config import settings
from app.core.rag.config import RetrievalConfig
from app.policy.answer import retrieve
from app.policy.handbook import authorize
from app.policy.handbook_reader import find_parts, respond
from app.policy.handbook_seed import KB
from app.policy.seed import EMPLOYEE
from app.policy.storage import TENANT, sections, transaction
from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider
from scripts.handbook_eval import DAY, load_cases, snapshot


async def run():
    records = []
    queries = json.loads(Path("eval/fixtures/handbook_load.json").read_text())
    async with httpx.AsyncClient(trust_env=False) as client:
        ps = await client.get("http://127.0.0.1:11434/api/ps")
        model_state = [
            {k: r.get(k) for k in ("name", "digest", "size", "size_vram", "context_length")}
            for r in ps.json().get("models", [])
        ]
        for q in queries:
            stages = {}
            start = time.perf_counter()
            await retrieve(
                EMPLOYEE,
                DAY,
                q,
                config=RetrievalConfig(mode="hybrid", top_k=20, vector_top_k=20, bm25_top_k=20),
                timings=stages,
            )
            stages["hybrid_with_scope_and_canonical_read_ms"] = round(
                (time.perf_counter() - start) * 1000, 2
            )
            start = time.perf_counter()
            groups = await find_parts(EMPLOYEE, DAY, q, "vector")
            stages["serve_retrieval_including_neighbors_ms"] = round(
                (time.perf_counter() - start) * 1000, 2
            )
            raw = []

            async def capture(reply, raw=raw):
                await reply.aread()
                meta = reply.json()
                raw.append(
                    {
                        k: meta.get(k)
                        for k in (
                            "load_duration",
                            "total_duration",
                            "eval_duration",
                            "prompt_eval_duration",
                            "prompt_eval_count",
                            "eval_count",
                        )
                    }
                )

            async with (
                transaction() as db,
                httpx.AsyncClient(trust_env=False, event_hooks={"response": [capture]}) as timed,
            ):
                await authorize(db, EMPLOYEE, DAY, [r for _, rows in groups for r in rows])
                start = time.perf_counter()
                await respond(groups, timed, os.getenv("HANDBOOK_CHAT_MODEL", "qwen2.5:latest"))
                stages["reader_wall_ms"] = round((time.perf_counter() - start) * 1000, 2)
            records.append({"query": q, "stages": stages, "ollama_calls_duration_ns": raw})
    snapshot(
        Path("eval/results/handbook_en/stages.json"),
        {
            "scope": "Same-host diagnostic, sequential six-question sample. Ollama reports nanoseconds. Model residency captured before first question.",
            "resident_at_start": model_state,
            "records": records,
        },
    )


async def lexical():
    records = []
    async with transaction() as db:
        corpus = await sections(db, EMPLOYEE, DAY)
    eligible = sorted({r["revision_id"] for r in corpus if r["kb_id"] == KB})
    for case in load_cases("dev"):
        captures = []

        async def capture(request, captures=captures):
            if request.url.path.endswith("/_search"):
                captures.append(json.loads(request.content))

        async with httpx.AsyncClient(trust_env=False, event_hooks={"request": [capture]}) as client:
            result = await client.post(
                f"{settings.elasticsearch_url}/{settings.elasticsearch_index}/_analyze",
                json={"field": "content", "text": case["question"]},
            )
            result.raise_for_status()
            row = {
                "id": case["id"],
                "question": case["question"],
                "analysis": [t["token"] for t in result.json()["tokens"]],
            }
            for rule in ("50%", "1"):
                provider = ElasticsearchKeywordSearchProvider(
                    client=client,
                    english=True,
                    minimum_should_match=rule,
                    document_ids=eligible,
                )
                hits = await provider.keyword_search_scope(
                    query=case["question"],
                    tenant_id=TENANT,
                    index_versions={KB: "v1"},
                    schema_versions={KB: "v1"},
                    top_k=20,
                )
                row[rule] = {
                    "returned": len(hits),
                    "multi_match": captures[-1]["query"]["bool"]["must"][0]["multi_match"],
                }
            records.append(row)
    snapshot(
        Path("eval/results/handbook_en/lexical.json"),
        {
            "source_index_version": "v1",
            "max_returned": 20,
            "eligible_revisions": len(eligible),
            "records": records,
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lexical", action="store_true")
    asyncio.run(lexical() if parser.parse_args().lexical else run())
