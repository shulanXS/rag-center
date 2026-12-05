"""Exercise a broker outage and worker process loss in a dedicated local policy pilot."""

import argparse
import asyncio
import json
import os
import signal
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import httpx

from app.policy import jobs, runtime
from app.policy.demo import login
from app.policy.evaluation import fixtures
from app.policy.storage import one, transaction
from scripts import policy_pilot as pilot


def checkpoint_worker(marker):
    async def pause_after_claim(job, lease, **kwargs):
        marker.write_text(str(job["id"]))
        await asyncio.Event().wait()

    jobs.run_answer = pause_after_claim
    jobs.worker.worker_main(
        [
            "worker",
            "--pool=solo",
            "--loglevel=WARNING",
            "-Q",
            "policy",
            "--hostname=policy-drill@%h",
            "--without-gossip",
            "--without-mingle",
        ]
    )


async def snapshot(job_id):
    async with transaction() as db:
        return await one(
            db,
            """SELECT j.state,j.attempts,j.finished_at IS NOT NULL AS finished,
            EXISTS(SELECT 1 FROM policy.delivery d WHERE d.job_id=j.id) AS delivery,
            (j.lease_until > now()) AS active_lease FROM policy.job j WHERE j.id=%s""",
            (job_id,),
        )


async def exercise(output):
    project = os.getenv("POLICY_COMPOSE_PROJECT")
    worker_pid = pilot.pilot_pid("worker")
    if not (
        runtime.demo()
        and project
        and worker_pid
        and Path(f"/proc/{worker_pid}/cwd").resolve() == pilot.ROOT
    ):
        raise RuntimeError("Start an explicit disposable policy pilot from this checkout first")
    async with transaction() as db:
        state = await one(
            db,
            """SELECT current_database() AS db,
            (SELECT count(*) FROM policy.job WHERE state IN ('pending','running')) AS active""",
        )
        if state != {"db": "policy_pilot", "active": 0}:
            raise RuntimeError("The synthetic pilot must be idle before fault injection")
    _, day = await fixtures()
    with closing(login("employee")) as client, tempfile.TemporaryDirectory() as tmp:
        body = {"question": "去上海出差，住宿标准是多少？", "grade": "P2", "travel_date": str(day)}
        headers = {"Idempotency-Key": "fault-" + uuid4().hex}
        marker = Path(tmp) / "claimed"
        # The regular worker's verified pilot PID is retired gracefully before the test consumer starts.
        os.kill(worker_pid, signal.SIGTERM)
        redis_stopped = False
        child = None
        try:
            for _ in range(100):
                if pilot.pilot_pid("worker") is None:
                    break
                await asyncio.sleep(0.2)
            else:
                raise TimeoutError("Pilot worker did not stop")
            redis_stopped = True
            pilot.compose("stop", "redis")
            observed = []

            def discard_ack(response):
                # The real endpoint has already replied. Lose this one receipt at the client boundary.
                response.read()
                observed.append((response.status_code, response.json()["id"]))
                raise httpx.ReadTimeout(
                    "Synthetic loss of the accepted receipt", request=response.request
                )

            client.event_hooks["response"].append(discard_ack)
            try:
                try:
                    client.post("/api/questions", json=body, headers=headers)
                except httpx.ReadTimeout:
                    pass
                else:
                    raise AssertionError("Client received the receipt marked for loss")
            finally:
                client.event_hooks["response"].remove(discard_ack)
            replay = client.post("/api/questions", json=body, headers=headers)
            assert replay.status_code == 202
            job_id = replay.json()["id"]
            assert observed == [(202, job_id)]
            offline = await snapshot(job_id)
            assert (
                offline["state"] == "pending" and offline["delivery"] and offline["attempts"] == 0
            )
            pilot.compose("start", "redis")
            redis_stopped = False
            with (Path(tmp) / "worker.log").open("wb") as log:
                child = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "scripts.policy_delivery_drill",
                    "worker",
                    str(marker),
                    cwd=pilot.ROOT,
                    env=pilot.env(),
                    stdout=log,
                    stderr=log,
                )
                for _ in range(100):
                    if marker.exists() and marker.read_text() == job_id:
                        break
                    if child.returncode is not None:
                        raise RuntimeError("Checkpoint worker exited before claim")
                    await asyncio.sleep(0.5)
                else:
                    raise TimeoutError("Checkpoint worker did not receive the accepted job")
                claimed = await snapshot(job_id)
                assert (
                    claimed["state"] == "running"
                    and claimed["active_lease"]
                    and claimed["attempts"] == 1
                )
                # Terminate exactly the child created above while its real database lease is live.
                child.kill()
                await asyncio.wait_for(child.wait(), timeout=10)
            start = time.monotonic()
            pilot.start("worker", pilot.WORKER_ARGS)
            for _ in range(180):
                response = client.get("/api/questions/" + job_id)
                response.raise_for_status()
                result = response.json()
                if result["state"] == "completed":
                    break
                assert result["state"] != "failed", result["state"]
                await asyncio.sleep(1)
            else:
                raise TimeoutError("Periodic dispatcher did not recover the expired lease")
            terminal = await snapshot(job_id)
            assert result["result"]["kind"] == "answered" and result["result"]["citations"]
            assert terminal["attempts"] == 2 and terminal["finished"] and not terminal["delivery"]
            report = {
                "project": project,
                "job": job_id,
                "accepted_with_broker_offline": observed[0][0],
                "first_ack_discarded_at_client": True,
                "replay_same_id": True,
                "offline": offline,
                "before_process_loss": claimed,
                "terminal": terminal,
                "recovery_seconds_after_process_loss": time.monotonic() - start,
                "result_kind": result["result"]["kind"],
            }
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(report, indent=2) + "\n")
            print(json.dumps(report))
        finally:
            if child is not None and child.returncode is None:
                child.kill()
                await asyncio.wait_for(child.wait(), timeout=10)
            try:
                if redis_stopped:
                    pilot.compose("start", "redis")
            finally:
                pilot.start("worker", pilot.WORKER_ARGS)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run", "worker"])
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    if args.action == "worker":
        checkpoint_worker(args.path)
    else:
        asyncio.run(exercise(args.path))
