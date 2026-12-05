"""A bounded policy-answer workflow using the shared balanced retrieval kernel."""

import os
import time
from contextvars import ContextVar

import httpx
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from app.core.rag.config import RetrievalConfig
from app.core.rag.kernel import KernelRequest, RetrievalKernel
from app.core.rag.models import RetrievalScope
from app.core.rag.pass_service import RetrievalPassService
from app.core.rag.tiers import TIERS
from app.db.async_session import get_session_factory
from app.providers.keyword_search.elasticsearch import ElasticsearchKeywordSearchProvider
from app.providers.vectorstores.pgvector import PgVectorStore
from app.services.rag_service import RagService

from . import runtime
from .dates import travel_window as travel_window  # noqa: PLC0414 -- public calendar helper
from .rules import select_rule
from .storage import (
    TENANT,
    effective_bounds,
    libraries,
    one,
    rows,
    sections,
    transaction,
    validate_inputs,
)

evaluation_retrieval_mode = ContextVar("evaluation_retrieval_mode", default="hybrid")


async def ambiguity(db, subject, start, end, question):
    if start == end:
        return False
    records = await rows(
        db,
        """SELECT s.rule FROM policy.revision r JOIN policy.library l USING(kb_id)
        JOIN policy.membership m USING(group_name) JOIN policy.section s ON s.revision_id=r.id
        WHERE m.subject=%s AND r.state='published' AND s.rule IS NOT NULL
          AND (r.audience='全员' OR EXISTS(SELECT 1 FROM policy.membership a WHERE a.subject=m.subject AND a.group_name='hr'))
          AND ((r.effective_from>%s AND r.effective_from<=%s) OR (r.effective_until>%s AND r.effective_until<=%s))""",
        (subject, start, end, start, end),
    )
    return any(any(term in question for term in row["rule"]["terms"]) for row in records)


class QueryEmbedding:
    def __init__(self, subject, kbs):
        self.subject, self.kbs = subject, set(kbs)

    async def embed_query(self, query):
        async with transaction() as db:
            await one(
                db,
                "SELECT subject FROM policy.employee WHERE subject=%s FOR SHARE",
                (self.subject,),
            )
            await rows(
                db,
                "SELECT kb_id FROM policy.library WHERE kb_id=ANY(%s) FOR SHARE",
                (list(self.kbs),),
            )
            allowed = {k["kb_id"]: k for k in await libraries(db, self.subject)}
            if not self.kbs <= allowed.keys():
                raise HTTPException(403)
            for k in self.kbs:
                runtime.approve(allowed[k], runtime.embedding_endpoint())
            async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
                if runtime.handbook_demo():
                    query = "Represent this sentence for searching relevant passages: " + query
                return (await runtime.embed([query], client))[0]


class PolicyPass(RetrievalPassService):
    """An index hit nominates an ID. PG supplies the text, status, and permissions."""

    def __init__(self, subject, day, versions, revision_ids):
        self.revision_ids = revision_ids
        super().__init__(
            embedding_provider=QueryEmbedding(subject, versions),
            vector_store=PgVectorStore(
                session_factory=get_session_factory(),
                document_ids=revision_ids,
                exact=runtime.handbook_demo(),
            ),
        )
        self.subject, self.day = subject, day

    def build_keyword_search_provider(self):
        english = runtime.handbook_demo()
        return ElasticsearchKeywordSearchProvider(
            document_ids=self.revision_ids,
            english=english,
            minimum_should_match=os.getenv("HANDBOOK_BM25_MIN_MATCH", "1") if english else None,
        )

    async def retrieve_multi_kb(self, **kwargs):
        hits, metadata = await super().retrieve_multi_kb(**kwargs)
        async with transaction() as db:
            canonical = await sections(
                db, self.subject, self.day, chunk_ids=[h.chunk_id for h in hits]
            )
        by_id = {item["chunk_id"]: item for item in canonical}
        from app.core.rag.candidate import Candidate

        safe = []
        for hit in hits:
            row = by_id.get(hit.chunk_id)
            if row:
                safe.append(
                    Candidate(
                        chunk_id=hit.chunk_id,
                        kb_id=row["kb_id"],
                        document_id=row["revision_id"],
                        title=row["title"],
                        content=row["content"],
                        section_id=row["section_id"],
                        score=hit.score,
                    )
                )
        return safe, metadata


