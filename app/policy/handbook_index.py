"""Build a heading-aware projection, then switch the dedicated library atomically."""

import asyncio
import os
import uuid

import httpx

from app.core.config import settings
from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider

from . import runtime
from .handbook_seed import KB, validate_store
from .storage import TENANT, one, rows, transaction

VERSION = (
    "en-bounded512-bge-v1" if os.getenv("HANDBOOK_LAYOUT") == "bounded" else "en-heading-bge-v1"
)


async def build():
    validate_store()
    provider = ElasticsearchKeywordSearchProvider(english=True)
    async with transaction() as db, httpx.AsyncClient(trust_env=False, timeout=120) as client:
        await db.execute("SELECT pg_advisory_xact_lock(667211)")
        kb = await one(
            db, "SELECT active_index_version FROM knowledge_bases WHERE id=%s FOR UPDATE", (KB,)
        )
        if kb["active_index_version"] == VERSION:
            return
        source = await rows(
            db,
            """SELECT c.*,s.heading FROM chunks c JOIN policy.section s ON s.revision_id=c.document_id AND s.section_id=c.section_id
            WHERE c.tenant_id=%s AND c.kb_id=%s AND c.index_version=%s ORDER BY c.id""",
            (TENANT, KB, kb["active_index_version"]),
        )
        if not source:
            raise RuntimeError("Empty source generation")
        for i in range(0, len(source), 24):
            batch = source[i : i + 24]
            texts = [
                "\n".join(
                    x
                    for x in (
                        r["title"],
                        r["heading"].rsplit(" [L", 1)[0],
                        r["metadata"].get("prefix"),
                        r["content"],
                    )
                    if x
                )
                for r in batch
            ]
            vectors = await runtime.embed(texts, client)
            projection = []
            for r, t, v in zip(batch, texts, vectors, strict=True):
                cid = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL, r["document_id"] + "/" + r["section_id"] + "/" + VERSION
                    )
                )
                await db.execute(
                    """INSERT INTO chunks(id,tenant_id,kb_id,document_id,title,content,metadata,embedding,created_at,index_version,retrieval_text,section_id,order_index,schema_version)
                    SELECT %s,tenant_id,kb_id,document_id,title,content,metadata,%s::vector,now(),%s,%s,section_id,order_index,schema_version FROM chunks WHERE id=%s
                    ON CONFLICT(id) DO NOTHING""",
                    (cid, str(v), VERSION, t, r["id"]),
                )
                projection.append(dict(r, chunk_id=cid, index_version=VERSION, retrieval_text=t))
            await provider.add_chunks(projection)
        await provider.refresh()
        count = await client.post(
            settings.elasticsearch_url + "/" + settings.elasticsearch_index + "/_count",
            json={
                "query": {
                    "bool": {
                        "filter": [
                            {"term": {"kb_id": KB}},
                            {"term": {"tenant_id": TENANT}},
                            {"term": {"index_version": VERSION}},
                        ]
                    }
                }
            },
        )
        count.raise_for_status()
        pg_count = await one(
            db,
            "SELECT count(*) AS n FROM chunks WHERE tenant_id=%s AND kb_id=%s AND index_version=%s",
            (TENANT, KB, VERSION),
        )
        if pg_count["n"] != len(source) or count.json()["count"] != len(source):
            raise RuntimeError("Incomplete staged search projection")
        await db.execute(
            "UPDATE knowledge_bases SET active_index_version=%s WHERE id=%s", (VERSION, KB)
        )
    print(VERSION, len(source))


if __name__ == "__main__":
    asyncio.run(build())
