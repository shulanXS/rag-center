"""Transactional delivery, renewable via redelivery after the bounded job lease."""

import asyncio
import logging
import os
from uuid import uuid4

from celery import Celery
from celery.signals import (
    worker_init,
    worker_process_init,
    worker_process_shutdown,
    worker_shutdown,
)
from fastapi import HTTPException
from kombu.exceptions import OperationalError as BrokerError
from psycopg import OperationalError as DatabaseError
from psycopg.types.json import Jsonb

from app.core.config import settings

from .answer import run_answer
from .catalog import project_one
from .privacy import activate
from .storage import close_service_pool, one, open_service_pool, rows, transaction, validate_inputs

_process_loop = None


def perform(coro):
    global _process_loop
    if _process_loop is None:
        _process_loop = asyncio.new_event_loop()
    try:
        _process_loop.run_until_complete(open_service_pool("policy-worker"))
    except BaseException:
        coro.close()
        raise
    return _process_loop.run_until_complete(coro)


@worker_process_shutdown.connect
@worker_shutdown.connect
def close_worker_connections(**kwargs):
    global _process_loop
    if _process_loop is not None:
        _process_loop.run_until_complete(close_service_pool())
        _process_loop.close()
        _process_loop = None


@worker_init.connect
@worker_process_init.connect
def protect_worker_logs(**kwargs):
    activate()
    from . import runtime

    runtime.check_config()


if os.getenv("POLICY_PROFILE") == "enterprise":
    from . import runtime

    runtime.check_config()

worker = Celery("policy", broker=settings.celery_broker_url)
worker.conf.update(
    task_default_queue="policy",
    task_ignore_result=True,
    worker_prefetch_multiplier=1,
    task_time_limit=90,
    beat_schedule={
        "deliver-policy": {"task": "policy.dispatch", "schedule": 2.0},
        "project-policy": {"task": "policy.project", "schedule": 3.0},
    },
)


async def submit(db, actor, question, day, grade, immediate=None, *, key=None, fingerprint=None):
    jid = uuid4()
    await db.execute(
        """INSERT INTO policy.job(id,owner_id,question,travel_date,grade,state,result,request_key,request_digest,finished_at)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN clock_timestamp() END)""",
        (
            jid,
            actor,
            question,
            day,
            grade,
            "completed" if immediate else "pending",
            Jsonb(immediate) if immediate else None,
            key,
            fingerprint,
            bool(immediate),
        ),
    )
    if not immediate:
        await db.execute("INSERT INTO policy.delivery(job_id) VALUES(%s)", (jid,))
    return jid


async def dispatch(job_id=None):
    async with transaction() as db:
        due = await rows(
            db,
            """SELECT d.job_id FROM policy.delivery d JOIN policy.job j ON j.id=d.job_id
          WHERE ((%s::uuid IS NULL AND d.due_at<=now()) OR d.job_id=%s::uuid) AND (j.state='pending' OR j.lease_until<now())
          ORDER BY d.due_at LIMIT 20 FOR UPDATE OF d SKIP LOCKED""",
            (job_id, job_id),
        )
        for event in due:
            await asyncio.to_thread(
                worker.send_task,
                "policy.execute",
                args=[str(event["job_id"])],
                queue="policy",
                retry=False,
            )
            await db.execute(
                "UPDATE policy.delivery SET due_at=now()+interval '10 seconds' WHERE job_id=%s",
                (event["job_id"],),
            )


async def dispatch_after_commit(job_id):
    try:
        await dispatch(job_id)
    except (BrokerError, DatabaseError, OSError) as exc:
        logging.getLogger("policy.audit").warning(
            "dispatch deferred job=%s error_class=%s", job_id, type(exc).__name__
        )


async def execute(job_id, *, max_rounds=2):
    from . import runtime

    async with transaction() as db:
        await runtime.verify_database(db)
    lease = uuid4()
    async with transaction() as db:
        job = await one(
            db,
            """UPDATE policy.job SET state='running',lease=%s,lease_until=now()+interval '100 seconds',
           started_at=coalesce(started_at,now()),attempts=attempts+1
           WHERE id=%s AND (state='pending' OR (state='running' AND lease_until<now())) RETURNING *""",
            (lease, job_id),
        )
    if not job:
        return
    try:
        if job["attempts"] > 3:
            raise HTTPException(503)
        result = await asyncio.wait_for(run_answer(job, lease, max_rounds=max_rounds), timeout=55)
        async with transaction() as db:
            current = await one(
                db, "SELECT * FROM policy.job WHERE id=%s AND lease=%s FOR UPDATE", (job_id, lease)
            )
            if not current:
                return
            await validate_inputs(db, job["owner_id"], job["travel_date"], current["inputs"])
            await db.execute(
                "UPDATE policy.job SET state='completed',result=%s,lease_until=NULL,finished_at=clock_timestamp() WHERE id=%s",
                (Jsonb(result), job_id),
            )
            await db.execute("DELETE FROM policy.delivery WHERE job_id=%s", (job_id,))
    except Exception as exc:  # noqa: BLE001 -- release or retry every failed lease
        logging.getLogger("policy.audit").warning(
            "job=%s error_class=%s", job_id, type(exc).__name__
        )
        terminal = (isinstance(exc, HTTPException) and exc.status_code in (403, 409)) or job[
            "attempts"
        ] >= 3
        async with transaction() as db:
            current = await one(
                db,
                "UPDATE policy.job SET state=%s,lease=NULL,lease_until=NULL,finished_at=CASE WHEN %s THEN clock_timestamp() END WHERE id=%s AND lease=%s RETURNING id",
                ("failed" if terminal else "pending", terminal, job_id, lease),
            )
            if current and terminal:
                await db.execute("DELETE FROM policy.delivery WHERE job_id=%s", (job_id,))


@worker.task(name="policy.execute")
def execute_task(job_id):
    perform(execute(job_id))


@worker.task(name="policy.dispatch")
def dispatch_task():
    perform(dispatch())


@worker.task(name="policy.project")
def project_task():
    perform(project_one())
