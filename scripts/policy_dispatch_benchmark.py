"""Provision isolated synthetic OIDC users and compare periodic and fast job delivery."""

import argparse
import asyncio
import gzip
import json
import os
import platform
import resource
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx
from psycopg import OperationalError

from app.core.config import settings
from app.policy.demo import ask, login
from app.policy.evaluation import fixtures, percentile
from app.policy.storage import one, rows, transaction
from scripts.policy_pilot import ROOT, compose_command, env

COUNT = 64


def identity(i):
    name = f"bench-{i:03d}"
    return name, str(uuid5(NAMESPACE_URL, "rag-center/local-pilot/" + name))


def realm(target):
    source = ROOT / "ops/policy/realm.json"
    if target.resolve() == source.resolve():
        raise ValueError("Write to a fresh benchmark copy, separate from the source realm")
    data = json.loads(source.read_text())
    for i in range(COUNT):
        name, subject = identity(i)
        data["users"].append(
            {
                "id": subject,
                "username": name,
                "email": name + "@example.invalid",
                "firstName": name,
                "lastName": "Bench",
                "emailVerified": True,
                "enabled": True,
                "credentials": [
                    {"type": "password", "value": f"demo-{name}-only", "temporary": False}
                ],
            }
        )
    target.write_text(json.dumps(data))


async def sessions():
    async with transaction() as db:
        if (await one(db, "SELECT current_database() AS db"))["db"] != "policy_pilot":
            raise RuntimeError("Dedicated policy pilot required")
        for i in range(COUNT):
            name, subject = identity(i)
            await db.execute(
                "INSERT INTO policy.employee(subject,display_name) VALUES(%s,%s) "
                "ON CONFLICT(subject) DO NOTHING",
                (subject, name),
            )
            await db.execute(
                "INSERT INTO policy.membership VALUES(%s,'staff') ON CONFLICT DO NOTHING",
                (subject,),
            )

    def sign_in(i):
        with closing(login(identity(i)[0])) as client:
            return client.cookies["policy_session"]

    values = []
    for start in range(0, COUNT, 4):
        values.extend(
            await asyncio.gather(*(asyncio.to_thread(sign_in, i) for i in range(start, start + 4)))
        )
    return values


async def drain(run):
    started = time.monotonic()
    for _ in range(120):
        async with transaction() as db:
            state = await one(
                db,
                """SELECT count(*) AS committed,
                count(*) FILTER(WHERE state='completed') AS completed,
                count(*) FILTER(WHERE state='failed') AS failed,
                count(*) FILTER(WHERE state IN ('running','pending')) AS unfinished,
                coalesce(sum(greatest(attempts-1,0)),0) AS extra_attempts FROM policy.job
                WHERE request_key LIKE %s""",
                (run["run_id"] + "-%",),
            )
        if not state["unfinished"]:
            if int(state["committed"]) != run["accepted"]:
                raise ValueError("Durable job count changed after cutoff")
            return {
                **{k: int(v) for k, v in state.items()},
                "wait_seconds_after_recheck": time.monotonic() - started,
            }
        await asyncio.sleep(2)
    raise TimeoutError(f"Queue still has outstanding work for {run['run_id']}")


