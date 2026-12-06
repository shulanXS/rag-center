"""Exercise documentary-gap routing on known development questions with one source withheld."""

import argparse
import asyncio
import os
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx
from pydantic import BaseModel, Field

from app.knowledge import reader, service
from app.knowledge.storage import one, transaction
from scripts.knowledge_cross_eval import SUBJECTS
from scripts.knowledge_release_eval import DEV, PROTOCOL, ROOT, read, write

# Fixed from previously diagnosed development examples. No holdout labels enter this diagnostic.
PROBES = {
    "confirm-11": "Can a regular Kubernetes init container have a readiness probe?",
    "confirm-14": "When should an unfamiliar acronym be expanded in accessible writing?",
    "confirm-15": "How does a startup probe affect liveness and readiness probes?",
}


class ExplicitLookup(reader.Item):
    lookup: str = Field(max_length=300)


class ExplicitGaps(BaseModel):
    items: list[ExplicitLookup] = Field(min_length=1, max_length=8)


class ExplicitOne(ExplicitGaps):
    items: list[ExplicitLookup] = Field(min_length=1, max_length=1)


async def probe(required=False):
    fixture = read(DEV)
    report = []
    async with transaction() as db:
        if (await one(db, "SELECT active FROM knowledge.state WHERE singleton"))["active"] != read(
            PROTOCOL
        )["generation"]["dev"]:
            raise ValueError("Probes require the development catalog")
    async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
        tags = (
            (
                await client.get(
                    os.getenv("KNOWLEDGE_OLLAMA_URL", "http://127.0.0.1:11434") + "/api/tags"
                )
            )
            .raise_for_status()
            .json()["models"]
        )
        if not any(
            m["digest"] == read(PROTOCOL)["reader_digest"]
            and m["name"] == os.getenv("KNOWLEDGE_READER", "qwen2.5:latest")
            for m in tags
        ):
            raise ValueError("Reader changed")
        for q in fixture["cases"]:
            if q["id"] not in PROBES and not (required and q["id"] in ("confirm-29", "confirm-30")):
                continue
            subject = SUBJECTS[q["actor"]]
            visible = await service.ranked(subject, q["question"], "dense", client)
            withheld = fixture["facts"][q["facts"][-1]][0] if q["facts"] else None
            kept = [r for r in visible if r["document"] != withheld]
            inputs, lookups, pack = set(), {}, []
            try:
                items, usage, seen = await reader.read_items(
                    subject,
                    q["question"],
                    kept,
                    client,
                    2560,
                    1250,
                    360,
                    inputs,
                    packed=pack,
                    policy="coverage",
                    lookups=lookups,
                )
            except reader.InvalidReaderOutput:
                items, usage, seen = [reader.missing(q["question"])], {}, set()
                first_error = "invalid_output"
            else:
                first_error = None
            first = reader.FirstPass(kept, items, usage, seen, inputs, lookups)
            row = {
                "id": q["id"],
                "withheld_document": withheld,
                "first_error": first_error,
                "first_statuses": [i["status"] for i in items],
                "model_lookup": lookups,
            }
            profiles = [("natural_trigger", first)]
            if required:
                profiles.append(("original_candidates", first))
            if q["id"] == "confirm-11":
                # Positive plumbing control. The supplied gap is an intervention, not an autonomous win.
                gap = PROBES[q["id"]]
                profiles.append(
                    (
                        "stipulated_gap_control",
                        reader.FirstPass(
                            kept, [reader.missing(gap)], usage, seen, inputs, {0: gap}
                        ),
                    )
                )
            for name, state in profiles:
                more = []
                result, deps = await reader.finish(
                    subject,
                    q["question"],
                    "dense",
                    client,
                    state,
                    followup="reselect" if name == "original_candidates" else "search",
                    policy="coverage",
                    deadline=asyncio.get_running_loop().time() + 120,
                    follow_pack=more,
                )
                async with transaction() as db:
                    await service.guard(db, subject, deps)
                row[name] = {
                    "attempted": result["supplement_attempted"],
                    "status": result["status"],
                    "new_spans": len(more),
                    "withheld_source_in_followup": any(c["document"] == withheld for c in more),
                    "withheld_source_cited": any(
                        c["document"] == withheld for c in result["citations"]
                    ),
                    "error": result.get("supplement_error"),
                }
            report.append(row)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--required-lookup",
        action="store_true",
        help="Development-only schema intervention with two live-record controls",
    )
    args = parser.parse_args()
    with ExitStack() as stack:
        if args.required_lookup:
            stack.enter_context(patch.object(reader, "GapItems", ExplicitGaps))
            stack.enter_context(patch.object(reader, "OneGap", ExplicitOne))
        filename = (
            "development-required-gap-probe.json"
            if args.required_lookup
            else "development-gap-probe.json"
        )
        write(args.out or ROOT / filename, asyncio.run(probe(args.required_lookup)))
