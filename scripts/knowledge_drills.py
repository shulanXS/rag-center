"""Replay catalog publication and employee authorization on the isolated local service."""

import argparse
import asyncio
import copy
import json
import os
import time
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from fastapi import HTTPException
from psycopg.rows import dict_row

from app.knowledge import index, service
from app.knowledge.storage import (
    close_service_pool,
    one,
    open_service_pool,
    rows,
    settings,
    transaction,
)
from scripts.knowledge_login import login

HR = "34000000-0000-4000-8000-000000000002"
QUESTION = "Which Slack command declares an engineering incident and how should Support hand over an ongoing account escalation?"


async def change(subject, lib, grant):
    async with transaction() as db:
        await db.execute("SELECT 1 FROM knowledge.state FOR UPDATE")
        stmt = (
            "INSERT INTO knowledge.access VALUES(%s,%s) ON CONFLICT DO NOTHING"
            if grant
            else "DELETE FROM knowledge.access WHERE subject=%s AND library=%s"
        )
        await db.execute(stmt, (subject, lib))


async def active():
    async with transaction() as db:
        return await one(db, "SELECT active,pending FROM knowledge.state")


async def vectors():
    async with transaction() as db:
        return (await one(db, "SELECT count(*) AS n FROM knowledge.vector_cache"))["n"]


async def lexical_signature(gen):
    async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
        request = {
            "size": 20,
            "_source": ["chunk"],
            "sort": [{"_score": "desc"}, {"chunk": "asc"}],
            "query": {"match": {"body": "ticket escalation incident"}},
        }
        response = await client.post(index.projection_url(gen) + "/_search", json=request)
        response.raise_for_status()
        return [(hit["_source"]["chunk"], hit["_score"]) for hit in response.json()["hits"]["hits"]]


async def publish_drill(catalog, dsn):
    before = await active()
    original = before["active"]
    extra = {
        "library": "engineering",
        "project": "fixture",
        "path": "release.md",
        "revision": "fixture-v1",
        "uri": "urn:knowledge:integration-fixture",
        "chunks": [
            {
                "first": 1,
                "last": 1,
                "heading": "Release rehearsal",
                "text": "This is a local release rehearsal.",
                "retrieval_text": "Release rehearsal\nThis is a local release rehearsal.",
            }
        ],
    }
    marker = uuid4().hex[:12]
    extra["chunks"][0]["text"] += " " + marker
    extra["chunks"][0]["retrieval_text"] += " " + marker
    log = {}
    async with await psycopg.AsyncConnection.connect(
        dsn, autocommit=True, row_factory=dict_row
    ) as lock:
        await lock.execute("SELECT pg_advisory_lock(738991)")
        try:
            before_scores = await lexical_signature(original)
            start = await vectors()
            await index.publish(catalog)
            assert before_scores and await lexical_signature(original) == before_scores
            log["identical_import_bm25_scores_stable"] = True
            assert await vectors() == start
            log["identical_import_new_vectors"] = 0
            rewritten = copy.deepcopy(extra)
            rewritten["revision"] = "fixture-v2"
            new_line = f"Rehearsal {marker} is owned by the duty manager."
            rewritten["chunks"][0].update(text=new_line, retrieval_text=new_line)
            await index.publish([*catalog, extra])
            intermediate = (await active())["active"]
            assert intermediate != original and await lexical_signature(original) == before_scores
            log["new_generation_preserves_previous_bm25_scores"] = True
            start = await vectors()
            # The transport is deliberately unavailable after the authoritative transaction commits.
            with patch.object(index, "ES", "http://127.0.0.1:1/knowledge_sections"):
                try:
                    await index.publish([*catalog, rewritten])
                except httpx.ConnectError:
                    pass
                else:
                    raise AssertionError("Expected unavailable ES")
            interrupted = await active()
            assert interrupted["active"] == intermediate and interrupted["pending"] not in (
                None,
                intermediate,
            )
            start_drain = time.perf_counter()
            await index.drain(lock)
            restored = await active()
            assert restored["active"] == interrupted["pending"] and not restored["pending"]
            log.update(
                previous_visible_during_outage=True,
                recovered_from_outbox=True,
                delivery_ms=round((time.perf_counter() - start_drain) * 1000, 1),
                modified_chunk_new_vectors=await vectors() - start,
            )
            async with transaction() as db:
                old = await rows(
                    db,
                    "SELECT id FROM knowledge.chunk WHERE generation=%s AND document='fixture/release.md'",
                    (intermediate,),
                )
                assert not await service.allowed(db, HR, [r["id"] for r in old])
                new = await rows(
                    db,
                    "SELECT id FROM knowledge.chunk WHERE generation=%s AND document='fixture/release.md'",
                    (restored["active"],),
                )
                assert len(new) == 1
            start_delete = time.perf_counter()
            await index.publish(catalog)
            async with transaction() as db:
                assert not await service.allowed(db, HR, [new[0]["id"]])
            log["delete_publish_ms"] = round((time.perf_counter() - start_delete) * 1000, 1)
            log["old_revision_and_deleted_source_hidden"] = True
        finally:
            state = await active()
            if state["active"] != original or state["pending"]:
                await index.publish(catalog)
    return log


