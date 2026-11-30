"""Tests for the bulk KB-deletion path.

The delete path follows the outbox protocol: PostgreSQL rows are
removed in the caller's transaction and an outbox event announces the
matching Elasticsearch cleanup. The projector performs the ES work
afterwards, so this path performs **no** ES calls itself.

These tests guard two properties:

* exactly one PG delete per index version (not one per document), and
* exactly one outbox event per index version plus one KB-wide event.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.chunk_purge_service import purge_kb_all_versions


class _FakeVersion:
    def __init__(self, version: str) -> None:
        self.version = version


class _FakeOutbox:
    """Records the outbox events the purge path emits."""

    def __init__(self) -> None:
        self.version_events: list[dict] = []
        self.kb_events: list[dict] = []
        self.document_events: list[dict] = []

    async def emit_kb_version_deleted(self, **kwargs) -> None:
        self.version_events.append(kwargs)

    async def emit_kb_deleted(self, **kwargs) -> None:
        self.kb_events.append(kwargs)

    async def emit_document_chunks_deleted(self, **kwargs) -> None:
        self.document_events.append(kwargs)


@pytest.fixture
def fake_db() -> AsyncMock:
    return AsyncMock()


def _install_fakes(monkeypatch, versions: list[str], chunk_count: int = 7):
    fake_version_repo = AsyncMock()
    fake_version_repo.list_by_kb.return_value = [_FakeVersion(v) for v in versions]
    fake_chunk_repo = AsyncMock()
    fake_chunk_repo.count_by_kb_id.return_value = chunk_count
    fake_outbox = _FakeOutbox()
    monkeypatch.setattr(
        "app.services.chunk_purge_service.ChunkRepository",
        lambda *a, **kw: fake_chunk_repo,
    )
    monkeypatch.setattr(
        "app.services.chunk_purge_service.IndexVersionRepository",
        lambda *a, **kw: fake_version_repo,
    )
    monkeypatch.setattr(
        "app.services.chunk_purge_service.OutboxService",
        lambda *a, **kw: fake_outbox,
    )
    return fake_chunk_repo, fake_outbox


def test_purge_kb_all_versions_deletes_once_per_version(monkeypatch, fake_db):
    """The whole point of this path is one PG delete per index
    version, not one per document."""
    fake_chunk_repo, fake_outbox = _install_fakes(monkeypatch, ["v1", "v2", "v3"])

    removed = asyncio.run(purge_kb_all_versions(fake_db, "t1", "kb-1"))

    # 3 versions => 3 SQL deletes, regardless of how many documents
    # the KB contains.
    assert fake_chunk_repo.delete_by_kb_version.call_count == 3
    assert removed == 21  # 7 chunks * 3 versions


def test_purge_kb_all_versions_emits_outbox_events_per_version(monkeypatch, fake_db):
    """ES cleanup is announced through the outbox, one event per
    version, so the projector can converge the derived index."""
    _fake_chunk_repo, fake_outbox = _install_fakes(monkeypatch, ["v1", "v2", "v3"])

    asyncio.run(purge_kb_all_versions(fake_db, "t1", "kb-1"))

    assert fake_outbox.version_events == [
        {"tenant_id": "t1", "kb_id": "kb-1", "index_version": "v1"},
        {"tenant_id": "t1", "kb_id": "kb-1", "index_version": "v2"},
        {"tenant_id": "t1", "kb_id": "kb-1", "index_version": "v3"},
    ]
    # A KB-wide event covers every version at once, so a partially
    # applied projection can still converge.
    assert fake_outbox.kb_events == [{"tenant_id": "t1", "kb_id": "kb-1"}]


def test_purge_kb_all_versions_makes_no_direct_es_calls(monkeypatch, fake_db):
    """The purge path must not talk to Elasticsearch directly — ES is
    a derived index and its cleanup is a projection of the PG delete."""
    _install_fakes(monkeypatch, ["v1"])

    def _explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("the purge path must not call Elasticsearch directly")

    # ``raising=False`` because the purge module deliberately does not
    # import the Elasticsearch provider at all any more.
    monkeypatch.setattr(
        "app.services.chunk_purge_service.ElasticsearchKeywordSearchProvider",
        _explode,
        raising=False,
    )

    asyncio.run(purge_kb_all_versions(fake_db, "t1", "kb-1"))


def test_purge_kb_all_versions_without_versions_is_a_noop(monkeypatch, fake_db):
    fake_chunk_repo, fake_outbox = _install_fakes(monkeypatch, [])

    removed = asyncio.run(purge_kb_all_versions(fake_db, "t1", "kb-1"))

    assert removed == 0
    assert fake_chunk_repo.delete_by_kb_version.call_count == 0
    assert fake_outbox.version_events == []
    assert fake_outbox.kb_events == []


def test_purge_document_chunks_emits_document_event(monkeypatch, fake_db):
    """A per-document purge deletes the PG rows and announces the ES
    cleanup for that document."""
    fake_chunk_repo = AsyncMock()
    fake_outbox = _FakeOutbox()
    monkeypatch.setattr(
        "app.services.chunk_purge_service.ChunkRepository",
        lambda *a, **kw: fake_chunk_repo,
    )
    monkeypatch.setattr(
        "app.services.chunk_purge_service.OutboxService",
        lambda *a, **kw: fake_outbox,
    )
    monkeypatch.setattr(
        "app.services.chunk_purge_service._resolve_tenant_id",
        lambda db, document_id: "t1",
    )

    from app.services.chunk_purge_service import purge_document_chunks

    asyncio.run(
        purge_document_chunks(fake_db, "doc-1", index_version="v2", tenant_id="t1")
    )

    fake_chunk_repo.delete_by_document_id.assert_called_once_with(
        "doc-1", index_version="v2"
    )
    assert fake_outbox.document_events == [
        {"tenant_id": "t1", "document_id": "doc-1", "index_version": "v2"}
    ]
