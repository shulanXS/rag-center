"""Install the attributed English policy in the isolated demonstration catalog."""

import asyncio
import json
from datetime import date
from pathlib import Path

from . import runtime
from .catalog import Draft, draft, project_one, review, transition
from .hotel import POLICY_CODE
from .rules import Rule
from .seed import ADMIN, EMPLOYEE, HR, IMPORTER
from .storage import TENANT, one, transaction

LIBRARY = "hotel-staff"
SOURCE = Path(__file__).with_name("hotel_source.json")


async def seed():
    if not runtime.demo():
        raise RuntimeError("The example publisher and identities require the demo profile.")
    spec = json.loads(SOURCE.read_text())
    async with transaction() as db:
        if (await one(db, "SELECT current_database() AS name"))["name"] != "policy_pilot":
            raise RuntimeError("Expected the isolated policy_pilot database.")
        await db.execute("SELECT pg_advisory_xact_lock(379045820)")
        await db.execute(
            """INSERT INTO tenants(id,name,status,created_at)
            VALUES (%s,'Hotel policy pilot','active',now()) ON CONFLICT DO NOTHING""",
            (TENANT,),
        )
        for sid, name, publisher in (
            (EMPLOYEE, "Employee", False),
            (HR, "HR", False),
            (ADMIN, "Policy administrator", True),
            (IMPORTER, "Policy publisher", True),
        ):
            inserted = await one(
                db,
                """INSERT INTO policy.employee(subject,display_name,publisher)
                VALUES(%s,%s,%s) ON CONFLICT DO NOTHING RETURNING subject""",
                (sid, name, publisher),
            )
            if inserted:
                await db.execute("INSERT INTO policy.membership VALUES (%s,'staff')", (sid,))
        await db.execute(
            """INSERT INTO knowledge_bases(id,tenant_id,name,settings,active_index_version,created_at,updated_at)
            VALUES(%s,%s,'Employee travel policy','{}','v1',now(),now()) ON CONFLICT DO NOTHING""",
            (LIBRARY, TENANT),
        )
        await db.execute(
            """INSERT INTO policy.library(kb_id,group_name,destinations)
            VALUES(%s,'staff','{"embedding":["local:fixture"]}') ON CONFLICT DO NOTHING""",
            (LIBRARY,),
        )
        existing = await one(
            db,
            """SELECT id,state FROM policy.revision
            WHERE kb_id=%s AND owner_id=%s AND policy_code=%s ORDER BY created_at DESC LIMIT 1""",
            (LIBRARY, IMPORTER, POLICY_CODE),
        )
        if existing:
            if existing["state"] != "draft":
                return
            rid = existing["id"]
        else:
            rid = await draft(
                db,
                IMPORTER,
                Draft(
                    kb_id=LIBRARY,
                    policy_code=POLICY_CODE,
                    title=spec["title"],
                    audience="全员",
                    source=spec["source"],
                    start=date(2026, 12, 2),
                    sections=[
                        {"heading": s["heading"], "text": s["text"]} for s in spec["sections"]
                    ],
                ),
            )
        rules = {}
        for n, section in enumerate(spec["sections"], 1):
            numeric = (
                {"value": "300", "unit": "USD"} if section["key"] in ("limit", "exception") else {}
            )
            rules[str(n)] = Rule(
                topic="lodging",
                hotel_clause=section["key"],
                terms=["hotel"],
                quote=section["text"],
                **numeric,
            )
        await review(db, IMPORTER, rid, rules)
    from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider

    provider = ElasticsearchKeywordSearchProvider(index_name="hotel_policy_sections_en", english=True)
    await provider.ensure_index()
    while await project_one(provider):
        pass
    async with transaction() as db:
        await transition(db, IMPORTER, rid, "publish")


if __name__ == "__main__":
    asyncio.run(seed())
