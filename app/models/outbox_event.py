"""Transactional outbox for the PG → Elasticsearch projection.

The outbox is the glue that makes PostgreSQL the single source of truth
for chunk data while Elasticsearch remains a *derived* index.

The write protocol is:

1. In one PG transaction we write the chunk rows **and** an
   ``outbox_events`` row describing what must happen in ES.
2. The transaction commits. At this point the data is durable in PG,
   which is the only system that must be correct.
3. A projector (``app.tasks.maintenance.project_outbox_events``) picks
   the event up and applies it to ES. If ES is down the event simply
   stays in the table with ``attempts`` incremented and is retried
   later.

The old model wrote PG first and then ES, with a rollback of the PG
transaction on ES failure. That ordering is what produced the silent
data loss documented in the architecture plan: the PG transaction was
rolled back (or never committed) while ES kept the rows.

Deleting data follows the same protocol: PG rows are removed inside the
transaction and a ``chunk_deleted`` event is emitted. ES deletion is a
projection of that event, never a precondition for the PG delete.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# ---------------------------------------------------------------------------
# Event types
# ---------------------------------------------------------------------------

#: A batch of chunks must be (re)indexed into ES.
EVENT_CHUNK_INDEXED = "chunk_indexed"

#: All chunks for a document (optionally scoped to one index version)
#: must be removed from ES.
EVENT_CHUNK_DELETED = "chunk_deleted"

#: All chunks for a (tenant, kb, index version) triple must be removed
#: from ES.
EVENT_KB_VERSION_DELETED = "kb_version_deleted"

#: Every chunk of a knowledge base must be removed from ES.
EVENT_KB_DELETED = "kb_deleted"

#: The whole ES index must be rebuilt from PG.
EVENT_REBUILD_ES = "rebuild_es"

ALL_EVENT_TYPES = (
    EVENT_CHUNK_INDEXED,
    EVENT_CHUNK_DELETED,
    EVENT_KB_VERSION_DELETED,
    EVENT_KB_DELETED,
    EVENT_REBUILD_ES,
)


def utc_now() -> datetime:
    return datetime.now(UTC)


class OutboxEvent(Base):
    """One pending projection of a PG change onto the ES index."""

    __tablename__ = "outbox_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # Coarse grouping so the projector can batch by aggregate.
    aggregate_type: Mapped[str] = mapped_column(String(32), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # Event-specific payload. Kept as JSONB so new event types can be
    # introduced without a schema migration.
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    # NULL until the projector has successfully applied the event.
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Number of projection attempts so far. Incremented on every failed
    # attempt; used to decide when to give up / alert.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Last error message, useful for operators debugging a stuck event.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        # The projector scans for unprocessed events in creation order.
        #
        # The partial-index predicate must be a SQL *expression*
        # (``text(...)``), not a ``Text`` type instance. Using
        # ``Text("processed_at IS NULL")`` makes ``MetaData.create_all``
        # raise ``ArgumentError: SQL expression element for DDL
        # constraint expected`` — which silently breaks every test
        # that builds the schema from the models (including the
        # PostgreSQL integration suite).
        Index(
            "ix_outbox_unprocessed",
            "processed_at",
            "created_at",
            postgresql_where=text("processed_at IS NULL"),
        ),
        Index("ix_outbox_aggregate", "aggregate_type", "aggregate_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debug only
        return (
            f"<OutboxEvent id={self.id} type={self.event_type} "
            f"aggregate={self.aggregate_type}:{self.aggregate_id} "
            f"processed_at={self.processed_at}>"
        )


__all__ = [
    "ALL_EVENT_TYPES",
    "EVENT_CHUNK_DELETED",
    "EVENT_CHUNK_INDEXED",
    "EVENT_KB_DELETED",
    "EVENT_KB_VERSION_DELETED",
    "EVENT_REBUILD_ES",
    "OutboxEvent",
]
