"""Exercise the public import, confirmation and replacement contracts on synthetic material."""

import asyncio
from datetime import timedelta
from uuid import uuid4

from .catalog import project_one
from .seed import EMPLOYEE
from .storage import one, rows, sections, transaction


async def run(admin, employee, day):
    code = "DRILL_" + uuid4().hex[:12]
    params = {
        "filename": "policy.md",
        "kb_id": "policy-public",
        "policy_code": code,
        "title": "演练制度",
        "audience": "全员",
        "source": "合成验收",
        "start": str(day),
    }

    async def create(body, key, start):
        q = {**params, "start": str(start)}
        headers = {"Idempotency-Key": key}
        raw = ("# 费用\n\n" + body).encode()
        response = admin.post("/admin/import", params=q, content=raw, headers=headers)
        response.raise_for_status()
        rid = response.json()["revision"]
        assert (
            admin.post("/admin/import", params=q, content=raw, headers=headers).json()["revision"]
            == rid
        )
        assert (
            admin.post("/admin/import", params=q, content=raw + b"!", headers=headers).status_code
            == 409
        )
        assert employee.get(f"/api/originals/{rid}").status_code == 404
        data = admin.get("/admin/revisions/" + rid).json()
        rules = data["suggestions"]
        rules["1"].update(terms=[code], region="上海", topic="expense")
        admin.post(f"/admin/revisions/{rid}/review", json=rules).raise_for_status()
        for _ in range(80):
            await project_one()
            async with transaction() as db:
                if (await one(db, "SELECT projected_at FROM policy.revision WHERE id=%s", (rid,)))[
                    "projected_at"
                ]:
                    break
        return rid

    tomorrow = day + timedelta(days=1)
    old = await create("上海出差可报销 60 元。", code + "-old", day)
    admin.post(f"/admin/revisions/{old}/publish").raise_for_status()
    assert employee.get(f"/api/originals/{old}").content.startswith("# 费用".encode())
    new = await create("上海出差可报销 80 元。", code + "-new", tomorrow)
    other = await create("上海出差可报销 90 元。", code + "-other", tomorrow)
    payload = {"previous_revision": old, "effective_date": str(tomorrow)}
    results = await asyncio.gather(
        *(
            asyncio.to_thread(admin.post, f"/admin/revisions/{rid}/supersede", json=payload)
            for rid in (new, other)
        )
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = (new, other)[results[0].status_code != 200]
    async with transaction() as db:
        assert [
            r["revision_id"]
            for r in await sections(db, EMPLOYEE, day, revision_ids=[old, new, other])
        ] == [old]
        assert [
            r["revision_id"]
            for r in await sections(db, EMPLOYEE, tomorrow, revision_ids=[old, new, other])
        ] == [winner]
        assert (
            len(
                await rows(
                    db,
                    "SELECT id FROM policy.publication_event WHERE previous_id=%s AND action='supersede'",
                    (old,),
                )
            )
            == 1
        )
    for rid in (old, new, other):
        admin.post(f"/admin/revisions/{rid}/withdraw").raise_for_status()
    assert employee.get(f"/api/originals/{old}").status_code == 404
    return [
        "import_retry_and_conflict",
        "reviewed_original_authorization",
        "concurrent_atomic_supersession",
    ]
