from datetime import UTC, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.config import settings
from app.core.index_schema import CURRENT_INDEX_SCHEMA
from app.core.index_versions import DEFAULT_INDEX_VERSION
from app.db.base import Base


def utc_now() -> datetime:
    return datetime.now(UTC)


class Chunk(Base):
    __tablename__ = "chunks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    kb_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    document_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    retrieval_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    index_version: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=DEFAULT_INDEX_VERSION,
        server_default=DEFAULT_INDEX_VERSION,
        index=True,
    )
    #: Index *format* of the build this chunk belongs to (``v1`` / ``v2``).
    #: Orthogonal to ``index_version``, which is the build generation.
    schema_version: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=CURRENT_INDEX_SCHEMA,
        server_default=CURRENT_INDEX_SCHEMA,
    )
    #: Identity of the build this chunk belongs to. The chunk uniqueness
    #: constraint is keyed on ``(document_id, build_id, order_index)``,
    #: so two builds of the same document never collide.
    build_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    section_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_section_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    order_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, default=dict)
    embedding: Mapped[list[float]] = mapped_column(Vector(settings.embedding_dimensions))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    document = relationship("Document", back_populates="chunks")
