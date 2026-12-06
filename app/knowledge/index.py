"""Build immutable generations, retry ES projection, and publish one verified pointer."""

import argparse
import asyncio
import json
import os
from hashlib import sha256
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.knowledge.storage import database_dsn, one, rows, transaction

from . import MODEL_REV

ES = (
    os.getenv("ELASTICSEARCH_URL", "http://127.0.0.1:18969").rstrip("/")
    + "/"
    + os.getenv("KNOWLEDGE_INDEX", "knowledge_sections")
)
ENCODER = os.getenv("KNOWLEDGE_ENCODER", "http://127.0.0.1:18870/embeddings")
DDL = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS policy;
CREATE TABLE IF NOT EXISTS policy.employee (
            subject text PRIMARY KEY, display_name text NOT NULL,
            active boolean NOT NULL DEFAULT true, publisher boolean NOT NULL DEFAULT false
        );
CREATE TABLE IF NOT EXISTS policy.service_key (
            digest text PRIMARY KEY, subject text NOT NULL REFERENCES policy.employee,
            scopes text[] NOT NULL
        );
CREATE TABLE IF NOT EXISTS policy.session (
            digest text PRIMARY KEY, subject text NOT NULL REFERENCES policy.employee,
            expires_at timestamptz NOT NULL
        );
CREATE TABLE IF NOT EXISTS policy.login (
            digest text PRIMARY KEY, verifier text NOT NULL, nonce text NOT NULL,
            expires_at timestamptz NOT NULL
        );
CREATE SCHEMA IF NOT EXISTS knowledge;
CREATE TABLE IF NOT EXISTS knowledge.state(singleton bool PRIMARY KEY CHECK(singleton), active text);
INSERT INTO knowledge.state(singleton,active) VALUES(true,NULL) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS knowledge.access(subject text NOT NULL REFERENCES policy.employee,
 library text NOT NULL, PRIMARY KEY(subject,library));
CREATE TABLE IF NOT EXISTS knowledge.withdrawn(document text PRIMARY KEY);
CREATE TABLE IF NOT EXISTS knowledge.document_acl(
 library text NOT NULL, document text NOT NULL, readers text[] NOT NULL,
 PRIMARY KEY(library,document));
CREATE TABLE IF NOT EXISTS knowledge.vector_cache(key text PRIMARY KEY, embedding vector(384) NOT NULL);
CREATE TABLE IF NOT EXISTS knowledge.chunk(generation text NOT NULL,id text NOT NULL,library text NOT NULL,
 document text NOT NULL, revision text NOT NULL, uri text NOT NULL,heading text NOT NULL,
 first_line int NOT NULL,last_line int NOT NULL,first_col int NOT NULL,
 body text NOT NULL,retrieval text NOT NULL, vector_key text NOT NULL REFERENCES knowledge.vector_cache,
 PRIMARY KEY(generation,id));
CREATE TABLE IF NOT EXISTS knowledge.outbox(generation text PRIMARY KEY, delivered boolean NOT NULL DEFAULT false);
ALTER TABLE knowledge.chunk ADD COLUMN IF NOT EXISTS context jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE knowledge.chunk ADD COLUMN IF NOT EXISTS locator jsonb;
ALTER TABLE knowledge.chunk ALTER COLUMN first_line DROP NOT NULL;
ALTER TABLE knowledge.chunk ALTER COLUMN last_line DROP NOT NULL;
ALTER TABLE knowledge.state ADD COLUMN IF NOT EXISTS pending text;
ALTER TABLE knowledge.outbox ADD COLUMN IF NOT EXISTS expected int;
CREATE TABLE IF NOT EXISTS knowledge.answer(id uuid PRIMARY KEY,subject text NOT NULL,
 inputs text[] NOT NULL,result jsonb NOT NULL);
