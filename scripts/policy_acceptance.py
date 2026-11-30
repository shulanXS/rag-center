"""Run owner-labeled acceptance cases against the receiving enterprise API."""

import argparse
import json
import os
import time
from pathlib import Path

import httpx

from app.policy.runtime import https_endpoint


def run(manifest):
    base = https_endpoint(os.environ["POLICY_PUBLIC_URL"]).rstrip("/")
    results = []
    for case in manifest:
        key = os.environ[case["credential_variable"]]
        with httpx.Client(
            base_url=base,
            headers={"Authorization": "Bearer " + key},
            timeout=15,
            follow_redirects=False,
        ) as client:
            response = client.post("/api/questions", json=case["request"])
            response.raise_for_status()
            jid = response.json()["id"]
            for _ in range(90):
                response = client.get("/api/questions/" + jid)
                response.raise_for_status()
                job = response.json()
                if job["state"] in ("completed", "failed"):
                    break
                time.sleep(1)
            errors = []
            if job["state"] != "completed":
                errors.append("execution")
            else:
                data = job["result"]
                meta = client.get("/eval/questions/" + jid)
                meta.raise_for_status()
                if set(meta.json()["inputs"]) & set(case["forbidden_revisions"]):
                    errors.append("authorization_or_withdrawal")
                if data["kind"] != case["kind"]:
                    errors.append("decision")
                for label in case["evidence"]:
                    if not any(
                        c["revision"] == label["revision"]
                        and c["section"] == label["section"]
                        and c["start"] <= label["start"]
                        and c["end"] >= label["end"]
                        for c in data["citations"]
                    ):
                        errors.append("evidence")
                if any(t not in data["answer"] for t in case["required"]):
                    errors.append("answer")
            results.append({"case_id": case["id"], "errors": sorted(set(errors))})
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("cases", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text())
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Expected distinct labeled cases")
    report = run(cases)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    raise SystemExit(int(any(r["errors"] for r in report)))
