"""Employee-facing API. Legacy administration and experiment routes are not mounted here."""

import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from html import escape
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.exceptions import AppError
from app.services.rate_limit_service import get_rate_limit_service

from . import auth, runtime
from .answer import ambiguity, output
from .catalog import Draft, can_manage, draft, review, supersede, transition
from .dates import ClarifyDate, travel_window
from .imports import parse_source
from .jobs import dispatch_after_commit, submit
from .privacy import activate
from .rules import Rule, suggest
from .storage import (
    close_service_pool,
    digest,
    libraries,
    one,
    open_service_pool,
    rows,
    sections,
    transaction,
    validate_inputs,
)


@asynccontextmanager
async def lifespan(app):
    activate()
    runtime.check_config()
    await open_service_pool("policy-api")
    try:
        async with transaction() as db:
            await runtime.verify_database(db)
        yield
    finally:
        await close_service_pool()


app = FastAPI(lifespan=lifespan, title="制度助手", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(auth.router)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Question(Input):
    question: str = Field(min_length=1, max_length=1000)
    travel_date: date | None = None
    grade: str | None = Field(default=None, max_length=32)
    region: str | None = Field(default=None, max_length=80)
    qualification: str | None = Field(default=None, max_length=100)


class Feedback(Input):
    revision_id: str | None = None
    category: Literal["制度过期", "引用不支持结论", "不应对我可见"]


class Membership(Input):
    hr: bool


@app.middleware("http")
async def audit(request, call_next):
    rid = str(uuid4())
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as exc:  # noqa: BLE001 -- redact all uncaught request failures
        logging.getLogger("policy.audit").error(
            "request=%s error_class=%s", rid, type(exc).__name__
        )
        response = JSONResponse({"detail": "服务暂不可用"}, status_code=503)
    logging.getLogger("policy.audit").info(
        "request=%s status=%d elapsed_ms=%.1f",
        rid,
        response.status_code,
        (time.perf_counter() - start) * 1000,
    )
    response.headers.update(
        {
            "X-Request-ID": rid,
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        }
    )
    return response


@app.exception_handler(RequestValidationError)
async def invalid(request, err):
    return JSONResponse({"detail": "请求格式无效"}, status_code=422)


@app.get("/health/ready")
async def ready():
    async with transaction() as db:await one(db,"SELECT 1")
    return {"ready":True}

@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("portal.html"))


@app.get("/api/me")
async def me(request: Request):
    actor = await auth.principal(request)
    async with transaction() as db:
        return {
            "name": actor.name,
            "publisher": actor.publisher,
            "libraries": [
                {"id": k["kb_id"], "name": k["name"]} for k in await libraries(db, actor.subject)
            ],
        }


def idempotency_key(request: Request) -> str | None:
    key = request.headers.get("Idempotency-Key")
    if key is not None and (not key.strip() or len(key) > 180):
        raise HTTPException(422, "无效的幂等键")
    return key


