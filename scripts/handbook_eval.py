"""Evaluate frozen employee questions through the service's real ranking and generation functions."""

import argparse
import asyncio
import hashlib
import json
import math
import os
from datetime import date
from pathlib import Path
from statistics import mean

import httpx
import numpy as np

from app.policy.handbook import authorize, context, generate, locate, ranked
from app.policy.handbook_seed import KB
from app.policy.seed import EMPLOYEE
from app.policy.storage import close_service_pool, one, open_service_pool, sections, transaction
from scripts.handbook_data import MODEL_REV, REV

FIXTURE = Path("eval/fixtures/handbook_en.jsonl")
DAY = date(2026, 12, 4)


def snapshot(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    tmp.replace(path)


def load_cases(split):
    return [d for s in FIXTURE.read_text().splitlines() if (d := json.loads(s))["split"] == split]


def relevant(c, rows):
    return [
        r
        for r in rows
        if any(f == locate(r)[0] and locate(r)[1] <= line <= locate(r)[2] for f, line in c["gold"])
    ]


def metrics(gold, ranking):
    truth = set(map(tuple, gold))
    seen = set()
    hits = []
    for i, span in enumerate(ranking[:10]):
        key = tuple(span)
        if key in truth and key not in seen:
            hits.append(i)
            seen.add(key)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(10, len(truth))))
    return {
        "recall20": len(truth.intersection(map(tuple, ranking[:20]))) / len(truth),
        "ndcg10": sum(1 / math.log2(i + 2) for i in hits) / ideal,
        "all5": int(truth <= set(map(tuple, ranking[:5]))),
    }


def summarize(rows):
    answerable = [r for r in rows if r["gold"]]
    return {
        m: {
            **{
                k: round(mean(r[m][k] for r in answerable), 5)
                for k in ("recall20", "ndcg10", "all5")
            },
            "retrieval_p95_ms": round(float(np.percentile([r[m]["ms"] for r in rows], 95)), 2),
            "empty": sum(not r[m]["ranked"] for r in rows),
        }
        for m in ("bm25", "vector", "hybrid")
    }


async def run(args):
    cases = load_cases(args.split)
    await open_service_pool("handbook-eval")
    try:
        async with transaction() as db:
            canonical = await sections(db, EMPLOYEE, DAY)
            library = await one(
                db, "SELECT active_index_version FROM knowledge_bases WHERE id=%s", (KB,)
            )
        records = []
        async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
            for i, c in enumerate(cases):
                gold = relevant(c, canonical)
                if any(
                    not any(
                        locate(r)[0] == f and locate(r)[1] <= line <= locate(r)[2] for r in gold
                    )
                    for f, line in c["gold"]
                ):
                    raise ValueError("Missing canonical label for " + c["id"])
                record = {
                    "id": c["id"],
                    "question": c["question"],
                    "family": c["family"],
                    "expected": c["expected"],
                    "gold": list(map(locate, gold)),
                }
                if args.stage == "ranking":
                    modes = ["bm25", "vector", "hybrid"]
                    for mode in modes[i % 3 :] + modes[: i % 3]:
                        ranked_rows, ms = await ranked(EMPLOYEE, DAY, c["question"], mode)
                        ranges = list(map(locate, ranked_rows))
                        record[mode] = {
                            "ranked": ranges,
                            "ms": ms,
                            **(metrics(record["gold"], ranges) if gold else {}),
                        }
                else:
                    record["gold_ranges"] = record.pop("gold")
                    actual, _ = await ranked(EMPLOYEE, DAY, c["question"], args.mode)
                    for name, evidence in (("actual", actual[:5]), ("gold", gold), ("empty", [])):
                        async with transaction() as db:
                            await authorize(db, EMPLOYEE, DAY, evidence)
                            answer, trace = await generate(c["question"], evidence, client)
                        record[name] = {
                            "kind": answer["kind"],
                            "answer": answer["answer"],
                            "sources": [[x["title"], x["quote"]] for x in answer["citations"]],
                            "context": [
                                [*locate(r), ctx["text"]]
                                for r, ctx in zip(evidence, context(evidence))
                            ],
                            "trace": trace,
                        }
                records.append(record)
                snapshot(args.output, {"complete": False, "records": records})
        result = {
            "complete": True,
            "index_version": library["active_index_version"],
            "source": REV,
            "encoder": MODEL_REV,
            "generator": os.getenv("HANDBOOK_CHAT_MODEL", "qwen2.5:latest"),
            "mode": args.mode,
            "split": args.split,
            "fixture_sha256": hashlib.sha256(FIXTURE.read_bytes()).hexdigest(),
            "records": records,
        }
        if args.stage == "ranking":
            result["summary"] = summarize(records)
        snapshot(args.output, result)
        print(result.get("summary", len(records)))
    finally:
        await close_service_pool()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=["ranking", "answers"])
    p.add_argument("split", choices=["dev", "test"])
    p.add_argument("output", type=Path)
    p.add_argument("--mode", choices=["bm25", "vector", "hybrid"], default="vector")
    asyncio.run(run(p.parse_args()))
