"""Persistence helpers for chunks.

Every read method that can return chunk data requires an explicit
``index_version`` scope. Loading chunks "by id" without a version was
the source of the cross-version data leak: a caller could read the
chunks of a different build of the same knowledge base. The
unversioned entry point has been removed entirely.

Read methods accept an optional ``session_factory``. When one is given,
the read opens its own short-lived session, which is what the
concurrent retrieval branches need — a SQLAlchemy session must never
be used by two coroutines at once.
"""

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rag.candidate import Candidate
from app.db.async_session import SessionFactory
from app.models.chunk import Chunk
from app.repositories.session_scope import resolve_session


class ChunkRepository:
    def __init__(
        self,
        db: AsyncSession | None = None,
        *,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self.db = db
        self.session_factory = session_factory

    async def add_many(self, chunks: list[Chunk]) -> None:
        db = self._require_db()
        db.add_all(chunks)
        await db.flush()

    async def count_by_document_id(
        self, document_id: str, index_version: str | None = None
    ) -> int:
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = (
                select(func.count())
                .select_from(Chunk)
                .where(Chunk.document_id == document_id)
            )
            if index_version is not None:
                stmt = stmt.where(Chunk.index_version == index_version)
            return int((await db.scalar(stmt)) or 0)

    async def count_by_kb_id(
        self, tenant_id: str, kb_id: str, index_version: str | None = None
    ) -> int:
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = (
                select(func.count())
                .select_from(Chunk)
                .where(Chunk.tenant_id == tenant_id, Chunk.kb_id == kb_id)
            )
            if index_version is not None:
                stmt = stmt.where(Chunk.index_version == index_version)
            return int((await db.scalar(stmt)) or 0)

    async def count_searchable_by_kb_version(
        self, tenant_id: str, kb_id: str, index_version: str
    ) -> int:
        """Count the chunks of a build that are *projected* to ES.

        A build stores two kinds of rows in PG:

        * searchable chunks — embedded and projected into ES, and
        * ``reference_pointer`` chunks — PG-only navigation aids that
          are deliberately never sent to the keyword index.

        Comparing the raw PG row count against the ES document count
        would therefore always be off by the number of pointers. This
        method counts only the searchable rows, which is exactly what
        the derived index must contain.
        """
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = (
                select(func.count())
                .select_from(Chunk)
                .where(
                    Chunk.tenant_id == tenant_id,
                    Chunk.kb_id == kb_id,
                    Chunk.index_version == index_version,
                )
                .where(
                    or_(
                        Chunk.metadata_["chunk_type"].astext.is_(None),
                        Chunk.metadata_["chunk_type"].astext != "reference_pointer",
                    )
                )
            )
            return int((await db.scalar(stmt)) or 0)

    async def delete_by_document_id(
        self, document_id: str, index_version: str | None = None
    ) -> None:
        db = self._require_db()
        stmt = delete(Chunk).where(Chunk.document_id == document_id)
        if index_version is not None:
            stmt = stmt.where(Chunk.index_version == index_version)
        await db.execute(stmt)
        await db.flush()

    async def delete_by_kb_version(
        self, tenant_id: str, kb_id: str, index_version: str
    ) -> None:
        db = self._require_db()
        stmt = delete(Chunk).where(
            Chunk.tenant_id == tenant_id,
            Chunk.kb_id == kb_id,
            Chunk.index_version == index_version,
        )
        await db.execute(stmt)
        await db.flush()

    async def list_by_kb_version(
        self, tenant_id: str, kb_id: str, index_version: str
    ) -> list[Chunk]:
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = (
                select(Chunk)
                .where(
                    Chunk.tenant_id == tenant_id,
                    Chunk.kb_id == kb_id,
                    Chunk.index_version == index_version,
                )
                .order_by(Chunk.document_id, Chunk.order_index)
            )
            result = await db.scalars(stmt)
            return list(result.all())

    async def iter_all_for_projection(self) -> list[Chunk]:
        """Every chunk in the database, for a full ES rebuild from PG.

        Returns a list rather than a generator so the caller controls
        the transaction lifetime (the list is materialised inside the
        caller's transaction).
        """
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = select(Chunk).order_by(Chunk.tenant_id, Chunk.kb_id, Chunk.id)
            result = await db.scalars(stmt)
            return list(result.all())

    async def get_by_ids_in_scope(
        self,
        chunk_ids: list[str],
        *,
        tenant_id: str,
        kb_id: str,
        index_version: str,
    ) -> list[Chunk]:
        if not chunk_ids:
            return []
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = select(Chunk).where(
                Chunk.id.in_(chunk_ids),
                Chunk.tenant_id == tenant_id,
                Chunk.kb_id == kb_id,
                Chunk.index_version == index_version,
            )
            result = await db.scalars(stmt)
            return list(result.all())

    async def find_neighbors(
        self,
        *,
        tenant_id: str,
        kb_id: str,
        document_id: str,
        index_version: str,
        order_indexes: list[int],
        section_id: str | None = None,
    ) -> list[Chunk]:
        if not order_indexes:
            return []
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = select(Chunk).where(
                Chunk.tenant_id == tenant_id,
                Chunk.kb_id == kb_id,
                Chunk.document_id == document_id,
                Chunk.index_version == index_version,
                Chunk.order_index.in_(order_indexes),
            )
            if section_id is not None:
                stmt = stmt.where(Chunk.section_id == section_id)
            result = await db.scalars(stmt)
            return list(result.all())

    async def first_in_section(
        self,
        *,
        tenant_id: str,
        kb_id: str,
        document_id: str,
        index_version: str,
        section_id: str,
    ) -> Chunk | None:
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = (
                select(Chunk)
                .where(
                    Chunk.tenant_id == tenant_id,
                    Chunk.kb_id == kb_id,
                    Chunk.document_id == document_id,
                    Chunk.index_version == index_version,
                    Chunk.section_id == section_id,
                )
                .order_by(Chunk.order_index)
                .limit(1)
            )
            return await db.scalar(stmt)

    async def find_neighbors_batch(
        self,
        anchors: list[Candidate],
        *,
        tenant_id: str,
        allowed_kb_ids: list[str],
    ) -> list[Chunk]:
        conditions = []
        for anchor in anchors:
            order_index = anchor.order_index
            section_id = anchor.section_id
            if not isinstance(order_index, int) or not section_id:
                continue
            conditions.append(
                and_(
                    Chunk.kb_id == anchor.kb_id,
                    Chunk.document_id == anchor.document_id,
                    Chunk.index_version == anchor.index_version,
                    Chunk.section_id == section_id,
                    Chunk.order_index.in_([order_index - 1, order_index + 1]),
                )
            )
        if not conditions:
            return []
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = select(Chunk).where(
                Chunk.tenant_id == tenant_id,
                Chunk.kb_id.in_(allowed_kb_ids),
                or_(*conditions),
            )
            result = await db.scalars(stmt)
            return list(result.all())

    async def first_in_sections_batch(
        self,
        anchors: list[Candidate],
        *,
        tenant_id: str,
        allowed_kb_ids: list[str],
    ) -> list[Chunk]:
        conditions = []
        for anchor in anchors:
            parent_section_id = anchor.parent_section_id
            if not parent_section_id:
                continue
            conditions.append(
                and_(
                    Chunk.kb_id == anchor.kb_id,
                    Chunk.document_id == anchor.document_id,
                    Chunk.index_version == anchor.index_version,
                    Chunk.section_id == parent_section_id,
                )
            )
        if not conditions:
            return []
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = (
                select(Chunk)
                .where(
                    Chunk.tenant_id == tenant_id,
                    Chunk.kb_id.in_(allowed_kb_ids),
                    or_(*conditions),
                )
                .order_by(Chunk.order_index)
            )
            result = await db.scalars(stmt)
            chunks = list(result.all())
        first_by_section: dict[tuple[str, str, str, str], Chunk] = {}
        for chunk in chunks:
            key = (chunk.kb_id, chunk.document_id, chunk.index_version, str(chunk.section_id))
            first_by_section.setdefault(key, chunk)
        return list(first_by_section.values())

    async def get_by_ids_in_versioned_scope(
        self,
        chunk_ids: list[str],
        *,
        tenant_id: str,
        index_versions: dict[str, str],
    ) -> list[Chunk]:
        """Load chunks restricted to the ``(kb_id, index_version)`` pairs.

        This is the **only** supported way to load chunks by id for
        retrieval. The unversioned
        ``get_by_ids_in_allowed_scope`` entry point was removed
        because it allowed a caller to read chunks from any index
        version of a knowledge base — the cross-version data leak.
        """
        if not chunk_ids or not index_versions:
            return []
        version_conditions = [
            and_(Chunk.kb_id == kb_id, Chunk.index_version == index_version)
            for kb_id, index_version in index_versions.items()
        ]
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = select(Chunk).where(
                Chunk.id.in_(chunk_ids),
                Chunk.tenant_id == tenant_id,
                or_(*version_conditions),
            )
            result = await db.scalars(stmt)
            return list(result.all())

    def _require_db(self) -> AsyncSession:
        if self.db is None:
            raise RuntimeError(
                "this operation requires an ambient session; "
                "construct the repository with a session"
            )
        return self.db
