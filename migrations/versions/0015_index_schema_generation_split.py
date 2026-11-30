"""Split the index version into schema (format) and generation (build).

``index_version`` used to express three things at once: the index
*format* (``v1`` / ``v2``), the *build generation*, and the activation
pointer. This migration makes the format explicit:

* ``knowledge_base_index_versions.schema_version`` — the format.
* ``knowledge_base_index_versions.build_id`` — the identity of one build.
* ``chunks.schema_version`` / ``chunks.build_id`` — the same, denormalised
  onto every chunk so a row can be attributed to a build without a join.

The chunk uniqueness constraint moves from
``(document_id, index_version, order_index)`` to
``(document_id, build_id, order_index)``: two builds of the same
document must not collide, and the build identity is the correct key.

Revision ID: 0015_schema_generation_split
Revises: 0014_index_version_build_state
Create Date: 2026-10-24
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
# NOTE: Alembic stores the revision id in a ``VARCHAR(32)`` column, so
# the identifier must not exceed 32 characters.
revision: str = "0015_schema_generation_split"
down_revision: str | None = "0014_index_version_build_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. Index version table: add the format and build-identity columns.
    # ------------------------------------------------------------------
    op.add_column(
        "knowledge_base_index_versions",
        sa.Column(
            "schema_version",
            sa.String(length=16),
            nullable=False,
            server_default="v2",
        ),
    )
    op.add_column(
        "knowledge_base_index_versions",
        sa.Column("build_id", sa.String(length=36), nullable=True),
    )

    # Backfill the schema from the legacy marker: a version literally
    # named "v1" was built with the legacy format, everything else with
    # the contextual one.
    op.execute(
        """
        UPDATE knowledge_base_index_versions
        SET schema_version = CASE WHEN version = 'v1' THEN 'v1' ELSE 'v2' END
        WHERE schema_version IS NULL OR schema_version = ''
        """
    )

    # Backfill the build identity from the version row's own id. The id
    # is already a UUID and is unique per build.
    op.execute(
        """
        UPDATE knowledge_base_index_versions
        SET build_id = id
        WHERE build_id IS NULL
        """
    )

    op.create_index(
        "ix_kb_index_versions_build_id",
        "knowledge_base_index_versions",
        ["build_id"],
    )
    op.create_unique_constraint(
        "uq_kb_index_versions_build_id",
        "knowledge_base_index_versions",
        ["build_id"],
    )

    # ------------------------------------------------------------------
    # 2. Chunk table: add the same two columns.
    # ------------------------------------------------------------------
    op.add_column(
        "chunks",
        sa.Column(
            "schema_version",
            sa.String(length=16),
            nullable=False,
            server_default="v2",
        ),
    )
    op.add_column(
        "chunks",
        sa.Column("build_id", sa.String(length=36), nullable=True),
    )

    op.execute(
        """
        UPDATE chunks
        SET schema_version = CASE WHEN index_version = 'v1' THEN 'v1' ELSE 'v2' END
        WHERE schema_version IS NULL OR schema_version = ''
        """
    )

    # Attach every existing chunk to the build of its index version.
    op.execute(
        """
        UPDATE chunks c
        SET build_id = v.build_id
        FROM knowledge_base_index_versions v
        WHERE c.build_id IS NULL
          AND v.tenant_id = c.tenant_id
          AND v.kb_id = c.kb_id
          AND v.version = c.index_version
        """
    )

    # Chunks whose version row no longer exists get a synthetic build
    # identity so the new unique constraint can still be created.
    op.execute(
        """
        UPDATE chunks
        SET build_id = md5(tenant_id || ':' || kb_id || ':' || document_id || ':' || index_version)
        WHERE build_id IS NULL
        """
    )

    op.create_index("ix_chunks_build_id", "chunks", ["build_id"])

    # ------------------------------------------------------------------
    # 3. Move the chunk uniqueness constraint onto the build identity.
    # ------------------------------------------------------------------
    op.drop_constraint(
        "uq_chunks_document_version_order",
        "chunks",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_chunks_document_build_order",
        "chunks",
        ["document_id", "build_id", "order_index"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_chunks_document_build_order", "chunks", type_="unique")
    op.drop_index("ix_chunks_build_id", table_name="chunks")
    op.create_unique_constraint(
        "uq_chunks_document_version_order",
        "chunks",
        ["document_id", "index_version", "order_index"],
    )
    op.drop_column("chunks", "build_id")
    op.drop_column("chunks", "schema_version")

    op.drop_constraint("uq_kb_index_versions_build_id", "knowledge_base_index_versions", type_="unique")
    op.drop_index("ix_kb_index_versions_build_id", table_name="knowledge_base_index_versions")
    op.drop_column("knowledge_base_index_versions", "build_id")
    op.drop_column("knowledge_base_index_versions", "schema_version")
