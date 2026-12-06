"""Recompute paired release evidence from frozen outputs, with separate machine and human verdicts."""

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path
from statistics import median

from app.knowledge import service
from app.knowledge.storage import one, rows, transaction
from scripts.knowledge_cross_eval import SUBJECTS
from scripts.knowledge_cross_load import inspect_window
from scripts.knowledge_release_eval import (
    DEV,
    PROTOCOL,
    ROOT,
    TEST,
    effective_status,
    lines,
    read,
    write,
)


async def audit(out):
    fixture = read(TEST)
    owners = {q["id"]: q["actor"] for q in fixture["cases"]}
    logged = lines(out / "holdout.jsonl")
    checked = Counter()
    async with transaction() as db:
        active = await one(db, "SELECT active FROM knowledge.state WHERE singleton FOR SHARE")
        if active["active"] != read(PROTOCOL)["generation"]["holdout"]:
            raise ValueError("Audit requires the registered generation")
        for role, subject in SUBJECTS.items():
            allowed = await rows(db, "SELECT " + service.FIELDS + service.VISIBLE, (subject,))
            by_id = {r["id"]: r for r in allowed}
            original = {
                key: {c["evidence_id"]: c for _, c in service.evidence_lines([r], 10**8)}
                for key, r in by_id.items()
            }
            for row in logged:
                if owners[row["id"]] != role:
                    continue
                for field in ("ranks", "follow_ranks", "inputs"):
                    if set(row[field]) - by_id.keys():
                        raise ValueError(f"Unauthorized {field} at {row['id']}")
                    checked[field] += len(row[field])
                supplied = {c["evidence_id"]: c for c in [*row["pack"], *row["follow_pack"]]}
                for c in supplied.values():
                    if original.get(c["chunk"], {}).get(c["evidence_id"]) != c:
                        raise ValueError(f"Source anchor mismatch at {row['id']}")
                if {c["chunk"] for c in supplied.values()} != set(row["inputs"]):
                    raise ValueError("The input receipt omitted or added a prompt chunk")
                for c in row["answer"]["citations"]:
                    if supplied.get(c["evidence_id"]) != c:
                        raise ValueError("Citation outside the actual reader input")
                checked["packed_spans"] += len(supplied)
                checked["returned_citations"] += len(row["answer"]["citations"])
                checked["answers"] += 1
    return {
        "generation": active["active"],
        "checked": dict(checked),
        "unauthorized_inputs": 0,
        "citation_mismatches": 0,
    }


def development(out):
    cases = {q["id"]: q for q in read(DEV)["cases"]}
    records = {(r["id"], r["arm"]): r for r in lines(out / "dev.jsonl")}
    winner = read(out / "dev-summary.json")["candidate"]
    result = {}
    for qid, case in cases.items():
        slice_ = result.setdefault(
            case["kind"],
            {"n": 0, "passes": Counter(), "wins": [], "losses": [], "evidence_recovered": []},
        )
        slice_["n"] += 1
        passed = {}
        for arm in ("baseline", "dense", "bm25", "rrf"):
            row = records[qid, arm]
            passed[arm] = set(row["cited"]) == set(case["facts"]) and row["answer"][
                "status"
            ] == effective_status(case)
            slice_["passes"][arm] += int(passed[arm])
        if passed[winner] != passed["baseline"]:
            slice_["wins" if passed[winner] else "losses"].append(qid)
        before, after = records[qid, "baseline"], records[qid, winner]
        if set(before["first"]) < set(after["first"]):
            slice_["evidence_recovered"].append(qid)
    return result