@app.post("/api/questions", status_code=202)
async def ask(request: Request, body: Question, background: BackgroundTasks):
    actor = await auth.principal(request)
    today = datetime.now(runtime.timezone()).date()
    immediate = None
    try:
        day, end = travel_window(body.question, body.travel_date, today)
    except (ClarifyDate, ValueError):
        day = end = today
        immediate = output("clarify", "请确认完整业务日期，确保与表单日期一致。")
    key = idempotency_key(request)
    fingerprint = digest(body.model_dump_json()) if key is not None else None
    async with transaction() as db:
        if not await libraries(db, actor.subject):
            raise HTTPException(403)
        if key is not None:
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (json.dumps(["question", actor.subject, key]),),
            )
            previous = await one(db, "SELECT id,request_digest FROM policy.job "
                                 "WHERE owner_id=%s AND request_key=%s", (actor.subject, key))
            if previous:
                if previous["request_digest"] != fingerprint:
                    raise HTTPException(409, "幂等键对应不同的问题")
                return {"id": previous["id"]}
        if not runtime.demo():
            try:
                await get_rate_limit_service().check_retrieve(actor.subject)
            except AppError as exc:
                raise HTTPException(429, "请求配额已用完") from exc
        await db.execute("SELECT pg_advisory_xact_lock(8539635)")
        if await one(
            db,
            "SELECT 1 FROM policy.job WHERE state IN ('running','pending') AND owner_id=%s OFFSET 3 LIMIT 1",
            (actor.subject,),
        ) or await one(
            db, "SELECT 1 FROM policy.job WHERE state IN ('running','pending') OFFSET 199 LIMIT 1"
        ):
            raise HTTPException(429, "待处理任务已满")
        if not immediate and await ambiguity(db, actor.subject, day, end, body.question):
            immediate = output("clarify", "这段时间内制度发生变化，请提供准确的业务日期。")
        jid = await submit(db, actor.subject, body.question, day, body.grade, immediate,
                           key=key, fingerprint=fingerprint)
        facts = {
            k: v
            for k, v in {"region": body.region, "qualification": body.qualification}.items()
            if v
        }
        if facts:
            from psycopg.types.json import Jsonb

            await db.execute("UPDATE policy.job SET facts=%s WHERE id=%s", (Jsonb(facts), jid))
    if not immediate and os.getenv("POLICY_FAST_DISPATCH", "1") == "1":
        background.add_task(dispatch_after_commit, jid)
    return {"id": jid}


async def owned(db, actor, jid):
    job = await one(
        db, "SELECT * FROM policy.job WHERE id=%s AND owner_id=%s", (jid, actor.subject)
    )
    if not job:
        raise HTTPException(404)
    await validate_inputs(db, actor.subject, job["travel_date"], job["inputs"])
    return job


@app.get("/api/question-receipts")
async def receipt(request: Request):
    actor = await auth.principal(request)
    key = idempotency_key(request)
    if key is None:
        raise HTTPException(422, "缺少幂等键")
    async with transaction() as db:
        row = await one(
            db, "SELECT id, travel_date, inputs FROM policy.job WHERE owner_id=%s AND request_key=%s",
            (actor.subject, key),
        )
        if not row:
            raise HTTPException(404)
        await validate_inputs(db, actor.subject, row["travel_date"], row["inputs"])
        return {"id": row["id"]}


@app.get("/api/questions/{jid}")
async def result(request: Request, jid: UUID):
    actor = await auth.principal(request)
    async with transaction() as db:
        job = await owned(db, actor, jid)
        answer = job["result"]
        return {
            "state": job["state"],
            "result": {k: v for k, v in answer.items() if k != "metrics"} if answer else None,
        }


@app.get("/api/revisions/{rid}/{section_id}")
async def source(request: Request, rid: str, section_id: str):
    actor = await auth.principal(request)
    async with transaction() as db:
        # The managed policy archive permits historical reads. The English handbook also enforces current eligibility in sections().
        rev = await one(db, "SELECT effective_from FROM policy.revision WHERE id=%s", (rid,))
        evidence = (
            await sections(
                db, actor.subject, rev["effective_from"], revision_ids=[rid]
            )
            if rev
            else []
        )
        item = next((e for e in evidence if e["section_id"] == section_id), None)
        if not item:
            raise HTTPException(404)
        return {
            k: item[k]
            for k in (
                "title",
                "content",
                "heading",
                "section_id",
                "source",
                "effective_from",
                "effective_until",
            )
        }


@app.get("/policies/{rid}/sections/{section_id}")
async def original(request: Request, rid: str, section_id: str):
    from fastapi.responses import HTMLResponse

    item = await source(request, rid, section_id)
    title, heading, body, origin = (
        escape(item[k]) for k in ("title", "heading", "content", "source")
    )
    dates = f"{item['effective_from']} 至 {item['effective_until'] or '长期有效'}"
    async with transaction() as db:
        has_original = await one(db, "SELECT 1 FROM policy.original WHERE revision_id=%s", (rid,))
    download = (
        f'<p><a href="/api/originals/{escape(rid, quote=True)}">下载受控原件</a></p>'
        if has_original
        else ""
    )
    return HTMLResponse(
        f'<!doctype html><html lang="zh"><meta charset="utf-8"><title>{title}</title><main><h1>{title}</h1><p>{origin} · {dates}（截止日不含当天）</p><h2>{heading}</h2><pre style="white-space:pre-wrap">{body}</pre>{download}</main></html>'
    )


