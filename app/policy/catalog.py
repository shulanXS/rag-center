"""Create immutable drafts, project them to search, and serialize publication per policy."""

import hashlib
import json
import math
import re
from datetime import date
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.config import settings
from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider

from . import runtime
from .storage import TENANT, libraries, one, rows, transaction

LOCAL = "local:fixture"


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")
    heading: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=8000)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kb_id: str
    policy_code: str = Field(pattern=r"^[A-Za-z0-9_-]{1,60}$")
    title: str = Field(min_length=1, max_length=200)
    audience: Literal["全员", "HR"]
    source: str = Field(min_length=1, max_length=500)
    start: date
    end: date | None = None
    sections: list[Section] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def check_dates(self):
        if self.end and self.end <= self.start:
            raise ValueError("end must be after start")
        return self


def embedding(text):
    """Deterministic synthetic embedding for fixtures, never a model-quality benchmark."""
    features = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text.lower())
    vector = [0.0] * settings.embedding_dimensions
    for term in features or ["unknown"]:
        index = int.from_bytes(hashlib.sha256(term.encode()).digest()[:4], "big") % len(vector)
        vector[index] += 1
    norm = math.sqrt(sum(v * v for v in vector))
    return [v / norm for v in vector]


class FixtureEmbedding:
    async def embed_query(self, query):
        return embedding(query)


async def can_manage(db, subject, kb):
    actor = await one(
        db, "SELECT publisher FROM policy.employee WHERE subject=%s AND active", (subject,)
    )
    allowed = {item["kb_id"]: item for item in await libraries(db, subject)}
    if not actor or not actor["publisher"] or kb not in allowed:
        raise HTTPException(403)
    return allowed[kb]


