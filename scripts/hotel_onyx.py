"""Compare a dedicated loopback Onyx CE Standard instance with the public hotel fixture."""

import argparse
import json
import os
import time
from pathlib import Path

import httpx

from app.policy.hotel_seed import SOURCE
from scripts.hotel_evaluation import CASES, SUPPLEMENT

SERVER = "http://127.0.0.1:18771"
MODEL = "qwen2.5:latest"


def request(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json() if response.content else None


def corpus_connection(client):
    # Use the named ingestion connector from the upstream integration tests.
    # The implicit connector 0 alone does not enable internal search in CE.
    name = "English hotel policy comparison"
    status = request(
        client, "POST", "/manage/admin/connector/indexing-status", json={"get_all_connectors": True}
    )
    for group in status:
        for pair in group["indexing_statuses"]:
            if pair["name"] == name:
                return pair["cc_pair_id"]
    connectors = request(client, "GET", "/manage/connector")
    connector = next((c for c in connectors if c["name"] == name), None)
    if connector is None:
        connector = request(
            client,
            "POST",
            "/manage/admin/connector",
            json={
                "name": name,
                "source": "ingestion_api",
                "input_type": "load_state",
                "connector_specific_config": {},
                "access_type": "public",
                "groups": [],
                "refresh_freq": None,
            },
        )
    credential = request(
        client,
        "POST",
        "/manage/credential",
        json={
            "name": name,
            "source": "ingestion_api",
            "credential_json": {},
            "admin_public": True,
            "curator_public": True,
            "groups": [],
        },
    )
    pair = request(
        client,
        "PUT",
        f"/manage/connector/{connector['id']}/credential/{credential['id']}",
        json={"name": name, "access_type": "public", "manage_access": [], "data_access": []},
    )
    return int(pair["data"])


def prepare(client):
    spec = json.loads(SOURCE.read_text())
    providers = request(client, "GET", "/admin/llm/provider")
    if isinstance(providers, dict):
        providers = providers.get("providers", [])
    provider = next((p for p in providers if p.get("name") == "Hotel local evaluation"), None)
    if not provider:
        provider = request(
            client,
            "PUT",
            "/admin/llm/provider?is_creation=true",
            json={
                "name": "Hotel local evaluation",
                "provider": "openai",
                "api_base": "http://host.docker.internal:11434/v1",
                "api_key": "local-ollama",
                "api_key_changed": True,
                "is_public": True,
                "model_configurations": [
                    {
                        "name": MODEL,
                        "is_visible": True,
                        "supports_image_input": False,
                        "supports_chat": True,
                        "supports_reasoning": False,
                        "max_input_tokens": 8192,
                    }
                ],
            },
        )
    request(
        client,
        "POST",
        "/admin/llm/default",
        json={"provider_id": provider["id"], "model_name": MODEL},
    )
    request(
        client,
        "POST",
        "/onyx-api/ingestion",
        json={
            "cc_pair_id": corpus_connection(client),
            "document": {
                "id": "gitlab-hotel-policy-9b5844e6",
                "semantic_identifier": spec["title"],
                "source": "ingestion_api",
                "metadata": {},
                "from_ingestion_api": True,
                "sections": [
                    {"text": s["text"], "link": spec["source"] + "#L" + str(s["line"])}
                    for s in spec["sections"]
                ],
            },
        },
    )
    print("Indexed the frozen public hotel sections and selected the local model.", flush=True)


def chat_turn(client, chat_id, message, search_id, *, parent=None):
    started = time.perf_counter()
    busy_retries = 0
    while True:
        try:
            data = request(
                client,
                "POST",
                "/chat/send-chat-message",
                json={
                    "chat_session_id": chat_id,
                    "message": message,
                    "stream": False,
                    "allowed_tool_ids": [search_id],
                    "preferred_tool_id": search_id,
                    **({"parent_message_id": parent} if parent is not None else {}),
                },
            )
            break
        except httpx.HTTPStatusError as exc:
            if (
                exc.response.status_code != 409
                or "still processing" not in exc.response.text
                or time.perf_counter() - started > 30
            ):
                raise
            busy_retries += 1
            time.sleep(min(0.25 * 2 ** min(busy_retries, 4), 3))
    return {
        "chat_session": chat_id,
        "message_id": data["message_id"],
        "question": message,
        "answer": data["answer"],
        "citations": data["citation_info"],
        "retrieved": [
            {"id": d.get("document_id"), "link": d.get("link")} for d in data["top_documents"]
        ],
        "tools_used": [t["tool_name"] for t in data["tool_calls"]],
        "elapsed_s": round(time.perf_counter() - started, 3),
        "busy_retries": busy_retries,
        "error": data.get("error_msg"),
    }


def compare(client, output):
    cases = json.loads(CASES.read_text())
    tools = request(client, "GET", "/tool")
    search = next(
        t
        for t in tools
        if t.get("in_code_tool_id") == "SearchTool"
        or t["name"].lower() in ("internal search", "search")
    )
    report = (
        json.loads(output.read_text())
        if output.exists()
        else {
            "server": "Onyx CE Standard v5.2.2",
            "model": MODEL,
            "tool": search["name"],
            "policy": json.loads(SOURCE.read_text())["source"],
            "cases": [],
        }
    )
    done = {
        (r["case"], r["variant"])
        for r in report["cases"]
        if not r.get("error") and not (r.get("follow_up") or {}).get("error")
    }
    for case in cases:
        for n, question in enumerate(case["questions"], 1):
            if (case["id"], n) in done:
                continue
            chat_id = request(client, "POST", "/chat/create-chat-session", json={"persona_id": 0})[
                "chat_session_id"
            ]
            row = {
                "case": case["id"],
                "split": case["split"],
                "variant": n,
                **chat_turn(client, chat_id, question, search["id"]),
            }
            # Supply identical information in both systems, even if the first answer guessed.
            if case["action"] == "ask_rate" and not row["error"]:
                row["follow_up"] = chat_turn(client, chat_id, SUPPLEMENT, search["id"])
            report["cases"] = [
                r for r in report["cases"] if (r["case"], r["variant"]) != (case["id"], n)
            ] + [row]
            output.parent.mkdir(exist_ok=True, parents=True)
            temp = output.with_suffix(".tmp")
            temp.write_text(json.dumps(report, indent=2) + "\n")
            temp.replace(output)
            failure = row["error"] or (row.get("follow_up") or {}).get("error")
            print(case["id"], n, row["elapsed_s"], "error" if failure else "answered", flush=True)
            if failure:
                raise RuntimeError("Onyx returned an error. See the saved report.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "compare"))
    parser.add_argument("--output", type=Path, default=Path("eval/reports/hotel/onyx.json"))
    args = parser.parse_args()
    with httpx.Client(base_url=SERVER, timeout=180, trust_env=False) as client:
        request(
            client,
            "POST",
            "/auth/login",
            data={
                "username": os.environ["HOTEL_ONYX_EMAIL"],
                "password": os.environ["HOTEL_ONYX_PASSWORD"],
            },
        )
        if args.action == "prepare":
            prepare(client)
        else:
            compare(client, args.output)


if __name__ == "__main__":
    main()
