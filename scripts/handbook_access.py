"""Access and index-generation drills using a separate test library and synthetic principals."""

import argparse
import asyncio
import secrets
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from app.policy import runtime
from app.policy.catalog import Draft, draft, project_one, review, transition
from app.policy.handbook import authorize, ranked
from app.policy.handbook_api import app
from app.policy.handbook_reader import find_parts, read_part
from app.policy.handbook_seed import GENERATOR
from app.policy.jobs import submit
from app.policy.storage import TENANT, digest, sections, transaction
from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider
from scripts.handbook_eval import DAY, snapshot


async def run(live=False):
    suffix = uuid4().hex[:12]
    kb, group = "check-" + suffix, "scope-" + suffix
    reader, reviewer, publisher = [
        "check-" + s + "-" + suffix for s in ("reader", "reviewer", "publisher")
    ]
    async with transaction() as db:
        for sub in (reader, reviewer, publisher):
            await db.execute(
                "INSERT INTO policy.employee(subject,display_name,publisher) VALUES(%s,%s,%s)",
                (sub, sub, sub == publisher),
            )
            await db.execute("INSERT INTO policy.membership VALUES(%s,%s)", (sub, group))
        await db.execute("INSERT INTO policy.membership VALUES(%s,'hr')", (reviewer,))
        await db.execute(
            "INSERT INTO knowledge_bases(id,tenant_id,name,settings,active_index_version,created_at,updated_at) VALUES(%s,%s,'Synthetic access drill','{}','v1',now(),now())",
            (kb, TENANT),
        )
        await db.execute(
            "INSERT INTO policy.library VALUES(%s,%s,%s)",
            (
                kb,
                group,
                Jsonb({"embedding": [runtime.embedding_endpoint()], "generation": [GENERATOR]}),
            ),
        )
    ids = {}
    for code, aud, end in (
        ("public", "全员", None),
        ("restricted", "HR", None),
        ("expired", "全员", DAY),
    ):
        async with transaction() as db:
            rid = await draft(
                db,
                publisher,
                Draft(
                    kb_id=kb,
                    policy_code=code,
                    title="Synthetic approval routing " + code,
                    audience=aud,
                    source="synthetic:access-regression",
                    start=DAY - timedelta(days=2),
                    end=end,
                    sections=[
                        {
                            "heading": "Approval routing [L1-L1]",
                            "text": "The synthetic approval route for this group is " + code + ".",
                        }
                    ],
                ),
            )
            await review(db, publisher, rid, {"1": None})
            ids[code] = rid
    provider = ElasticsearchKeywordSearchProvider(english=True)
    while await project_one(provider):
        pass
    async with transaction() as db:
        for rid in ids.values():
            await transition(db, publisher, rid, "publish")
    checks = {}
    for mode in ("bm25", "vector", "hybrid"):
        for sub, expected, name in (
            (reader, {"public"}, "employee"),
            (reviewer, {"public", "restricted"}, "reviewer"),
        ):
            rs, _ = await ranked(sub, DAY, "synthetic approval routing", mode)
            checks[name + "-" + mode] = {r["policy_code"] for r in rs} == expected
    # Observe the actual serialized model request without sending the synthetic fixture to a model.
    import json

    import httpx

    for sub, name, has_restricted in ((reader, "employee", False), (reviewer, "reviewer", True)):
        observed = []

        def capture(req, observed=observed):
            question = json.loads(json.loads(req.content)["messages"][1]["content"])
            observed.extend(s["text"] for s in question["excerpts"])
            return httpx.Response(
                200,
                json={
                    "message": {
                        "content": json.dumps(
                            {
                                "disposition": "insufficient",
                                "sentence_ids": [],
                                "missing_detail": "",
                            }
                        )
                    }
                },
            )

        groups = await find_parts(sub, DAY, "synthetic approval routing", "vector")
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(capture)) as spy,
            transaction() as db,
        ):
            for q, rs in groups:
                await authorize(db, sub, DAY, rs)
                await read_part(q, rs, spy, "fixture")
        text = " ".join(observed)
        checks[name + "-serialized-model-context"] = (
            "group is public." in text
            and ("group is restricted." in text) == has_restricted
            and "group is expired." not in text
        )
    async with transaction() as db:
        await transition(db, publisher, ids["restricted"], "withdraw")
        checks["withdrawn-original-unreadable"] = not await sections(
            db, reviewer, DAY, revision_ids=[ids["restricted"]]
        )
    # Authenticated GETs exercise the real ASGI routes and PostgreSQL session lookup.
    session = secrets.token_urlsafe(32)
    key = "expired-" + suffix
    async with transaction() as db:
        await db.execute(
            "INSERT INTO policy.session VALUES (%s,%s,now()+interval '1 minute')",
            (digest(session), reviewer),
        )
        jid = await submit(
            db,
            reviewer,
            "Earlier policy",
            DAY - timedelta(days=1),
            None,
            {"kind": "answer", "answer": "Synthetic earlier rule", "citations": []},
            key=key,
            fingerprint=digest(key),
        )
        await db.execute("UPDATE policy.job SET inputs=%s WHERE id=%s", ([ids["expired"]], jid))
    async with httpx.AsyncClient(
        transport=None if live else httpx.ASGITransport(app=app),
        trust_env=False,
        base_url="http://127.0.0.1:18865",
        cookies={"policy_session": session},
    ) as browser:
        for case, expected in (("public", 200), ("expired", 404), ("restricted", 404)):
            rid = ids[case]
            label = "withdrawn" if case == "restricted" else case
            for prefix, route in (
                ("json", f"/api/revisions/{rid}/1"),
                ("html", f"/policies/{rid}/sections/1"),
            ):
                checks[label + "-source-" + prefix] = (
                    await browser.get(route)
                ).status_code == expected
        checks["expired-receipt-by-id"] = (
            await browser.get(f"/api/questions/{jid}")
        ).status_code == 403
        checks["expired-receipt-by-key"] = (
            await browser.get("/api/question-receipts", headers={"Idempotency-Key": key})
        ).status_code == 403
        old_date_search = await browser.post(
            "/api/search",
            headers={"Origin": "http://127.0.0.1:18865"},
            json={
                "question": "synthetic approval routing",
                "business_date": str(DAY - timedelta(days=1)),
            },
        )
        old_date_search.raise_for_status()
        checks["historical-query-current-visibility"] = {
            r["title"] for r in old_date_search.json()["results"]
        } == {"Synthetic approval routing public"}
    # ES deliberately still contains the withdrawn item.
    for mode in ("bm25", "vector", "hybrid"):
        rs, _ = await ranked(reviewer, DAY, "synthetic approval routing", mode)
        checks["withdrawn-" + mode] = {r["policy_code"] for r in rs} == {"public"}
    previous = rs
    async with transaction() as db:
        await db.execute(
            "UPDATE knowledge_bases SET active_index_version='unpublished-next' WHERE id=%s", (kb,)
        )
    try:
        async with transaction() as db:
            await authorize(db, reviewer, DAY, previous)
    except HTTPException as e:
        checks["inflight-old-generation"] = e.status_code == 409
    else:
        checks["inflight-old-generation"] = False
    rs, _ = await ranked(reviewer, DAY, "synthetic approval routing", "hybrid")
    checks["obsolete-index-candidates-hidden"] = not rs
    snapshot(
        Path("eval/results/handbook_en/access.json"),
        {
            "checks": checks,
            "fixture": "synthetic, separate membership group",
            "routes": "live loopback HTTP" if live else "in-process ASGI",
            "passed": sum(checks.values()),
        },
    )
    if not all(checks.values()):
        raise AssertionError(checks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    asyncio.run(run(parser.parse_args().live))