async def measure(args, temporary, day, port, rate, rep, mode):
    run_id = f"bench-{uuid4().hex}"
    summary = temporary / "summary.json"
    summary.unlink(missing_ok=True)
    api = f"http://127.0.0.1:{port}"
    settings = dict(
        os.environ,
        API=api,
        RATE=str(rate),
        SECONDS=str(args.seconds),
        RUN_ID=run_id,
        BUSINESS_DATE=str(day),
        SESSIONS=str(temporary / "sessions.json"),
        SUMMARY=str(summary),
    )
    child_time = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.monotonic()
    with (temporary / "k6.log").open("wb") as log:
        proc = await asyncio.create_subprocess_exec(
            str(args.k6),
            "run",
            "--quiet",
            str(ROOT / "scripts/bench/policy_arrivals.js"),
            env=settings,
            stdout=log,
            stderr=log,
        )
        peaks = {"pending": 0, "running": 0, "db_sessions": 0, "policy_api_sessions": 0, "policy_worker_sessions": 0}
        missed_samples = 0
        while proc.returncode is None:
            try:
                async with transaction() as db:
                    snap = await one(
                        db,
                        "SELECT count(*) FILTER(WHERE state='pending') AS pending, "
                        """count(*) FILTER(WHERE state='running') AS running,
                           (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
                            AND backend_type='client backend') AS db_sessions,
                           (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
                            AND application_name='policy-api') AS policy_api_sessions,
                           (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
                            AND application_name='policy-worker') AS policy_worker_sessions
                           FROM policy.job WHERE request_key LIKE %s""",
                        (run_id + "-%",),
                    )
                for k, value in peaks.items():
                    peaks[k] = max(value, snap[k])
            except OperationalError:
                missed_samples += 1
            try:
                await asyncio.wait_for(proc.wait(), timeout=1)
            except TimeoutError:
                pass
    if proc.returncode != 0:
        raise RuntimeError((temporary / "k6.log").read_text()[-1200:])
    duration = time.monotonic() - start
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    counts = json.loads(summary.read_text())
    async with transaction() as db:
        jobs = await rows(
            db,
            """SELECT id::text AS id,state,attempts,
            extract(epoch FROM started_at-created_at)*1000 AS queue_ms,
            extract(epoch FROM finished_at-created_at)*1000 AS server_ms
            FROM policy.job WHERE request_key LIKE %s ORDER BY created_at""",
            (run_id + "-%",),
        )
    completed = [j for j in jobs if j["state"] == "completed"]

    def count(name):
        return int(counts[name].get("count", 0))

    def distribution(column):
        vals = [float(j[column]) for j in completed if j[column] is not None]
        return {"p50": percentile(vals, 0.5), "p95": percentile(vals)}

    record = {
        "run_id": run_id,
        "mode": mode,
        "rate": rate,
        "repeat": rep,
        "seconds": args.seconds,
        "wall_seconds_including_drain": duration,
        "planned": rate * args.seconds,
        "actual_posts": int(counts["submit_ms"].get("count", 0)),
        "dropped_iterations": count("dropped_iterations"),
        "accepted": len(jobs),
        "http_202": count("jobs_accepted"),
        "committed_minus_observed_202": len(jobs) - count("jobs_accepted"),
        "missed_depth_samples": missed_samples,
        "http_429": count("jobs_rejected"),
        "client_errors": count("job_errors"),
        "completed": len(completed),
        "failed": sum(j["state"] == "failed" for j in jobs),
        "unfinished": sum(j["state"] in ("pending", "running") for j in jobs),
        "extra_attempts": sum(max(0, j["attempts"] - 1) for j in jobs),
        "completed_per_s_including_drain": len(completed) / duration,
        "submit_ms": counts["submit_ms"],
        "queue_ms": distribution("queue_ms"),
        "server_ms": distribution("server_ms"),
        "observed_ms": counts["client_completion_ms"],
        "peak_sampled": peaks,
        "k6_cpu_s": usage.ru_utime + usage.ru_stime - child_time.ru_utime - child_time.ru_stime,
    }
    with gzip.open(args.output / (run_id + ".jsonl.gz"), "wt") as handle:
        for job in jobs:
            handle.write(json.dumps(job, default=float) + "\n")
    return record


async def run(args):
    if os.getenv("POLICY_FAST_DISPATCH", "1") != "1":
        raise RuntimeError("Start the main API with fast dispatch enabled")
    if not args.k6.is_file() or args.seconds < 5 or args.repeats < 1:
        raise ValueError("Expected k6 executable, at least 5 seconds and at least one repeat")
    args.output.mkdir(parents=True, exist_ok=True)
    report_path = args.output / "load.json"
    previous = json.loads(report_path.read_text()) if args.resume and report_path.exists() else None
    if report_path.exists() and not args.resume:
        raise ValueError("Previous results exist; use a fresh output directory or --resume")
    _, day = await fixtures()
    with tempfile.TemporaryDirectory(prefix="policy-benchmark-") as directory:
        temp = Path(directory)
        token_path = temp / "sessions.json"
        token_path.touch(mode=0o600)
        tokens = await sessions()
        token_path.write_text(json.dumps(tokens))
        port = args.control_port
        with (temp / "api.log").open("wb") as log:
            control = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "uvicorn",
                "app.policy.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
                cwd=ROOT,
                env=dict(env(), POLICY_FAST_DISPATCH="0"),
                stdout=log,
                stderr=log,
            )
            try:
                with httpx.Client(timeout=1, trust_env=False) as client:
                    for _ in range(60):
                        if control.returncode is not None:
                            raise RuntimeError("Control API failed to start")
                        try:
                            if client.get(f"http://127.0.0.1:{port}/health/ready").is_success:
                                break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.5)
                    else:
                        raise TimeoutError("Control API readiness")
                for api_port in (port, 18765):
                    with httpx.Client(
                        base_url=f"http://127.0.0.1:{api_port}",
                        headers={
                            "Origin": "http://127.0.0.1:18765",
                            "Cookie": "policy_session=" + tokens[0],
                        },
                        timeout=15,
                        trust_env=False,
                    ) as client:
                        for _ in range(3):
                            _, answer = await asyncio.to_thread(
                                ask,
                                client,
                                "上海酒店的住宿标准是多少？",
                                grade="P2",
                                travel_date=str(day),
                            )
                            if answer["kind"] != "answered":
                                raise RuntimeError("Warmup answer failed")
                report = {
                    "platform": platform.platform(),
                    "cpus": os.cpu_count(),
                    "workers": 1,
                    "poll_ms": 500,
                    "identities": COUNT,
                    "seconds": args.seconds,
                    "repeats": args.repeats,
                    "k6": (
                        await asyncio.to_thread(
                            subprocess.check_output, [str(args.k6), "version"], text=True
                        )
                    ).strip(),
                    "runs": [],
                }
                report["rates"] = args.rates
                report["client_timer"] = os.getenv("K6_TIMING_MODE", "elapsed")
                if previous is not None:
                    if previous.get("client_timer", "wall") != report["client_timer"]:
                        raise ValueError("Previous report used a different client timer")
                    for key in (
                        "seconds",
                        "repeats",
                        "k6",
                        "cpus",
                        "workers",
                        "poll_ms",
                        "identities",
                        "rates",
                    ):
                        if key in previous and previous[key] != report[key]:
                            raise ValueError(f"Previous report has a different {key}")
                    report["runs"] = previous["runs"]
                    for r in report["runs"]:
                        if r["unfinished"] and "post_drain" not in r:
                            r["post_drain"] = await drain(r)
                done = {(r["rate"], r["repeat"], r["mode"]) for r in report["runs"]}
                for rate in args.rates:
                    for rep in range(args.repeats):
                        modes = [("periodic", port), ("fast", 18765)]
                        if rep % 2:
                            modes.reverse()
                        for mode, api_port in modes:
                            if (rate, rep + 1, mode) in done:
                                continue
                            rec = await measure(args, temp, day, api_port, rate, rep + 1, mode)
                            report["runs"].append(rec)
                            pending = report_path.with_suffix(".tmp")
                            pending.write_text(json.dumps(report, indent=2) + "\n")
                            pending.replace(report_path)
                            if rec["unfinished"]:
                                rec["post_drain"] = await drain(rec)
                                pending.write_text(json.dumps(report, indent=2) + "\n")
                                pending.replace(report_path)
                            print(mode, rate, rep + 1, rec["accepted"], rec["queue_ms"], flush=True)
            finally:
                control.terminate()
                await asyncio.wait_for(control.wait(), timeout=20)


