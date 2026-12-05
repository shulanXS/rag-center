"""End-to-end policy contract checks against the isolated synthetic pilot."""

import asyncio
import json
import os
from collections import Counter
from contextlib import ExitStack, asynccontextmanager, closing
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from psycopg.types.json import Jsonb

from .catalog import project_one
from .demo import ask, login
from .evaluation import MARKER, fixtures, inspection
from .seed import EMPLOYEE
from .storage import one, transaction


@asynccontextmanager
async def published_supplement(
    admin, day, *, audience="全员", grade="P2", expired=False, code="TRAVEL_EXCEPTION", rule=None
):
    """A reviewed public-library supplement can have a narrower audience than its library."""
    params = {
        "filename": "supplement.md",
        "source": "合成验收",
        "title": "验收补充 " + uuid4().hex,
        "kb_id": "policy-public",
        "policy_code": code,
        "audience": audience,
        "start": str(day - timedelta(days=10)),
    }
    if expired:
        params["end"] = str(day)
    rule = rule or {
        "topic": "exception",
        "terms": ["特批"],
        "grade": grade,
        "region": "上海",
        "quote": "附加复核程序。",
    }
    response = admin.post(
        "/admin/import", params=params, content=("# 审批\n\n" + rule["quote"]).encode()
    )
    response.raise_for_status()
    rid = response.json()["revision"]
    try:
        admin.post(f"/admin/revisions/{rid}/review", json={"1": rule}).raise_for_status()
        for _ in range(100):
            await project_one()
            async with transaction() as db:
                row = await one(db, "SELECT projected_at FROM policy.revision WHERE id=%s", (rid,))
            if row["projected_at"]:
                break
        admin.post(f"/admin/revisions/{rid}/publish").raise_for_status()
        yield rid
    finally:
        admin.post(f"/admin/revisions/{rid}/withdraw").raise_for_status()


