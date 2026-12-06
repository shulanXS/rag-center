"""Exercise document restrictions, source rendering and publication in a disposable database."""

import argparse
import asyncio
import copy
import json
import os
import secrets
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb

from app.knowledge import auth, index, service
from app.knowledge.api import app
from app.knowledge.permissions import set_readers
from app.knowledge.storage import database_dsn, digest, one, rows, transaction
from scripts.knowledge_drills import change, publish_drill

EMP, HR, OTHER = ["34000000-0000-4000-8000-00000000000" + str(i) for i in (1, 2, 3)]
CARD = "gsa/card"
QUERY = "Georgia and Florida sales tax hotel exemption certificates travel card delinquency suspension payment bank"


def fixture_completion(answer):
    choice = {"delta": {"content": json.dumps(answer)}, "finish_reason": "stop"}
    return ("data: " + json.dumps({"choices": [choice]}) + "\n\ndata: [DONE]\n\n").encode()


async def revoke_during_followup(api, headers, model_url):
    """Revoke a second-pass-only document after the model accepts its prompt."""
    accepted, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Paused(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
            accepted.set()
            await release.wait()
            choice = {
                "items": [
                    {
                        "topic": "Status",
                        "status": "supported",
                        "ids": [1],
                        "conclusion": "Chart entry.",
                    }
                ]
            }
            yield fixture_completion(choice)

    def scripted_model(request):
        evidence = json.loads(json.loads(request.content)["messages"][-1]["content"])["evidence"]
        calls.append(evidence)
        if len(calls) == 1:
            first = {
                "items": [
                    {
                        "topic": "Florida",
                        "status": "supported",
                        "ids": [1],
                        "conclusion": "State rule.",
                    },
                    {
                        "topic": "Appendix C account delinquency suspension calendar days from billing date",
                        "lookup": "Appendix C account delinquency suspension calendar days from billing date",
                        "status": "missing",
                        "ids": [],
                        "conclusion": "",
                    },
                ]
            }
            return httpx.Response(
                200,
                content=fixture_completion(first),
            )
        return httpx.Response(200, stream=Paused())

    async with transaction() as db:
        before = await one(db, "SELECT count(*) AS n FROM knowledge.answer")
    async with httpx.AsyncClient(
        trust_env=False, mounts={model_url: httpx.MockTransport(scripted_model)}
    ) as client:
        with (
            patch.object(app.state, "client", client),
            patch.dict(os.environ, {"KNOWLEDGE_SUPPLEMENT_POLICY": "on"}),
        ):
            question = {"question": "Florida", "mode": "bm25"}
            task = asyncio.create_task(api.post("/api/answers", headers=headers(HR), json=question))
            try:
                await asyncio.wait_for(accepted.wait(), 10)
                assert not any(
                    "Government travel charge card program" in e["heading"] for e in calls[0]
                )
                assert any(
                    "Government travel charge card program" in e["heading"] for e in calls[1]
                )
                await asyncio.wait_for(set_readers("finance", CARD, []), 5)
            finally:
                release.set()
                response = await task
                await set_readers("finance", CARD, [HR, OTHER])
    assert response.status_code == 409 and len(calls) == 2
    async with transaction() as db:
        assert await one(db, "SELECT count(*) AS n FROM knowledge.answer") == before
    return {"model_calls": 2, "status": 409, "receipt_created": False}


async def run(out):
    if (
        "drill" not in database_dsn().rsplit("/", 1)[-1]
        or "drill" not in index.ES.rsplit("/", 1)[-1]
    ):
        raise ValueError("Choose a disposable drill database and an independent drill index")
    root = Path(os.environ["KNOWLEDGE_DATA"])
    catalog = json.loads((root / "catalog.json").read_text())
    log = {
        "reader": "deterministic DeepSeek SSE fixture; real API, PG, ES, encoder and PDF renderer"
    }
    async with app.router.lifespan_context(app):
        await index.init()
        await index.publish(catalog)
        log["publication"] = await publish_drill(catalog, database_dsn())
        for s in [EMP, HR]:
            await change(s, "finance", True)
        await change(OTHER, "finance", False)
        await set_readers("finance", CARD, [HR, OTHER])
        secrets_by_actor = {s: secrets.token_urlsafe(30) for s in (EMP, HR, OTHER)}
        async with transaction() as db:
            for actor, value in secrets_by_actor.items():
                await db.execute(
                    "INSERT INTO policy.session VALUES(%s,%s,now()+interval '2 hours')",
                    (digest(value), actor),
                )
            [card] = await rows(
                db,
                "SELECT "
                + service.FIELDS
                + service.VISIBLE
                + " AND c.document=%s AND (c.locator->>'page')::int=18 ORDER BY c.id LIMIT 1",
                (HR, CARD),
            )

        def headers(s):
            return {"Cookie": "knowledge_session=" + secrets_by_actor[s], "Origin": auth.PUBLIC}

        trace = []

        def model(request):
            trace.append(json.loads(request.content)["messages"][-1]["content"])
            evidence = json.loads(trace[-1])["evidence"]
            picked = next((e for e in evidence if "tax" in e["text"].lower()), evidence[0])
            raw = {
                "items": [
                    {
                        "topic": "Selected fact",
                        "status": "supported",
                        "ids": [picked["id"]],
                        "conclusion": picked["text"][:900],
                    }
                ]
            }
            return httpx.Response(
                200,
                content=fixture_completion(raw),
            )

        model_url = "https://api.deepseek.com"
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=auth.PUBLIC) as api,
            httpx.AsyncClient(
                trust_env=False, mounts={model_url: httpx.MockTransport(model)}
            ) as model_client,
        ):
            with (
                patch.object(app.state, "client", model_client),
                patch.dict(
                    os.environ, {"LLM_API_KEY": "offline-fixture", "LLM_BASE_URL": model_url}
                ),
            ):
                scopes = {}
                for mode in ["dense", "bm25", "rrf"]:
                    for actor, name in [(EMP, "employee"), (HR, "reviewer"), (OTHER, "no_finance")]:
                        q = {"question": QUERY, "mode": mode, "supplement": True}
                        retrieved = await api.post("/api/search", headers=headers(actor), json=q)
                        retrieved.raise_for_status()
                        docs = {r["document"] for r in retrieved.json()["results"]}
                        result = await api.post("/api/answers", headers=headers(actor), json=q)
                        result.raise_for_status()
                        reply = result.json()
                        assert not reply["supplement_attempted"]
                        async with transaction() as db:
                            stored = await one(
                                db,
                                "SELECT inputs FROM knowledge.answer WHERE id=%s",
                                (reply["id"],),
                            )
                            deps = await service.allowed(db, actor, stored["inputs"])
                        assert len(deps) == len(stored["inputs"])
                        input_docs = {r["document"] for r in deps}
                        assert input_docs <= docs
                        if actor != HR:
                            assert CARD not in docs | input_docs
                        if actor == OTHER:
                            assert not any(d.startswith("gsa/") for d in docs | input_docs)
                        else:
                            assert any(d.startswith("gsa/") for d in docs)
                        if actor == HR:
                            assert CARD in docs
                        scopes[mode + "/" + name] = {
                            "candidates": len(retrieved.json()["results"]),
                            "input_chunks": len(deps),
                            "finance_inputs": sorted(d for d in input_docs if d.startswith("gsa/")),
                        }
                        if actor == HR and mode == "rrf":
                            saved = reply
                            uncited = next(
                                r["document"]
                                for r in deps
                                if r["library"] == "finance"
                                and r["document"] not in {c["document"] for c in reply["citations"]}
                            )
                log["three_identities"] = scopes
                table_chunk = card["id"]
                row = next(n for n, s in enumerate(card["locator"]["spans"]) if s.get("table"))
                for path in [
                    f"/sources/{table_chunk}?region={row}",
                    f"/api/sources/{table_chunk}",
                    f"/api/sources/{table_chunk}/original",
                    f"/api/sources/{table_chunk}/region/{row}",
                ]:
                    visible = await api.get(path, headers=headers(HR))
                    assert visible.status_code == 200
                    if path.endswith("/original"):
                        assert visible.content.startswith(b"%PDF")
                    if "/region/" in path:
                        assert visible.content.startswith(b"\x89PNG")
                    for denied in [EMP, OTHER]:
                        assert (await api.get(path, headers=headers(denied))).status_code == 404
                history = "/api/answers/" + saved["id"]
                assert (await api.get(history, headers=headers(HR))).status_code == 200
                assert (await api.get(history, headers=headers(EMP))).status_code == 404
                legacy_id = uuid4()
                legacy = {
                    key: saved[key] for key in ("status", "answer", "clarification", "model_usage")
                }
                legacy["citations"] = [
                    {k: v for k, v in cite.items() if k not in ("locator", "evidence_id")}
                    for cite in saved["citations"]
                ]
                async with transaction() as db:
                    await db.execute(
                        "INSERT INTO knowledge.answer SELECT %s,subject,inputs,%s FROM knowledge.answer WHERE id=%s",
                        (legacy_id, Jsonb(legacy), saved["id"]),
                    )
                legacy_url = f"/api/answers/{legacy_id}"
                reopened = await api.get(legacy_url, headers=headers(HR))
                assert reopened.status_code == 200 and reopened.json() == {
                    "id": str(legacy_id),
                    **legacy,
                }
                await set_readers("finance", uncited, [])
                assert (await api.get(legacy_url, headers=headers(HR))).status_code == 409
                log["legacy_receipt_reauthorized"] = True
                assert (await api.get(history, headers=headers(HR))).status_code == 409
                log.update(
                    uncited_document=uncited,
                    receipt_after_restrict=409,
                    forbidden_source_routes=4,
                    unauthorized_inputs=0,
                    reader_calls=len(trace),
                    table_page=18,
                    table_region=row,
                )
                await set_readers("finance", uncited, [HR, OTHER] if uncited == CARD else None)
                # Change the path/revision but retain the same source identity and restriction.
                changed = copy.deepcopy(catalog)
                d = next(d for d in changed if d.get("document_id") == CARD)
                d.update(revision=d["revision"] + "-drill", path="New display name for travel card")
                await index.publish(changed)
                async with transaction() as db:
                    assert not await service.allowed(db, HR, [table_chunk])
                    for s, accessible in ((EMP, False), (HR, True), (OTHER, False)):
                        current = await rows(
                            db, "SELECT c.id" + service.VISIBLE + " AND c.document=%s", (s, CARD)
                        )
                        assert bool(current) == accessible
                log["document_acl_survives_revision_and_rename"] = True
                # The employee has Support library access. A move cannot make the card visible to them.
                await set_readers("support", CARD, [EMP, HR])
                d["library"] = "support"
                await index.publish(changed)
                async with transaction() as db:
                    for actor, expected in ((EMP, False), (HR, True), (OTHER, False)):
                        found = await rows(
                            db,
                            "SELECT c.id" + service.VISIBLE + " AND c.document=%s",
                            (actor, CARD),
                        )
                        assert bool(found) == expected
                log["library_move_intersects_old_and_destination_acl"] = True
                await index.publish([doc for doc in catalog if doc.get("document_id") != CARD])
                await set_readers("finance", CARD, None)
                await index.publish(catalog)
                async with transaction() as db:
                    acl = await one(
                        db,
                        "SELECT readers FROM knowledge.document_acl WHERE library=%s AND document=%s",
                        ("finance", CARD),
                    )
                    assert acl and set(acl["readers"]) == {HR}
                log["reintroduction_after_deletion_preserves_restriction"] = True
                # Hold the actual authorization lock and time a concurrent ACL commit.
                started = asyncio.Event()

                async def revoke():
                    started.set()
                    before = time.perf_counter()
                    await set_readers("finance", CARD, [])
                    return round((time.perf_counter() - before) * 1000, 1)

                async with transaction() as db:
                    await service.guard(db, HR, [table_chunk])
                    pending = asyncio.create_task(revoke())
                    await started.wait()
                    await asyncio.sleep(0.05)
                    assert not pending.done()
                log["revoke_wait_ms_with_50ms_injected_hold"] = await pending
                from fastapi import HTTPException

                try:
                    await service.infer(HR, model_client, [table_chunk], {})
                except HTTPException as exc:
                    assert exc.status_code == 409
                else:
                    raise AssertionError("Revoked input reached reader")
                assert len(trace) == log["reader_calls"]
                log["model_calls_after_prior_revoke"] = 0
                await set_readers("finance", CARD, [HR, OTHER])
                log["revoke_second_round_only_input"] = await revoke_during_followup(
                    api, headers, model_url
                )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(log, indent=2) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", required=True, type=Path)
    asyncio.run(run(p.parse_args().out))