"""


def digest(text):
    return sha256(text.encode()).hexdigest()


async def encode(client, texts):
    response = await client.post(ENCODER, json={"input": texts})
    response.raise_for_status()
    return [x["embedding"] for x in sorted(response.json()["data"], key=lambda x: x["index"])]


async def init():
    async with transaction() as db:
        await db.execute(DDL)
        for suffix, name, libraries in [
            ("1", "Employee", ["support"]),
            ("2", "Reviewer", ["engineering", "support"]),
            ("3", "Publisher", ["engineering", "support"]),
        ]:
            subject = "34000000-0000-4000-8000-00000000000" + suffix
            inserted = await one(
                db,
                """INSERT INTO policy.employee(subject,display_name) VALUES(%s,%s)
                ON CONFLICT DO NOTHING RETURNING subject""",
                (subject, name),
            )
            if inserted:
                for lib in libraries:
                    await db.execute("INSERT INTO knowledge.access VALUES(%s,%s)", (subject, lib))


async def publish(catalog):
    if not catalog:
        raise ValueError("An empty snapshot requires an explicit withdrawal")
    gen = digest(MODEL_REV + json.dumps(catalog, sort_keys=True))
    chunks, missing = [], {}
    identities = set()
    for d in catalog:
        document = d.get("document_id") or d["project"] + "/" + d["path"]
        identity = (d["library"], document)
        if identity in identities:
            raise ValueError(f"Multiple revisions for one active document: {identity}")
        identities.add(identity)
        for c in d["chunks"]:
            text = c["retrieval_text"]
            key = digest(MODEL_REV + "\0" + text)
            cid = digest(
                json.dumps(
                    [
                        d["library"],
                        document,
                        d["revision"],
                        c["first"],
                        c["last"],
                        c.get("first_col", 0),
                        c["text"],
                    ]
                    + ([c["locator"]] if c.get("locator") else [])
                )
            )
            chunks.append(
                (
                    gen,
                    cid,
                    d["library"],
                    document,
                    d["revision"],
                    d["uri"],
                    c["heading"],
                    c["first"],
                    c["last"],
                    c.get("first_col", 0),
                    c["text"],
                    text,
                    key,
                    Jsonb(c.get("context", [])),
                    Jsonb(c["locator"]) if c.get("locator") else None,
                )
            )
            missing[key] = text
    async with transaction() as db:
        existing = await rows(
            db, "SELECT key FROM knowledge.vector_cache WHERE key=ANY(%s)", (list(missing),)
        )
        for item in existing:
            del missing[item["key"]]
    async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
        pairs = list(missing.items())
        for start in range(0, len(pairs), 24):
            batch = pairs[start : start + 24]
            vectors = await encode(client, [t for _, t in batch])
            async with transaction() as db, db.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO knowledge.vector_cache VALUES(%s,%s::vector) ON CONFLICT DO NOTHING",
                    [(key, str(v)) for (key, _), v in zip(batch, vectors, strict=True)],
                )
        async with transaction() as db:
            async with db.cursor() as cur:
                await cur.executemany(
                    """INSERT INTO knowledge.chunk (generation,id,library,document,revision,uri,heading,
                    first_line,last_line,first_col,body,retrieval,vector_key,context,locator) VALUES(
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    chunks,
                )
            await db.execute(
                "INSERT INTO knowledge.outbox(generation) VALUES(%s) ON CONFLICT DO NOTHING", (gen,)
            )
            if len({r[1] for r in chunks}) != len(chunks):
                raise ValueError("Duplicate chunk IDs")
            await db.execute(
                "UPDATE knowledge.outbox SET expected=%s,delivered=false WHERE generation=%s",
                (len(chunks), gen),
            )
            await db.execute("UPDATE knowledge.state SET pending=%s WHERE singleton", (gen,))
        await project(client, gen, len(chunks))
    print(json.dumps({"generation": gen, "chunks": len(chunks), "encoded": len(missing)}))


def projection_url(generation):
    # A term filter alone leaves inactive generations in BM25's corpus statistics.
    return f"{ES}_{generation}"


