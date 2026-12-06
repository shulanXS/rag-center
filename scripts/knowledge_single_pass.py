"""Capture and inspect the employee single-pass reader on the public confirmation fixture."""

import argparse
import asyncio
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import httpx

from app.knowledge import MODEL, MODEL_REV, reader, service
from app.knowledge.storage import one, rows, transaction
from scripts.knowledge_cross_eval import SUBJECTS
from scripts.knowledge_reader_eval import ARCHIVE, covered, digest, read, write

FIXTURE = Path("eval/fixtures/reader_confirmation/questions.json")
REGISTRATION = ARCHIVE / "confirmation-registration.json"
REFERENCE = ARCHIVE / "confirmation" / "replay.jsonl"
OPTIONS = {"temperature": 0, "seed": 31, "num_ctx": 4096, "num_predict": 360}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def json_lines(path):
    with path.open() as source:
        return [json.loads(line) for line in source]


def check_record(record, case, chunks, manifest):
    """Validate the entire chain, including the text transmitted and each item's own quotes."""
    qid = case["id"]
    require(
        (record["id"], record["question"], record["actor"])
        == (qid, case["question"], case["actor"]),
        f"{qid}: fixture mismatch",
    )
    ranks = record["ranks"]
    require(len(set(ranks)) == len(ranks) <= manifest["candidate_limit"], f"{qid}: ranks")
    visible = manifest["visible_documents"][case["actor"]]
    spans = {}
    for cid in ranks:
        chunk = chunks[cid]
        require(
            [chunk[k] for k in ("library", "document", "revision")] in visible,
            f"{qid}: candidate outside frozen scope",
        )
        for cite in chunk["spans"]:
            eid = cite["evidence_id"]
            require(
                cite["chunk"] == cid
                and cite["document"] == chunk["document"]
                and cite["revision"] == chunk["revision"]
                and eid not in spans,
                f"{qid}: inconsistent candidate span",
            )
            spans[eid] = cite

    ids = record["pack"]
    wire = record["wire"]
    require(len(ids) == len(set(ids)) and set(ids) <= spans.keys(), f"{qid}: unknown packed span")
    require(len(wire) == int(bool(ids)), f"{qid}: unexpected model call count")
    if wire:
        call = wire[0]
        require(
            call["question"] == case["question"]
            and call["options"] == manifest["options"]
            and call["model"] == manifest["reader"]["tag"],
            f"{qid}: different model input",
        )
        expected = [
            {
                "id": i,
                "heading": chunks[spans[eid]["chunk"]]["heading"],
                "text": spans[eid]["quote"],
            }
            for i, eid in enumerate(ids, 1)
        ]
        require(call["evidence"] == expected, f"{qid}: transmitted evidence differs from pack")

    answer = record["answer"]
    require(
        not answer["supplement_attempted"] and len(answer["model_usage"]) == len(wire),
        f"{qid}: different inference path",
    )
    require(
        set(record["inputs"]) == {spans[eid]["chunk"] for eid in ids},
        f"{qid}: authorization dependencies differ from pack",
    )
    cited = {}
    for item in answer["items"]:
        for cite in item["citations"]:
            eid = cite["evidence_id"]
            require(eid in ids and cite == spans[eid], f"{qid}: unsupported citation provenance")
            cited[eid] = cite
    require(list(cited.values()) == answer["citations"], f"{qid}: item and answer citations differ")
    return list(spans.values()), [spans[eid] for eid in ids], list(cited.values())


def audit(records, chunks, manifest, fixture):
    cases = fixture["cases"]
    require([r["id"] for r in records] == [q["id"] for q in cases], "Incomplete or reordered cases")
    require(len({q["id"] for q in cases}) == len(cases), "Duplicate question ID")
    counts = Counter(questions=len(cases), labeled_facts=sum(len(q["facts"]) for q in cases))
    for record, case in zip(records, cases, strict=True):
        stages = check_record(record, case, chunks, manifest)
        counts["model_calls"] += len(record["wire"])
        for name, cites in zip(("at20", "packed", "cited"), stages, strict=True):
            counts[name] += len(covered(cites, case, fixture["facts"]))
    return dict(counts)


