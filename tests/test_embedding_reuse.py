import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.exceptions import AppError
from app.core.rag.pass_service import RetrievalPassService
from app.providers.embedding.openai_compatible import OpenAICompatibleEmbeddingProvider


def test_embedding_batches_preserve_order_and_validate_provider_results():
    batches = []
    response_mode = "ok"

    def respond(request):
        texts = json.loads(request.content)["input"]
        batches.append(texts)
        rows = [{"index": i, "embedding": [float(ord(t))]} for i, t in enumerate(texts)]
        if response_mode == "index":
            rows[-1]["index"] = 0
        if response_mode == "dimension":
            rows[0]["embedding"] = []
        return httpx.Response(200, json={"data": rows[::-1]})

    async def run():
        nonlocal response_mode
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            provider = OpenAICompatibleEmbeddingProvider(
                base_url="https://test.invalid", client=client, batch_size=2, dimensions=1
            )
            vectors = await provider.embed_texts(["b", "a", "b", "c"])
            assert batches == [["b", "a"], ["c"]]
            assert vectors == [[98], [97], [98], [99]]
            assert vectors[0] is not vectors[2]
            for response_mode in ("index", "dimension"):
                with pytest.raises(AppError):
                    await provider.embed_texts(["a", "b"])

    asyncio.run(run())


def test_vectors_reused_by_tenant_while_index_search_runs_every_time():
    async def run():
        provider = AsyncMock()
        provider.embed_query.side_effect = [RuntimeError("transient"), [0.5], [0.6]]
        store = AsyncMock()
        store.similarity_search_scope.return_value = []
        service = RetrievalPassService(embedding_provider=provider, vector_store=store)

        async def search(tenant, version):
            return await service.run_vector_scope_branch(
                tenant_id=tenant, index_versions={"kb": version}, search_query="policy", top_k=5
            )

        assert (await search("a", "v1")).error is not None
        assert (await search("a", "v1")).details["embedding_request_count"] == 1
        assert (await search("a", "v2")).details["embedding_request_count"] == 0
        assert (await search("b", "v2")).details["embedding_request_count"] == 1
        assert provider.embed_query.await_count == 3
        assert [c.kwargs["index_versions"]["kb"] for c in store.similarity_search_scope.await_args_list] == [
            "v1", "v2", "v2"
        ]

    asyncio.run(run())
