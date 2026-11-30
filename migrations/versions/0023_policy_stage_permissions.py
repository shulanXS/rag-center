"""Use the stage-specific allowlist as the sole model authorization source."""

from alembic import op

revision = "0023_policy_stage_permissions"
down_revision = "0022_policy_destinations"
branch_labels = depends_on = None


def upgrade():
    op.execute("ALTER TABLE policy.library DROP COLUMN allowed_endpoints")


def downgrade():
    # The older schema grants a destination access at every stage.
    op.execute("""ALTER TABLE policy.library ADD COLUMN allowed_endpoints text[] NOT NULL DEFAULT '{}';
    UPDATE policy.library l SET allowed_endpoints=ARRAY(
        SELECT value FROM jsonb_array_elements_text(l.destinations->'embedding') AS url(value)
        INTERSECT SELECT value FROM jsonb_array_elements_text(l.destinations->'answer') AS url(value)
        INTERSECT SELECT value FROM jsonb_array_elements_text(l.destinations->'evaluation') AS url(value)
    );""")
