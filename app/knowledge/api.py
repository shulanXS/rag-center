"""Independent employee API for the versioned knowledge catalog."""

import asyncio
import hashlib
import os
import re
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from app.knowledge import auth, deepseek
from app.knowledge.storage import close_service_pool, one, open_service_pool, transaction

from . import reader, service, timing
from .service import Mode, allowed, guard, ranked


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
    mode: Mode = Field(
        default_factory=lambda: os.getenv("KNOWLEDGE_RETRIEVAL_MODE", "dense"),
        validate_default=True,
    )
    supplement: bool = False


@app.middleware("http")
async def private_responses(request: Request, call_next):
    if request.method == "POST" and request.url.path == "/api/answers":
        with timing.capture() as metrics, timing.stage("total"):
            response = await call_next(request)
        response.headers["Server-Timing"] = ", ".join(
            f"{key};dur={value:.2f}" for key, value in metrics.items()
        )
    else:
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
    deadline = asyncio.get_running_loop().time() + 120
    policy = os.getenv("KNOWLEDGE_SUPPLEMENT_POLICY", "off")
    supplement = policy == "on" or (
        policy == "evaluation" and body.supplement and actor.service and "evaluate" in actor.scopes
    )
    try:
        async with asyncio.timeout_at(deadline):
            if os.getenv("KNOWLEDGE_ANSWER_STYLE") == "extractive":
                result, inputs = await service.answer(
                    actor.subject, body.question, body.mode, False, request.app.state.client
                )
            else:
                result, inputs = await reader.answer(
                    actor.subject,
                    body.question,
                    body.mode,
                    supplement,
                    request.app.state.client,
                    deadline=deadline,
                )
    except deepseek.ProviderError as exc:
        raise HTTPException(502, str(exc)) from exc
    except httpx.NetworkError as exc:
        raise HTTPException(502, "Upstream connection failed") from exc
    except httpx.RemoteProtocolError as exc:
        raise HTTPException(502, "Upstream connection interrupted") from exc
    except reader.InvalidReaderOutput as exc:
        raise HTTPException(502, "invalid_output") from exc
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise HTTPException(504, "model_or_retrieval_timeout") from exc
    with timing.stage("receipt"):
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
async def source_page(request: Request, cid: str, region: int = 0):
    item = await source(request, cid)
    title = escape(item["document"])
    loc = item.get("locator")
    if loc and loc["kind"] == "pdf":
        if not 0 <= region < len(loc["spans"]):
            raise HTTPException(404)
        span = loc["spans"][region]
        page = int(loc["page"])
        href = f"/api/sources/{cid}/original#page={page}"
        return HTMLResponse(
            f"<h1>{title}</h1><p>Revision {escape(item['revision'])} · PDF page {page}</p>"
            f'<blockquote>{escape(span["text"])}</blockquote><p><a href="{href}">Open pinned PDF</a></p>'
            f'<img alt="Original page with the cited region highlighted" src="/api/sources/{cid}/region/{region}">'
        )
    upstream = ""
    if item["uri"].startswith("https://gitlab.com/"):
        target = escape(item["uri"], quote=True)
        upstream = f' · <a href="{target}#L{item["first_line"]}" rel="noreferrer">Open the complete revision on GitLab</a>'
    if loc and loc["kind"] == "markdown":
        blob = await asyncio.to_thread(original_bytes, item, "markdown")
        await source(request, cid)
        spans = enumerate(blob.decode("utf-8").splitlines(), 1)
    else:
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


def original_bytes(item, kind="pdf"):
    loc = item.get("locator") or {}
    sha = loc.get("sha256", "")
    if loc.get("kind") != kind or not re.fullmatch("[0-9a-f]{64}", sha):
        raise HTTPException(404)
    path = (
        Path(os.environ["KNOWLEDGE_DATA"])
        / "originals"
        / (sha + (".pdf" if kind == "pdf" else ".md"))
    )
    if not path.is_file():
        raise HTTPException(503, "Pinned original unavailable")
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != sha:
        raise HTTPException(503, "Pinned original changed")
    return blob


@app.get("/api/sources/{cid}/original")
async def pdf_original(request: Request, cid: str):
    item = await source(request, cid)
    blob = await asyncio.to_thread(original_bytes, item)
    await source(request, cid)
    return Response(blob, media_type="application/pdf")


def highlighted_page(item, region):
    import io

    import pdfplumber
    from PIL import ImageDraw

    loc = item.get("locator") or {}
    spans = loc.get("spans", [])
    if not 0 <= region < len(spans):
        raise HTTPException(404)
    span = spans[region]
    with pdfplumber.open(io.BytesIO(original_bytes(item))) as document:
        page = document.pages[loc["page"] - 1]
        image = page.to_image(resolution=110).original
        sx, sy = image.width / page.width, image.height / page.height
        pen = ImageDraw.Draw(image)
        table = span.get("table", {})
        boxes = [span["bbox"], *table.get("notes", [])]
        if table:
            boxes.append(table["header_bbox"])
        for x0, top, x1, bottom in boxes:
            pen.rectangle((x0 * sx, top * sy, x1 * sx, bottom * sy), outline="#db6600", width=3)
        out = io.BytesIO()
        image.save(out, format="PNG")
        return out.getvalue()


@app.get("/api/sources/{cid}/region/{region}")
async def pdf_region(request: Request, cid: str, region: int):
    item = await source(request, cid)
    data = await asyncio.to_thread(highlighted_page, item, region)
    await source(request, cid)
    return Response(data, media_type="image/png")