class PausedReader(httpx.AsyncByteStream):
    def __init__(self, after_accept, release):
        self.after_accept, self.release = after_accept, release

    async def __aiter__(self):
        yield b'{"message":{"content":""},"done":false}\n'
        self.after_accept.set()
        await self.release.wait()
        selection = json.dumps({"status": "answer", "ids": [1], "missing": ""})
        yield (json.dumps({"message": {"content": selection}, "done": True}) + "\n").encode()


async def access_drill():
    log = {}
    with ExitStack() as stack:
        limited = stack.enter_context(closing(login("employee")))
        both = stack.enter_context(closing(login("hr")))
        stranger = stack.enter_context(closing(login("admin")))
        both.timeout = 120
        for mode in ["bm25", "dense", "rrf"]:

            def search(client, mode=mode):
                reply = client.post("/api/search", json={"question": QUESTION, "mode": mode})
                reply.raise_for_status()
                return reply.json()["results"]

            low, high = search(limited), search(both)
            assert low and all(r["library"] == "support" for r in low)
            assert any(r["library"] == "engineering" for r in high)
            log[mode] = {
                "employee_libraries": sorted({r["library"] for r in low}),
                "reviewer_libraries": sorted({r["library"] for r in high}),
            }
        cid = next(r["id"] for r in high if r["library"] == "engineering")
        assert limited.get("/api/sources/" + cid).status_code == 404
        assert both.get("/sources/" + cid).status_code == 200
        receipt = both.post("/api/answers", json={"question": QUESTION, "supplement": True})
        receipt.raise_for_status()
        aid = receipt.json()["id"]
        assert stranger.get("/api/answers/" + aid).status_code == 404
        assert both.get("/api/answers/" + aid).status_code == 200
        async with transaction() as db:
            row = await one(db, "SELECT inputs FROM knowledge.answer WHERE id=%s", (aid,))
            deps = await service.allowed(db, HR, row["inputs"])
        assert any(r["library"] == "engineering" for r in deps)
        limited.timeout = 120
        low_answer = limited.post("/api/answers", json={"question": QUESTION, "supplement": True})
        low_answer.raise_for_status()
        low = low_answer.json()
        assert all("runbooks/" not in c["document"] for c in low["citations"])
        assert low["status"] == "partial" and any(
            c["line"] == 39 and c["document"].endswith("emergency-to-escalation-process.md")
            for c in low["citations"]
        ), low["status"]
        full = receipt.json()
        assert full["status"] == "answer" and all(
            any(c["document"].endswith(doc) and c["line"] == line for c in full["citations"])
            for doc, line in [
                ("docs/incidents/README.md", 21),
                ("emergency-to-escalation-process.md", 39),
            ]
        ), [(c["document"], c["line"]) for c in full["citations"]]
        log["same_question"] = {
            "supplement": True,
            "question": QUESTION,
            "employee": {
                "status": low["status"],
                "lines": [[c["document"], c["line"]] for c in low["citations"]],
            },
            "reviewer": {
                "status": receipt.json()["status"],
                "lines": [[c["document"], c["line"]] for c in receipt.json()["citations"]],
            },
        }
        events = []
        accepted, unblock = asyncio.Event(), asyncio.Event()

        def fake(req):
            events.append("input_received")
            return httpx.Response(200, stream=PausedReader(accepted, unblock))

        entries = service.evidence_lines([r for r in high if r["id"] == cid])
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as transport:
            try:
                await change(HR, "engineering", False)
                assert both.get("/api/answers/" + aid).status_code == 409
                assert both.get("/sources/" + cid).status_code == 404
                try:
                    await service.read(HR, QUESTION, entries, transport, {cid})
                except HTTPException as exc:
                    assert exc.status_code == 409 and not events
                else:
                    raise AssertionError("Revoked prompt delivered")
                await change(HR, "engineering", True)
                task = asyncio.create_task(service.read(HR, QUESTION, entries, transport, {cid}))
                try:
                    await asyncio.wait_for(accepted.wait(), 10)
                    await asyncio.wait_for(change(HR, "engineering", False), 5)
                finally:
                    unblock.set()
                    await task
                try:
                    async with transaction() as db:
                        await service.guard(db, HR, {cid})
                except HTTPException as exc:
                    assert exc.status_code == 409
                else:
                    raise AssertionError("Revoked result could be published")
                log.update(
                    owner_only=True,
                    reopen_after_revoke=409,
                    source_after_revoke=404,
                    revoke_before_input_model_calls=0,
                    revoke_after_accept_publish=409,
                )
            finally:
                await change(HR, "engineering", True)
        # Revoke an uncited input to prove the receipt tracks more than the displayed quotations.
        cited = {c["document"] for c in receipt.json()["citations"]}
        uncited = next((r["document"] for r in deps if r["document"] not in cited), None)
        if uncited is None:
            single = both.post("/api/answers", json={"question": QUESTION, "supplement": False})
            single.raise_for_status()
            saved = single.json()
            aid = saved["id"]
            cited = {c["document"] for c in saved["citations"]}
            async with transaction() as db:
                row = await one(db, "SELECT inputs FROM knowledge.answer WHERE id=%s", (aid,))
                other = await service.allowed(db, HR, row["inputs"])
            uncited = next(r["document"] for r in other if r["document"] not in cited)
        try:
            async with transaction() as db:
                await db.execute("SELECT 1 FROM knowledge.state FOR UPDATE")
                await db.execute("INSERT INTO knowledge.withdrawn VALUES(%s)", (uncited,))
            assert both.get("/api/answers/" + aid).status_code == 409
            log["uncited_input_withdrawal_blocks_history"] = True
        finally:
            async with transaction() as db:
                await db.execute("SELECT 1 FROM knowledge.state FOR UPDATE")
                await db.execute("DELETE FROM knowledge.withdrawn WHERE document=%s", (uncited,))
    return log


