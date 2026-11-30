"""Separate authority for embedding, answering and evaluation."""

from alembic import op

revision = "0022_policy_destinations"
down_revision = "0021_policy_handover"
branch_labels = depends_on = None


def upgrade():
    op.execute("""ALTER TABLE policy.library ADD COLUMN destinations jsonb NOT NULL DEFAULT '{}';
    UPDATE policy.library SET destinations=jsonb_build_object('embedding',ARRAY['local:fixture'],'answer',ARRAY['local:fixture'],'evaluation',ARRAY['local:fixture'])
      WHERE 'local:fixture'=ANY(allowed_endpoints);""")


def downgrade():
    op.execute("ALTER TABLE policy.library DROP COLUMN destinations")
