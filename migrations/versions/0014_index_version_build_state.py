"""Add build state machine counters to the index version table.

The rebuild flow used to be a Celery ``chain``: a single failing batch
aborted the chain, the finalisation task never ran, and the version
stayed ``building`` forever — permanently locking the knowledge base.

These counters make the build convergent: every batch task increments
``completed_batches`` in its own transaction, and whichever task
observes ``completed_batches == total_batches`` performs the
finalisation. A failed batch increments ``failed_batches`` and pushes
the version to ``failed`` instead of leaving it dangling.

Revision ID: 0014_index_version_build_state
Revises: 0013_outbox_events
Create Date: 2026-10-23
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0014_index_version_build_state"
down_revision: str | None = "0013_outbox_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "knowledge_base_index_versions",
        sa.Column(
            "total_batches",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "knowledge_base_index_versions",
        sa.Column(
            "completed_batches",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "knowledge_base_index_versions",
        sa.Column(
            "failed_batches",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "knowledge_base_index_versions",
        sa.Column(
            "indexed_document_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    op.drop_column("knowledge_base_index_versions", "indexed_document_count")
    op.drop_column("knowledge_base_index_versions", "failed_batches")
    op.drop_column("knowledge_base_index_versions", "completed_batches")
    op.drop_column("knowledge_base_index_versions", "total_batches")
