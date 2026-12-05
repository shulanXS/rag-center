"""Sign in to the loopback acceptance realm using a fixture account."""

from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from app.knowledge.auth import ISSUER, PUBLIC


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
    if (
        not form.action
        or urlsplit(form.action)[:2] != urlsplit(ISSUER)[:2]
        or urlsplit(ISSUER).scheme != "http"
        or urlsplit(ISSUER).hostname != "127.0.0.1"
    ):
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
