"""Deployment profile and explicit, per-stage model destinations."""

import os
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from app.providers.embedding.openai_compatible import OpenAICompatibleEmbeddingProvider


def demo():
    return os.getenv("POLICY_PROFILE", "enterprise") == "demo"


def timezone():
    return ZoneInfo(os.getenv("POLICY_TIMEZONE", "Asia/Shanghai"))


def handbook_demo():
    return demo() and os.getenv("HANDBOOK_PILOT") == "1"


def embedding_endpoint():
    if handbook_demo():
        return "http://127.0.0.1:18870/embeddings"
    return (
        "local:fixture"
        if demo()
        else os.environ["POLICY_EMBEDDING_URL"].rstrip("/") + "/embeddings"
    )


def https_endpoint(value):
    u = urlsplit(value)
    if u.scheme != "https" or not u.hostname or u.password or u.username or u.fragment or u.query:
        raise ValueError("Expected exact HTTPS endpoint")
    return value


def check_config():
    profile = os.getenv("POLICY_PROFILE", "enterprise")
    if profile not in ("demo", "enterprise"):
        raise RuntimeError("Invalid POLICY_PROFILE")
    timezone()
    if demo():
        if not os.getenv("DATABASE_URL", "").split("?")[0].endswith("/policy_pilot"):
            raise RuntimeError("Demo requires isolated policy_pilot database")
        return
    for name in (
        "POLICY_PUBLIC_URL",
        "POLICY_ISSUER",
        "POLICY_EMBEDDING_URL",
        "ELASTICSEARCH_URL",
    ):
        u = urlsplit(os.environ.get(name, ""))
        if (
            u.scheme != "https"
            or not u.hostname
            or u.username
            or u.password
            or u.query
            or u.fragment
        ):
            raise RuntimeError("Enterprise HTTPS configuration required for " + name)
    for name in (
        "POLICY_CLIENT_ID",
        "POLICY_EMBEDDING_MODEL",
        "POLICY_EMBEDDING_KEY",
        "POLICY_SEARCH_KEY",
        "DATABASE_URL",
        "CELERY_BROKER_URL",
    ):
        value = os.environ.get(name, "")
        if not value or any(
            x in value.lower()
            for x in ("fixture", "synthetic-local", "your-api-key", "policy_pilot", "changeme")
        ):
            raise RuntimeError("Enterprise configuration required for " + name)
    original_cipher()
    if not os.environ["CELERY_BROKER_URL"].startswith("rediss://"):
        raise RuntimeError("Use a TLS broker")
    from urllib.parse import parse_qs

    if parse_qs(urlsplit(os.environ["DATABASE_URL"]).query).get("sslmode") != ["verify-full"]:
        raise RuntimeError("Use verified database TLS")


async def verify_database(db):
    if not demo():
        from .storage import one

        if await one(
            db,
            "SELECT subject FROM policy.employee WHERE subject IN ('fixture-catalog-owner','34000000-0000-4000-8000-000000000001','34000000-0000-4000-8000-000000000002','34000000-0000-4000-8000-000000000003') LIMIT 1",
        ):
            raise RuntimeError("Synthetic identities present in enterprise database")


async def embed(texts, client):
    if handbook_demo():
        response = await client.post(embedding_endpoint(), json={"input": texts}, timeout=120)
        response.raise_for_status()
        return [item["embedding"] for item in response.json()["data"]]
    if demo():
        from .catalog import embedding

        return [embedding(text) for text in texts]
    provider = OpenAICompatibleEmbeddingProvider(
        base_url=os.environ["POLICY_EMBEDDING_URL"],
        api_key=os.environ["POLICY_EMBEDDING_KEY"],
        model=os.environ["POLICY_EMBEDDING_MODEL"],
        client=client,
    )
    return await provider.embed_texts(texts)


def approve(library, destination, stage="embedding"):
    if destination not in library["destinations"].get(stage, []):
        raise HTTPException(403, "该知识库未批准此端点")


def original_cipher():
    from cryptography.fernet import Fernet

    try:
        return Fernet(os.environ["POLICY_ORIGINAL_KEY"].encode())
    except (KeyError, ValueError) as exc:
        raise RuntimeError("Enterprise original encryption key is required") from exc
