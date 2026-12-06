import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from app.knowledge import deepseek, service


def test_credentials_are_scoped_and_environment_wins(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("LLM_API_KEY=test-file-key\nDATABASE_URL=ignored\n")
    monkeypatch.setenv("DEEPSEEK_ENV_FILE", str(path))
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    assert deepseek.headers() == {"Authorization": "Bearer test-file-key"}
    monkeypatch.setenv("LLM_API_KEY", "test-env-key")
    assert deepseek.headers() == {"Authorization": "Bearer test-env-key"}
    assert "test-env-key" not in repr(deepseek.settings())
    monkeypatch.setenv("LLM_BASE_URL", "https://elsewhere.invalid")
    with pytest.raises(deepseek.ProviderError):
        deepseek.endpoint()
    monkeypatch.setenv("LLM_API_KEY", "")
    with pytest.raises(deepseek.ProviderError):
        deepseek.headers()


def infer(monkeypatch, frames, *, done=True, status=200):
    locked = False

    @asynccontextmanager
    async def transaction():
        nonlocal locked
        locked = True
        yield object()
        locked = False

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": keepalive\n\n"
            for n, frame in enumerate(frames):
                assert locked == (n == 0)
                yield ("data: " + json.dumps(frame) + "\n\n").encode()
            if done:
                yield b"data: [DONE]\n\n"

    def respond(request):
        assert locked and request.url == "https://api.deepseek.com/chat/completions"
        assert request.headers["Authorization"] == "Bearer offline-test"
        body = json.loads(request.content)
        assert body["stream_options"]["include_usage"]
        assert body["response_format"] == {"type": "json_object"}
        return httpx.Response(status, stream=Stream())

    monkeypatch.setattr(service, "transaction", transaction)
    guard = AsyncMock()
    monkeypatch.setattr(service, "guard", guard)
    monkeypatch.setenv("LLM_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("LLM_API_KEY", "offline-test")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await service.infer("employee", client, {"chunk"}, deepseek.payload([], 360))

    try:
        return asyncio.run(run())
    finally:
        guard.assert_awaited_once()


def test_stream_preserves_finish_and_usage_only_frame(monkeypatch):
    frames = [
        {"choices": [{"delta": {"role": "assistant"}}], "model": "deepseek-flash"},
        {"choices": [{"delta": {"content": "{x"}, "finish_reason": "length"}]},
        {"choices": [], "usage": {"prompt_tokens": 23, "completion_tokens": 5}},
    ]
    raw, usage = infer(monkeypatch, frames)
    assert raw == "{x"
    assert usage == {
        "model": "deepseek-flash",
        "finish_reason": "length",
        "prompt_tokens": 23,
        "completion_tokens": 5,
    }


@pytest.mark.parametrize(
    ("frames", "done", "status"),
    [
        ([{"choices": [{"delta": {"content": "{}"}, "finish_reason": "stop"}]}], False, 200),
        ([{"choices": [{"delta": {"content": "{}"}}]}], True, 200),
        ([{"error": {"message": "sensitive upstream response"}}], True, 200),
        ([], True, 429),
    ],
)
def test_failed_stream_cannot_complete(monkeypatch, frames, done, status):
    with pytest.raises(deepseek.ProviderError) as exc:
        infer(monkeypatch, frames, done=done, status=status)
    assert "sensitive" not in str(exc.value)


def test_batch_judge_rejects_truncation_even_with_valid_json():
    with pytest.raises(deepseek.ProviderError):
        deepseek.completion(
            {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]}
        )
