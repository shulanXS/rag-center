"""Employee hotel pilot. Run separately from the existing managed policy service."""

from datetime import UTC, date, datetime
from html import escape
from http import HTTPStatus
from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import auth, main
from .answer import output
from .hotel import GUIDANCE, POLICY_CODE, Facts, decide, parse, reviewed_clauses
from .jobs import submit
from .storage import digest, libraries, one, rows, sections, transaction, validate_inputs

app = FastAPI(title="Employee travel policy", lifespan=main.lifespan)
app.include_router(auth.router)


@app.middleware("http")
async def audit(request: Request, call_next):
    response = await main.audit(request, call_next)
    if response.status_code == 503:
        headers = {k: v for k, v in response.headers.items() if k != "content-length"}
        return JSONResponse(
            {"detail": "The policy service is temporarily unavailable."}, 503, headers
        )
    return response


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, error: StarletteHTTPException):
    detail = error.detail
    if not isinstance(detail, str) or not detail.isascii():
        detail = {
            401: "Sign in to access the employee portal.",
            403: "Your access or the policy has changed. Start a new question.",
            422: "The request or its idempotency key is invalid.",
        }.get(error.status_code, HTTPStatus(error.status_code).phrase)
    return JSONResponse({"detail": detail}, error.status_code, headers=error.headers)


app.get("/health/ready")(main.ready)
app.get("/api/me")(main.me)
app.get("/api/questions/{jid}")(main.result)
app.get("/api/question-receipts")(main.receipt)
app.get("/api/revisions/{rid}/{section_id}")(main.source)


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=1000)
    previous_question_id: UUID | None = None
    business_date: date | None = None


@app.get("/")
def portal():
    return FileResponse(Path(__file__).with_name("hotel_portal.html"))


@app.get("/policies/{rid}/sections/{section_id}", response_class=HTMLResponse)
async def source_page(request: Request, rid: str, section_id: str):
    item = await main.source(request, rid, section_id)
    upstream = escape(item["source"], quote=True)
    link = (
        f'<a href="{upstream}" rel="noreferrer">Open the original policy</a>'
        if item["source"].startswith("https://")
        else upstream
    )
    return HTMLResponse(
        "<!doctype html><html lang=en><meta charset=utf-8><title>Policy source</title>"
        f"<main><h1>{escape(item['heading'])}</h1><p>{escape(item['content'])}</p>"
        f"<p>{escape(item['title'])} · Active from {item['effective_from']}</p>"
        f"<p>{link}</p></main></html>"
    )


@app.post("/api/questions", status_code=202)
async def ask(request: Request, body: Question):
    actor = await auth.principal(request)
    key = main.idempotency_key(request)
    fingerprint = digest(body.model_dump_json()) if key else None
    day = body.business_date or datetime.now(UTC).date()
    async with transaction() as db:
        if not await libraries(db, actor.subject):
            raise HTTPException(403)
        if key:
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str((actor.subject, key)),)
            )
            existing = await one(
                db,
                "SELECT id,request_digest FROM policy.job WHERE owner_id=%s AND request_key=%s",
                (actor.subject, key),
            )
            if existing:
                if existing["request_digest"] != fingerprint:
                    raise HTTPException(409, "Request key already used for a different question.")
                await main.owned(db, actor, existing["id"])
                return {"id": existing["id"]}
        previous, pending = None, None
        if body.previous_question_id:
            parent = await main.owned(db, actor, body.previous_question_id)
            saved = parent["result"] or {}
            if "hotel_facts" not in saved:
                raise HTTPException(409, "Start a new hotel question.")
            previous = Facts.model_validate(saved["hotel_facts"])
            pending = saved.get("action")
            day = body.business_date or parent["travel_date"]
        facts = parse(body.question, previous, pending)
        revs = await rows(
            db,
            """SELECT id FROM policy.revision
            WHERE policy_code=%s AND state='published' AND effective_from<=%s
            AND (effective_until IS NULL OR effective_until>%s)""",
            (POLICY_CODE, day, day),
        )
        evidence = await sections(db, actor.subject, day, revision_ids=[r["id"] for r in revs])
        inputs = sorted({r["revision_id"] for r in evidence})
        await validate_inputs(db, actor.subject, day, inputs)
        reviewed = reviewed_clauses(evidence)
        if reviewed:
            clauses, limit = reviewed
            action = decide(facts, limit)
            kind, message, keys = GUIDANCE[action]
            answer = output(kind, message, [clauses[k] for k in keys])
        else:
            action = "no_policy"
            answer = output(
                "insufficient", "No complete, reviewed hotel policy is available for this date."
            )
        answer.update(
            action=action, hotel_facts=facts.model_dump(mode="json"), business_date=str(day)
        )
        jid = await submit(
            db, actor.subject, body.question, day, None, answer, key=key, fingerprint=fingerprint
        )
        await db.execute("UPDATE policy.job SET inputs=%s WHERE id=%s", (inputs, jid))
    return {"id": jid}