def quality(out):
    fixture = read(TEST)
    cases = {q["id"]: q for q in fixture["cases"]}
    logs = lines(out / "holdout.jsonl")
    by = {(r["id"], r["arm"]): r for r in logs}
    reg = read(out / "blind/registration.json")
    grades = {r["id"]: r for r in lines(out / "blind/grades.jsonl")}
    if grades.keys() != reg["cards"].keys():
        raise ValueError("Machine grading incomplete")

    def verdict(qid, arm):
        return grades[reg["assignment"][qid + "/" + arm]]

    arms = {}
    for arm in sorted({r["arm"] for r in logs}):
        group = [by[qid, arm] for qid in cases]
        errors = Counter()
        slices = {}
        for qid, case in cases.items():
            r = by[qid, arm]
            answer = r["answer"]
            grade = verdict(qid, arm)
            vals = slices.setdefault(case["kind"], Counter())
            vals.update(
                {
                    "n": 1,
                    "pass": int(grade["pass"]),
                    "unsupported": int(grade["unsupported_claim"]),
                    "all_in_first": int(set(r["first"]) == set(case["facts"])),
                }
            )
            if answer["status"] == "error":
                errors[answer["error"]] += 1
            if answer.get("supplement_error"):
                errors["follow_" + answer["supplement_error"]] += 1
        usage = [v for r in group for v in r["answer"]["model_usage"]]
        arms[arm] = {
            "n": len(group),
            "complete_supported": sum(verdict(q, arm)["pass"] for q in cases),
            "unsupported": sum(verdict(q, arm)["unsupported_claim"] for q in cases),
            "false_abstentions": sum(
                bool(cases[r["id"]]["facts"])
                and r["answer"]["status"] in ("insufficient", "clarify")
                for r in group
            ),
            "expected_status": sum(
                r["answer"]["status"] == effective_status(cases[r["id"]]) for r in group
            ),
            "required_fact_instances": sum(len(q["facts"]) for q in cases.values()),
            **{k: sum(len(r[k]) for r in group) for k in ["at20", "first", "packed", "cited"]},
            "follow_attempts": sum(r["answer"].get("supplement_attempted", False) for r in group),
            "reader_calls": sum(bool(r["pack"]) + bool(r["follow_pack"]) for r in group),
            "calls_with_usage": len(usage),
            "prompt_tokens": sum(
                v.get("prompt_tokens", v.get("prompt_eval_count", 0)) for v in usage
            ),
            "output_tokens": sum(v.get("completion_tokens", v.get("eval_count", 0)) for v in usage),
            "errors": dict(errors),
            "slices": slices,
            "cited_outside_first_top20": [
                r["id"]
                for r in group
                if {c["chunk"] for c in r["answer"]["citations"]} - set(r["ranks"])
            ],
        }
    winner = read(out / "dev-summary.json")["candidate"]
    paired = {}
    for a, b in [
        ("baseline", winner),
        (winner, "stop"),
        ("stop", "reselect"),
        ("reselect", "search"),
        (winner, "search"),
        ("baseline", "search"),
    ]:
        wins = [q for q in cases if not verdict(q, a)["pass"] and verdict(q, b)["pass"]]
        losses = [q for q in cases if verdict(q, a)["pass"] and not verdict(q, b)["pass"]]
        paired[a + "->" + b] = {
            "wins": wins,
            "losses": losses,
            "ties": len(cases) - len(wins) - len(losses),
            "wins_with_new_chunk_cited": sorted(
                set(wins) & set(arms[b]["cited_outside_first_top20"])
            ),
        }
    return {
        "judge": reg.get("judge_model", "retired pre-migration reader"),
        "grading": "independent rubric, anonymous deduplicated cards",
        "unique_cards": len(grades),
        "arms": arms,
        "pairs": paired,
    }


def review_comparison(out, reviewer):
    work = out / "blind"
    assignment = read(work / "sample-key.json")
    filename = "human-grades.json" if reviewer == "human" else "assistant-review.json"
    if not (work / filename).exists():
        delegated = reviewer == "human" and (work / "assistant-review.json").exists()
        return {
            "status": "delegated_to_assistant" if delegated else "awaiting_review",
            "reviewer": reviewer,
            "selected": len(assignment),
        }
    submitted = read(work / filename)["reviews"]
    if set(assignment) != set(submitted):
        raise ValueError("Incomplete review")
    grades = {r["id"]: r["pass"] for r in lines(work / "grades.jsonl")}
    comparisons = {}
    for code, row in assignment.items():
        machine = {
            (True, False): "A",
            (False, True): "B",
            (True, True): "both",
            (False, False): "neither",
        }[grades[row["A"]], grades[row["B"]]]
        comparisons[code] = {
            "question": row["id"],
            reviewer: submitted[code],
            "machine": machine,
            "agrees": submitted[code]["vote"] == machine,
        }
    return {
        "status": "reviewed",
        "reviewer": reviewer,
        "selected": len(comparisons),
        "distinct_questions": len({v["question"] for v in comparisons.values()}),
        "agrees": sum(v["agrees"] for v in comparisons.values()),
        "comparisons": comparisons,
    }


