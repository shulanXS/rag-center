"""Replay public source-line judgments against the same retrieval and reader used by the API."""

import argparse
import asyncio
import csv
import hashlib
import json
import math
import os
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx

from app.knowledge import service
from app.knowledge.storage import close_service_pool, open_service_pool, rows, transaction

SUBJECT = "34000000-0000-4000-8000-000000000002"
FIX = Path("eval/fixtures")


def cases(split):
    documents = json.loads((FIX / "knowledge_documents.json").read_text())
    with (FIX / f"knowledge_{split}.tsv").open() as f:
        data = list(csv.DictReader(f, delimiter="\t"))
    for i, row in enumerate(data, 1):

        def location(s):
            name, line = s.split(":")
            return (documents[name], int(line))

        facts = (
            []
            if row["facts"] == "-"
            else [
                [[location(point) for point in option.split("+")] for option in group.split("|")]
                for group in row["facts"].split(",")
            ]
        )
        yield f"{split}-{i:02}", row["kind"], row["question"], facts


def raw_lines():
    root = Path(os.environ["KNOWLEDGE_DATA"])
    catalog = json.loads((root / "catalog.json").read_text())
    source = {}
    for doc in catalog:
        if doc.get("format") == "pdf":
            continue
        key = (
            doc["sha256"]
            if "document_id" in doc
            else hashlib.sha256(doc["uri"].encode()).hexdigest()
        )
        blob = (root / "originals" / (key + ".md")).read_bytes()
        if hashlib.sha256(blob).hexdigest() != doc["sha256"]:
            raise ValueError("Changed source")
        for n, line in enumerate(blob.decode().splitlines(), 1):
            source[(doc.get("document_id") or doc["project"] + "/" + doc["path"], n)] = line
    return source


def source_points(items, source):
    return {
        (r["document"], r["first_line"] + i)
        for r in items
        if r["first_line"] is not None
        for i, line in enumerate(r["body"].splitlines())
        if source.get((r["document"], r["first_line"] + i)) == line
    }


def coverage(facts, points):
    return sum(any(set(option) <= points for option in group) for group in facts)


def ndcg(order, relevant):
    if not relevant:
        return None
    dcg = sum(1 / math.log2(i + 2) for i, cid in enumerate(order[:10]) if cid in relevant)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(len(relevant), 10)))
    return dcg / ideal


def entry_points(entries, source):
    points = set()
    for _, c in entries:
        if c["line"] is None:
            continue
        key = (c["document"], c["line"])
        original = source[key]
        if c["quote"] != original[c["start"] : c["end"]]:
            raise ValueError("Quote does not resolve to the original span")
        if c["quote"] == original:
            points.add(key)
    return points


