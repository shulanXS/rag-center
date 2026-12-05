"""Exercise the public portal with three real local Keycloak sessions and synthetic text."""

import json
import os
import time
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .auth import ISSUER, PUBLIC
from .seed import HR


class Form(HTMLParser):
    action = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form" and attributes.get("id") == "kc-form-login":
            self.action = attributes.get("action")


def login(name):
    client = httpx.Client(base_url=PUBLIC, timeout=10, follow_redirects=True, trust_env=False)
    page = client.get("/auth/login")
    form = Form()
    form.feed(page.text)
    if (not form.action or urlsplit(form.action)[:2] != urlsplit(ISSUER)[:2]
        or urlsplit(ISSUER).scheme != "http" or urlsplit(ISSUER).hostname != "127.0.0.1"):
        raise RuntimeError("local Keycloak login form unavailable")
    # Chromium treats loopback as a secure context. httpx omits Keycloak's
    # secure login cookies on HTTP, so forward these only to this exact local form.
    cookie_header = "; ".join(
        c.name + "=" + c.value
        for c in client.cookies.jar
        if c.secure and c.path.startswith("/realms/policy-pilot/")
    )
    response = client.post(
        form.action,
        headers={"Cookie": cookie_header},
        data={"username": name, "password": "demo-" + name + "-only"},
    )
    response.raise_for_status()
    client.headers["Origin"] = PUBLIC
    client.get("/api/me").raise_for_status()
    return client


def ask(client, text, *, request_key=None, **fields):
    headers = {"Idempotency-Key": request_key} if request_key is not None else {}
    r = client.post("/api/questions", headers=headers, json={"question": text, **fields})
    r.raise_for_status()
    jid = r.json()["id"]
    for _ in range(100):
        response = client.get("/api/questions/" + jid)
        response.raise_for_status()
        job = response.json()
        if job["state"] == "completed":
            return jid, job["result"]
        if job["state"] == "failed":
            raise RuntimeError("job failed")
        time.sleep(0.5)
    raise TimeoutError("research did not complete")


def main():
    with (
        closing(login("employee")) as employee,
        closing(login("hr")) as hr,
        closing(login("admin")) as admin,
    ):
        report = []
        for actor, client, q, grade, expected in [
            ("employee", employee, "我下个月去上海出差，住宿上限是多少？", None, "clarify"),
            ("employee", employee, "我下个月去上海出差，住宿上限是多少？", "P2", "answered"),
            ("employee", employee, "上海住宿例外如何特殊审批？", "P2", "insufficient"),
            ("hr", hr, "上海住宿例外如何特殊审批？", "P2", "answered"),
            ("employee", employee, "股票什么时候上涨？", None, "insufficient"),
        ]:
            jid, result = ask(client, q, grade=grade)
            assert result["kind"] == expected, (actor, expected, result["kind"])
            assert ("HR-FIXTURE-741" in result["answer"]) == (actor == "hr")
            for citation in result["citations"]:
                client.get(citation["url"]).raise_for_status()
                page = client.get(citation["page_url"])
                page.raise_for_status()
                assert (
                    "text/html" in page.headers["content-type"] and citation["title"] in page.text
                )
            if actor == "hr":
                hr_job = jid
            report.append(
                {
                    "role": actor,
                    "expected": expected,
                    "actual": result["kind"],
                    "citations": len(result["citations"]),
                }
            )
        url = "/api/questions/" + hr_job
        assert employee.get(url).status_code == 404
        assert hr.post(url + "/feedback", json={"category": "制度过期"}).status_code == 201
        # Only exercise the access change on the synthetic realm and its named fixture.
        response = admin.post("/admin/employees/" + HR + "/hr", json={"hr": False})
        response.raise_for_status()
        try:
            assert hr.get(url).status_code == 403
        finally:
            admin.post("/admin/employees/" + HR + "/hr", json={"hr": True}).raise_for_status()
        out = Path(os.getenv("POLICY_REPORT_DIR", "eval/reports/policy-pilot"))
        out.mkdir(parents=True, exist_ok=True)
        path = out / "demo.json"
        path.write_text(
            json.dumps(
                {
                    "provider": "local:fixture",
                    "cases": report,
                    "private_history": "blocked_after_revocation",
                    "unauthorized_disclosures": 0,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        print(
            f"PASS: {len(report)} QA cases, source access, feedback, ownership and revocation. {path}"
        )


if __name__ == "__main__":
    main()