async def capture_question(case, client, host, chunks, manifest):
    ranked = service.ranked
    candidates, packed, wire = [], [], []

    # Observe the real call made by reader.answer, in this sequential CLI process only.
    async def observe_ranking(*args, **kwargs):
        result = await ranked(*args, **kwargs)
        candidates.append(result)
        return result

    async def observe_request(request):
        if str(request.url) == host + "/api/chat":
            payload = json.loads(request.content)
            message = json.loads(payload["messages"][1]["content"])
            wire.append({**message, "model": payload["model"], "options": payload["options"]})

    actor = SUBJECTS[case["actor"]]
    client.event_hooks["request"].append(observe_request)
    start = time.monotonic()
    try:
        with patch.object(service, "ranked", observe_ranking):
            async with asyncio.timeout(120):
                answer, deps = await reader.answer(
                    actor, case["question"], "dense", False, client, first_pack=packed
                )
    finally:
        client.event_hooks["request"].remove(observe_request)
    elapsed = time.monotonic() - start
    require(len(candidates) == 1, f"{case['id']}: expected one search")
    result = candidates[0]
    ranks = [r["id"] for r in result]
    async with transaction() as db:
        await service.guard(db, actor, set(ranks) | deps)
        state = await one(db, "SELECT active FROM knowledge.state WHERE singleton")
        require(state["active"] == manifest["generation"], "Generation changed during run")
    for row in result:
        if row["id"] not in chunks:
            spans = [c for _, c in service.evidence_lines([row], 100000)]
            chunks[row["id"]] = {k: row[k] for k in ("library", "document", "revision", "heading")}
            chunks[row["id"]]["spans"] = spans
    record = {
        "id": case["id"],
        "actor": case["actor"],
        "question": case["question"],
        "ranks": ranks,
        "pack": [c["evidence_id"] for c in packed],
        "wire": wire,
        "inputs": sorted(deps),
        "answer": answer,
        "seconds": elapsed,
    }
    check_record(record, case, chunks, manifest)
    return record