def load_summary(out):
    work = out / "load"
    manifest = read(work / "manifest.json")
    protocol = read(PROTOCOL)["load"]
    result = {}
    for arm, (mode, _, _) in manifest["profiles"].items():
        result[arm] = {}
        for rate in protocol["per_minute"]:
            windows = []
            for rep in range(1, protocol["windows"] + 1):
                path = work / arm / f"answers-{rate}pm-{rep}.json"
                if inspect_window(path, protocol["seconds"], rate, arm, mode) != "complete":
                    raise ValueError("Incomplete window " + str(path))
                windows.append(read(path))
            measures = {
                k: sum((w[k] or {}).get("count", 0) for w in windows)
                for k in [
                    "completed_tasks",
                    "failed_tasks",
                    "dropped_iterations",
                    "iterations",
                    "prompt_tokens",
                    "output_tokens",
                    "supplement_attempts",
                ]
            }
            for k in ["single_question_ms", "multi_question_ms"]:
                p95 = [(w[k] or {}).get("p(95)") for w in windows]
                measures[k + "_p95_by_window"] = p95
                measures[k + "_median_p95"] = (
                    median(p95) if all(x is not None for x in p95) else None
                )
            result[arm][str(rate)] = measures
    rate = str(protocol["target_per_minute"])
    for arm, matrix in result.items():
        cell = matrix[rate]
        base = result["baseline"][rate]
        ratios = {}
        for k in ["single_question_ms", "multi_question_ms"]:
            x, y = cell[k + "_median_p95"], base[k + "_median_p95"]
            ratios[k] = x / y if x is not None and y else None
        cell["latency_ratios"] = ratios
        cell["passes_target"] = (
            cell["failed_tasks"] <= protocol["target_max_failed"]
            and cell["dropped_iterations"] <= protocol["target_max_dropped"]
            and ratios["single_question_ms"] is not None
            and ratios["single_question_ms"] <= protocol["max_ordinary_p95_ratio"]
            and ratios["multi_question_ms"] is not None
            and ratios["multi_question_ms"] <= protocol["max_compound_p95_ratio"]
        )
    return result


def render_load(matrix):
    target = str(read(PROTOCOL)["load"]["target_per_minute"])
    table = [
        "# Authenticated employee QA load",
        "",
        (
            "Each row combines three five-minute constant-arrival windows on one workstation. "
            "Latency includes the successful answer and receipt reopen. Each p95 column gives the "
            "median of the three per-window p95s in milliseconds. Failures and dropped arrivals "
            "are counted separately. Login and warm-up precede each window."
        ),
        "",
        "| Offered QA/min | Profile | Completed | Failed | Dropped | Follow-up attempts | Ordinary p95 ms | Compound p95 ms | Target gate |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---|",
    ]

    def latency(value):
        return "unavailable" if value is None else f"{value:,.0f}"

    for rate in read(PROTOCOL)["load"]["per_minute"]:
        for arm in ("baseline", "single", "targeted"):
            cell = matrix[arm][str(rate)]
            gate = (
                ("pass" if cell["passes_target"] else "fail") if str(rate) == target else "stress"
            )
            table.append(
                f"| {rate} | {arm} | {cell['completed_tasks']} | {cell['failed_tasks']} | "
                f"{cell['dropped_iterations']} | {cell['supplement_attempts']} | "
                f"{latency(cell['single_question_ms_median_p95'])} | "
                f"{latency(cell['multi_question_ms_median_p95'])} | {gate} |"
            )
    table.extend(
        [
            "",
            (
                "The release target is 6 QA/min with zero failed tasks and zero dropped arrivals. "
                "Compared with the contemporaneous control at the same rate, ordinary p95 must be at most "
                "1.2 times baseline and compound p95 at most 2 times baseline. "
                "15 and 30 QA/min are stress measurements."
            ),
            "",
            "[Per-window records](load/) · [Aggregates and ratios](load-results.json)",
        ]
    )
    return "\n".join(table) + "\n"


