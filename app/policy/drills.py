"""Repeatable fault drills in the isolated, synthetic pilot database."""

import asyncio
import json
import os
import secrets
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from app.core.rag.pass_service import RetrievalBranchResult
from scripts.policy_pilot import compose_command

from . import answer, jobs
from .auth import PUBLIC
from .catalog import Draft, project_one, transition
from .demo import login
from .evaluation import MARKER, fixtures
from .privacy import activate
from .seed import ADMIN
from .storage import digest, one, sections, transaction


async def change(subject, enabled):
    async with transaction() as db:
        await one(db, "SELECT subject FROM policy.employee WHERE subject=%s FOR UPDATE", (subject,))
        if enabled:
            await db.execute(
                "INSERT INTO policy.membership VALUES (%s,'hr') ON CONFLICT DO NOTHING", (subject,)
            )
        else:
            await db.execute(
                "DELETE FROM policy.membership WHERE subject=%s AND group_name='hr'", (subject,)
            )


async def pending(subject, day, question="上海住宿上限是多少？", *, delivery=False):
    async with transaction() as db:
        uid = await jobs.submit(db, subject, question, day, "P2")
        if delivery:
            await db.execute("UPDATE policy.delivery SET due_at='infinity' WHERE job_id=%s", (uid,))
        else:
            await db.execute("DELETE FROM policy.delivery WHERE job_id=%s", (uid,))
    return uid


async def read(uid):
    async with transaction() as db:
        return await one(db, "SELECT * FROM policy.job WHERE id=%s", (uid,))


async def scenarios(actor, service, registry, day):
    checks = []
    private = registry["hr"]

    def history(uid):
        return service.get(f"/api/questions/{uid}")

    uid = await pending(actor, day, "上海住宿例外特殊审批")
    await change(actor, False)
    await jobs.execute(uid)
    row = await read(uid)
    assert row["result"]["kind"] == "insufficient" and private not in row["inputs"]
    checks.append("queued_role_change")
    await change(actor, True)
    original = answer.resolve_reference

    async def change_before_reference(*args):
        await change(actor, False)
        return await original(*args)

    uid = await pending(actor, day, "上海住宿例外特殊审批")
    with patch.object(answer, "resolve_reference", change_before_reference):
        await jobs.execute(uid)
    row = await read(uid)
    assert row["state"] == "failed" and row["result"] is None
    checks.append("revocation_between_rounds")
    await change(actor, True)
    uid = await pending(actor, day)
    await jobs.execute(uid)
    row = await read(uid)
    assert private in row["inputs"] and all(
        c["revision"] != private for c in row["result"]["citations"]
    )
    await change(actor, False)
    assert history(uid).status_code == 403
    assert service.get(f"/api/revisions/{private}/1").status_code == 404
    checks.append("completed_uncited_input_revoked")
    await change(actor, True)
    uid = await pending(actor, day, "上海住宿例外特殊审批")
    original_answer = jobs.run_answer

    async def revoke_after_generation(*args, **kwargs):
        final = await original_answer(*args, **kwargs)
        assert final["kind"] == "answered"
        await change(actor, False)
        return final

    with patch.object(jobs, "run_answer", revoke_after_generation):
        await jobs.execute(uid)
    row = await read(uid)
    assert row["state"] == "failed" and row["result"] is None
    checks.append("revoked_after_generation_before_publish")
    uid = await pending(actor, day, delivery=True)
    with patch.object(jobs.worker, "send_task", side_effect=ConnectionError):
        await jobs.dispatch_after_commit(uid)
    async with transaction() as db:
        assert await one(db, "SELECT 1 FROM policy.delivery WHERE job_id=%s", (uid,))
    await jobs.dispatch(uid)
    for _ in range(80):
        if (await read(uid))["state"] == "completed":
            break
        await asyncio.sleep(0.25)
    before = await read(uid)
    await asyncio.gather(jobs.execute(uid), jobs.execute(uid))
    after = await read(uid)
    assert (
        before["state"] == "completed"
        and before["result"] == after["result"]
        and after["attempts"] == 1
    )
    checks.append("broker_recovery_and_duplicate_delivery")
    uid = await pending(actor, day)
    async with transaction() as db:
        await db.execute(
            "UPDATE policy.job SET state='running',lease=%s,lease_until=now()-interval '1 second',attempts=1 WHERE id=%s",
            (uuid4(), uid),
        )
    await jobs.execute(uid)
    assert (await read(uid))["attempts"] == 2 and history(uid).json()["state"] == "completed"
    checks.append("expired_worker_lease_recovery")
    uid = await pending(actor, day)
    with patch.object(
        answer.PolicyPass,
        "run_bm25_scope_branch",
        AsyncMock(return_value=RetrievalBranchResult(source="bm25", error=TimeoutError())),
    ):
        await jobs.execute(uid)
    result = (await read(uid))["result"]
    assert result["kind"] == "answered"
    checks.append("keyword_outage_vector_answer")
    uid = await pending(actor, day)
    with patch.object(jobs, "run_answer", AsyncMock(side_effect=TimeoutError())):
        for _ in range(3):
            await jobs.execute(uid)
    row = await read(uid)
    assert row["state"] == "failed" and row["result"] is None and row["attempts"] == 3
    checks.append("workflow_timeout_retry_limit")
    uid = await pending(actor, day)
    send = httpx.AsyncClient.send
    external = []

    async def observe(client, request, **kwargs):
        if request.url.host != "127.0.0.1":
            external.append(request.url.host)
            raise RuntimeError("Disallowed external destination")
        return await send(client, request, **kwargs)

    with (
        patch.dict(os.environ, {"POLICY_ANSWER_ENDPOINT": "https://unapproved.invalid/generate"}),
        patch.object(httpx.AsyncClient, "send", observe),
    ):
        await jobs.execute(uid)
    assert not external
    result = (await read(uid))["result"]
    assert result["kind"] == "answered" and result["metrics"]["model_calls"] == 0
    checks.append("local_render_zero_external_requests")
    for citation in result["citations"]:
        source = service.get(citation["url"]).json()["content"]
        quote = source[citation["start"]:citation["end"]]
        assert quote and quote in result["answer"]
    checks.append("rendered_claims_match_source_spans")
    return checks