async def capture(out):
    require(not out.exists(), f"Choose a new output directory: {out}")
    registration = read(REGISTRATION)
    for path, checksum in registration["files"].items():
        require(digest(Path(path)) == checksum, f"Registered input changed: {path}")
    require(
        digest(Path(reader.__file__)) == registration["candidate"], "Confirmation reader changed"
    )
    data = Path(os.environ["KNOWLEDGE_DATA"])
    tokenizer_hash = digest(data / "reader-tokenizer.json")
    expected_tokenizer = read(Path("eval/results/knowledge/cross/manifest.json"))["reader"][
        "tokenizer_sha256"
    ]
    require(tokenizer_hash == expected_tokenizer, "Reader tokenizer changed")
    fixture = read(FIXTURE)
    old = {r["id"]: r for r in json_lines(REFERENCE) if r["arm"] == "new"}
    tag = os.getenv("KNOWLEDGE_READER", "qwen2.5:latest")
    host = os.getenv("KNOWLEDGE_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
        response = await client.get(host + "/api/tags")
        response.raise_for_status()
        model = next((m for m in response.json()["models"] if m["name"] == tag), None)
        require(model and model["digest"] == registration["reader"], "Reader model changed")
        async with transaction() as db:
            state = await one(db, "SELECT active FROM knowledge.state WHERE singleton")
            require(state["active"] == registration["generation"], "Wrong confirmation generation")
            visible = {}
            for role, subject in SUBJECTS.items():
                docs = await rows(
                    db,
                    "SELECT DISTINCT c.library,c.document,c.revision"
                    + service.VISIBLE
                    + " ORDER BY 1,2,3",
                    (subject,),
                )
                visible[role] = [[r[k] for k in ("library", "document", "revision")] for r in docs]
        files = {
            *(Path(name) for name in registration["files"]),
            Path("app/knowledge/__init__.py"),
            Path("app/knowledge/storage.py"),
            Path("scripts/knowledge_reader_eval.py"),
            Path("scripts/knowledge_cross_eval.py"),
            Path("scripts/knowledge_encoder.py"),
            Path("pyproject.toml"),
            Path("eval/results/knowledge/cross/manifest.json"),
            REGISTRATION,
            REFERENCE,
            FIXTURE,
            Path("uv.lock"),
            Path(reader.__file__),
            Path(service.__file__),
            Path("app/knowledge/index.py"),
            Path(__file__),
        }
        paths = sorted({path.resolve().relative_to(Path.cwd()) for path in files})
        manifest = {
            "generation": registration["generation"],
            "visible_documents": visible,
            "reader": {
                "tag": tag,
                "digest": model["digest"],
                "quantization": model["details"]["quantization_level"],
            },
            "reader_tokenizer_sha256": tokenizer_hash,
            "encoder": {"model": MODEL, "revision": MODEL_REV},
            "mode": "dense",
            "supplement": False,
            "candidate_limit": 20,
            "pack_candidate_limit": 8,
            "evidence_tokens": 2000,
            "options": OPTIONS,
            "environment": {
                "os": platform.platform(),
                "python": platform.python_version(),
                "cpu": next(
                    (
                        s.split(":", 1)[1].strip()
                        for s in Path("/proc/cpuinfo").read_text().splitlines()
                        if s.startswith("model name")
                    ),
                    None,
                ),
                "available_cpus": len(os.sched_getaffinity(0)),
            },
            "files": {path.as_posix(): digest(path) for path in paths},
        }
        out.mkdir(parents=True, exist_ok=False)
        write(out / "manifest.json", manifest)
        # Preserve the executed sources even when the checkout has uncommitted changes.
        with zipfile.ZipFile(out / "baseline.zip", "x", zipfile.ZIP_DEFLATED) as archive:
            for path in paths:
                archive.write(path, path.as_posix())
        chunks = {}
        with (out / "questions.jsonl").open("x") as sink:
            for case in fixture["cases"]:
                record = await capture_question(case, client, host, chunks, manifest)
                require(
                    all(record[k] == old[case["id"]][k] for k in ("ranks", "pack")),
                    f"{case['id']}: ranks or prompt spans differ from frozen confirmation",
                )
                sink.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
                sink.flush()
                print(case["id"], flush=True)
    write(out / "chunks.json", chunks)
    counts = audit(json_lines(out / "questions.jsonl"), chunks, manifest, fixture)
    files = {
        f: digest(out / f)
        for f in ("manifest.json", "chunks.json", "questions.jsonl", "baseline.zip")
    }
    write(out / "verification.json", {"counts": counts, "sha256": files})
    print(json.dumps(counts))


def inspect_run(out, case_id=None):
    seal = read(out / "verification.json")
    for filename in ("manifest.json", "chunks.json", "questions.jsonl", "baseline.zip"):
        require(
            digest(out / filename) == seal["sha256"][filename], f"Trace file changed: {filename}"
        )
    manifest = read(out / "manifest.json")
    with zipfile.ZipFile(out / "baseline.zip") as archive:
        fixture = json.loads(archive.read(FIXTURE.as_posix()))
    chunks, records = read(out / "chunks.json"), json_lines(out / "questions.jsonl")
    counts = audit(records, chunks, manifest, fixture)
    require(counts == seal["counts"], "Stored summary differs from replay")
    if case_id is None:
        return counts
    record = next((r for r in records if r["id"] == case_id), None)
    require(record is not None, f"Unknown case: {case_id}")
    case = next(case for case in fixture["cases"] if case["id"] == case_id)
    candidates, packed, cited = check_record(record, case, chunks, manifest)
    return {
        "id": case_id,
        "question": case["question"],
        "actor": case["actor"],
        "required_facts": case["facts"],
        "matched_anchors": {
            stage: covered(spans, case, fixture["facts"])
            for stage, spans in (
                ("candidates", candidates),
                ("model_input", packed),
                ("citations", cited),
            )
        },
        "candidates": [
            dict(rank=n, id=cid, **chunks[cid]) for n, cid in enumerate(record["ranks"], 1)
        ],
        "model_input": [dict(prompt_id=n, **c) for n, c in enumerate(packed, 1)],
        "answer": record["answer"],
    }


def recapture(out):
    """Run the recorded implementation in a separate directory after serving changes."""
    if (
        digest(Path(reader.__file__)) == read(REGISTRATION)["candidate"]
        and digest(Path(service.__file__))
        == read(REGISTRATION)["files"]["app/knowledge/service.py"]
    ):
        return asyncio.run(capture(out))
    source = ARCHIVE / "single-pass-baseline"
    seal = read(source / "verification.json")
    bundle = source / "baseline.zip"
    require(digest(bundle) == seal["sha256"]["baseline.zip"], "Baseline bundle changed")
    with tempfile.TemporaryDirectory() as temp, zipfile.ZipFile(bundle) as archive:
        root = Path(temp)
        for name in archive.namelist():
            target = (root / name).resolve()
            require(root.resolve() in target.parents, "Unexpected archive path")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(name))
        for package in ("app", "scripts"):
            (root / package / "__init__.py").touch()
        subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.knowledge_single_pass",
                "capture",
                "--out",
                str(out.resolve()),
            ],
            cwd=root,
            check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["capture", "verify", "show"])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case")
    args = parser.parse_args()
    if (args.action == "show") != bool(args.case):
        parser.error("Use --case with show only")
    if args.action == "capture":
        recapture(args.out)
    else:
        print(json.dumps(inspect_run(args.out, args.case), ensure_ascii=False, indent=2))