async def evaluate(args):
    source = raw_lines()
    async with transaction() as db:
        catalog = await rows(db, "SELECT " + service.FIELDS + service.VISIBLE, (SUBJECT,))
    indexed = {r["id"]: source_points([r], source) for r in catalog}
    with ExitStack() as stack:
        reranker = None
        if "bm25-ce" in args.arms:
            reranker = await asyncio.create_subprocess_exec(
                args.reranker_python,
                "-m",
                "scripts.knowledge_rerank",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
            stack.callback(reranker.stdin.close)
        sink = stack.enter_context(open_service_output(args.out))
        async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
            for key, kind, question, facts in cases(args.split):
                gold = {point for group in facts for option in group for point in option}
                relevant = {cid for cid, points in indexed.items() if gold & points}
                if gold - set().union(*(indexed[cid] for cid in relevant)):
                    raise ValueError(f"{key}: labeled text missing from index")
                result = {"id": key, "kind": kind, "question": question, "facts": len(facts)}
                if args.stage == "rank":
                    for mode in ("dense", "bm25", "rrf"):
                        tick = time.perf_counter()
                        ordered = await service.ranked(SUBJECT, question, mode, client)
                        ids = [r["id"] for r in ordered]
                        packed = service.evidence_lines(ordered[:8])
                        result[mode] = {
                            "top20": ids,
                            "found": coverage(facts, source_points(ordered, source)),
                            "packed": coverage(facts, entry_points(packed, source)),
                            "ndcg10": ndcg(ids, relevant),
                            "ms": round((time.perf_counter() - tick) * 1000, 1),
                        }
                    sink.write(json.dumps(result) + "\n")
                else:
                    for arm in args.arms:
                        entries = []
                        if arm == "gold":
                            ranked = [r for r in catalog if r["id"] in relevant]
                            # A diagnostic with exact source lines from the rubric, kept in document order.
                            candidates = service.evidence_lines(
                                sorted(ranked, key=lambda r: (r["document"], r["first_line"])),
                                budget=1000000,
                            )
                            entries = [
                                (record, c)
                                for record, c in candidates
                                if (c["document"], c["line"]) in gold
                            ]
                            for i, (record, _) in enumerate(entries, 1):
                                record["id"] = i
                        elif arm not in ("empty", "dense+1"):
                            ranked = await service.ranked(
                                SUBJECT, question, arm.split("-")[0].split("+")[0], client
                            )
                            if arm == "bm25-ce":
                                reranker.stdin.write(
                                    (
                                        json.dumps(
                                            [
                                                question,
                                                [r["heading"] + "\n" + r["body"] for r in ranked],
                                            ]
                                        )
                                        + "\n"
                                    ).encode()
                                )
                                await reranker.stdin.drain()
                                ranked = [
                                    ranked[i] for i in json.loads(await reranker.stdout.readline())
                                ]
                            entries = service.evidence_lines(ranked[:8])
                        tick = time.perf_counter()
                        if arm == "dense+1":
                            final = []
                            actual, _ = await service.answer(
                                SUBJECT, question, "dense", True, client, observe=final.extend
                            )
                            entries = final
                            chosen = {
                                (c["chunk"], c["line"], c["start"]) for c in actual["citations"]
                            }
                            ids = []
                            for n, (_, c) in enumerate(entries, 1):
                                key_span = (c["chunk"], c["line"], c["start"])
                                if key_span in chosen:
                                    ids.append(n)
                                    chosen.remove(key_span)
                            selection = service.CombinedSelection(
                                status=actual["status"],
                                ids=ids,
                                missing=actual.get("clarification") or "",
                            )
                            usage = actual["model_usage"]
                        else:
                            selection, usage = await service.read(
                                SUBJECT, question, entries, client, {c["chunk"] for _, c in entries}
                            )
                        picked = [entries[i - 1] for i in dict.fromkeys(selection.ids)]
                        expected = {"none": "insufficient", "partial": "partial"}.get(
                            kind, "answer"
                        )
                        status = (
                            selection.status
                            if picked or selection.status == "clarify"
                            else "insufficient"
                        )
                        points = entry_points(picked, source)
                        sink.write(
                            json.dumps(
                                result
                                | {
                                    "arm": arm,
                                    "status": status,
                                    "expected": expected,
                                    "clarification": selection.missing
                                    if status == "clarify"
                                    else "",
                                    "supported_facts": coverage(facts, points),
                                    "packed": coverage(facts, entry_points(entries, source)),
                                    "status_match": expected == status,
                                    "extra_lines": len(points - gold),
                                    "citations": [c for _, c in picked],
                                    "model_usage": usage,
                                    "reader_ms": round((time.perf_counter() - tick) * 1000, 1),
                                }
                            )
                            + "\n"
                        )
                sink.flush()
        if reranker:
            reranker.stdin.close()
            await reranker.wait()


@contextmanager
def open_service_output(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as output:
        yield output


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=["rank", "reader"])
    p.add_argument("split", choices=["dev", "holdout"])
    p.add_argument("--out", type=Path, required=True)
    p.add_argument(
        "--arms",
        nargs="+",
        choices=["dense", "bm25", "rrf", "gold", "empty", "bm25-ce", "dense+1"],
        default=["dense", "gold", "empty"],
    )
    p.add_argument("--reranker-python", default="/tmp/rag-knowledge-encoder/bin/python")
    args = p.parse_args()
    await open_service_pool("knowledge-eval")
    try:
        await evaluate(args)
    finally:
        await close_service_pool()


if __name__ == "__main__":
    asyncio.run(main())
