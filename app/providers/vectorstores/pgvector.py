from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.index_schema import CURRENT_INDEX_SCHEMA
from app.core.index_versions import DEFAULT_INDEX_VERSION
from app.core.rag.candidate import Candidate
from app.db.async_session import SessionFactory
from app.models.chunk import Chunk
from app.providers.vectorstores.base import VectorStore
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.session_scope import resolve_session


class PgVectorStore(VectorStore):
    """pgvector-backed vector store.

    The similarity search opens its own session when a session factory
    is supplied. This is what makes it safe to run the vector and the
    BM25 branch of a hybrid retrieval concurrently: the two branches
    never touch the same SQLAlchemy session.
    """

    name = "pgvector"

    def __init__(
        self,
        db: AsyncSession | None = None,
        *,
        session_factory: SessionFactory | None = None,
        document_ids: list[str] | None = None,
        exact: bool = False,
    ) -> None:
        self.document_ids = document_ids
        self.exact = exact
        self.db = db
        self.session_factory = session_factory
        self.chunk_repository = ChunkRepository(db, session_factory=session_factory)

    async def add_chunks(self, chunks: list[dict]) -> None:
        db_chunks = [
            Chunk(
                id=chunk["chunk_id"],
                tenant_id=chunk["tenant_id"],
                kb_id=chunk["kb_id"],
                document_id=chunk["document_id"],
                title=chunk["title"],
                content=chunk["content"],
                retrieval_text=chunk.get("retrieval_text"),
                index_version=chunk.get("index_version", DEFAULT_INDEX_VERSION),
                schema_version=chunk.get("schema_version") or CURRENT_INDEX_SCHEMA,
                build_id=chunk.get("build_id"),
                section_id=chunk.get("section_id"),
                parent_section_id=chunk.get("parent_section_id"),
                order_index=chunk.get("order_index"),
                metadata_=chunk.get("metadata", {}),
                embedding=chunk["embedding"],
            )
            for chunk in chunks
        ]
        await self.chunk_repository.add_many(db_chunks)

    async def similarity_search(
        self,
        query_vector: list[float],
        *,
        tenant_id: str,
        kb_id: str,
        index_version: str | None = None,
        top_k: int = 5,
    ) -> list[Candidate]:
        effective_version = index_version or DEFAULT_INDEX_VERSION
        return await self.similarity_search_scope(
            query_vector,
            tenant_id=tenant_id,
            index_versions={kb_id: effective_version},
            top_k=top_k,
        )

    async def similarity_search_scope(
        self,
        query_vector: list[float],
        *,
        tenant_id: str,
        index_versions: dict[str, str],
        top_k: int = 5,
    ) -> list[Candidate]:
        if not index_versions:
            return []
        distance = Chunk.embedding.cosine_distance(query_vector).label("distance")
        version_scope = or_(
            *[
                and_(Chunk.kb_id == kb_id, Chunk.index_version == index_version)
                for kb_id, index_version in sorted(index_versions.items())
            ]
        )
        stmt = select(Chunk, distance).where(
            Chunk.tenant_id == tenant_id,
            version_scope,
        )
        if self.document_ids is not None:
            stmt = stmt.where(Chunk.document_id.in_(self.document_ids))
        stmt = stmt.where(
            or_(
                Chunk.metadata_["chunk_type"].astext.is_(None),
                Chunk.metadata_["chunk_type"].astext != "reference_pointer",
            )
        )
        stmt = stmt.order_by(distance, Chunk.kb_id, Chunk.id).limit(top_k)
        async with resolve_session(self.db, self.session_factory) as db:
            if self.exact:
                await db.execute(text("SET LOCAL enable_indexscan=off"))
            rows = (await db.execute(stmt)).all()

        results: list[Candidate] = []
        for rank, (chunk, distance_value) in enumerate(rows, start=1):
            score = 1.0 - float(distance_value)
            results.append(
                Candidate(
                    chunk_id=chunk.id,
                    kb_id=chunk.kb_id,
                    document_id=chunk.document_id,
                    index_version=chunk.index_version,
                    title=chunk.title,
                    content=chunk.content,
                    retrieval_text=chunk.retrieval_text,
                    section_id=chunk.section_id,
                    parent_section_id=chunk.parent_section_id,
                    order_index=chunk.order_index,
                    metadata=dict(chunk.metadata_ or {}),
                    score=score,
                    vector_score=score,
                    vector_rank=rank,
                    retrieval_source="vector",
                    best_rank=rank,
                )
            )
        return results

    async def delete_by_document_id(
        self, document_id: str, *, index_version: str | None = None
    ) -> None:
        await self.chunk_repository.delete_by_document_id(document_id, index_version=index_version)