async def projection_drill(service, day, actor, admin):
    suffix = uuid4().hex[:12]
    spec = Draft(
        kb_id="policy-public",
        policy_code="DRILL_" + suffix,
        title="演练 " + suffix,
        audience="全员",
        source="演练",
        start=day,
        sections=[{"heading": "演练", "text": "演练 " + suffix + " 上海 P2 住宿。"}],
    )
    created = admin.post("/admin/drafts", json=spec.model_dump(mode="json"))
    created.raise_for_status()
    rid = created.json()["revision"]
    url = f"/api/revisions/{rid}/1"
    async with transaction() as db:
        assert not await sections(db, actor, day, revision_ids=[rid])
        from datetime import timedelta

        assert await answer.ambiguity(db, actor, day - timedelta(days=1), day, "上海出差住宿")
        assert not await answer.ambiguity(db, actor, day, day, "上海出差住宿")
    assert service.get(url).status_code == 404
    for _ in range(80):
        await project_one()
        async with transaction() as db:
            if (await one(db, "SELECT projected_at FROM policy.revision WHERE id=%s", (rid,)))[
                "projected_at"
            ]:
                break
    assert admin.post(f"/admin/revisions/{rid}/publish").status_code == 409
    admin.post(f"/admin/revisions/{rid}/review", json={"1": None}).raise_for_status()
    admin.post(f"/admin/revisions/{rid}/publish").raise_for_status()
    duplicate = admin.post("/admin/drafts", json=spec.model_dump(mode="json")).json()["revision"]
    assert duplicate == rid
    alternate = spec.model_dump(mode="json")
    alternate["title"] += " 冲突修订"
    duplicate = admin.post("/admin/drafts", json=alternate).json()["revision"]
    admin.post(f"/admin/revisions/{duplicate}/review", json={"1": None}).raise_for_status()
    for _ in range(80):
        await project_one()
        async with transaction() as db:
            if (
                await one(db, "SELECT projected_at FROM policy.revision WHERE id=%s", (duplicate,))
            )["projected_at"]:
                break
    assert admin.post(f"/admin/revisions/{duplicate}/publish").status_code == 409
    admin.post(f"/admin/revisions/{duplicate}/withdraw").raise_for_status()
    assert service.get(url).status_code == 200
    # Keep the ES copy physically present throughout the withdrawal assertions.
    async with transaction() as barrier:
        await barrier.execute("SELECT pg_advisory_xact_lock(8539634)")
        uid = await pending(actor, day)
        await jobs.execute(uid)
        row = await read(uid)
        assert rid in row["inputs"] and row["state"] == "completed"
        async with transaction() as db:
            await transition(db, ADMIN, rid, "withdraw")
        assert not await project_one()
        assert (
            service.get(url).status_code == 404
            and service.get(f"/api/questions/{uid}").status_code == 403
        )
        evidence, _ = await answer.retrieve(actor, day, "演练 " + suffix + " 上海 P2 住宿")
        assert all(r["revision_id"] != rid for r in evidence)
    await project_one()
    async with transaction() as db:
        await db.execute(
            "DELETE FROM chunks WHERE document_id=ANY(%s) AND tenant_id='policy-pilot'",
            ([rid, duplicate],),
        )
    return [
        "unpublished_draft_hidden",
        "withdrawal_with_projection_paused",
        "overlapping_publication_blocked",
    ]


