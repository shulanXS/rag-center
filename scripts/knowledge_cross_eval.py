"""Replay frozen item-level labels against the same authorized reader as the employee API."""

import argparse
import asyncio
import hashlib
import json
import os
import random
from pathlib import Path

import httpx

from app.knowledge import reader, service
from app.knowledge.storage import close_service_pool, open_service_pool, transaction

FIXTURE = Path("eval/fixtures/knowledge_cross.json")
SUBJECTS = {
    name: "34000000-0000-4000-8000-00000000000" + suffix
    for name, suffix in [("employee", "1"), ("hr", "2")]
}


def match(citation, label):
    doc, anchor, fragment, _ = label
    loc = citation["locator"]
    position = f"p{loc['page']}" if loc["kind"] == "pdf" else f"L{loc['line']}"
    return (
        citation["document"] == "gsa/" + doc
        and position == anchor
        and fragment.casefold() in citation["quote"].casefold()
    )


def coverage(citations, names, labels):
    return [name for name in names if any(match(c, labels[name]) for c in citations)]


def validate(data):
    families = []
    for cases in data["cases"].values():
        if len({q["id"] for q in cases}) != len(cases):
            raise ValueError("Repeated question ID")
        families.append({data["families"][data["facts"][n][0]] for q in cases for n in q["facts"]})
    if families[0] & families[1]:
        raise ValueError("Document families cross the split")


async def replay(args):
    data = json.loads(FIXTURE.read_text())
    validate(data)
    labels = data["facts"]
    catalog = json.loads((Path(os.environ["KNOWLEDGE_DATA"]) / "catalog.json").read_text())
    hashes = {d["document_id"]: d["sha256"] for d in catalog if "document_id" in d}
    await open_service_pool("cross-domain-eval")
    try:
        async with httpx.AsyncClient(timeout=90, trust_env=False) as client, transaction() as db:
            from app.knowledge.storage import rows

            gold_rows = await rows(
                db, "SELECT " + service.FIELDS + service.VISIBLE, (SUBJECTS["hr"],)
            )
            full = [c for row in gold_rows for _, c in service.evidence_lines([row], 100000)]
            for name in {n for case in data["cases"][args.split] for n in case["facts"]}:
                if not any(match(c, labels[name]) for c in full):
                    raise ValueError("Unresolvable gold anchor: " + name)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("x") as sink:
            async with httpx.AsyncClient(timeout=90, trust_env=False) as client:
                for case in data["cases"][args.split]:
                    actor = SUBJECTS[case["actor"]]
                    for mode in args.modes:
                        candidates = await service.ranked(actor, case["question"], mode, client)
                        all_cites = [
                            c
                            for row in candidates
                            for _, c in service.evidence_lines([row], 100000)
                        ]
                        for arm in args.arms:
                            inputs, packed = [], []
                            async with asyncio.timeout(120):
                                answer, deps = await reader.answer(
                                    actor,
                                    case["question"],
                                    mode,
                                    arm == "targeted",
                                    client,
                                    observe=inputs.extend,
                                    first_pack=packed,
                                )
                            async with transaction() as db:
                                await service.guard(db, actor, deps)
                            log = {
                                "id": case["id"],
                                "mode": mode,
                                "arm": arm,
                                "expected": case["facts"],
                                "kind": case["kind"],
                                "golds_at20": coverage(all_cites, case["facts"], labels),
                                "golds_in_first_pack": coverage(packed, case["facts"], labels),
                                "golds_cited": coverage(answer["citations"], case["facts"], labels),
                                "answer": answer,
                                "inputs": inputs,
                                "source_hashes": hashes,
                                "question_sha256": hashlib.sha256(FIXTURE.read_bytes()).hexdigest(),
                            }
                            sink.write(json.dumps(log, ensure_ascii=False) + "\n")
                            sink.flush()
    finally:
        await close_service_pool()


def blind(path):
    data = json.loads(FIXTURE.read_text())
    questions = {q["id"]: q for c in data["cases"].values() for q in c}
    cards, key = {}, {}
    for line in path.read_text().splitlines():
        r = json.loads(line)
        case = questions[r["id"]]
        answer = r["answer"]
        items = [
            {
                "topic": i["topic"],
                "status": i["status"],
                "conclusion": i["conclusion"],
                "evidence": [c["quote"] for c in i["citations"]],
            }
            for i in answer["items"]
        ]
        card = {
            "question": case["question"],
            "actor": case["actor"],
            "status": answer["status"],
            "expected_status": {"partial": "partial", "absent": "insufficient"}.get(
                case["kind"], "answer"
            ),
            "expected": [data["facts"][n][3] for n in case["facts"]],
            "items": items,
        }
        cid = hashlib.sha256(json.dumps(card, sort_keys=True).encode()).hexdigest()[:16]
        cards[cid] = dict(card, card=cid)
        key[r["id"] + "/" + r["mode"] + "/" + r["arm"]] = cid
    deck = list(cards.values())
    random.Random(3197).shuffle(deck)
    output = path.parent / "blind"
    output.mkdir(exist_ok=True)
    with (output / "cards.jsonl").open("x") as f:
        f.writelines(json.dumps(c) + "\n" for c in deck)
    with (output / "key.json").open("x") as f:
        json.dump(key, f, indent=2)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("split", choices=["dev", "holdout", "blind"])
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--modes", nargs="+", choices=["bm25", "rrf", "dense"], default=["dense"])
    p.add_argument(
        "--arms", nargs="+", choices=["single", "targeted"], default=["single", "targeted"]
    )
    args = p.parse_args()
    if args.split == "blind":
        blind(args.out)
    else:
        asyncio.run(replay(args))
