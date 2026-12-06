"""DeepSeek JSON chat, with credentials confined to the official HTTPS origin."""

import json
import os
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ProviderError(RuntimeError):
    """A sanitized provider configuration or protocol failure."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", env_file_encoding="utf-8")
    llm_model: str = "deepseek-flash"
    llm_base_url: str = "https://api.deepseek.com"
    llm_api_key: SecretStr | None = None


def settings():
    path = os.getenv("DEEPSEEK_ENV_FILE", Path(__file__).resolve().parents[2] / ".env")
    return Settings(_env_file=path)


def endpoint():
    base = settings().llm_base_url.rstrip("/")
    if base not in ("https://api.deepseek.com", "https://api.deepseek.com/v1"):
        raise ProviderError("Expected the official DeepSeek HTTPS endpoint")
    return base + "/chat/completions"


def headers():
    key = settings().llm_api_key
    if not key or not key.get_secret_value().strip():
        raise ProviderError("Set LLM_API_KEY in the environment or the local .env")
    return {"Authorization": "Bearer " + key.get_secret_value()}


def require_model(expected):
    if settings().llm_model != expected:
        raise ValueError("Configured DeepSeek model differs from the registered model")


def instructions(guide, schema):
    return (
        guide
        + "\nReturn only a JSON object matching this schema:\n"
        + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    )


def payload(messages, max_tokens, *, stream=True):
    body = {
        "model": settings().llm_model,
        "messages": messages,
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    return body


def completion(packet):
    try:
        choice = packet["choices"][0]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ProviderError("Invalid DeepSeek completion") from exc
    if choice.get("finish_reason") != "stop" or not isinstance(content, str) or not content:
        raise ProviderError("Incomplete DeepSeek completion")
    return content


async def events(response):
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            data = line[5:].strip()
            if data == "[DONE]":
                return
            try:
                event = json.loads(data)
            except ValueError as exc:
                raise ProviderError("Invalid DeepSeek stream event") from exc
            if not isinstance(event, dict) or not isinstance(event.get("choices"), list):
                raise ProviderError("DeepSeek sent an invalid completion")
            for choice in event["choices"]:
                if not isinstance(choice, dict) or not isinstance(choice.get("delta"), dict):
                    raise ProviderError("Invalid DeepSeek stream choice")
                content = choice["delta"].get("content")
                if content is not None and not isinstance(content, str):
                    raise ProviderError("Invalid DeepSeek content")
            if event.get("usage") is not None and not isinstance(event["usage"], dict):
                raise ProviderError("Invalid DeepSeek usage frame")
            yield event
    raise ProviderError("DeepSeek stream ended before its terminal event")
