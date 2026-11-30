"""Add the transactional outbox table.

The outbox makes PostgreSQL the single source of truth for chunk data.
Every chunk mutation now writes the data change and an outbox event in
one transaction; a projector applies the event to Elasticsearch
afterwards. This replaces the old "write PG, then write ES, then
roll back PG if ES fails" ordering that caused silent data loss.

Revision ID: 0013_outbox_events
Revises: 0012_research_task_table
Create Date: 2026-10-23
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

# revision identifiers, used by Alembic.
revision: str = "0013_outbox_events"
down_revision: str | None = "0012_research_task_table"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "outbox_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("aggregate_type", sa.String(length=32), nullable=False),
        sa.Column("aggregate_id", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column(
            "payload",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
    )
    # The projector scans for unprocessed events in creation order.
    op.create_index(
        "ix_outbox_unprocessed",
        "outbox_events",
        ["processed_at", "created_at"],
        postgresql_where=sa.text("processed_at IS NULL"),
    )
    op.create_index(
        "ix_outbox_aggregate",
        "outbox_events",
        ["aggregate_type", "aggregate_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_outbox_aggregate", table_name="outbox_events")
    op.drop_index("ix_outbox_unprocessed", table_name="outbox_events")
    op.drop_table("outbox_events")