async def project(client, gen, count):
    destination = projection_url(gen)
    if (await client.head(destination)).status_code == 404:
        resp = await client.put(
            destination,
            json={
                "settings": {"number_of_shards": 1, "number_of_replicas": 0},
                "mappings": {
                    "properties": {
                        "library": {"type": "keyword"},
                        "generation": {"type": "keyword"},
                        "doc": {"type": "keyword"},
                        "chunk": {"type": "keyword"},
                        "hash": {"type": "keyword"},
                        "body": {"type": "text", "analyzer": "english"},
                    }
                },
            },
        )
        resp.raise_for_status()
    # Replaying a committed outbox generation after interruption is idempotent.
    async with transaction() as db:
        projected = await rows(
            db,
            "SELECT id,library,document,retrieval FROM knowledge.chunk WHERE generation=%s",
            (gen,),
        )
    for start in range(0, len(projected), 128):
        batch = projected[start : start + 128]
        payload = []
        for row in batch:
            payload.extend(
                [
                    json.dumps({"update": {"_id": gen + "-" + row["id"]}}),
                    json.dumps(
                        {
                            "doc_as_upsert": True,
                            "detect_noop": True,
                            "doc": {
                                "generation": gen,
                                "library": row["library"],
                                "doc": row["document"],
                                "chunk": row["id"],
                                "hash": digest(row["retrieval"]),
                                "body": row["retrieval"],
                            },
                        }
                    ),
                ]
            )
        resp = await client.post(
            destination + "/_bulk",
            content="\n".join(payload) + "\n",
            headers={"Content-Type": "application/x-ndjson"},
        )
        resp.raise_for_status()
        if resp.json()["errors"]:
            raise RuntimeError("Search projection failed; old generation remains active")
    resp = await client.post(destination + "/_refresh")
    resp.raise_for_status()
    inventory = await client.get(destination + "/_count")
    inventory.raise_for_status()
    if inventory.json()["count"] != count:
        raise RuntimeError("Search projection cardinality mismatch")
    expected = {r["id"]: r for r in projected}
    if len(projected) != count:
        raise RuntimeError("Catalog and database disagree")
    for start in range(0, len(projected), 128):
        ids = [gen + "-" + r["id"] for r in projected[start : start + 128]]
        resp = await client.post(destination + "/_mget", json={"ids": ids})
        resp.raise_for_status()
        docs = resp.json()["docs"]
        if len(docs) != len(ids):
            raise RuntimeError("Incomplete search index response")
        for cid, item in zip(ids, docs, strict=True):
            src = item.get("_source", {})
            if (
                not item.get("found")
                or item.get("_id") != cid
                or src.get("generation") != gen
                or cid != gen + "-" + src.get("chunk", "")
                or src.get("chunk") not in expected
                or src.get("doc") != expected[src["chunk"]]["document"]
                or src.get("library") != expected[src["chunk"]]["library"]
                or src.get("hash") != digest(expected[src["chunk"]]["retrieval"])
                or digest(src.get("body", "")) != src.get("hash")
            ):
                raise RuntimeError("Incomplete search index")
    async with transaction() as db:
        from .permissions import carry_restrictions

        state = await one(
            db, "SELECT active FROM knowledge.state WHERE pending=%s FOR UPDATE", (gen,)
        )
        if state is None:
            return
        await carry_restrictions(db, state["active"], gen)
        await db.execute("UPDATE knowledge.outbox SET delivered=true WHERE generation=%s", (gen,))
        await db.execute(
            "UPDATE knowledge.state SET active=%s,pending=NULL WHERE pending=%s", (gen, gen)
        )


async def drain(db):
    pending = await one(
        db,
        "SELECT o.generation,o.expected FROM knowledge.outbox o JOIN knowledge.state s ON o.generation=s.pending",
    )
    if pending:
        async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
            await project(client, pending["generation"], pending["expected"])
    return pending


async def main():
    p = argparse.ArgumentParser()
    p.add_argument(
        "action",
        choices=[
            "init",
            "import",
            "drain",
            "worker",
            "withdraw",
            "restore",
            "grant",
            "revoke",
            "restrict",
            "inherit",
        ],
    )
    p.add_argument("args", nargs="*")
    a = p.parse_args()
    if a.action in ("restrict", "inherit"):
        from .permissions import set_readers

        library, document, *readers = a.args
        if a.action == "inherit" and readers:
            p.error("inherit takes only a library and document")
        return await set_readers(library, document, readers if a.action == "restrict" else None)
    if a.action == "init":
        return await init()
    if a.action in ("import", "drain", "worker"):
        catalog = Path(a.args[0]) if a.args else Path(os.environ["KNOWLEDGE_DATA"]) / "catalog.json"
        dsn = database_dsn()
        async with await psycopg.AsyncConnection.connect(
            dsn, autocommit=True, row_factory=dict_row
        ) as guard:
            if a.action != "worker":
                await guard.execute("SELECT pg_advisory_lock(738991)")
                if a.action == "drain":
                    print(json.dumps(await drain(guard)))
                    return
                return await publish(json.loads(catalog.read_text()))
            while True:
                if (await one(guard, "SELECT pg_try_advisory_lock(738991) AS acquired"))[
                    "acquired"
                ]:
                    try:
                        await drain(guard)
                    except (httpx.HTTPError, RuntimeError) as exc:
                        print(f"Projection retry: {type(exc).__name__}", flush=True)
                    finally:
                        await guard.execute("SELECT pg_advisory_unlock(738991)")
                await asyncio.sleep(5)
    async with transaction() as db:
        await db.execute("SELECT 1 FROM knowledge.state FOR UPDATE")
        if a.action in ("withdraw", "restore"):
            (doc,) = a.args
            sql = (
                "INSERT INTO knowledge.withdrawn VALUES(%s) ON CONFLICT DO NOTHING"
                if a.action == "withdraw"
                else "DELETE FROM knowledge.withdrawn WHERE document=%s"
            )
            await db.execute(sql, (doc,))
        else:
            sub, library = a.args
            sql = (
                "INSERT INTO knowledge.access VALUES(%s,%s) ON CONFLICT DO NOTHING"
                if a.action == "grant"
                else "DELETE FROM knowledge.access WHERE subject=%s AND library=%s"
            )
            await db.execute(sql, (sub, library))


if __name__ == "__main__":
    asyncio.run(main())