async def draft(db, subject, spec, *, key=None, original=None):
    library = await can_manage(db, subject, spec.kb_id)
    await one(db, "SELECT kb_id FROM policy.library WHERE kb_id=%s FOR SHARE", (spec.kb_id,))
    await one(db, "SELECT subject FROM policy.employee WHERE subject=%s FOR SHARE", (subject,))
    library = await can_manage(db, subject, spec.kb_id)
    runtime.approve(library, runtime.embedding_endpoint())
    data = spec.model_dump(mode="json")
    fingerprint = hashlib.sha256(
        json.dumps(
            [
                "v1",
                data,
                original[0] if original else None,
                hashlib.sha256(original[1]).hexdigest() if original else None,
            ],
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    if key is not None and (not key.strip() or len(key) > 180):
        raise HTTPException(422)
    key = key or fingerprint
    await db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (json.dumps([spec.kb_id, subject, key]),),
    )
    receipt = await one(
        db,
        "SELECT * FROM policy.import_receipt WHERE kb_id=%s AND actor=%s AND key=%s",
        (spec.kb_id, subject, key),
    )
    if receipt:
        if receipt["fingerprint"] != fingerprint:
            raise HTTPException(409, "幂等键对应不同的导入内容")
        return receipt["revision_id"]
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        vectors = await runtime.embed([s.text for s in spec.sections], client)
    if len(vectors) != len(spec.sections):
        raise HTTPException(502)

    rid = str(uuid4())
    await db.execute(
        """INSERT INTO documents(id,tenant_id,kb_id,title,content,source_type,status,created_at,updated_at)
           VALUES(%s,%s,%s,%s,%s,'markdown',2,now(),now())""",
        (rid, TENANT, spec.kb_id, spec.title, "\n\n".join(s.text for s in spec.sections)),
    )
    await db.execute(
        """INSERT INTO policy.revision(id,kb_id,policy_code,audience,owner_id,source,
                        effective_from,effective_until) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            rid,
            spec.kb_id,
            spec.policy_code,
            spec.audience,
            subject,
            spec.source,
            spec.start,
            spec.end,
        ),
    )
    for i, section in enumerate(spec.sections, 1):
        await db.execute(
            "INSERT INTO policy.section VALUES(%s,%s,%s,%s,%s)",
            (rid, str(i), section.heading, section.text, i),
        )
        await db.execute(
            """INSERT INTO chunks(id,tenant_id,kb_id,document_id,title,content,embedding,
          index_version,schema_version,section_id,order_index,metadata,created_at)
          VALUES(%s,%s,%s,%s,%s,%s,%s::vector,%s,'v1',%s,%s,%s,now())""",
            (
                str(uuid4()),
                TENANT,
                spec.kb_id,
                rid,
                spec.title,
                section.text,
                str(vectors[i - 1]),
                library["active_index_version"],
                str(i),
                i,
                Jsonb({"heading": section.heading}),
            ),
        )
    await db.execute(
        "INSERT INTO policy.import_receipt VALUES (%s,%s,%s,%s,%s)",
        (spec.kb_id, subject, key, fingerprint, rid),
    )
    if original:
        await db.execute(
            "INSERT INTO policy.original VALUES(%s,%s,%s,%s)",
            (
                rid,
                original[0],
                hashlib.sha256(original[1]).hexdigest(),
                original[1] if runtime.demo() else runtime.original_cipher().encrypt(original[1]),
            ),
        )
    return rid


async def transition(db, subject, rid, action):
    row = await one(db, "SELECT * FROM policy.revision WHERE id=%s FOR UPDATE", (rid,))
    if not row:
        raise HTTPException(404)
    await can_manage(db, subject, row["kb_id"])
    if action == "withdraw":
        await db.execute(
            "UPDATE policy.revision SET state='withdrawn',projection_requested_at=now(),projected_at=NULL WHERE id=%s",
            (rid,),
        )
        await audit_change(db, subject, rid, "withdraw")
        return
    if row["state"] != "draft" or not row["reviewed_by"] or not row["projected_at"]:
        raise HTTPException(409, "草稿索引尚未就绪或修订已关闭")
    key = "|".join([row["kb_id"], row["policy_code"], row["audience"]])
    await db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
    existing = await one(
        db,
        """SELECT id FROM policy.revision WHERE kb_id=%s AND policy_code=%s
        AND audience=%s AND state='published' AND daterange(effective_from,effective_until,'[)')
        && daterange(%s::date,%s::date,'[)') LIMIT 1""",
        (
            row["kb_id"],
            row["policy_code"],
            row["audience"],
            row["effective_from"],
            row["effective_until"],
        ),
    )
    if existing:
        raise HTTPException(409, "生效区间冲突")
    await db.execute("UPDATE policy.revision SET state='published' WHERE id=%s", (rid,))
    await audit_change(db, subject, rid, "publish")


async def project_one(provider=None):
    if provider is None:
        provider = ElasticsearchKeywordSearchProvider()
    async with transaction() as db:
        # A maintenance session may pause only this projection pipeline.
        lock = await one(db, "SELECT pg_try_advisory_xact_lock_shared(8539634) AS acquired")
        if not lock["acquired"]:
            return False
        revision = await one(
            db,
            """SELECT * FROM policy.revision WHERE projected_at IS NULL
                    ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1""",
        )
        if not revision:
            return False
        if revision["state"] == "withdrawn":
            await provider.delete_by_document_id(revision["id"])
        else:
            chunks = await rows(
                db,
                """SELECT id AS chunk_id,tenant_id,kb_id,document_id,title,content,
                     index_version,schema_version,section_id,order_index,metadata
                     FROM chunks WHERE document_id=%s AND kb_id=%s AND tenant_id=%s""",
                (revision["id"], revision["kb_id"], TENANT),
            )
            await provider.add_chunks(chunks)
        await provider.refresh()
        await db.execute(
            "UPDATE policy.revision SET projected_at=now() WHERE id=%s", (revision["id"],)
        )
        return True


async def audit_change(db, actor, rid, action, previous=None, previous_end=None, day=None):
    await db.execute(
        "INSERT INTO policy.publication_event(revision_id,actor,action,previous_id,previous_end,effective_date) VALUES(%s,%s,%s,%s,%s,%s)",
        (rid, actor, action, previous, previous_end, day),
    )


async def review(db, actor, rid, rules):
    rev = await one(db, "SELECT * FROM policy.revision WHERE id=%s FOR UPDATE", (rid,))
    if not rev:
        raise HTTPException(404)
    await can_manage(db, actor, rev["kb_id"])
    if rev["state"] != "draft":
        raise HTTPException(409)
    sections = await rows(
        db, "SELECT section_id,body FROM policy.section WHERE revision_id=%s", (rid,)
    )
    if set(rules) != {s["section_id"] for s in sections}:
        raise HTTPException(422, "请逐节核对")
    for s in sections:
        rule = rules[s["section_id"]]
        if rule is not None:
            try:
                rule.span(s["body"])
            except ValueError:
                raise HTTPException(422, "引用必须在对应章节中唯一定位") from None
        await db.execute(
            "UPDATE policy.section SET rule=%s WHERE revision_id=%s AND section_id=%s",
            (Jsonb(rule.model_dump()) if rule else None, rid, s["section_id"]),
        )
    await db.execute("UPDATE policy.revision SET reviewed_by=%s WHERE id=%s", (actor, rid))
    await audit_change(db, actor, rid, "review")


async def supersede(db, actor, rid, previous, day):
    new = await one(db, "SELECT * FROM policy.revision WHERE id=%s FOR UPDATE", (rid,))
    if not new:
        raise HTTPException(404)
    await can_manage(db, actor, new["kb_id"])
    if new["state"] != "draft" or new["effective_from"] != day:
        raise HTTPException(409, "草稿生效日期或状态已变化")
    key = "|".join([new["kb_id"], new["policy_code"], new["audience"]])
    await db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
    old = await one(
        db,
        "SELECT * FROM policy.revision WHERE id=%s AND kb_id=%s AND policy_code=%s AND audience=%s AND state='published' FOR UPDATE",
        (previous, new["kb_id"], new["policy_code"], new["audience"]),
    )
    if (
        not old
        or not old["effective_from"] < day
        or (old["effective_until"] and old["effective_until"] <= day)
    ):
        raise HTTPException(409, "旧修订已更改")
    await db.execute("UPDATE policy.revision SET effective_until=%s WHERE id=%s", (day, previous))
    await transition(db, actor, rid, "publish")
    await audit_change(db, actor, rid, "supersede", previous, old["effective_until"], day)