@app.post("/api/questions/{jid}/feedback", status_code=201)
async def feedback(request: Request, jid: UUID, body: Feedback):
    actor = await auth.principal(request)
    async with transaction() as db:
        job = await owned(db, actor, jid)
        cited = [r["revision"] for r in (job["result"] or {}).get("citations", [])]
        selected = body.revision_id or (cited[0] if len(cited) == 1 else None)
        if selected and selected not in cited:
            raise HTTPException(422)
        await db.execute(
            "INSERT INTO policy.feedback(id,job_id,reporter,category,revision_id) VALUES(%s,%s,%s,%s,%s)",
            (uuid4(), jid, actor.subject, body.category, selected),
        )
    return {"saved": True}


@app.get("/eval/questions/{jid}")
async def evaluation_metadata(request: Request, jid: UUID):
    actor = await auth.principal(request, "eval")
    async with transaction() as db:
        job = await owned(db, actor, jid)
        return {
            "state": job["state"],
            "inputs": job["inputs"],
            "metrics": (job["result"] or {}).get("metrics", {}),
        }


@app.post("/admin/drafts", status_code=201)
async def create_draft(request: Request, body: Draft):
    actor = await auth.principal(request, "import")
    async with transaction() as db:
        return {
            "revision": await draft(
                db, actor.subject, body, key=request.headers.get("Idempotency-Key")
            )
        }


class Supersession(Input):
    previous_revision: str
    effective_date: date


@app.post("/admin/revisions/{rid}/supersede")
async def replace_revision(request: Request, rid: str, body: Supersession):
    actor = await auth.principal(request, "import")
    async with transaction() as db:
        await supersede(db, actor.subject, rid, body.previous_revision, body.effective_date)
    return {"ok": True}


@app.post("/admin/revisions/{rid}/review")
async def review_revision(request: Request, rid: str, body: dict[str, Rule | None]):
    actor = await auth.principal(request, "import")
    async with transaction() as db:
        await review(db, actor.subject, rid, body)
    return {"ok": True}


@app.post("/admin/import", status_code=201)
async def import_file(
    request: Request,
    filename: str,
    kb_id: str,
    policy_code: str,
    title: str,
    audience: Literal["全员", "HR"],
    source: str,
    start: date,
    end: date | None = None,
):
    actor = await auth.principal(request, "import")
    async with transaction() as db:
        await can_manage(db, actor.subject, kb_id)
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > 8 * 1024 * 1024:
            raise HTTPException(413)
        data.extend(part)
    sections = await parse_source(filename, bytes(data))
    try:
        spec = Draft(
            kb_id=kb_id,
            policy_code=policy_code,
            title=title,
            audience=audience,
            source=source,
            start=start,
            end=end,
            sections=sections,
        )
    except ValueError:
        raise HTTPException(422, "草稿字段无效") from None
    async with transaction() as db:
        return {
            "revision": await draft(
                db,
                actor.subject,
                spec,
                key=request.headers.get("Idempotency-Key"),
                original=(filename, bytes(data)),
            )
        }


@app.get("/admin/originals/{rid}")
async def draft_original(request:Request,rid:str):
    actor=await auth.principal(request,"import")
    async with transaction() as db:
        item=await one(db,"SELECT r.kb_id,o.filename,o.raw FROM policy.revision r JOIN policy.original o ON o.revision_id=r.id WHERE r.id=%s",(rid,))
        if not item:raise HTTPException(404)
        await can_manage(db,actor.subject,item["kb_id"])
        return download_original(item)

