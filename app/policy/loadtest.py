"""Small repeatable queue/load exercise; production capacity is measured at handoff."""

import asyncio
import json
import os
import time
from contextlib import ExitStack, closing
from pathlib import Path

from .demo import ask, login
from .evaluation import fixtures, inspection, percentile


async def main():
    _, boundary = await fixtures()
    elapsed = []
    queues = []
    retrieval = []
    calls = 0
    renders = 0
    with ExitStack() as stack:
        clients = [
            stack.enter_context(closing(login(name)))
            for name in ["employee", "hr", "admin", "employee"]
        ]
        for _ in range(3):

            async def query(client):
                start = time.perf_counter()
                jid, result = await asyncio.to_thread(
                    ask, client, "上海出差酒店的标准是多少？", grade="P2", travel_date=str(boundary)
                )
                if result["kind"] != "answered" or "650 元/晚" not in result["answer"]:
                    raise RuntimeError("Load probe answer mismatch")
                return await inspection(jid), (time.perf_counter() - start) * 1000

            for job, ms in await asyncio.gather(*(query(c) for c in clients)):
                elapsed.append(ms)
                queues.append(float(job["queue_ms"]))
                metrics = job["result"]["metrics"]
                retrieval.append(metrics["retrieval_ms"])
                calls += metrics["model_calls"]
                renders += metrics["render_calls"]
    report = {
        "provider": "local:fixture",
        "requests": len(elapsed),
        "concurrency": len(clients),
        "end_to_end_p95_ms": percentile(elapsed),
        "queue_p95_ms": percentile(queues),
        "retrieval_p95_ms": percentile(retrieval),
        "answer_model_calls": calls,
        "local_render_calls": renders,
        "billed_model_calls": 0,
        "monetary_cost": None,
    }
    path = Path(os.getenv("POLICY_REPORT_DIR", "eval/reports/policy-pilot")) / "load.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))


if __name__ == "__main__":
    asyncio.run(main())
