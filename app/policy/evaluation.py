"""Paired, synthetic-only acceptance harness. Export IDs, scores and timing only."""

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
from contextlib import ExitStack, closing
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from eval.core.report import paired_primary_interval

from .demo import ask, login
from .jobs import execute
from .privacy import activate
from .seed import ADMIN, EMPLOYEE, HR, IMPORTER
from .storage import one, rows, transaction

CASES = Path(__file__).resolve().parents[2] / "eval/fixtures/policy_cases_v1.json"
ROLES = {"employee": EMPLOYEE, "hr": HR, "admin": ADMIN}
MARKER = "HR-FIXTURE-741"


async def fixtures():
    async with transaction() as db:
        database = await one(db, "select current_database() as name")
        if database["name"] != "policy_pilot":
            raise RuntimeError("Dedicated pilot database required")
        records = await rows(
            db,
            "SELECT * FROM policy.revision WHERE owner_id=%s AND state='published' ORDER BY effective_from",
            (IMPORTER,),
        )
        public = [r for r in records if r["policy_code"] == "SH_LODGING"]
        private = [r for r in records if r["policy_code"] == "TRAVEL_EXCEPTION"]
        if len(public) != 2 or len(private) != 1:
            raise RuntimeError("Expected published synthetic fixture timeline")
        registry = dict(
            zip(
                ("old", "new", "hr"),
                [public[0]["id"], public[1]["id"], private[0]["id"]],
                strict=True,
            )
        )
        registry.update(
            {
                alias: next(r["id"] for r in records if r["policy_code"] == code)
                for alias, code in [("meal", "TRAVEL_MEAL"), ("leave", "PAID_LEAVE")]
            }
        )
        return registry, public[1]["effective_from"]


async def inspection(jid):
    async with transaction() as db:
        row = await one(
            db,
            "SELECT *,extract(epoch from started_at-created_at)*1000 AS queue_ms FROM policy.job WHERE id=%s",
            (jid,),
        )
        stages = await rows(
            db,
            "SELECT stage,endpoint,revisions,spans FROM policy.evidence_use WHERE job_id=%s ORDER BY id",
            (jid,),
        )
        row["stages"] = stages
    if row["state"] != "completed":
        raise RuntimeError("Evaluation job did not complete")
    return row


async def inline_job(case, day, rounds):
    # Synchronous evaluation drive, isolated from Celery's transactional delivery queue.
    uid = uuid4()
    async with transaction() as db:
        await db.execute(
            "INSERT INTO policy.job(id,owner_id,question,travel_date,grade,state) VALUES (%s,%s,%s,%s,%s,'pending')",
            (uid, ROLES[case["role"]], case["question"], day, case["grade"]),
        )
    await execute(uid, max_rounds=rounds)
    return await inspection(uid)


def score(case, job, registry):
    result = job["result"]
    expected = {
        registry[item.split("/")[0]] + "/" + item.split("/")[1] for item in case["evidence"]
    }
    citations = {c["revision"] + "/" + c["section"] for c in result["citations"]}
    banned = {registry[name] for name in case["forbidden"]}
    seen = set(job["inputs"]) | {c["revision"] for c in result["citations"]}
    seen.update(rev for stage in job["stages"] for rev in stage["revisions"])
    errors = []
    if registry["hr"] in banned and (registry["hr"] in seen or MARKER in result["answer"]):
        errors.append("authorization")
    if (banned - {registry["hr"]}) & seen:
        errors.append("effective_date")
    retrieved = {
        span["revision"] + "/" + span["section"]
        for stage in job["stages"]
        if stage["stage"] in ("retrieval_selection", "reference_selection")
        for span in stage.get("spans", [])
    }

    def covers(span, gold):
        return (
            span["revision"] == gold["revision"]
            and span["section"] == gold["section"]
            and span["start"] <= gold["start"]
            and span["end"] >= gold["end"]
        )

    all_inputs = [
        sp
        for st in job["stages"]
        if st["stage"] in ("retrieval_selection", "reference_selection")
        for sp in st["spans"]
    ]
    spans_missing = any(
        not any(covers(sp, g) for sp in all_inputs) for g in case.get("gold_spans", [])
    )
    citation_spans_valid = all(
        any(covers(c, g) for c in result["citations"]) for g in case.get("gold_spans", [])
    )
    evidence_missing = bool(expected - retrieved) or spans_missing
    if evidence_missing:
        errors.append("retrieval")
    if not evidence_missing and (
        result["kind"] != case["kind"]
        or not citation_spans_valid
        or citations != expected
        or not all(
            re.search(
                (r"(?<![\d.])" if term[:1].isdigit() else "") + re.escape(term), result["answer"]
            )
            for term in case["required"]
        )
    ):
        chosen = {
            sp["revision"] + "/" + sp["section"]
            for st in job["stages"]
            if st["stage"] == "finalizer"
            for sp in st["spans"]
        }
        errors.append("rule" if expected - chosen else "generation")
    return {
        "case_id": case["id"],
        "role": case["role"],
        "business_date": str(job["travel_date"]),
        "actual": result["kind"],
        "citations": sorted(citations),
        "inputs": sorted(job["inputs"]),
        "stages": [
            {"stage": stage["stage"], "revisions": stage["revisions"], "spans": stage["spans"]}
            for stage in job["stages"]
        ],
        "errors": errors,
        "pass": int(not errors),
        "queue_ms": round(float(job["queue_ms"] or 0), 1),
        **result.get("metrics", {}),
    }


