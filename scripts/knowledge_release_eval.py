"""Paired evidence and follow-up ablations on isolated local generations."""

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

import httpx

from app.knowledge import MODEL_REV, packing, reader, service
from app.knowledge.storage import close_service_pool, one, open_service_pool, transaction
from scripts.knowledge_cross_eval import SUBJECTS
from scripts.knowledge_reader_eval import covered, digest, read, write

ROOT = Path("eval/results/knowledge/evidence-release")
DEV = Path("eval/fixtures/reader_confirmation/questions.json")
TEST = Path("eval/fixtures/evidence_release/questions.json")
PROTOCOL = Path("eval/fixtures/evidence_release/protocol.json")
CONFIGS = {
    "baseline": ("dense", "ranked"),
    **{m: (m, "coverage") for m in ("dense", "bm25", "rrf")},
}


def effective_status(case):
    return {"partial": "partial", "absent": "insufficient"}.get(case["kind"], "answer")


def lines(path):
    return [json.loads(s) for s in path.read_text().splitlines()]


def trace(case, fixture, result, deps, first, pack, extra, follow_ids, elapsed, more):
    candidates = [c for _, c in service.evidence_lines(first.rows, 10**8)]
    stages = {
        "at20": candidates,
        "first": pack,
        "packed": [*pack, *extra],
        "cited": result.get("citations", []),
    }
    return {
        "answer": result,
        "inputs": sorted(deps),
        "ranks": [r["id"] for r in first.rows],
        "follow_ranks": follow_ids,
        "pack": pack,
        "follow_pack": extra,
        "first_items": first.items,
        "seconds": elapsed,
        "first_seconds": more,
        **{name: covered(cites, case, fixture["facts"]) for name, cites in stages.items()},
    }


async def run_case(case, fixture, mode, policy, client, reserve, branches):
    actor, question = SUBJECTS[case["actor"]], case["question"]
    records = {}
    start = time.monotonic()
    pack, candidates = [], []
    try:
        async with asyncio.timeout(120):
            first = await reader.first_pass(
                actor,
                question,
                mode,
                client,
                reserve=reserve,
                policy=policy,
                packed=pack,
                candidates=candidates,
            )
    except (reader.InvalidReaderOutput, httpx.TimeoutException, TimeoutError) as exc:
        available = [c for _, c in service.evidence_lines(candidates, 10**8)]
        deps = {c["chunk"] for c in pack}
        async with transaction() as db:
            await service.guard(db, actor, deps)
        return {
            key: {
                "answer": {
                    "status": "error",
                    "error": type(exc).__name__,
                    "items": [],
                    "citations": [],
                    "model_usage": [exc.usage]
                    if isinstance(exc, reader.InvalidReaderOutput) and exc.usage
                    else [],
                },
                "pack": pack,
                "at20": covered(available, case, fixture["facts"]),
                "inputs": sorted(deps),
                "ranks": [r["id"] for r in candidates],
                "follow_pack": [],
                "follow_ranks": [],
                "first": covered(pack, case, fixture["facts"]),
                "packed": covered(pack, case, fixture["facts"]),
                "cited": [],
                "seconds": time.monotonic() - start,
            }
            for key in branches
        }
    first_time = time.monotonic() - start
    for name in branches:
        extra, follow_ids = [], []
        branch_start = time.monotonic()
        deadline = asyncio.get_running_loop().time() + max(0, 120 - first_time)
        async with asyncio.timeout_at(deadline):
            result, deps = await reader.finish(
                actor,
                question,
                mode,
                client,
                first,
                followup=name,
                policy=policy,
                deadline=deadline,
                follow_pack=extra,
                follow_ranks=follow_ids,
            )
        async with transaction() as db:
            await service.guard(db, actor, deps)
        records[name] = trace(
            case,
            fixture,
            result,
            deps,
            first,
            pack,
            extra,
            follow_ids,
            first_time + time.monotonic() - branch_start,
            first_time,
        )
    return records


def summarize(rows, fixture):
    cases = {q["id"]: q for q in fixture["cases"]}
    summary = {}
    for arm in sorted({r["arm"] for r in rows}):
        group = [r for r in rows if r["arm"] == arm]
        strict = sum(
            set(r["cited"]) == set(cases[r["id"]]["facts"])
            and r["answer"]["status"] == effective_status(cases[r["id"]])
            for r in group
        )
        cross = [r for r in group if cases[r["id"]]["kind"] == "cross"]
        summary[arm] = {
            "n": len(group),
            "strict": strict,
            "calls_with_usage": sum(len(r["answer"]["model_usage"]) for r in group),
            "attempted_reader_calls": sum(bool(r["pack"]) + bool(r["follow_pack"]) for r in group),
            "errors": sum(r["answer"]["status"] == "error" for r in group),
            "cross_all_in_first": sum(
                set(r["first"]) == set(cases[r["id"]]["facts"]) for r in cross
            ),
            "cross_n": len(cross),
            **{k: sum(len(r[k]) for r in group) for k in ("at20", "first", "packed", "cited")},
        }
    return summary


