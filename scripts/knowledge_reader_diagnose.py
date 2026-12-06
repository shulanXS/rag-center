"""Trace the historical single-pass misses on the original 23-document generation."""

import argparse
import asyncio
import json
from pathlib import Path

import httpx

from app.knowledge import reader, service
from app.knowledge.storage import close_service_pool, one, open_service_pool, transaction
from scripts.knowledge_cross_eval import FIXTURE, SUBJECTS, coverage, match

HISTORY = Path("eval/results/knowledge/cross")


async def replay(out, with_answers):
    data = json.loads(FIXTURE.read_text())
    scored = json.loads((HISTORY / "summary.json").read_text())["quality"]["by_question"]
    expected_gen = json.loads((HISTORY / "manifest.json").read_text())["generation"]
    output = {}
    await open_service_pool("historical-reader-diagnosis")
    try:
        async with transaction() as db:
            state = await one(db, "SELECT active FROM knowledge.state WHERE singleton")
            if state["active"] != expected_gen:
                raise ValueError("Requires the original mixed-format generation")
        async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
            for q in data["cases"]["holdout"]:
                if scored[q["id"]]["single"]["grade"] != "fail":
                    continue
                subject = SUBJECTS[q["actor"]]
                ranked = await service.ranked(subject, q["question"], "dense", client)
                budget = [c for _, c in service.evidence_lines(ranked[:8], 2000)]
                positions = {}
                for name in q["facts"]:
                    positions[name] = [
                        i
                        for i, row in enumerate(ranked, 1)
                        if any(
                            match(c, data["facts"][name])
                            for _, c in service.evidence_lines([row], 100000)
                        )
                    ]
                record = {
                    "ranks": positions,
                    "pre_window": coverage(budget, q["facts"], data["facts"]),
                }
                if with_answers:
                    packed = []
                    answer, deps = await reader.answer(
                        subject, q["question"], "dense", False, client, first_pack=packed
                    )
                    async with transaction() as db:
                        await service.guard(db, subject, deps)
                    record.update(answer=answer, packed=coverage(packed, q["facts"], data["facts"]))
                output[q["id"]] = record
    finally:
        await close_service_pool()
    with out.open("x") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
        f.write("\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--with-answers", action="store_true")
    args = p.parse_args()
    asyncio.run(replay(args.out, args.with_answers))