async def retrieve(subject, day, query, *, config=None, timings=None):
    async with transaction() as db:
        allowed = await libraries(db, subject)
        revs = await rows(
            db,
            """SELECT r.id FROM policy.revision r JOIN policy.library l USING(kb_id)
              JOIN policy.membership m USING(group_name) WHERE m.subject=%s AND r.state='published'
              AND r.effective_from<=%s AND (r.effective_until IS NULL OR r.effective_until>%s)
              AND (r.audience='全员' OR EXISTS(SELECT 1 FROM policy.membership a WHERE a.subject=m.subject AND a.group_name='hr'))""",
            (subject, *effective_bounds(day)),
        )
    if not allowed or not revs:
        return [], False
    if any(
        runtime.embedding_endpoint() not in kb["destinations"].get("embedding", [])
        for kb in allowed
    ):
        raise HTTPException(403)
    versions = {k["kb_id"]: k["active_index_version"] for k in allowed}
    scope = RetrievalScope(
        TENANT,
        tuple(versions),
        index_versions=versions,
        schema_versions={k: "v1" for k in versions},
    )
    # The pilot's approved retrieval endpoint is local. Never invoke a legacy remote reranker.
    from dataclasses import replace

    if config is None:
        config = replace(
            RetrievalConfig.from_tier(TIERS["balanced"]), rerank="off", mode=evaluation_retrieval_mode.get()
        )
    result = await RetrievalKernel(
        pass_service=PolicyPass(subject, day, versions, [r["id"] for r in revs])
    ).run(
        KernelRequest(
            scope=scope,
            config=config,
            plan=RagService._single_query_plan(query),
            query=query,
            max_rounds=1,
            expand_context=False,
            graph_injection=False,
        )
    )
    if not result.passes or result.passes[0].error:
        raise HTTPException(503, "检索服务暂不可用")
    if timings is not None:
        timings.update({k:v for k,v in result.passes[0].retrieval_metadata.items() if k.endswith("_ms") and v is not None})
    ids = [c.chunk_id for c in result.passes[0].retrieved_chunks]
    async with transaction() as db:
        evidence = await sections(db, subject, day, chunk_ids=ids)
    by_id = {e["chunk_id"]: e for e in evidence}
    return [by_id[i] for i in ids if i in by_id], result.passes[0].degraded


async def resolve_reference(subject, day, code, facts):
    async with transaction() as db:
        candidates = await sections(db, subject, day, policy_code=code)
    matches = {}
    for row in candidates:
        rule = row["rule"]
        if all(
            not rule.get(key) or rule[key] == facts.get(key)
            for key in ("region", "grade", "qualification")
        ):
            matches[(row["revision_id"], row["section_id"])] = row
    return list(matches.values())


def evidence_span(row, selected):
    body = row["content"]
    quote = row["rule"]["quote"] if selected and row.get("rule") else body
    start = body.index(quote)
    return {
        "revision": row["revision_id"],
        "section": row["section_id"],
        "start": start,
        "end": start + len(quote),
    }


def output(kind, text, citations=()):
    return {
        "kind": kind,
        "answer": text,
        "citations": [
            {
                "revision": r["revision_id"],
                "section": r["section_id"],
                **evidence_span(r, True),
                "title": r["title"],
                "effective_from": r["effective_from"].isoformat(),
                "page_url": f"/policies/{r['revision_id']}/sections/{r['section_id']}",
                "url": f"/api/revisions/{r['revision_id']}/{r['section_id']}",
            }
            for r in citations
        ],
    }


async def run_answer(job, lease, *, max_rounds=2):
    subject, day, question, grade = (
        job["owner_id"],
        job["travel_date"],
        job["question"],
        job["grade"],
    )
    seen = set(job["inputs"])
    reference_lookups = 0
    started = time.perf_counter()

    async def guard(evidence=(), stage=None):
        async with transaction() as db:
            current = await one(
                db, "SELECT lease,state FROM policy.job WHERE id=%s FOR UPDATE", (job["id"],)
            )
            if not current or current["lease"] != lease or current["state"] != "running":
                raise HTTPException(409)
            if not await libraries(db, subject):
                raise HTTPException(403)
            seen.update(r["revision_id"] for r in evidence)
            await validate_inputs(db, subject, day, seen)
            if stage:
                await db.execute(
                    "INSERT INTO policy.evidence_use(job_id,attempt,stage,endpoint,revisions,spans) VALUES(%s,%s,%s,%s,%s,%s)",
                    (
                        job["id"],
                        lease,
                        stage,
                        "local:selection",
                        sorted({r["revision_id"] for r in evidence}),
                        Jsonb([evidence_span(r, stage == "render") for r in evidence]),
                    ),
                )
            await db.execute(
                "UPDATE policy.job SET inputs=%s WHERE id=%s", (sorted(seen), job["id"])
            )

    await guard()
    facts = dict(job.get("facts") or {})
    if grade:
        facts["grade"] = grade

    retrieval_started = time.perf_counter()
    evidence, degraded = await retrieve(subject, day, " ".join([question, *facts.values()]))
    retrieval_ms = (time.perf_counter() - retrieval_started) * 1000
    await guard(evidence, "retrieval_selection")
    picked, clarification = select_rule(evidence, question, facts)
    if picked and any(term in question for term in ("例外", "特殊审批", "特批", "高风险", "超标", "超限", "超出标准", "超过标准")):
        code = picked[0]["rule"].get("reference")
        matches = []
        if code and max_rounds > 1:
            reference_lookups += 1
            matches = await resolve_reference(subject, day, code, facts)
            await guard(matches, "reference_selection")
        picked = picked + matches if len(matches) == 1 else []

    if clarification:
        answer = output("clarify", clarification)
    elif picked:
        await guard(picked, "render")
        answer = output("answered", "\n".join(row["rule"]["quote"] for row in picked), picked)
    else:
        answer = output("insufficient", "在当前可读的有效制度中没有找到完整依据。")
    await guard()
    answer["conditions"] = {**facts, "business_date": str(day)}
    answer["metrics"] = {
        "model_calls": 0,
        "billed_model_calls": 0,
        "render_calls": int(answer["kind"] == "answered"),
        "reference_lookups": reference_lookups,
        "retrieval_degraded": degraded,
        "retrieval_ms": round(retrieval_ms, 1),
        "retrieval_rounds": 1,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    return answer