async def recheck_invalid_output(question, mode, policy, supplement):
    import httpx

    from app.knowledge import reader

    async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
        try:
            await reader.first_pass(
                SUBJECTS["hr"], question, mode, client, reserve=supplement, policy=policy
            )
        except reader.InvalidReaderOutput as exc:
            detail = {"reproduced": True, "validation_error": str(exc), "usage": exc.usage}
            if hasattr(exc.__cause__, "errors"):
                detail["fields"] = [
                    {"location": e["loc"], "type": e["type"], "message": e["msg"]}
                    for e in exc.__cause__.errors(include_input=False)
                ]
            return detail
    return {"reproduced": False}


async def invalid_output_probe(out):
    profiles = read(out / "load/manifest.json")["profiles"]
    results = []
    for arm, records in read(out / "errors-results.json").items():
        mode, policy, supplement = profiles[arm]
        for row in records:
            if row["http"] == 502 and row["error"] == "invalid_output":
                attempts = []
                for _ in range(3):
                    attempts.append(
                        await recheck_invalid_output(row["question"], mode, policy, supplement)
                    )
                results.append({"arm": arm, "question": row["question"], "attempts": attempts})
    return results


def error_replay(out):
    """Retest a failed load profile at concurrency one through the ordinary employee API."""
    import os
    from contextlib import closing

    from scripts.knowledge_login import login
    from scripts.knowledge_release_load import WORKLOAD, serve

    matrix = load_summary(out)
    profiles = read(out / "load/manifest.json")["profiles"]
    result = {}
    for arm, (mode, policy, supplement) in profiles.items():
        if not any(cell["failed_tasks"] for cell in matrix[arm].values()):
            continue
        result[arm] = []
        with (
            serve(os.environ["KNOWLEDGE_PUBLIC_URL"], mode, policy, supplement),
            closing(login("hr")) as client,
        ):
            client.timeout = 125
            for case in read(WORKLOAD):
                response = client.post("/api/answers", json={"question": case["question"]})
                data = response.json()
                receipt = None
                if response.is_success:
                    receipt = client.get("/api/answers/" + data["id"]).status_code
                recheck = None
                if response.status_code == 502 and data.get("detail") == "invalid_output":
                    recheck = asyncio.run(
                        recheck_invalid_output(case["question"], mode, policy, supplement)
                    )
                result[arm].append(
                    {
                        "question": case["question"],
                        "parser_recheck": recheck,
                        "http": response.status_code,
                        "answer_status": data.get("status"),
                        "error": data.get("detail"),
                        "supplement_error": data.get("supplement_error"),
                        "receipt_http": receipt,
                    }
                )
    return result


def explain_case(out, qid, arm):
    from scripts.knowledge_reader_eval import matches

    fixture = read(TEST)
    cases = {q["id"]: q for q in fixture["cases"]}
    if qid not in cases:
        raise ValueError("Unknown holdout question")
    case = cases[qid]
    record = next(
        (r for r in lines(out / "holdout.jsonl") if r["id"] == qid and r["arm"] == arm), None
    )
    if record is None:
        raise ValueError("Unknown holdout profile")
    facts = []
    for fact in case["facts"]:
        definition = fixture["facts"][fact]
        item = {"required": definition[3], "in_top20": fact in record["at20"]}
        for key, spans in [
            ("first", record["pack"]),
            ("followup", record["follow_pack"]),
            ("cited", record["answer"]["citations"]),
        ]:
            cite = next((c for c in spans if matches(c, definition)), None)
            item[key] = (
                {
                    "document": cite["document"],
                    "revision": cite["revision"],
                    "locator": cite["locator"],
                    "quote": cite["quote"],
                }
                if cite
                else None
            )
        facts.append(item)
    ans = record["answer"]
    return {
        "id": qid,
        "arm": arm,
        "question": case["question"],
        "actor": case["actor"],
        "facts": facts,
        "ranked_chunk_ids": record["ranks"],
        "status": ans["status"],
        "error": ans.get("error"),
        "items": [
            {
                "topic": v["topic"],
                "status": v["status"],
                "conclusion": v["conclusion"],
                "evidence_ids": [c["evidence_id"] for c in v["citations"]],
            }
            for v in ans["items"]
        ],
        "model_usage": ans["model_usage"],
    }


