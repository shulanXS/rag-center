"""Authenticated employee portal for multi-document English handbook questions."""

import os
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import auth, main
from .handbook import authorize, ranked
from .handbook_reader import find_parts, respond
from .hotel_api import Question, audit, http_error, source_page
from .jobs import submit
from .storage import digest, libraries, one, transaction, validate_inputs

app = FastAPI(title="Employee handbook", lifespan=main.lifespan)
app.include_router(auth.router)
app.middleware("http")(audit)
app.exception_handler(StarletteHTTPException)(http_error)
for path, endpoint in (
    ("/health/ready", main.ready),
    ("/api/me", main.me),
    ("/api/questions/{jid}", main.result),
    ("/api/question-receipts", main.receipt),
    ("/api/revisions/{rid}/{section_id}", main.source),
    ("/policies/{rid}/sections/{section_id}", source_page),
):
    app.get(path)(endpoint)


@app.get("/", response_class=HTMLResponse)
def home():
    return Path(__file__).with_name("handbook_portal.html").read_text()


@app.post("/api/search")
async def search(request: Request, body: Question):
    actor = await auth.principal(request)
    day = body.business_date or datetime.now(UTC).date()
    if body.previous_question_id:
        raise HTTPException(422, "Search accepts a standalone question.")
    rows, ms = await ranked(actor.subject, day, body.question, os.getenv("HANDBOOK_MODE", "vector"))
    async with transaction() as db:
        await authorize(db, actor.subject, day, rows, for_generation=False)
        return {
            "retrieval_ms": ms,
            "results": [
                {
                    "title": r["title"],
                    "heading": r["heading"],
                    "url": f"/api/revisions/{r['revision_id']}/{r['section_id']}",
                }
                for r in rows
            ],
        }


async def existing(db, actor, key, fingerprint):
    if key is None:
        return None
    await db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str((actor.subject, key)),)
    )
    row = await one(
        db,
        "SELECT id,request_digest FROM policy.job WHERE owner_id=%s AND request_key=%s",
        (actor.subject, key),
    )
    if row:
        if row["request_digest"] != fingerprint:
            raise HTTPException(409, "Request key already used.")
        await main.owned(db, actor, row["id"])
        return {"id": row["id"]}


@app.post("/api/questions", status_code=202)
async def ask(request: Request, body: Question):
    actor = await auth.principal(request)
    key = main.idempotency_key(request)
    fingerprint = digest(body.model_dump_json()) if key else None
    day = body.business_date or datetime.now(UTC).date()
    query = body.question
    history = []
    async with transaction() as db:
        receipt = await existing(db, actor, key, fingerprint)
        if receipt:
            return receipt
        if not await libraries(db, actor.subject):
            raise HTTPException(403)
        if body.previous_question_id:
            parent = await main.owned(db, actor, body.previous_question_id)
            if not parent["result"] or "handbook_query" not in parent["result"]:
                raise HTTPException(409)
            day = body.business_date or parent["travel_date"]
            history = parent["inputs"] or []
            query = (
                parent["result"]["handbook_query"]
                + "\nAdditional employee detail: "
                + body.question
            )
            if len(query) > 3000:
                raise HTTPException(422, "Start a new question.")
    groups = await find_parts(actor.subject, day, query, os.getenv("HANDBOOK_MODE", "vector"))
    rows = [row for _, items in groups for row in items]
    inputs = sorted(set(history) | {r["revision_id"] for r in rows})
    async with transaction() as db:
        receipt = await existing(db, actor, key, fingerprint)
        if receipt:
            return receipt
        await validate_inputs(db, actor.subject, day, inputs)
        await authorize(db, actor.subject, day, rows)
        async with httpx.AsyncClient(trust_env=False) as client:
            answer = await respond(
                groups, client, os.getenv("HANDBOOK_CHAT_MODEL", "qwen2.5:latest")
            )
        answer["handbook_query"] = query
        jid = await submit(
            db, actor.subject, body.question, day, None, answer, key=key, fingerprint=fingerprint
        )
        await db.execute("UPDATE policy.job SET inputs=%s WHERE id=%s", (inputs, jid))
    return {"id": jid}
