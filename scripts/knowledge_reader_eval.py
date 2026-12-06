"""Paired replay of two readers over identical, authorized evidence. Run from the repo root."""

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import random
import sys
import time
from collections import Counter
from importlib.machinery import SourceFileLoader
from pathlib import Path

import httpx

from app.knowledge import reader, service
from app.knowledge.storage import close_service_pool, one, open_service_pool, rows, transaction
from scripts.knowledge_cross_eval import SUBJECTS

FIXTURE = Path("eval/fixtures/reader_holdout/questions.json")
ARCHIVE = Path("eval/results/knowledge/reader-audit")
BASELINE = ARCHIVE / "baseline-reader.py.txt"


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    with path.open("x") as target:
        json.dump(value, target, ensure_ascii=False, indent=2)
        target.write("\n")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def archived_reader(path):
    name = "app.knowledge.archived_" + digest(path)[:12]
    loader = SourceFileLoader(name, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    sys.modules[name] = module
    loader.exec_module(module)
    return module


def matches(c, definition):
    doc, anchor, fragment, _ = definition
    loc = c["locator"]
    pos = f"p{loc['page']}" if loc["kind"] == "pdf" else f"L{loc['line']}"
    return c["document"] == doc and pos == anchor and fragment.casefold() in c["quote"].casefold()


def covered(citations, case, labels):
    return [n for n in case["facts"] if any(matches(c, labels[n]) for c in citations)]


async def replay(out, registration_path, candidate_path):
    registration = read(registration_path)
    for name, expected in registration["files"].items():
        if digest(Path(name)) != expected:
            raise ValueError(f"Frozen file changed: {name}")
    data = read(FIXTURE)
    old = archived_reader(BASELINE)
    candidate = archived_reader(candidate_path) if candidate_path else reader
    await open_service_pool("paired-reader-eval")
    try:
        async with httpx.AsyncClient(timeout=100, trust_env=False) as client, transaction() as db:
            model = await client.get(
                os.getenv("KNOWLEDGE_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
                + "/api/tags"
            )
            model.raise_for_status()

            tag = os.getenv("KNOWLEDGE_READER", "qwen2.5:latest")
            if not any(
                m["name"] == tag and m["digest"] == registration["reader"]
                for m in model.json()["models"]
            ):
                raise ValueError("Model digest changed")
            state = await one(db, "SELECT active FROM knowledge.state WHERE singleton")
            if state["active"] != registration["generation"]:
                raise ValueError("Wrong dataset generation")
            for role, actor in SUBJECTS.items():
                visible = await rows(db, "SELECT " + service.FIELDS + service.VISIBLE, (actor,))
                cites = [c for row in visible for _, c in service.evidence_lines([row], 100000)]
                if role == "employee" and any(
                    c["document"].startswith(("python/", "k8s/")) for c in cites
                ):
                    raise ValueError("Restricted engineering docs visible")
                for case in data["cases"]:
                    if (
                        case["actor"] == role
                        and covered(cites, case, data["facts"]) != case["facts"]
                    ):
                        raise ValueError("Unresolvable gold: " + case["id"])
        out.mkdir(parents=True, exist_ok=True)
        write(
            out / "run-lock.json",
            {
                "fixture_registration": digest(registration_path),
                "candidate": digest(candidate_path or Path(reader.__file__)),
                "baseline": digest(BASELINE),
                "harness": digest(Path(__file__)),
                "unix_start": time.time(),
            },
        )
        with (out / "replay.jsonl").open("x") as sink:
            async with httpx.AsyncClient(timeout=100, trust_env=False) as client:
                for index, case in enumerate(data["cases"]):
                    actor, question = SUBJECTS[case["actor"]], case["question"]
                    candidates = await service.ranked(actor, question, "dense", client)
                    pool = [
                        c for row in candidates for _, c in service.evidence_lines([row], 100000)
                    ]
                    first_pack = None
                    arms = [("old", old), ("new", candidate)]
                    for name, module in reversed(arms) if index % 2 else arms:
                        packed = []
                        start = time.monotonic()
                        async with asyncio.timeout(120):
                            ans, inputs = await module.answer(
                                actor, question, "dense", False, client, first_pack=packed
                            )
                        elapsed = time.monotonic() - start
                        async with transaction() as db:
                            await service.guard(db, actor, inputs)
                        ids = [c["evidence_id"] for c in packed]
                        if first_pack is not None and first_pack != ids:
                            raise ValueError("Input evidence differs: " + case["id"])
                        first_pack = ids
                        record = {
                            "id": case["id"],
                            "arm": name,
                            "seconds": elapsed,
                            "answer": ans,
                            "inputs": sorted(inputs),
                            "pack": ids,
                            "ranks": [r["id"] for r in candidates],
                            "at20": covered(pool, case, data["facts"]),
                            "packed": covered(packed, case, data["facts"]),
                            "cited": covered(ans["citations"], case, data["facts"]),
                        }
                        sink.write(json.dumps(record, ensure_ascii=False) + "\n")
                        sink.flush()
                    print(case["id"], flush=True)
    finally:
        await close_service_pool()


def blind(out):
    dataset = read(FIXTURE)
    cases = {c["id"]: c for c in dataset["cases"]}
    cards, key = {}, {}
    for line in (out / "replay.jsonl").read_text().splitlines():
        r = json.loads(line)
        case = cases[r["id"]]
        answer = r["answer"]
        card = {
            "question": case["question"],
            "expected": [dataset["facts"][n][3] for n in case["facts"]],
            "gap": case.get("gap"),
            "expected_status": {"partial": "partial", "absent": "insufficient"}.get(
                case["kind"], "answer"
            ),
            "status": answer["status"],
            "items": [
                {
                    "topic": i["topic"],
                    "status": i["status"],
                    "conclusion": i["conclusion"],
                    "quotes": [c["quote"] for c in i["citations"]],
                }
                for i in answer["items"]
            ],
        }
        cid = hashlib.sha256(json.dumps(card, sort_keys=True).encode()).hexdigest()[:12]
        key[r["id"] + "/" + r["arm"]] = cid
        cards[cid] = dict(card, card=cid)
    if len(key) != len(cases) * 2:
        raise ValueError("Incomplete paired replay")
    deck = list(cards.values())
    random.Random(73201).shuffle(deck)
    write(out / "cards.json", deck)
    write(out / "key.json", key)


def summarize(out):
    key, grades = read(out / "key.json"), read(out / "grades.json")
    if set(key.values()) != set(grades):
        raise ValueError("Missing or extra blind grades")
    cases = read(FIXTURE)["cases"]
    logs = {
        (r["id"], r["arm"]): r
        for r in map(json.loads, (out / "replay.jsonl").read_text().splitlines())
    }
    results = {}
    for arm in ["old", "new"]:
        counts = Counter()
        for c in cases:
            qid = c["id"]
            grade = grades[key[qid + "/" + arm]]
            r = logs[qid, arm]
            counts["passed"] += grade["pass"]
            counts[c["kind"]] += grade["pass"]
            for field in ["at20", "packed", "cited"]:
                counts[field] += len(r[field])
            counts["calls"] += len(r["answer"]["model_usage"])
        results[arm] = dict(counts)
    results["paired"] = {
        c["id"]: {a: grades[key[c["id"] + "/" + a]] for a in ["old", "new"]} for c in cases
    }
    write(out / "summary.json", results)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["run", "blind", "summarize"])
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--cohort", choices=["first", "confirmation"], default="confirmation")
    p.add_argument("--candidate-file", type=Path, help="Replay an archived reader implementation")
    args = p.parse_args()
    registration_path = ARCHIVE / "registration.json"
    if args.cohort == "confirmation":
        FIXTURE = Path("eval/fixtures/reader_confirmation/questions.json")
        registration_path = ARCHIVE / "confirmation-registration.json"
    if args.action == "run":
        asyncio.run(replay(args.out, registration_path, args.candidate_file))
    elif args.action == "blind":
        blind(args.out)
    else:
        summarize(args.out)
