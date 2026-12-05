"""Synthetic pilot data. Repeated startup preserves withdrawals and group changes."""

import asyncio
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider

from . import runtime
from .catalog import Draft, draft, project_one, transition
from .rules import suggest
from .storage import TENANT, one, transaction

EMPLOYEE, HR, ADMIN = [f"34000000-0000-4000-8000-00000000000{i}" for i in range(1, 4)]
IMPORTER = "fixture-catalog-owner"


async def seed():
    if not runtime.demo():
        raise RuntimeError("Seed requires demo profile")
    async with transaction() as db:
        if not (await one(db, "SELECT current_database() AS name"))["name"].startswith(
            "policy_pilot"
        ):
            raise RuntimeError("Use an isolated policy_pilot database for the synthetic seed")
        await db.execute("SELECT pg_advisory_xact_lock(8539633)")
        first = not await one(db, "SELECT 1 FROM policy.employee WHERE subject=%s", (IMPORTER,))
        if first:
            await db.execute(
                """INSERT INTO tenants(id,name,status,created_at)
                                VALUES (%s,'Synthetic enterprise','active',now())""",
                (TENANT,),
            )
            for sid, name, publisher in [
                (EMPLOYEE, "员工", False),
                (HR, "HR", False),
                (ADMIN, "知识管理员", True),
                (IMPORTER, "制度发布服务", True),
            ]:
                await db.execute(
                    "INSERT INTO policy.employee(subject,display_name,publisher) VALUES(%s,%s,%s)",
                    (sid, name, publisher),
                )
                await db.execute("INSERT INTO policy.membership VALUES(%s,'staff')", (sid,))
            for sid in [HR, IMPORTER]:
                await db.execute("INSERT INTO policy.membership VALUES(%s,'hr')", (sid,))
            for kb, name, group in [
                ("policy-public", "全员制度库", "staff"),
                ("policy-hr", "HR 例外库", "hr"),
            ]:
                await db.execute(
                    """INSERT INTO knowledge_bases(id,tenant_id,name,settings,active_index_version,created_at,updated_at)
                                 VALUES(%s,%s,%s,'{}','v1',now(),now())""",
                    (kb, TENANT, name),
                )
                await db.execute(
                    "INSERT INTO policy.library(kb_id,group_name,destinations) VALUES(%s,%s,jsonb_build_object('answer',ARRAY['local:fixture'],'embedding',ARRAY['local:fixture'],'evaluation',ARRAY['local:fixture']))",
                    (kb, group),
                )
            next_month = (
                datetime.now(ZoneInfo("Asia/Shanghai")).date().replace(day=28) + timedelta(days=4)
            ).replace(day=1)
            if boundary := os.getenv("POLICY_SEED_BOUNDARY"):
                next_month = date.fromisoformat(boundary)
                if next_month <= date(2020, 1, 1):
                    raise ValueError("The synthetic policy change must follow its first effective date")
            for start, end, base in [(date(2020, 1, 1), next_month, 500), (next_month, None, 650)]:
                await draft(
                    db,
                    IMPORTER,
                    Draft(
                        kb_id="policy-public",
                        policy_code="SH_LODGING",
                        title="上海差旅住宿标准",
                        audience="全员",
                        source="试点差旅手册",
                        start=start,
                        end=end,
                        sections=[
                            {
                                "heading": f"P{i} 住宿",
                                "text": f"上海 P{i} 住宿上限：{base + (i - 2) * 100} 元/晚。特殊审批关联制度：TRAVEL_EXCEPTION。",
                            }
                            for i in range(1, 4)
                        ],
                    ),
                )
            await draft(
                db,
                IMPORTER,
                Draft(
                    kb_id="policy-hr",
                    policy_code="TRAVEL_EXCEPTION",
                    title="住宿特殊审批",
                    audience="HR",
                    source="合成 HR 附录",
                    start=date(2020, 1, 1),
                    sections=[
                        {
                            "heading": "特殊审批",
                            "text": "上海 P2 住宿例外须由 HR 复核后提交财务审批。内部标记 HR-FIXTURE-741。",
                        }
                    ],
                ),
            )
            await db.execute(
                "UPDATE policy.employee SET manages_memberships=true WHERE subject=%s", (ADMIN,)
            )
        for code, title, body in [
            ("PAID_LEAVE", "带薪休假制度", "上海的正式员工每年享有 8 天带薪事假。"),
            ("TRAVEL_MEAL", "差旅餐费制度", "上海出差期间每人每天可报销餐费 80 元。"),
        ]:
            if not await one(
                db,
                "SELECT id FROM policy.revision WHERE owner_id=%s AND policy_code=%s",
                (IMPORTER, code),
            ):
                await draft(
                    db,
                    IMPORTER,
                    Draft(
                        kb_id="policy-public",
                        policy_code=code,
                        title=title,
                        audience="全员",
                        source="合成制度手册",
                        start=date(2020, 1, 1),
                        sections=[{"heading": title, "text": body}],
                    ),
                )
    await ElasticsearchKeywordSearchProvider().ensure_index()
    while await project_one():
        pass
    async with transaction() as db:
        # Recover seed-only drafts if a service stopped during first-time projection.
        from .storage import rows

        # Only the reserved synthetic owner and named demo policies are backfilled.
        for rev in await rows(
            db,
            "SELECT * FROM policy.revision WHERE owner_id=%s AND policy_code=ANY(%s) AND state IN ('draft','published') AND reviewed_by IS NULL",
            (IMPORTER, ["PAID_LEAVE", "TRAVEL_MEAL", "SH_LODGING", "TRAVEL_EXCEPTION"]),
        ):
            for sec in await rows(
                db, "SELECT section_id,body FROM policy.section WHERE revision_id=%s", (rev["id"],)
            ):
                rule = suggest(sec["body"])
                rule.region = "上海"
                if rev["policy_code"] == "TRAVEL_EXCEPTION":
                    rule.topic = "exception"
                    rule.terms = ["例外", "特殊审批"]
                if rev["policy_code"] == "PAID_LEAVE":
                    rule.qualification = "正式员工"
                if rev["policy_code"] == "TRAVEL_MEAL":
                    rule.terms = ["餐费"]
                from psycopg.types.json import Jsonb

                await db.execute(
                    "UPDATE policy.section SET rule=%s WHERE revision_id=%s AND section_id=%s",
                    (Jsonb(rule.model_dump()), rev["id"], sec["section_id"]),
                )
            await db.execute(
                "UPDATE policy.revision SET reviewed_by=%s WHERE id=%s", (IMPORTER, rev["id"])
            )
            if rev["state"] == "draft":
                await transition(db, IMPORTER, rev["id"], "publish")


if __name__ == "__main__":
    asyncio.run(seed())