async def diagnose(report_path, output):
    report = json.loads(report_path.read_text())
    windows = []
    async with transaction() as db:
        maximum = int((await one(db, "SELECT current_setting('max_connections') AS n"))["n"])
        for run in report["runs"]:
            bounds = await one(
                db, """SELECT min(created_at) AS start, max(finished_at) AS finish, count(*) AS n
                       FROM policy.job WHERE request_key LIKE %s""", (run["run_id"] + "-%",),
            )
            if bounds["n"] != run["accepted"] or not bounds["finish"]:
                raise ValueError("Durable task count or end time missing for " + run["run_id"])
            start, finish = bounds["start"].isoformat(), bounds["finish"].isoformat()
            logs = await asyncio.to_thread(
                subprocess.check_output,
                compose_command("logs", "--no-color", "--since", start, "--until", finish, "postgres"),
                text=True,
            )
            exhaustion = sum(
                "remaining connection slots" in line or "too many clients" in line
                or "too many connections" in line for line in logs.splitlines()
            )
            windows.append({
                "run_id": run["run_id"], "mode": run["mode"], "repeat": run["repeat"],
                "first_committed": start, "last_finished": finish,
                "committed_ids": bounds["n"], "connection_exhaustion_log_lines": exhaustion,
                "missed_samples": run["missed_depth_samples"], "sampled_peaks": run["peak_sampled"],
            })
    output.write_text(json.dumps({
        "configured_max_connections": maximum, "max_policy_connections_per_process": settings.db_pool_size,
        "sample_interval_seconds": 1, "postgres_windows": windows,
    }, indent=2) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    prepare = sub.add_parser("realm")
    prepare.add_argument("target", type=Path)
    bench = sub.add_parser("run")
    bench.add_argument("k6", type=Path)
    bench.add_argument("output", type=Path)
    bench.add_argument("--seconds", type=int, default=300)
    bench.add_argument("--repeats", type=int, default=3)
    bench.add_argument("--rates", type=int, nargs="+", default=[2, 5, 10])
    bench.add_argument(
        "--resume", action="store_true", help="Keep completed legs in the same output directory"
    )
    bench.add_argument("--control-port", type=int, default=18770)
    diagnostics = sub.add_parser("diagnose", help="Read DB session peaks and scoped PostgreSQL logs")
    diagnostics.add_argument("report", type=Path)
    diagnostics.add_argument("output", type=Path)
    args = p.parse_args()
    if args.action == "realm":
        realm(args.target)
    elif args.action == "diagnose":
        asyncio.run(diagnose(args.report, args.output))
    else:
        asyncio.run(run(args))
