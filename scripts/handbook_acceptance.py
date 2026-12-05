"""Replay the follow-on set over OIDC HTTP; check source offsets and retained receipts."""

import argparse
import json
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from app.policy.demo import login
from scripts.handbook_eval import snapshot

OUT = Path("eval/results/handbook_en")
CASE = "I lost my receipt for a work trip. What should I attach, and when should I expect reimbursement?"


def question(client, question, parent=None, key=None):
    headers = {"Idempotency-Key": key or uuid4().hex}
    body = {"question": question}
    if parent:
        body["previous_question_id"] = parent
    post = client.post("/api/questions", headers=headers, json=body)
    post.raise_for_status()
    jid = post.json()["id"]
    got = client.get("/api/questions/" + jid)
    got.raise_for_status()
    answer = got.json()["result"]
    for c in answer["citations"]:
        src = client.get(c["url"])
        src.raise_for_status()
        if src.json()["content"][c["start"] : c["end"]] != c["quote"]:
            raise AssertionError("Citation offset does not open the displayed quotation")
    return jid, answer


def main(out):
    records = []
    with closing(login("employee")) as client, closing(login("hr")) as second:
        client.timeout = 120
        key = uuid4().hex
        jid, first = question(client, CASE, key=key)
        same, _ = question(client, CASE, key=key)
        _, follow = question(client, "I am an employee of GitLab Inc.", parent=jid)
        status = second.get("/api/questions/" + jid).status_code
        checks = {
            "idempotent": same == jid,
            "other_owner_hidden": status == 404,
            "missing_receipt_pdf": "pdf" in first["answer"].lower(),
            "asked_for_detail": first["kind"] == "clarify" and "?" in first["answer"],
            "entity_timeline": follow["kind"] == "answer"
            and "7 business days" in follow["answer"]
            and "GitLab Inc" in follow["answer"],
        }
        snapshot(out / "acceptance.json", {"checks": checks, "initial": first, "followup": follow})
        if not all(checks.values()):
            raise AssertionError(checks)
        for line in Path("eval/fixtures/handbook_followon_en.jsonl").read_text().splitlines():
            c = json.loads(line)
            t = time.perf_counter()
            _, answer = question(client, c["question"])
            records.append(
                dict(
                    c,
                    kind=answer["kind"],
                    answer=answer["answer"],
                    citations=answer["citations"],
                    elapsed_ms=round((time.perf_counter() - t) * 1000),
                )
            )
            snapshot(out / "followon.json", {"complete": False, "cases": records})
        # Replay the original incorrect individual-record claim as a named regression.
        _, answer = question(
            client, "Did Accounts Payable approve my personal claim number EXP-92401 today?"
        )
        snapshot(
            out / "personal_record_regression.json",
            {
                "passed": answer["kind"] == "insufficient" and not answer["citations"],
                "answer": answer,
            },
        )
    snapshot(out / "followon.json", {"complete": True, "cases": records})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    main(parser.parse_args().out)
