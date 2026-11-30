"""Keep published source sections independent of index generations."""

from alembic import op

revision = "0018_policy_source_sections"
down_revision = "0017_policy_pilot"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE policy.employee ADD COLUMN manages_memberships boolean NOT NULL DEFAULT false;
        ALTER TABLE policy.revision ADD COLUMN projection_requested_at timestamptz NOT NULL DEFAULT now();
        UPDATE policy.revision SET projection_requested_at = created_at;
        CREATE TABLE policy.section(
            revision_id varchar(36) REFERENCES policy.revision,
            section_id text NOT NULL, heading text NOT NULL, body text NOT NULL,
            ordinal integer NOT NULL, PRIMARY KEY(revision_id, section_id)
        );
        INSERT INTO policy.section
        SELECT DISTINCT ON (r.id,c.section_id) r.id,c.section_id,
               coalesce(c.metadata->>'heading',c.title,''),c.content,c.order_index
        FROM policy.revision r JOIN knowledge_bases k ON k.id=r.kb_id
        JOIN chunks c ON c.document_id=r.id AND c.kb_id=k.id AND c.tenant_id=k.tenant_id
        WHERE c.index_version=k.active_index_version AND c.section_id IS NOT NULL
        ORDER BY r.id,c.section_id,c.order_index;
    """)


def downgrade():
    op.execute("""
        DROP TABLE policy.section;
        ALTER TABLE policy.employee DROP COLUMN manages_memberships;
        ALTER TABLE policy.revision DROP COLUMN projection_requested_at;
    """)