async def run(split, out):
    fixture_path = DEV if split == "dev" else TEST
    fixture = read(fixture_path)
    protocol = read(PROTOCOL)
    await open_service_pool("evidence-eval")
    try:
        host = os.environ.get("KNOWLEDGE_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
        async with httpx.AsyncClient(timeout=120, trust_env=False) as client, transaction() as db:
            state = await one(db, "SELECT active FROM knowledge.state WHERE singleton")
            generation = protocol["generation"][split]
            if state["active"] != generation:
                raise ValueError("Wrong corpus generation")
            tags = (await client.get(host + "/api/tags")).raise_for_status().json()["models"]
            if not any(
                m["name"] == os.getenv("KNOWLEDGE_READER", "qwen2.5:latest")
                and m["digest"] == protocol["reader_digest"]
                for m in tags
            ):
                raise ValueError("Wrong model digest")
            if (
                digest(Path(os.environ["KNOWLEDGE_DATA"]) / "reader-tokenizer.json")
                != protocol["tokenizer_sha256"]
            ):
                raise ValueError("Wrong tokenizer")
            for role, subject in SUBJECTS.items():
                from app.knowledge.storage import rows

                visible = await rows(db, "SELECT " + service.FIELDS + service.VISIBLE, (subject,))
                spans = [c for row in visible for _, c in service.evidence_lines([row], 10**8)]
                if (
                    split == "holdout"
                    and role == "employee"
                    and any(c["document"].startswith("httpx/") for c in spans)
                ):
                    raise ValueError("Wrong fixture access")
                for case in fixture["cases"]:
                    if (
                        case["actor"] == role
                        and covered(spans, case, fixture["facts"]) != case["facts"]
                    ):
                        raise ValueError("Unresolvable fact: " + case["id"])
        hashes = {
            str(p): digest(p)
            for p in (
                fixture_path,
                PROTOCOL,
                Path(reader.__file__),
                Path(packing.__file__),
                Path(service.__file__),
                Path(__file__),
            )
        }
        winner = None
        if split == "holdout":
            dev = read(out / "dev-summary.json")
            winner = dev["candidate"]
            if any(
                hashes[k] != v
                for k, v in read(out / "dev-lock.json")["hashes"].items()
                if k != str(DEV)
            ):
                raise ValueError("Serving policy or protocol changed since development")
            hashes[str(out / "dev-summary.json")] = digest(out / "dev-summary.json")
        out.mkdir(parents=True, exist_ok=True)
        write(
            out / (split + "-lock.json"),
            {
                "generation": generation,
                "encoder_revision": MODEL_REV,
                "hashes": hashes,
                "selected": winner,
                "started": time.time(),
            },
        )
        log = out / (split + ".jsonl")
        with log.open("x") as sink:
            async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
                for n, case in enumerate(fixture["cases"]):
                    configs = list(CONFIGS) if split == "dev" else ["baseline", winner, "bounded"]
                    configs = configs[n % len(configs) :] + configs[: n % len(configs)]
                    for name in configs:
                        bounded = name == "bounded"
                        mode, policy = CONFIGS[winner if bounded else name]
                        branches = (
                            (
                                ["stop", "reselect", "search"]
                                if n % 2 == 0
                                else ["stop", "search", "reselect"]
                            )
                            if bounded
                            else ["stop"]
                        )
                        variants = await run_case(
                            case, fixture, mode, policy, client, bounded, branches
                        )
                        for branch, result in variants.items():
                            arm = branch if bounded else name
                            sink.write(
                                json.dumps(
                                    {"id": case["id"], "arm": arm, **result},
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                )
                                + "\n"
                            )
                        sink.flush()
                    print(split, case["id"], flush=True)
        summary = summarize(lines(log), fixture)
        if split == "dev":
            # Preregistered tie order: dense, BM25, hybrid RRF.
            winner = max(
                ("dense", "bm25", "rrf"),
                key=lambda arm: tuple(summary[arm][k] for k in protocol["selection"]),
            )
        write(out / (split + "-summary.json"), {"candidate": winner, "arms": summary})
    finally:
        await close_service_pool()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("split", choices=["dev", "holdout"])
    parser.add_argument("--out", type=Path, default=ROOT)
    args = parser.parse_args()
    asyncio.run(run(args.split, args.out))
