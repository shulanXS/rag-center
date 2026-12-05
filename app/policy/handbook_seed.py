"""Load the pinned handbook into the dedicated local English catalog."""

import asyncio
import hashlib
import json
import os
from datetime import date
from pathlib import Path

from psycopg.types.json import Jsonb

from app.core.config import settings
from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider
from scripts.handbook_data import MODEL_REV, REV, sections
from scripts.handbook_layout import read_prepared, store_names

from . import runtime
from .catalog import Draft, draft, project_one, review, transition
from .seed import ADMIN, EMPLOYEE, HR, IMPORTER
from .storage import TENANT, one, transaction

KB = "handbook-en"
GENERATOR = "http://127.0.0.1:11434/api/chat"
SNAPSHOT_DATE = date(2026, 12, 2)
UPSTREAM = f"https://gitlab.com/gitlab-com/content-sites/handbook/-/blob/{REV}/content/handbook/"


def validate_store():
    database, index = store_names(os.getenv("HANDBOOK_LAYOUT", "markdown"))
    if (
        not runtime.handbook_demo()
        or settings.database_url.split("@")[-1] != "127.0.0.1:18867/" + database
        or settings.elasticsearch_url.rstrip("/") != "http://127.0.0.1:18869"
        or settings.elasticsearch_index != index
    ):
        raise RuntimeError("The English seed requires the dedicated loopback pilot database.")


async def seed():
    validate_store()
    root = Path(os.environ["HANDBOOK_DATA"])
    bounded = None
    if os.getenv("HANDBOOK_LAYOUT") == "bounded":
        bounded = json.loads((root / "bounded-layout.json").read_text())
        if bounded["corpus"] != REV or bounded["model"] != MODEL_REV:
            raise ValueError("Token layout belongs to another corpus or encoder")
    manifest = json.loads((root / "sources.json").read_text())
    if manifest["commit"] != REV:
        raise ValueError("Unexpected source revision")
    async with transaction() as db:
        await db.execute("SELECT pg_advisory_xact_lock(667211)")
        dimension = await one(
            db,
            "SELECT format_type(atttypid,atttypmod) AS t FROM pg_attribute WHERE attrelid='chunks'::regclass AND attname='embedding'",
        )
        if dimension["t"] != "vector(384)":
            if await one(db, "SELECT id FROM chunks LIMIT 1"):
                raise RuntimeError("Refusing to change the dimension of a populated index.")
            await db.execute("ALTER TABLE chunks ALTER COLUMN embedding TYPE vector(384)")
        await db.execute(
            "INSERT INTO tenants(id,name,status,created_at) VALUES(%s,'Handbook','active',now()) ON CONFLICT DO NOTHING",
            (TENANT,),
        )
        for subject, name, publisher in (
            (EMPLOYEE, "Employee", False),
            (HR, "HR", False),
            (IMPORTER, "Publisher", True),
            (ADMIN, "Admin", True),
        ):
            await db.execute(
                "INSERT INTO policy.employee(subject,display_name,publisher) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                (subject, name, publisher),
            )
            await db.execute(
                "INSERT INTO policy.membership VALUES(%s,'staff') ON CONFLICT DO NOTHING",
                (subject,),
            )
        await db.execute(
            "INSERT INTO policy.membership VALUES(%s,'hr') ON CONFLICT DO NOTHING", (HR,)
        )
        await db.execute(
            "INSERT INTO knowledge_bases(id,tenant_id,name,settings,active_index_version,created_at,updated_at) VALUES(%s,%s,'English handbook','{}','v1',now(),now()) ON CONFLICT DO NOTHING",
            (KB, TENANT),
        )
        await db.execute(
            "INSERT INTO policy.library VALUES(%s,'staff',%s) ON CONFLICT DO NOTHING",
            (KB, Jsonb({"embedding": [runtime.embedding_endpoint()], "generation": [GENERATOR]})),
        )
    provider = ElasticsearchKeywordSearchProvider(english=True)
    await provider.ensure_index()
    rids = []
    for entry in manifest["pages"]:
        name = entry["file"]
        file = root / "source" / (name + ".md")
        if hashlib.sha256(file.read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError("Source checksum changed: " + name)
        if len(file.read_bytes()) < 300:  # Redirect stubs carry no source evidence.
            continue
        chunks = list(read_prepared(file, bounded["pages"][name]) if bounded else sections(file))
        for off in range(0, len(chunks), 40):
            part = chunks[off : off + 40]
            spec = Draft(
                kb_id=KB,
                policy_code="HB-" + hashlib.sha256(name.encode()).hexdigest()[:16] + "-" + str(off),
                title=name.removesuffix("/_index").replace("/", " / ").replace("-", " "),
                audience="全员",
                source=UPSTREAM + name + ".md",
                start=SNAPSHOT_DATE,
                sections=[
                    {
                        "heading": f"{s['heading'][:155]} [L{s['first']}-L{s['last']}]",
                        "text": s["text"],
                    }
                    for s in part
                ],
            )
            async with transaction() as db:
                rid = await draft(db, IMPORTER, spec)
                rec = await one(db, "SELECT state FROM policy.revision WHERE id=%s", (rid,))
                if rec["state"] == "draft":
                    await review(db, IMPORTER, rid, {str(i + 1): None for i in range(len(part))})
                    await db.execute(
                        """UPDATE chunks c SET metadata=jsonb_set(c.metadata,'{heading_path}',to_jsonb(s.heading))
                      FROM policy.section s WHERE s.revision_id=c.document_id AND s.section_id=c.section_id AND c.document_id=%s""",
                        (rid,),
                    )
                    if bounded:
                        for number, section in enumerate(part, 1):
                            metadata = {
                                k: section[k]
                                for k in ("prefix", "first_col", "last_col")
                                if k in section
                            }
                            await db.execute(
                                "UPDATE chunks SET metadata=metadata || %s WHERE document_id=%s AND section_id=%s",
                                (Jsonb(metadata), rid, str(number)),
                            )
                    rids.append(rid)
    while await project_one(provider):
        pass
    for rid in rids:
        async with transaction() as db:
            row = await one(db, "SELECT state FROM policy.revision WHERE id=%s FOR UPDATE", (rid,))
            if row["state"] == "draft":
                await transition(db, IMPORTER, rid, "publish")
    print("Published handbook snapshot", REV)


if __name__ == "__main__":
    asyncio.run(seed())
