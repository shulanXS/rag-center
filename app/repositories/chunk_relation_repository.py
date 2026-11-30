"""Persistence helpers for chunk relations.

Reads accept an optional ``session_factory`` so that concurrent
retrieval branches never share a session.
"""

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.async_session import SessionFactory
from app.models.chunk_relation import ChunkRelation
from app.repositories.session_scope import resolve_session


class ChunkRelationRepository:
    def __init__(
        self,
        db: AsyncSession | None = None,
        *,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self.db = db
        self.session_factory = session_factory

    async def add_many(self, relations: list[ChunkRelation]) -> None:
        db = self._require_db()
        if relations:
            db.add_all(relations)
            await db.flush()

    async def delete_by_kb_version(
        self, tenant_id: str, kb_id: str, index_version: str
    ) -> None:
        db = self._require_db()
        stmt = delete(ChunkRelation).where(
            ChunkRelation.tenant_id == tenant_id,
            ChunkRelation.kb_id == kb_id,
            ChunkRelation.index_version == index_version,
        )
        await db.execute(stmt)
        await db.flush()

    async def list_targets(
        self,
        source_chunk_id: str,
        *,
        tenant_id: str,
        kb_id: str,
        index_version: str,
        limit: int,
    ) -> list[str]:
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = (
                select(ChunkRelation.target_chunk_id)
                .where(
                    ChunkRelation.source_chunk_id == source_chunk_id,
                    ChunkRelation.tenant_id == tenant_id,
                    ChunkRelation.kb_id == kb_id,
                    ChunkRelation.index_version == index_version,
                    ChunkRelation.relation_type == "reference",
                )
                .order_by(ChunkRelation.created_at)
                .limit(limit)
            )
            result = await db.scalars(stmt)
            return list(result.all())

    async def list_targets_batch(
        self,
        source_chunk_ids: list[str],
        *,
        tenant_id: str,
        index_versions: dict[str, str],
    ) -> dict[str, list[str]]:
        """Resolve reference targets for a set of source chunks.

        ``index_versions`` maps a knowledge base to the index version
        that the caller is querying. The filter is applied per
        ``(kb_id, index_version)`` pair so a chunk can never be linked
        across index versions — that was the cross-version data leak
        this parameter now prevents.
        """
        if not source_chunk_ids or not index_versions:
            return {}
        version_conditions = [
            and_(
                ChunkRelation.kb_id == kb_id,
                ChunkRelation.index_version == index_version,
            )
            for kb_id, index_version in index_versions.items()
        ]
        async with resolve_session(self.db, self.session_factory) as db:
            stmt = (
                select(ChunkRelation.source_chunk_id, ChunkRelation.target_chunk_id)
                .where(
                    ChunkRelation.source_chunk_id.in_(source_chunk_ids),
                    ChunkRelation.tenant_id == tenant_id,
                    or_(*version_conditions),
                    ChunkRelation.relation_type == "reference",
                )
                .order_by(ChunkRelation.created_at)
            )
            rows = (await db.execute(stmt)).all()
        result: dict[str, list[str]] = {}
        for source_id, target_id in rows:
            targets = result.setdefault(source_id, [])
            if target_id not in targets:
                targets.append(target_id)
        return result

    def _require_db(self) -> AsyncSession:
        if self.db is None:
            raise RuntimeError(
                "this operation requires an ambient session; "
                "construct the repository with a session"
            )
        return self.db
