"""Independent employee API for the versioned knowledge catalog."""

import asyncio
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from app.knowledge import auth
from app.knowledge.storage import close_service_pool, one, open_service_pool, transaction

from .service import Mode, allowed, answer, guard, ranked


@asynccontextmanager
async def lifespan(app):
    await open_service_pool("knowledge-api")
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=90) as client:
            app.state.client = client
            yield
    finally:
        await close_service_pool()


app = FastAPI(title="Employee knowledge", lifespan=lifespan)
app.include_router(auth.router)


class Question(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=1200)
    mode: Mode = "dense"
    supplement: bool = False


@app.middleware("http")
async def private_responses(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/api/", "/sources/", "/auth/")):
        response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("portal.html"), media_type="text/html")


@app.get("/api/me")
async def me(request: Request):
    actor = await auth.principal(request)
    return {"name": actor.name}


@app.post("/api/search")
async def search(request: Request, body: Question):
    actor = await auth.principal(request)
    items = await ranked(actor.subject, body.question, body.mode, request.app.state.client)
    return {"results": items}


@app.post("/api/answers")
async def ask(request: Request, body: Question):
    actor = await auth.principal(request)
    async with asyncio.timeout(120):
        result, inputs = await answer(
            actor.subject, body.question, body.mode, body.supplement, request.app.state.client
        )
    async with transaction() as db:
        await guard(db, actor.subject, inputs)
        rid = uuid4()
        await db.execute(
            "INSERT INTO knowledge.answer VALUES(%s,%s,%s,%s)",
            (rid, actor.subject, sorted(inputs), Jsonb(result)),
        )
    return {"id": str(rid), **result}


@app.get("/api/answers/{rid}")
async def reopen(request: Request, rid: UUID):
    actor = await auth.principal(request)
    async with transaction() as db:
        row = await one(
            db,
            "SELECT inputs,result FROM knowledge.answer WHERE id=%s AND subject=%s",
            (rid, actor.subject),
        )
        if not row:
            raise HTTPException(404)
        await guard(db, actor.subject, row["inputs"])
    return {"id": str(rid), **row["result"]}


@app.get("/api/sources/{cid}")
async def source(request: Request, cid: str):
    actor = await auth.principal(request)
    async with transaction() as db:
        await db.execute("SELECT 1 FROM knowledge.state FOR SHARE")
        items = await allowed(db, actor.subject, [cid])
        if not items:
            raise HTTPException(404)
        return items[0]


@app.get("/sources/{cid}", response_class=HTMLResponse)
async def source_page(request: Request, cid: str):
    item = await source(request, cid)
    title = escape(item["document"])
    upstream = ""
    if item["uri"].startswith("https://gitlab.com/"):
        target = escape(item["uri"], quote=True)
        upstream = f' · <a href="{target}#L{item["first_line"]}" rel="noreferrer">Open the complete revision on GitLab</a>'
    spans = [(c["line"], c["text"]) for c in item.get("context", [])]
    spans.extend(enumerate(item["body"].splitlines(), item["first_line"]))
    content = "".join(
        f'<div id="L{i}"><small>{i}</small> {escape(line)}</div>' for i, line in spans
    )
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title}</title><style>body{{font:16px/1.55 system-ui;margin:3rem auto;padding:0 1rem;max-width:64rem}}
    small{{color:#586674}}div{{white-space:pre-wrap;overflow-wrap:anywhere}}:target{{background:#fff0ae}}</style>
    <a href="/">Employee knowledge</a><h1>{escape(item["heading"])}</h1><p>{title}<br>
    Revision <code>{escape(item["revision"])}</code>{upstream}</p>{content}</html>""",
        headers={"Cache-Control": "private, no-store"},
    )