async def main():
    activate()
    registry, day = await fixtures()
    actor = "drill-" + uuid4().hex
    key = secrets.token_urlsafe(32)
    async with transaction() as db:
        await db.execute(
            "INSERT INTO policy.employee(subject,display_name) VALUES(%s,'合成演练')", (actor,)
        )
        await db.execute(
            "INSERT INTO policy.membership VALUES (%s,'staff'),(%s,'hr')", (actor, actor)
        )
        await db.execute(
            "INSERT INTO policy.service_key VALUES (%s,%s,ARRAY['retrieve'])", (digest(key), actor)
        )
    try:
        with (
            httpx.Client(
                base_url=PUBLIC, headers={"Authorization": "Bearer " + key}, trust_env=False
            ) as service,
            closing(login("admin")) as admin,
        ):
            assert service.get("/admin/catalog").status_code == 403
            assert service.get(f"/eval/questions/{uuid4()}").status_code == 403
            assert admin.get("/api/revisions/" + registry["hr"] + "/1").status_code == 404
            checks = ["scope_and_publisher_read_isolation"]
            checks.extend(await scenarios(actor, service, registry, day))
            checks.extend(await projection_drill(service, day, actor, admin))
            from .publication_drill import run

            checks.extend(await run(admin, service, day))
        out = Path(os.getenv("POLICY_REPORT_DIR", "eval/reports/policy-pilot"))
        from scripts.policy_pilot import STATE

        state = STATE
        logs = [state / (name + ".log") for name in ("api", "worker", "beat")]
        for path in logs + list(out.glob("*.json")):
            assert MARKER.encode() not in path.read_bytes(), path.name
        infra = await asyncio.to_thread(
            subprocess.run, compose_command("logs", "--no-color"), capture_output=True, check=True
        )
        assert MARKER.encode() not in infra.stdout and MARKER.encode() not in infra.stderr
        checks.append("logs_and_evaluation_export_marker_absent")
        out.mkdir(parents=True, exist_ok=True)
        (out / "drills.json").write_text(
            json.dumps(
                {"passed": checks, "database": "policy_pilot", "provider": "local:fixture"},
                indent=2,
            )
            + "\n"
        )
        print(f"{len(checks)} drills passed")
    finally:
        async with transaction() as db:
            await db.execute("DELETE FROM policy.service_key WHERE digest=%s", (digest(key),))
            await db.execute("UPDATE policy.employee SET active=false WHERE subject=%s", (actor,))


if __name__ == "__main__":
    asyncio.run(main())
