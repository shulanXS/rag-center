"""Measure evidence coverage for the final reader on independently frozen follow-on tasks."""

import argparse
import asyncio
import json
from pathlib import Path

import httpx

from app.policy.handbook import locate, ranked
from app.policy.handbook_reader import find_parts, read_part, sentences
from app.policy.handbook_seed import KB
from app.policy.seed import EMPLOYEE
from app.policy.storage import one, sections, transaction
from scripts.handbook_eval import DAY, metrics, relevant, snapshot


async def prompt_lines(question, rows):
    """Replay the exact outgoing reader request without invoking generation."""
    spans = sentences(rows)
    sent = []

    def capture(request):
        payload = json.loads(request.read())
        message = json.loads(payload["messages"][1]["content"])
        for excerpt in message["excerpts"]:
            position, offset, _ = spans[excerpt["id"] - 1]
            source = rows[position]
            path, first, _ = locate(source)
            line = first + source["content"].count("\n", 0, offset)
            sent.append((path, line))
        selection = {"disposition": "insufficient", "sentence_ids": [], "missing_detail": ""}
        return httpx.Response(200, json={"message": {"content": json.dumps(selection)}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
        await read_part(question, rows, client, "replay")
    return sent


async def run(output):
    async with transaction() as db:
        catalog = await one(
            db, "SELECT active_index_version FROM knowledge_bases WHERE id=%s", (KB,)
        )
        corpus = await sections(db, EMPLOYEE, DAY)
    results = []
    for line in Path("eval/fixtures/handbook_followon_en.jsonl").read_text().splitlines():
        task = json.loads(line)
        gold = list(map(locate, relevant(task, corpus)))
        row = {"id": task["id"], "gold": gold}
        for mode in ("bm25", "vector", "hybrid"):
            hits, ms = await ranked(EMPLOYEE, DAY, task["question"], mode)
            ids = list(map(locate, hits))
            row[mode] = {"ranked": ids, "ms": ms, **(metrics(gold, ids) if gold else {})}
        groups = await find_parts(EMPLOYEE, DAY, task["question"], "vector")
        rows = [r for _, rs in groups for r in rs]
        row["reader_context"] = [
            {"question": q, "sources": list(map(locate, rs))} for q, rs in groups
        ]
        row["all_required_in_reader_context"] = (
            set(gold) <= set(map(locate, rows)) if gold else None
        )
        visible = set()
        for entry, (question, part_rows) in zip(row["reader_context"], groups, strict=True):
            lines = await prompt_lines(question, part_rows)
            entry["serialized_source_lines"] = lines
            visible.update(lines)
        labels = set(map(tuple, task["gold"]))
        row["missing_gold_lines_in_request"] = sorted(labels - visible)
        row["all_gold_lines_in_serialized_request"] = labels <= visible if labels else None
        row["context_capacity"] = 5 * len(groups)
        results.append(row)
    snapshot(
        output,
        {"index_version": catalog["active_index_version"], "cases": results},
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path("eval/results/handbook_en/followon_rank.json")
    )
    asyncio.run(run(parser.parse_args().output))
