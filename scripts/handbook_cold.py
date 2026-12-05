"""Measure an unloaded local generator once, without evicting an existing model."""

import asyncio
import os
import time
from pathlib import Path

import httpx

from app.policy.handbook import authorize
from app.policy.handbook_reader import find_parts, respond
from app.policy.seed import EMPLOYEE
from app.policy.storage import transaction
from scripts.handbook_eval import DAY, snapshot


async def run():
    model = os.getenv("HANDBOOK_CHAT_MODEL", "qwen2.5:latest")
    query = "What is the daily internet reimbursement limit while traveling?"
    groups = await find_parts(EMPLOYEE, DAY, query, "vector")
    async with httpx.AsyncClient(trust_env=False) as client:
        resident = await client.get("http://127.0.0.1:11434/api/ps")
        resident.raise_for_status()
        if any(m["name"] == model for m in resident.json()["models"]):
            raise SystemExit("Model is already resident. Re-run after its natural idle expiry.")
    records = []
    for state in ("unloaded", "resident-repeat"):
        timings = []

        async def capture(response, timings=timings):
            await response.aread()
            v = response.json()
            timings.append(
                {
                    k: v[k]
                    for k in (
                        "total_duration",
                        "load_duration",
                        "prompt_eval_duration",
                        "eval_duration",
                    )
                }
            )

        async with (
            httpx.AsyncClient(trust_env=False, event_hooks={"response": [capture]}) as client,
            transaction() as db,
        ):
            await authorize(db, EMPLOYEE, DAY, [r for _, rows in groups for r in rows])
            start = time.perf_counter()
            answer = await respond(groups, client, model)
            records.append(
                {
                    "generator_state": state,
                    "reader_ms": round(1000 * (time.perf_counter() - start), 2),
                    "ollama_ns": timings,
                    "kind": answer["kind"],
                }
            )
    snapshot(
        Path("eval/results/handbook_en/cold.json"),
        {
            "scope": "Model absent from Ollama residency list, then identical immediately repeated request. Disk page cache was not cleared.",
            "model": model,
            "records": records,
        },
    )


if __name__ == "__main__":
    asyncio.run(run())