async def main():
    registry, day = await fixtures()
    out = Path(os.getenv("POLICY_REPORT_DIR", "eval/reports/policy-pilot"))
    out.mkdir(exist_ok=True, parents=True)
    checks = []
    access = Counter()
    source_checks = []
    normal = "我去上海出差，酒店每晚能报多少？"
    compound = normal + "超出标准能否特批？"

    with ExitStack() as stack:
        employee, hr, admin = [
            stack.enter_context(closing(login(name))) for name in ("employee", "hr", "admin")
        ]

        async def query(client, text, kind, expected, *, grade="P2", date=day, request_key=None):
            jid, result = await asyncio.to_thread(
                ask, client, text, request_key=request_key, grade=grade, travel_date=str(date)
            )
            assert result["kind"] == kind, (text, result["kind"], kind)
            citations = result["citations"]
            assert [(c["revision"], c["section"]) for c in citations] == expected
            if kind == "insufficient":
                assert all(v not in result["answer"] for v in ("650", "120", MARKER))
            quotes = []
            for citation in citations:
                src = client.get(citation["url"])
                src.raise_for_status()
                body = src.json()["content"]
                quote = body[citation["start"] : citation["end"]]
                assert quote
                quotes.append(quote)
            if kind == "answered":
                assert result["answer"] == "\n".join(quotes)
            job = await inspection(jid)
            assert job["result"]["metrics"]["model_calls"] == 0
            checks.append(
                {
                    "job": str(jid),
                    "question": text,
                    "role": "employee" if client is employee else "hr",
                    "business_date": str(date),
                    "grade": grade,
                    "kind": kind,
                    "citations": len(citations),
                    "verified_spans": [
                        {k: c[k] for k in ("revision", "section", "start", "end")}
                        for c in citations
                    ],
                    "evidence_inputs": job["inputs"],
                    "reference_lookups": job["result"]["metrics"]["reference_lookups"],
                }
            )
            return result

        def check_paths(client, rid, status):
            for path in (
                f"/api/revisions/{rid}/1",
                f"/policies/{rid}/sections/1",
                f"/api/originals/{rid}",
            ):
                assert client.get(path).status_code == status, (path, status)
                access["allow" if status == 200 else "deny"] += 1
                source_checks.append(
                    {
                        "role": "employee" if client is employee else "hr",
                        "path": path,
                        "expected_and_observed": status,
                    }
                )

        request_key = "contract-" + uuid4().hex
        headers = {"Idempotency-Key": request_key}
        payload = {"question": normal, "grade": "P2", "travel_date": str(day)}
        submitted = await asyncio.gather(
            *(
                asyncio.to_thread(employee.post, "/api/questions", headers=headers, json=payload)
                for _ in range(4)
            )
        )
        assert all(r.status_code == 202 for r in submitted)
        job_ids = {r.json()["id"] for r in submitted}
        assert len(job_ids) == 1
        assert (
            employee.post(
                "/api/questions", headers=headers, json={**payload, "grade": "P3"}
            ).status_code
            == 409
        )
        receipts = "/api/question-receipts"
        assert employee.get(receipts).status_code == 422
        assert employee.get(receipts, headers=headers).json()["id"] in job_ids
        assert hr.get(receipts, headers=headers).status_code == 404
        other = hr.post("/api/questions", headers=headers, json=payload)
        assert other.status_code == 202 and other.json()["id"] not in job_ids

        assert hr.get(receipts, headers=headers).json() == other.json()
        assert employee.get(receipts, headers=headers).json()["id"] in job_ids

        base = [(registry["new"], "2")]
        private = (registry["hr"], "1")
        await query(employee, normal, "clarify", [], grade=None)
        current = await query(employee, normal, "answered", base)
        assert "650 元/晚" in current["answer"]
        # A completed result stored by the previous release has no receipt or render-stage record.
        legacy = uuid4()
        async with transaction() as db:
            await db.execute(
                """INSERT INTO policy.job(id,owner_id,question,travel_date,grade,state,inputs,result)
                   VALUES(%s,%s,%s,%s,'P2','completed',%s,%s)""",
                (
                    legacy,
                    EMPLOYEE,
                    normal,
                    day,
                    [registry["new"]],
                    Jsonb({**current, "metrics": {"model_calls": 1, "billed_model_calls": 0}}),
                ),
            )
        cached = employee.get(f"/api/questions/{legacy}")
        cached.raise_for_status()
        assert cached.json()["result"] == current
        previous = await query(
            employee, normal, "answered", [(registry["old"], "2")], date=day - timedelta(days=1)
        )
        assert "500 元/晚" in previous["answer"]
        await query(employee, compound, "insufficient", [])
        await query(hr, compound, "answered", base + [private])
        over_limit = "上海住宿超过标准还能报销吗？"
        await query(employee, over_limit, "insufficient", [])
        await query(hr, over_limit, "answered", base + [private])
        async with published_supplement(admin, day) as rid:
            check_paths(employee, rid, 200)
            supplement_key = str(uuid4())
            receipt_headers = {"Idempotency-Key": supplement_key}
            await query(employee, compound, "answered", base + [(rid, "1")], request_key=supplement_key)
            assert employee.get(receipts, headers=receipt_headers).json()["id"] == checks[-1]["job"]
            async with published_supplement(admin, day, audience="HR"):
                await query(employee, compound, "answered", base + [(rid, "1")])
            await query(hr, compound, "insufficient", [])
        assert employee.get(receipts, headers=receipt_headers).status_code == 403
        await query(hr, compound, "answered", base + [private])
        for options in ({"grade": "P3"}, {"expired": True}):
            async with published_supplement(admin, day, **options):
                await query(hr, compound, "answered", base + [private])
        async with published_supplement(admin, day, audience="HR") as rid:
            check_paths(hr, rid, 200)
            check_paths(employee, rid, 404)
            await query(employee, compound, "insufficient", [])
        async with published_supplement(
            admin,
            day,
            code="TEMP_RENT",
            rule={
                "topic": "lodging",
                "terms": ["短租补贴"],
                "quote": "上海 P2 短租补贴日标准为 120 元。",
                "region": "上海",
                "grade": "P2",
                "reference": "MISSING_POLICY",
            },
        ) as short_rent:
            await query(employee, "上海短租补贴是多少？", "answered", [(short_rent, "1")])
            missing = await query(employee, "上海短租补贴能否特批？", "insufficient", [])
            assert missing["citations"] == []
        await query(employee, "上海的股票什么时候上涨？", "insufficient", [])

    drill_names = set(json.loads((out / "drills.json").read_text())["passed"])
    evidence = {
        "09": "completed_uncited_input_revoked",
        "10": "revoked_after_generation_before_publish",
        "11": "withdrawal_with_projection_paused",
        "12": "local_render_zero_external_requests",
    }
    assert set(evidence.values()) <= drill_names
    report = {
        "groups_passed": [f"{n:02d}" for n in range(1, 13)],
        "queries": checks,
        "drill_evidence": evidence,
        "idempotent_concurrent_requests": len(submitted),
        "provider": "local:fixture",
        "query_outcomes": dict(Counter(q["kind"] for q in checks)),
        "audience_read_paths": dict(access),
        "source_checks": source_checks,
        "legacy_result_read": True,
        "receipt_ownership": {"missing_header": 422, "foreign_only": 404, "withdrawn_evidence": 403, "independent_same_key": True},
    }
    (out / "contracts.json").write_text(json.dumps(report, indent=2) + "\n")
    print(
        f"12 contract groups passed ({len(checks)} public queries plus authorization and lifecycle drills)"
    )


if __name__ == "__main__":
    asyncio.run(main())
