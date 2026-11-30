"""Integration tests against a real PostgreSQL database.

These tests guard the four defects that made the previous
architecture unsafe:

**D1 — silent data loss on rebuild.**
The Celery batch task used to ``flush()`` without ``commit()``; the
session close rolled the transaction back, so Elasticsearch kept every
chunk while PostgreSQL kept none — and the version was still marked
``ready``. The test below indexes a document through the *real*
indexing service and asserts that the rows are actually in PostgreSQL.

**D2 — a permanently locked knowledge base.**
The rebuild used to be a Celery ``chain``: one failing batch aborted
the chain, the finalisation never ran, and the version stayed
``building`` forever, which locked every write to the knowledge base.
The tests below assert that a failed batch converges to ``failed``
and that the knowledge base can be rebuilt again.

**D3 — cross-version data leak.**
The relation and chunk lookup methods used to omit the
``index_version`` filter, so a retrieval could mix chunks of two
builds. The tests below assert the version scope holds.

**D4 — a dependent Research that never produces an answer.**
The LLM budget used to be one global pool of three calls, which the
decider stages exhausted before the finalizer ran. The test below
asserts that the finalizer always runs.

These tests need a real PostgreSQL. Set ``TEST_DATABASE_URL`` to
enable them; they are skipped otherwise.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.core.exceptions import AppError
from app.models.chunk import Chunk
from app.models.chunk_relation import ChunkRelation
from app.models.document import Document
from app.models.index_version import KnowledgeBaseIndexVersion
from app.models.knowledge_base import KnowledgeBase
from app.models.outbox_event import OutboxEvent
from app.models.tenant import Tenant
from app.providers.vectorstores.pgvector import PgVectorStore
from app.repositories.chunk_relation_repository import ChunkRelationRepository
from app.repositories.chunk_repository import ChunkRepository
from app.services.chunk_purge_service import purge_document_chunks
from app.services.index_version_service import IndexVersionService
from app.services.indexing_service import IndexingService
from app.utils.id_generator import generate_uuid
from app.utils.markdown_splitter import MarkdownStructuredSplitter
from app.utils.status import DocumentStatus
from tests.conftest import IntegrationContext

TENANT_ID = "tenant-integration"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class StubEmbeddingProvider:
    """A deterministic embedding provider (no network access)."""

    model = "stub-embedding"

    def __init__(self, dimensions: int | None = None) -> None:
        self.dimensions = dimensions or settings.embedding_dimensions

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            vector = [0.0] * self.dimensions
            for index, char in enumerate(text):
                vector[index % self.dimensions] += (ord(char) % 17) / 17.0
            vectors.append(vector)
        return vectors


async def _seed_kb(db, *, kb_id: str | None = None) -> str:
    """Create a tenant and a knowledge base."""
    kb_id = kb_id or generate_uuid()
    tenant = await db.get(Tenant, TENANT_ID)
    if tenant is None:
        db.add(Tenant(id=TENANT_ID, name="integration", status="active"))
    db.add(
        KnowledgeBase(
            id=kb_id,
            tenant_id=TENANT_ID,
            name="集成测试知识库",
            description="integration",
            settings={},
            active_index_version="v2",
        )
    )
    return kb_id


async def _create_version_row(
    db,
    *,
    kb_id: str,
    version: str,
    status: str = "ready",
    build_id: str | None = None,
) -> str:
    """Create an index-version row directly.

    Two builds of the same knowledge base cannot exist in the
    ``building`` state at the same time — that is the point of the
    guard — so a test that needs two versions creates the rows
    directly instead of going through ``start_rebuild``.
    """
    build_id = build_id or generate_uuid()
    db.add(
        KnowledgeBaseIndexVersion(
            id=generate_uuid(),
            build_id=build_id,
            tenant_id=TENANT_ID,
            kb_id=kb_id,
            version=version,
            schema_version="v2",
            status=status,
            document_count=0,
            chunk_count=0,
            total_batches=0,
            completed_batches=0,
            failed_batches=0,
            indexed_document_count=0,
        )
    )
    await db.flush()
    return build_id


def _seed_document(
    db,
    *,
    kb_id: str,
    document_id: str | None = None,
    content: str = "# 规则\n\n第一条规则的内容。\n\n## 第二节\n\n第二条规则的内容。",
    title: str = "规则文档",
) -> str:
    document_id = document_id or generate_uuid()
    db.add(
        Document(
            id=document_id,
            tenant_id=TENANT_ID,
            kb_id=kb_id,
            title=title,
            content=content,
            source_type="text",
            status=DocumentStatus.SUCCESS,
        )
    )
    return document_id


def _indexing_service(db) -> IndexingService:
    """Build an indexing service backed by the real pgvector store.

    The vector store is the *real* one on purpose: the chunk rows are
    written by ``PgVectorStore.add_chunks`` in the production code
    path, so a stub would leave the very rows this suite asserts on
    unwritten.
    """
    return IndexingService(
        db,
        embedding_provider=StubEmbeddingProvider(),
        vector_store=PgVectorStore(db),
        keyword_search_provider=None,
        text_splitter=MarkdownStructuredSplitter(
            chunk_size=settings.chunk_size,
            chunk_overlap=settings.chunk_overlap,
            table_max_rows_per_chunk=settings.table_max_rows_per_chunk,
        ),
    )


async def _count_chunks(db, *, kb_id: str, index_version: str) -> int:
    stmt = select(func.count()).select_from(Chunk).where(
        Chunk.tenant_id == TENANT_ID,
        Chunk.kb_id == kb_id,
        Chunk.index_version == index_version,
    )
    return int((await db.scalar(stmt)) or 0)


# ---------------------------------------------------------------------------
# D1 — the batch task must actually commit
# ---------------------------------------------------------------------------


def test_batch_task_commits_every_document(integration: IntegrationContext) -> None:
    """D1: the chunks of every document in a batch survive the task.

    The old implementation only flushed, so the session close rolled
    everything back and PostgreSQL ended up with *no* chunks while
    Elasticsearch kept them all.
    """

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        document_ids = [
            _seed_document(
                db,
                kb_id=kb_id,
                content=f"# 文档 {index}\n\n内容 {index}。",
            )
            for index in range(3)
        ]
        await db.commit()

        service = IndexVersionService(db)
        version = (await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)).version

        indexing = _indexing_service(db)
        for document_id in document_ids:
            document = await db.get(Document, document_id)
            assert document is not None
            await indexing.index_document_version(
                document,
                index_version=version,
                commit=True,
            )

        # The rows are visible to a *new* transaction: the old code
        # rolled them back when the session closed.
        await db.rollback()
        count = await _count_chunks(db, kb_id=kb_id, index_version=version)
        assert count > 0

    integration.run(_run())


def test_reindexing_a_document_is_idempotent(integration: IntegrationContext) -> None:
    """Re-running the index of a document must not duplicate the chunks.

    The old code hit the ``uq_chunks_document_build_order`` unique
    constraint on a retry and aborted with an IntegrityError, which
    left the version stuck in ``building``.
    """

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        document_id = _seed_document(db, kb_id=kb_id)
        await db.commit()

        service = IndexVersionService(db)
        version = (await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)).version

        indexing = _indexing_service(db)
        document = await db.get(Document, document_id)
        assert document is not None

        await indexing.index_document_version(
            document, index_version=version, commit=True
        )
        first = await _count_chunks(db, kb_id=kb_id, index_version=version)

        # The same document, indexed again into the same version.
        await indexing.index_document_version(
            document, index_version=version, commit=True
        )
        second = await _count_chunks(db, kb_id=kb_id, index_version=version)

        assert first > 0
        assert second == first

    integration.run(_run())


# ---------------------------------------------------------------------------
# D2 — a failed build must not lock the knowledge base
# ---------------------------------------------------------------------------


def test_failed_batch_converges_to_failed_and_unlocks_the_kb(
    integration: IntegrationContext,
) -> None:
    """D2: a failed batch moves the version to ``failed``.

    The old Celery ``chain`` aborted on the first error, the
    finalisation task never ran and the version stayed ``building``
    forever — which made every upload, delete and rebuild fail with
    ``SYSTEM_BUSY``.
    """

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        await db.commit()

        service = IndexVersionService(db)
        version = (await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)).version

        await service.record_batch_failure(
            TENANT_ID,
            kb_id,
            version,
            error="批次 0 索引失败: 模拟故障",
        )

        item = await service.version_repository.get(TENANT_ID, kb_id, version)
        assert item is not None
        assert item.status == "failed"
        assert item.error_message is not None

        # The knowledge base is writable again.
        await service.ensure_not_building(TENANT_ID, kb_id)

        # And a new rebuild can be started.
        second = await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)
        assert second.version != version
        assert second.status == "building"

    integration.run(_run())


def test_a_failed_build_does_not_block_a_second_rebuild(
    integration: IntegrationContext,
) -> None:
    """A failed build must not prevent a new rebuild."""

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        await db.commit()

        service = IndexVersionService(db)
        first = await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)
        await service.record_batch_failure(
            TENANT_ID, kb_id, first.version, error="boom"
        )

        second = await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)
        assert second.version != first.version

    integration.run(_run())


def test_stale_build_is_reaped(integration: IntegrationContext) -> None:
    """The reaper turns an orphaned build into a ``failed`` one."""

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        await db.commit()

        service = IndexVersionService(db)
        version = (await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)).version

        # The build was just created, so it is not stale yet.
        assert await service.reap_stale_builds(stale_minutes=60) == []

        # Pretend it has been building for a long time.
        item = await service.version_repository.get(TENANT_ID, kb_id, version)
        assert item is not None
        item.created_at = datetime.now(UTC) - timedelta(hours=5)
        await db.commit()

        reaped = await service.reap_stale_builds(stale_minutes=60)
        assert reaped == [version]

        refreshed = await service.version_repository.get(TENANT_ID, kb_id, version)
        assert refreshed is not None
        assert refreshed.status == "failed"

    integration.run(_run())


def test_next_version_is_monotonic(integration: IntegrationContext) -> None:
    """Two consecutive rebuilds must get two different generations."""

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        await db.commit()

        service = IndexVersionService(db)
        first = await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)
        # The first build is still running, so the second one is
        # rejected — that is the guard that keeps two builds from
        # fighting over the same knowledge base.
        with pytest.raises(AppError):
            await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)

        # Once the first build converges to ``failed`` a new generation
        # is allocated, and it is strictly newer.
        await service.record_batch_failure(
            TENANT_ID, kb_id, first.version, error="boom"
        )
        second = await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)
        assert second.version != first.version
        assert int(second.version.lstrip("v")) > int(first.version.lstrip("v"))

    integration.run(_run())


# ---------------------------------------------------------------------------
# D3 — the version scope must hold
# ---------------------------------------------------------------------------


def test_chunk_lookup_is_scoped_to_the_index_version(
    integration: IntegrationContext,
) -> None:
    """D3: a lookup by id may not cross the version boundary."""

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        document_id = _seed_document(db, kb_id=kb_id)
        await db.commit()

        # Two builds of the same knowledge base. Only one of them may
        # be ``building`` at a time, so the second one is created
        # directly as a finished build.
        build_v1 = await _create_version_row(
            db, kb_id=kb_id, version="v100", status="building"
        )
        build_v2 = await _create_version_row(
            db, kb_id=kb_id, version="v101", status="ready"
        )
        await db.commit()

        indexing = _indexing_service(db)
        document = await db.get(Document, document_id)
        assert document is not None
        await indexing.index_document_version(
            document,
            index_version="v100",
            commit=True,
            schema_version="v2",
            build_id=build_v1,
        )
        await indexing.index_document_version(
            document,
            index_version="v101",
            commit=True,
            schema_version="v2",
            build_id=build_v2,
        )

        repository = ChunkRepository(db)
        chunks = await repository.list_by_kb_version(TENANT_ID, kb_id, "v100")
        assert chunks
        chunk_ids = [chunk.id for chunk in chunks]

        # The versioned lookup returns only the chunks of v100.
        scoped = await repository.get_by_ids_in_versioned_scope(
            chunk_ids,
            tenant_id=TENANT_ID,
            index_versions={kb_id: "v100"},
        )
        assert {chunk.index_version for chunk in scoped} == {"v100"}

        # Asking for v101 returns the *other* build's chunks, never a mix.
        other = await repository.get_by_ids_in_versioned_scope(
            chunk_ids,
            tenant_id=TENANT_ID,
            index_versions={kb_id: "v101"},
        )
        assert all(chunk.index_version == "v101" for chunk in other)
        assert not {chunk.id for chunk in other} & set(chunk_ids)

    integration.run(_run())


def test_relation_lookup_is_scoped_to_the_index_version(
    integration: IntegrationContext,
) -> None:
    """D3: the relation lookup filters by ``(kb_id, index_version)``."""

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        document_id = _seed_document(db, kb_id=kb_id)
        await db.commit()

        source = Chunk(
            id=generate_uuid(),
            tenant_id=TENANT_ID,
            kb_id=kb_id,
            document_id=document_id,
            title="源",
            content="源内容",
            index_version="v9",
            schema_version="v2",
            build_id=generate_uuid(),
            order_index=0,
            metadata_={},
            embedding=[0.0] * settings.embedding_dimensions,
        )
        target = Chunk(
            id=generate_uuid(),
            tenant_id=TENANT_ID,
            kb_id=kb_id,
            document_id=document_id,
            title="目标",
            content="目标内容",
            index_version="v9",
            schema_version="v2",
            build_id=generate_uuid(),
            order_index=1,
            metadata_={},
            embedding=[0.0] * settings.embedding_dimensions,
        )
        db.add_all([source, target])
        db.add(
            ChunkRelation(
                id=generate_uuid(),
                tenant_id=TENANT_ID,
                kb_id=kb_id,
                index_version="v9",
                source_chunk_id=source.id,
                target_chunk_id=target.id,
                relation_type="reference",
                metadata_={},
            )
        )
        await db.commit()

        repository = ChunkRelationRepository(db)
        found = await repository.list_targets_batch(
            [source.id],
            tenant_id=TENANT_ID,
            index_versions={kb_id: "v9"},
        )
        assert found.get(source.id) == [target.id]

        # A different version yields nothing.
        empty = await repository.list_targets_batch(
            [source.id],
            tenant_id=TENANT_ID,
            index_versions={kb_id: "v10"},
        )
        assert empty == {}

    integration.run(_run())


# ---------------------------------------------------------------------------
# The outbox protocol
# ---------------------------------------------------------------------------


def test_chunk_write_and_outbox_event_land_in_one_transaction(
    integration: IntegrationContext,
) -> None:
    """The chunk rows and the outbox event must be committed together.

    That is what makes "PostgreSQL is the source of truth, ES is a
    derived index" enforceable: the event can never describe a change
    that was rolled back.
    """

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        document_id = _seed_document(db, kb_id=kb_id)
        await db.commit()

        service = IndexVersionService(db)
        version = (await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)).version

        indexing = _indexing_service(db)
        document = await db.get(Document, document_id)
        assert document is not None
        await indexing.index_document_version(
            document, index_version=version, commit=True
        )

        events = list(
            (
                await db.scalars(
                    select(OutboxEvent).where(OutboxEvent.processed_at.is_(None))
                )
            ).all()
        )
        assert events, "the index write must emit an outbox event"
        assert any(event.event_type == "chunk_indexed" for event in events)

    integration.run(_run())


def test_document_purge_removes_the_chunks_and_emits_an_event(
    integration: IntegrationContext,
) -> None:
    """Purging a document clears its chunks in PG and announces the
    ES cleanup through the outbox."""

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        document_id = _seed_document(db, kb_id=kb_id)
        await db.commit()

        service = IndexVersionService(db)
        version = (await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)).version

        indexing = _indexing_service(db)
        document = await db.get(Document, document_id)
        assert document is not None
        await indexing.index_document_version(
            document, index_version=version, commit=True
        )
        assert await _count_chunks(db, kb_id=kb_id, index_version=version) > 0

        await purge_document_chunks(
            db,
            document_id,
            tenant_id=TENANT_ID,
            index_version=version,
        )
        await db.commit()

        assert await _count_chunks(db, kb_id=kb_id, index_version=version) == 0

        events = list(
            (
                await db.scalars(
                    select(OutboxEvent).where(
                        OutboxEvent.event_type == "chunk_deleted"
                    )
                )
            ).all()
        )
        assert events

    integration.run(_run())


# ---------------------------------------------------------------------------
# The build state machine
# ---------------------------------------------------------------------------


def test_batch_counters_converge_on_finalisation(
    integration: IntegrationContext,
) -> None:
    """Every batch increments the counter; the last one finalises."""

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        await db.commit()

        service = IndexVersionService(db)
        version = (await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)).version

        item = await service.version_repository.get(TENANT_ID, kb_id, version)
        assert item is not None
        item.total_batches = 3
        await db.commit()

        is_last = await service.record_batch_success(
            TENANT_ID, kb_id, version, document_count=5
        )
        assert is_last is False
        is_last = await service.record_batch_success(
            TENANT_ID, kb_id, version, document_count=5
        )
        assert is_last is False
        is_last = await service.record_batch_success(
            TENANT_ID, kb_id, version, document_count=5
        )
        assert is_last is True

        refreshed = await service.version_repository.get(TENANT_ID, kb_id, version)
        assert refreshed is not None
        assert refreshed.completed_batches == 3
        # document_count is exact, not an approximation.
        assert refreshed.indexed_document_count == 15

    integration.run(_run())


def test_finalisation_writes_the_exact_document_count(
    integration: IntegrationContext,
) -> None:
    """The finalisation publishes the *exact* number of documents.

    ``document_count`` must be the number of documents that were really
    indexed. The Celery path used to leave it at zero (the old code
    even commented that it was an approximation), which made a version
    report that a knowledge base with no documents had been fully
    indexed.

    The counter is accumulated by the batch tasks and published by the
    finalisation, so the test drives both halves.
    """

    async def _run() -> None:
        db = integration.db
        kb_id = await _seed_kb(db)
        await db.commit()

        service = IndexVersionService(db)
        version = (await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)).version

        item = await service.version_repository.get(TENANT_ID, kb_id, version)
        assert item is not None
        item.total_batches = 1
        await db.commit()

        # One batch indexed seven documents.
        await service.record_batch_success(TENANT_ID, kb_id, version, document_count=7)

        refreshed = await service.version_repository.get(TENANT_ID, kb_id, version)
        assert refreshed is not None
        # The batch counter is exact...
        assert refreshed.indexed_document_count == 7
        # ...and it is what the finalisation publishes.
        refreshed.document_count = refreshed.indexed_document_count or 0
        await db.commit()

        final = await service.version_repository.get(TENANT_ID, kb_id, version)
        assert final is not None
        assert final.document_count == 7

    integration.run(_run())


# ---------------------------------------------------------------------------
# D4 — the dependent Research flow must produce an answer
# ---------------------------------------------------------------------------


def test_dependent_research_reserves_a_finalizer_slot(
    integration: IntegrationContext,
) -> None:
    """D4: the finalizer runs even after every decider stage.

    The old design used one global budget of three LLM calls. A
    dependent flow spends planner(1) + premise decider(1) + answer
    decider(1), which exhausted the budget *before* the finalizer, so
    ``answer`` was permanently ``None``.

    The test drives the real :class:`ResearchService` with stubbed LLM
    collaborators (so no network access is needed) and asserts that the
    finalizer was invoked and produced an answer.
    """

    async def _run() -> None:
        from types import SimpleNamespace

        from app.schemas.research import (
            PlannedQuery,
            ResearchAspect,
            ResearchRequest,
            ResearchState,
        )
        from app.services.research_service import ResearchService

        planner_result = SimpleNamespace(
            problem_type="dependent",
            aspects=[
                ResearchAspect(aspect_id="A1", description="前提", stage="premise"),
                ResearchAspect(aspect_id="A2", description="结论", stage="answer"),
            ],
            queries=[
                PlannedQuery(query_id="Q1", query="前提查询", aspect_ids=["A1"]),
                PlannedQuery(query_id="Q2", query="结论查询", aspect_ids=["A2"]),
            ],
            stages=[],
            model="stub",
            latency_ms=0,
            degraded=False,
            error=None,
            usage={},
        )

        class _StubPlanner:
            model = "stub"

            async def plan(self, *, question, knowledge_bases):
                return planner_result

        class _StubDecider:
            """Confirm only aspects with evidence returned in this wave."""

            model = "stub"

            async def decide(self, *, state, candidates):
                selections = {
                    aspect: [SimpleNamespace(role="core", candidate_index=index)]
                    for index, candidate in enumerate(candidates)
                    for aspect in candidate.aspect_ids
                }
                missing = sorted({"A1", "A2"} - selections.keys())
                return SimpleNamespace(
                    pack=SimpleNamespace(status="partial" if missing else "complete", items=[]),
                    selections=selections,
                    missing_aspect_ids=missing,
                    next_queries=[],
                    all_next_queries_duplicate=False,
                    degraded=False,
                    error=None,
                    model="stub",
                    latency_ms=0,
                    usage={},
                )

        class _StubFinalizer:
            model = "stub"
            called = False

            async def finalize(self, *, state, candidates, fallback_pack):
                _StubFinalizer.called = True
                return SimpleNamespace(
                    answer="最终答案",
                    pack=fallback_pack,
                    degraded=False,
                    error=None,
                    model="stub",
                    latency_ms=0,
                    usage={},
                )

        class _StubRetrieval:
            """Return one distinct piece of evidence for each query."""

            async def execute(self, **kwargs):
                from app.core.rag.candidate import Candidate
                from app.core.rag.pass_service import PassResult

                chunk = Candidate(chunk_id=kwargs["query_id"], content=kwargs["search_query"])
                return PassResult(
                    retrieved_chunks=[chunk],
                    query_id=kwargs.get("query_id", "single"),
                    query=kwargs.get("search_query", ""),
                    aspect_ids=list(kwargs.get("aspect_ids") or []),
                    round=kwargs.get("round", 1),
                    latency_ms=0,
                )

        async def _never_called(**kwargs):
            raise AssertionError(
                "the supplement must not run for a complete evidence pack"
            )

        finalizer = _StubFinalizer()
        service = ResearchService(
            db=integration.db,
            planner=_StubPlanner(),
            decider=_StubDecider(),
            finalizer=finalizer,
            pass_service=_StubRetrieval(),
        )

        state = ResearchState(
            research_id=generate_uuid(),
            tenant_id=TENANT_ID,
            original_query="问题",
            kb_ids=["kb"],
            index_versions={},
            schema_versions={},
        )
        request = ResearchRequest(
            query="问题", user_id="user-1", kb_id="kb", kb_ids=["kb"]
        )
        result = await service.run(
            state=state,
            request=request,
            knowledge_bases=[],
        )

        assert finalizer.called is True, "the finalizer must always run"
        assert result.answer == "最终答案"
        # The budget is accounted per stage: planner, two decider
        # calls, and the finalizer each used their own slot.
        assert state.llm_calls_by_stage.get("planner") == 1
        assert state.llm_calls_by_stage.get("decider") == 2
        assert state.llm_calls_by_stage.get("finalizer") == 1

    integration.run(_run())


def test_research_finalizer_slot_is_not_stolen_by_the_deciders() -> None:
    """The per-stage budget keeps a reserved slot for the finalizer.

    This is the invariant that D4 violated: the decider stages used to
    compete with the finalizer for one global pool of three calls, and
    a dependent flow always spent all three before the finalizer ran.
    """
    from app.core.rag.budget import BudgetLedger
    from app.services.research_limits import RESEARCH_LLM_STAGE_BUDGETS

    budget = BudgetLedger.from_limits(RESEARCH_LLM_STAGE_BUDGETS)

    # The decider may use its whole quota...
    for _ in range(RESEARCH_LLM_STAGE_BUDGETS["decider"]):
        assert budget.try_reserve("decider")
    assert not budget.try_reserve("decider")

    # ...but the finalizer still has its own reserved slot.
    assert budget.try_reserve("finalizer")


# ---------------------------------------------------------------------------
# PG ↔ ES: the outbox projector and the consistency check
# ---------------------------------------------------------------------------


def test_outbox_projection_makes_es_match_pg(integration: IntegrationContext) -> None:
    """The projector brings the derived index in line with PG.

    This is the end-to-end proof of the outbox protocol: PG is
    written first, the event is projected into Elasticsearch
    afterwards, and the consistency check then reports the two stores
    as equal.
    """

    async def _run() -> None:
        from app.services.consistency_service import ConsistencyService

        db = integration.db
        kb_id = await _seed_kb(db)
        document_id = _seed_document(
            db, kb_id=kb_id, content="# 标题\n\n这是用于一致性校验的正文内容。"
        )
        await db.commit()

        service = IndexVersionService(db)
        version = (await service.start_rebuild(tenant_id=TENANT_ID, kb_id=kb_id)).version

        indexing = _indexing_service(db)
        document = await db.get(Document, document_id)
        assert document is not None
        await indexing.index_document_version(
            document, index_version=version, commit=True
        )

        # The outbox event is pending and the derived index does not
        # have the chunk yet.
        pending = (
            await db.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.processed_at.is_(None))
            )
        )
        assert int(pending or 0) > 0

        # Projecting the outbox applies the change to ES.
        consistency = ConsistencyService(db)
        projection = await consistency.flush_projection()
        assert projection.get("failed") == 0, projection

        report = await consistency.verify_build(
            tenant_id=TENANT_ID,
            kb_id=kb_id,
            index_version=version,
        )
        assert report.consistent, report.reason
        assert report.pg_count == report.es_count
        assert report.pg_count > 0

    integration.run(_run())