@app.get("/api/originals/{rid}")
async def original_file(request: Request, rid: str):
    actor = await auth.principal(request)
    async with transaction() as db:
        rev = await one(db, "SELECT effective_from FROM policy.revision WHERE id=%s", (rid,))
        if not rev or not await sections(
            db, actor.subject, rev["effective_from"], revision_ids=[rid]
        ):
            raise HTTPException(404)
        item = await one(
            db, "SELECT filename,raw FROM policy.original WHERE revision_id=%s", (rid,)
        )
        if not item:
            raise HTTPException(404)
        return download_original(item)


def download_original(item):
    from urllib.parse import quote

    return Response(
        bytes(item["raw"])
        if runtime.demo()
        else runtime.original_cipher().decrypt(bytes(item["raw"])),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''"
            + quote(item["filename"], safe="")
        },
    )



@app.post("/admin/revisions/{rid}/{action}")
async def update_revision(request: Request, rid: str, action: Literal["publish", "withdraw"]):
    actor = await auth.principal(request, "import")
    async with transaction() as db:
        await transition(db, actor.subject, rid, action)
    return {"ok": True}


@app.get("/admin/revisions/{rid}")
async def revision_details(request: Request, rid: str):
    actor = await auth.principal(request, "import")
    async with transaction() as db:
        record = await one(
            db, "SELECT kb_id,owner_id,source FROM policy.revision WHERE id=%s", (rid,)
        )
        if not record:
            raise HTTPException(404)
        from .catalog import can_manage

        await can_manage(db, actor.subject, record["kb_id"])
        contents = await rows(
            db,
            "SELECT section_id,heading,body,rule FROM policy.section WHERE revision_id=%s ORDER BY ordinal",
            (rid,),
        )
        reports = await rows(
            db,
            "SELECT category,count(*) AS count FROM policy.feedback WHERE revision_id=%s GROUP BY category",
            (rid,),
        )
        return {
            "source": record["source"],
            "owner": record["owner_id"],
            "original_url":f"/admin/originals/{rid}" if await one(db,"SELECT 1 FROM policy.original WHERE revision_id=%s",(rid,)) else None,
            "sections": contents,
            "suggestions": {
                r["section_id"]: r["rule"] or suggest(r["body"]).model_dump() for r in contents
            },
            "feedback": reports,
        }


@app.get("/admin/catalog")
async def catalog(request: Request):
    actor = await auth.principal(request, "import")
    if not actor.publisher:
        raise HTTPException(403)
    async with transaction() as db:
        ids = [k["kb_id"] for k in await libraries(db, actor.subject)]
        return await rows(
            db,
            """SELECT r.id,d.title,r.state,r.projected_at,r.effective_from,r.reviewed_by,r.effective_until,r.kb_id,r.policy_code,r.audience,
             (SELECT count(*) FROM policy.feedback f JOIN policy.job j ON j.id=f.job_id
              WHERE f.revision_id=r.id OR (f.revision_id IS NULL AND r.id=ANY(j.inputs))) AS feedback_count
             FROM policy.revision r JOIN documents d ON d.id=r.id WHERE r.kb_id=ANY(%s)
             ORDER BY r.created_at DESC""",
            (ids,),
        )


@app.post("/admin/employees/{subject}/hr")
async def change_membership(request: Request, subject: str, body: Membership):
    actor = await auth.principal(request, "import")
    if not actor.publisher or actor.subject == subject:
        raise HTTPException(403)
    async with transaction() as db:
        if actor.service or not await one(
            db,
            "SELECT 1 FROM policy.employee WHERE subject=%s AND active AND manages_memberships",
            (actor.subject,),
        ):
            raise HTTPException(403)
        if not await one(
            db, "SELECT 1 FROM policy.employee WHERE subject=%s FOR UPDATE", (subject,)
        ):
            raise HTTPException(404)
        if body.hr:
            await db.execute(
                "INSERT INTO policy.membership VALUES(%s,'hr') ON CONFLICT DO NOTHING", (subject,)
            )
        else:
            await db.execute(
                "DELETE FROM policy.membership WHERE subject=%s AND group_name='hr'", (subject,)
            )
    return {"ok": True}
