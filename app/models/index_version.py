from datetime import UTC, datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.index_schema import CURRENT_INDEX_SCHEMA
from app.db.base import Base


def utc_now() -> datetime:
    return datetime.now(UTC)


class KnowledgeBaseIndexVersion(Base):
    """One build of one knowledge base's index.

    The row doubles as the build state machine. ``status`` moves
    ``building`` → ``ready`` → ``active`` (or → ``failed``), and the
    ``completed_batches`` / ``total_batches`` counters let independent
    batch tasks converge on finalisation without a Celery ``chain``.

    Previously the rebuild was a Celery ``chain``: a single failing
    batch aborted the chain, so the finalisation task never ran and the
    version stayed ``building`` forever — which permanently locked the
    knowledge base. The counters below make the flow convergent and
    recoverable.
    """

    __tablename__ = "knowledge_base_index_versions"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "kb_id", "version", name="uq_kb_index_versions_tenant_kb_version"
        ),
        UniqueConstraint(
            "build_id", name="uq_kb_index_versions_build_id"
        ),
        CheckConstraint(
            "status IN ('building', 'ready', 'active', 'failed', 'archived')",
            name="ck_kb_index_versions_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    kb_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Build generation — a monotonic counter (``v3``, ``v4``, ...).
    #: It no longer carries the index *format*; see ``schema_version``.
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    #: Index *format* (``v1`` / ``v2``). Orthogonal to the generation.
    schema_version: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=CURRENT_INDEX_SCHEMA,
        server_default=CURRENT_INDEX_SCHEMA,
    )
    #: Stable identity of this build. Every chunk of the build carries
    #: the same ``build_id``, which makes "which build does this row
    #: belong to?" answerable without joining the version table.
    build_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    document_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # --- Build state machine counters -------------------------------------
    # Number of batches dispatched for this build.
    total_batches: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Number of batches that finished successfully. Each batch task
    # increments this in its own transaction.
    completed_batches: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Number of batches that failed. A non-zero value means the build
    # cannot reach ``ready`` and must converge to ``failed``.
    failed_batches: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Documents indexed so far (exact, not an approximation).
    indexed_document_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    knowledge_base = relationship("KnowledgeBase", back_populates="index_versions")