def decision(out):
    scores = quality(out)
    loads = load_summary(out)
    audit_row = read(out / "audit-results.json")
    author = review_comparison(out, "human")
    target = str(read(PROTOCOL)["load"]["target_per_minute"])
    winner = read(out / "dev-summary.json")["candidate"]

    def compare(arm, reference, load_arm):
        a, b = scores["arms"][arm], scores["arms"][reference]
        checks = {
            "more_complete_supported_answers": a["complete_supported"] > b["complete_supported"],
            "unsupported_answers_not_increased": a["unsupported"] <= b["unsupported"],
            "source_access_and_citations_valid": audit_row["unauthorized_inputs"]
            == audit_row["citation_mismatches"]
            == 0,
            "target_load_passed": loads[load_arm][target]["passes_target"],
        }
        return {"reference": reference, "checks": checks}

    single = compare(winner, "baseline", "single")
    reference = winner if all(single["checks"].values()) else "baseline"
    search = compare("search", reference, "targeted")
    search["checks"]["paired_win_with_newly_retrieved_citation"] = bool(
        scores["pairs"]["reselect->search"]["wins_with_new_chunk_cited"]
    )
    for candidate in (single, search):
        candidate["failed_checks"] = [k for k, v in candidate["checks"].items() if not v]
        candidate["outcome"] = (
            "rejected"
            if candidate["failed_checks"]
            else (
                "awaiting_author"
                if author["status"] != "reviewed"
                else "review_human_findings_before_promotion"
            )
        )
    return {
        "single": single,
        "targeted": search,
        "human_review": author["status"],
        "control_met_target_load": loads["baseline"][target]["passes_target"],
        "sample_pairs": author["selected"],
        "default": "dense / ranked / one pass"
        if single["outcome"] == search["outcome"] == "rejected"
        else "requires joint decision",
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "stage",
        choices=[
            "audit",
            "development",
            "quality",
            "human",
            "load",
            "decision",
            "errors",
            "invalid-outputs",
            "assistant",
            "case",
        ],
    )
    p.add_argument("--out", type=Path, default=ROOT)
    p.add_argument("--save", action="store_true", help="Exclusively create the named result")
    p.add_argument("--id", help="Holdout question ID for case inspection")
    p.add_argument("--arm", help="Evaluated profile for case inspection")
    args = p.parse_args()
    if args.stage == "case":
        if not args.id or not args.arm or args.save:
            p.error("case requires --id and --arm, and prints the selected case")
        print(json.dumps(explain_case(args.out, args.id, args.arm), ensure_ascii=False, indent=2))
        raise SystemExit(0)
    value = (
        asyncio.run(audit(args.out))
        if args.stage == "audit"
        else {
            "decision": decision,
            "errors": error_replay,
            "invalid-outputs": lambda out: asyncio.run(invalid_output_probe(out)),
            "development": development,
            "quality": quality,
            "human": lambda out: review_comparison(out, "human"),
            "assistant": lambda out: review_comparison(out, "assistant"),
            "load": load_summary,
        }[args.stage](args.out)
    )
    if args.save:
        write(args.out / (args.stage + "-results.json"), value)
        if args.stage == "load":
            with (args.out / "load-report.md").open("x") as report:
                report.write(render_load(value))
    print(json.dumps(value, indent=2))
