"""Authorization code + PKCE. Tokens stay on the backend; sessions and state are opaque."""

import base64
import hashlib
import os
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from .storage import digest, one, transaction

PUBLIC = (
    os.getenv("KNOWLEDGE_PUBLIC_URL") or os.getenv("POLICY_PUBLIC_URL", "http://127.0.0.1:18965")
).rstrip("/")
ISSUER = (
    os.getenv("KNOWLEDGE_ISSUER")
    or os.getenv("POLICY_ISSUER", "http://127.0.0.1:18966/realms/policy-pilot")
).rstrip("/")
CLIENT = os.getenv("KNOWLEDGE_CLIENT_ID") or os.getenv("POLICY_CLIENT_ID", "policy-portal")
CLIENT_SECRET = os.getenv("KNOWLEDGE_CLIENT_SECRET") or os.getenv("POLICY_CLIENT_SECRET")
CALLBACK = PUBLIC + "/auth/callback"
BASE = ISSUER + "/protocol/openid-connect"
router = APIRouter(prefix="/auth")


@dataclass(frozen=True)
class Principal:
    subject: str
    name: str
    publisher: bool
    scopes: frozenset[str]
    service: bool


def cookie(response, name, value, age):
    response.set_cookie(
        name,
        value,
        max_age=age,
        httponly=True,
        samesite="lax",
        secure=PUBLIC.startswith("https://"),
        path="/",
    )


@router.get("/login")
async def login():
    state, verifier, nonce = (secrets.token_urlsafe(48) for _ in range(3))
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    async with transaction() as db:
        await db.execute("DELETE FROM policy.login WHERE expires_at<=now()")
        await db.execute(
            "INSERT INTO policy.login VALUES (%s,%s,%s,now()+interval '5 minutes')",
            (digest(state), verifier, nonce),
        )
    query = urlencode(
        {
            "client_id": CLIENT,
            "response_type": "code",
            "scope": "openid",
            "redirect_uri": CALLBACK,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    response = RedirectResponse(BASE + "/auth?" + query)
    cookie(response, "knowledge_login", state, 300)
    return response


@router.get("/callback")
async def callback(request: Request, state: str, code: str):
    # Honor an authorization flow started immediately before the cutover.
    if not state or not any(
        secrets.compare_digest(state.encode(), request.cookies.get(name, "").encode())
        for name in ("knowledge_login", "policy_login")
    ):
        raise HTTPException(401)
    async with transaction() as db:
        pending = await one(
            db,
            "DELETE FROM policy.login WHERE digest=%s AND expires_at>now() RETURNING *",
            (digest(state),),
        )
    if not pending:
        raise HTTPException(401)
    try:
        async with httpx.AsyncClient(timeout=6, trust_env=False) as client:
            token = await client.post(
                BASE + "/token",
                data={
                    "grant_type": "authorization_code",
                    **({"client_secret": CLIENT_SECRET} if CLIENT_SECRET else {}),
                    "client_id": CLIENT,
                    "code": code,
                    "code_verifier": pending["verifier"],
                    "redirect_uri": CALLBACK,
                },
            )
            token.raise_for_status()
            encoded = token.json()["id_token"]
            keys = await client.get(BASE + "/certs")
            keys.raise_for_status()
            kid = jwt.get_unverified_header(encoded)["kid"]
            key = next(
                item
                for item in keys.json()["keys"]
                if item["kid"] == kid and item.get("use") == "sig"
            )
            claims = jwt.decode(
                encoded,
                jwt.PyJWK.from_dict(key).key,
                algorithms=["RS256"],
                issuer=ISSUER,
                audience=CLIENT,
                options={"require": ["exp", "iat", "sub", "nonce"]},
            )
            if claims["nonce"] != pending["nonce"] or claims.get("azp", CLIENT) != CLIENT:
                raise ValueError("OIDC binding")
    except (httpx.HTTPError, KeyError, ValueError, StopIteration, jwt.PyJWTError):
        raise HTTPException(401, "登录验证失败") from None
    session = secrets.token_urlsafe(48)
    async with transaction() as db:
        employee = await one(
            db, "SELECT subject FROM policy.employee WHERE subject=%s AND active", (claims["sub"],)
        )
        if not employee:
            raise HTTPException(403)
        await db.execute("DELETE FROM policy.session WHERE expires_at<=now()")
        await db.execute(
            "INSERT INTO policy.session VALUES (%s,%s,now()+interval '8 hours')",
            (digest(session), claims["sub"]),
        )
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie("knowledge_login")
    cookie(response, "knowledge_session", session, 28800)
    return response


def session_token(request: Request):
    return request.cookies.get("knowledge_session") or request.cookies.get("policy_session", "")


async def principal(request: Request, scope="retrieve"):
    token = request.headers.get("authorization", "")
    async with transaction() as db:
        if token:
            scheme, _, key = token.partition(" ")
            row = await one(
                db,
                """SELECT e.*,k.scopes FROM policy.service_key k JOIN policy.employee e
                          ON e.subject=k.subject WHERE e.active AND k.digest=%s""",
                (digest(key),),
            )
            if scheme.lower() != "bearer" or not row or scope not in row["scopes"]:
                raise HTTPException(403)
            return Principal(
                row["subject"],
                row["display_name"],
                row["publisher"],
                frozenset(row["scopes"]),
                True,
            )
        if request.method not in {"GET", "HEAD"} and request.headers.get("origin") != PUBLIC:
            raise HTTPException(403)
        row = await one(
            db,
            """SELECT e.* FROM policy.session s JOIN policy.employee e ON e.subject=s.subject
                    WHERE s.digest=%s AND s.expires_at>now() AND e.active""",
            (digest(session_token(request)),),
        )
        if not row:
            raise HTTPException(401)
        if scope == "eval" or (scope == "import" and not row["publisher"]):
            raise HTTPException(403)
        return Principal(row["subject"], row["display_name"], row["publisher"], frozenset(), False)


@router.post("/logout")
async def logout(request: Request):
    await principal(request)
    async with transaction() as db:
        # Browsers can still present both names for up to one pre-cutover session lifetime.
        tokens = [
            request.cookies[name]
            for name in ("knowledge_session", "policy_session")
            if name in request.cookies
        ]
        await db.execute(
            "DELETE FROM policy.session WHERE digest=ANY(%s)", ([digest(t) for t in tokens],)
        )
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie("knowledge_session")
    return response