async def single_slot_followup():
    calls = []

    async def partial_reader(subject, query, entries, client, dependencies):
        calls.append(len(entries))
        if len(calls) == 1:
            return service.Selection(
                status="partial", ids=[1], missing="When does Zendesk send a satisfaction survey?"
            ), {}
        return service.Selection(status="answer", ids=[1], missing=""), {}

    with (
        patch.object(settings, "db_pool_size", 1),
        patch.object(settings, "db_pool_timeout_seconds", 3),
        patch.object(service, "read", partial_reader),
    ):
        await open_service_pool("knowledge-one-slot-rehearsal")
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=8) as client:
                await asyncio.wait_for(
                    service.answer(
                        HR,
                        "Which commit convention triggers semantic versioning?",
                        "dense",
                        True,
                        client,
                    ),
                    8,
                )
        finally:
            await close_service_pool()
    assert len(calls) == 2 and all(calls)
    return {
        "pool_max_size": 1,
        "reader": "deterministic fixture to request a second retrieval",
        "reader_calls": len(calls),
    }


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    expected = f"postgresql+psycopg://postgres:synthetic-local-only@127.0.0.1:{os.getenv('KNOWLEDGE_PG_PORT', '18967')}/knowledge"
    if os.environ["DATABASE_URL"] != expected:
        raise ValueError("Requires the dedicated local rehearsal database")
    catalog = json.loads((Path(os.environ["KNOWLEDGE_DATA"]) / "catalog.json").read_text())
    report = {"generation": (await active())["active"]}
    report["index"] = await publish_drill(
        catalog, os.environ["DATABASE_URL"].replace("+psycopg", "")
    )
    report["access"] = await access_drill()
    report["one_connection_followup"] = await single_slot_followup()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(args.out)


if __name__ == "__main__":
    asyncio.run(main())