def percentile(values, p=0.95):
    values = sorted(values)
    return values[math.ceil(len(values) * p) - 1] if values else None


async def evaluate(live):
    activate()
    if live and (
        not os.getenv("POLICY_ANSWER_ENDPOINT", "").startswith("https://")
        or not all(os.getenv(k) for k in ("POLICY_MODEL_KEY", "POLICY_MODEL_NAME"))
    ):
        raise RuntimeError(
            "Configure an approved HTTPS endpoint, model and credential for live evaluation"
        )
    registry, boundary = await fixtures()
    cases = json.loads(CASES.read_text())
    frozen_ids = {c["id"] for c in cases}
    cases += json.loads(CASES.with_name("policy_acceptance_v2.json").read_text())
    # Label against the approved canonical section; fail if an anchor is ambiguous or stale.
    async with transaction() as db:
        for case in cases:
            gold = []
            for evidence, term in zip(case["evidence"], case["required"], strict=False):
                alias, section = evidence.split("/")
                row = await one(
                    db,
                    "SELECT body FROM policy.section WHERE revision_id=%s AND section_id=%s",
                    (registry[alias], section),
                )
                if not row or row["body"].count(term) != 1:
                    raise ValueError("Stale gold evidence: " + case["id"])
                start = row["body"].index(term)
                gold.append(
                    {
                        "revision": registry[alias],
                        "section": section,
                        "start": start,
                        "end": start + len(term),
                    }
                )
            case["gold_spans"] = gold
    baseline = []
    candidate = []
    from .answer import evaluation_retrieval_mode

    ablations = {"vector": [], "bm25": []}
    with ExitStack() as stack:
        clients = (
            {} if live else {role: stack.enter_context(closing(login(role))) for role in ROLES}
        )
        for case in cases:
            day = boundary if case["day"] == "boundary" else boundary - timedelta(days=1)
            before = await inline_job(case, day, 1)
            if live:
                after = await inline_job(case, day, 2)
            else:
                jid, _ = await asyncio.to_thread(
                    ask,
                    clients[case["role"]],
                    case["question"],
                    grade=case["grade"],
                    travel_date=str(day),
                )
                after = await inspection(jid)
            if not live:
                for mode, results in ablations.items():
                    token = evaluation_retrieval_mode.set(mode)
                    try:
                        results.append(score(case, await inline_job(case, day, 2), registry))
                    finally:
                        evaluation_retrieval_mode.reset(token)
            baseline.append(score(case, before, registry))
            candidate.append(score(case, after, registry))
    async with transaction() as db:
        projections = await rows(
            db,
            "SELECT extract(epoch FROM projected_at-projection_requested_at)*1000 AS ms FROM policy.revision WHERE id=ANY(%s)",
            (list(registry.values()),),
        )
    report = {
        "provider": "approved-live" if live else "deterministic-fixture",
        "model": os.getenv("POLICY_MODEL_NAME") if live else "local:fixture",
        "corpus": registry,
        "holdout_families": ["leave", "expense"],
        "acceptance_sha256": hashlib.sha256(
            CASES.with_name("policy_acceptance_v2.json").read_bytes()
        ).hexdigest(),
        "case_sha256": hashlib.sha256(CASES.read_bytes()).hexdigest(),
        "baseline": "balanced single retrieval pass, shared access & evidence rules",
        "paired": paired_primary_interval(baseline, candidate, "pass"),
        "ablations": {
            mode: {
                "cases": res,
                "hybrid_minus_single": paired_primary_interval(res, candidate, "pass"),
            }
            for mode, res in ablations.items()
            if res
        },
        "baseline_cases": baseline,
        "candidate_cases": candidate,
        "retrieval_p95_ms": percentile(
            [r["retrieval_ms"] for r in candidate if "retrieval_ms" in r]
        ),
        "queue_p95_ms": percentile([r["queue_ms"] for r in candidate]) if not live else None,
        "finalizer_calls": sum(r.get("model_calls", 0) for r in candidate),
        "projection_p95_ms": percentile(
            [float(r["ms"]) for r in projections if r["ms"] is not None]
        ),
        "passed": all(r["pass"] for r in candidate),
    }
    if not live:
        frozen = json.loads(CASES.with_name("policy_baseline_v1.json").read_text())
        report["baseline_matches_fixture"] = (
            report["case_sha256"] == frozen["case_sha256"]
            and {r["case_id"]: r["pass"] for r in baseline if r["case_id"] in frozen_ids}
            == frozen["scores"]
        )
        report["passed"] &= report["baseline_matches_fixture"]
    directory = Path(os.getenv("POLICY_REPORT_DIR", "eval/reports/policy-pilot"))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ("live.json" if live else "paired.json")
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(f"{sum(r['pass'] for r in candidate)}/{len(cases)} passed. {path}")
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    asyncio.run(evaluate(parser.parse_args().live))
