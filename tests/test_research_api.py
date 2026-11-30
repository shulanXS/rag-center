import asyncio
from types import SimpleNamespace

import pytest

from app.schemas.research import ResearchRequest


def test_research_request_reuses_kb_normalization_and_has_no_retrieval_controls():
    request = ResearchRequest(
        kb_ids=[" kb-1 ", "kb-1", "kb-2"],
        user_id="user",
        query=" 退款规则 ",
    )
    assert request.kb_id == "kb-1"
    assert request.kb_ids == ["kb-1", "kb-2"]
    assert request.query == "退款规则"
    assert not hasattr(request, "profile")
    assert not hasattr(request, "top_k")


@pytest.mark.parametrize(
    "field,value",
    [
        ("profile", "speed"),
        ("index_version", "v1"),
        ("retrieval_options", {"mode": "vector"}),
        ("rerank_options", {"enabled": False}),
        ("top_k", 10),
        ("max_rounds", 9),
        ("tools", ["browser"]),
        ("web_search", True),
    ],
)
def test_research_request_rejects_limits_and_external_tool_controls(field, value):
    payload = {"kb_id": "kb", "user_id": "user", "query": "问题", field: value}
    with pytest.raises(Exception):  # ValidationError or similar
        ResearchRequest(**payload)


def test_research_task_service_dispatches_celery(monkeypatch):
    """The service must persist the task, commit, then dispatch the
    Celery job — so the request handler can return immediately."""
    from app.services.research_task_service import ResearchTaskService

    dispatched_ids: list[str] = []
    persisted_ids: list[str] = []

    class FakeRepo:
        async def create(self, task):
            persisted_ids.append(task.id)
            return task

    class FakeDB:
        async def commit(self):
            pass

    monkeypatch.setattr(
        "app.services.research_task_service.submit_research_task",
        SimpleNamespace(delay=lambda task_id: dispatched_ids.append(task_id)),
    )

    service = ResearchTaskService(FakeDB(), repository=FakeRepo())
    task = asyncio.run(
        service.submit(
            "t1",
            ResearchRequest(kb_id="kb1", user_id="u1", query="q"),
        )
    )
    assert task.tenant_id == "t1"
    assert task.user_id == "u1"
    assert task.query == "q"
    assert task.kb_ids == ["kb1"]
    assert task.status == "pending"
    assert len(persisted_ids) == 1
    assert persisted_ids[0] == task.id
    assert dispatched_ids == [task.id]
