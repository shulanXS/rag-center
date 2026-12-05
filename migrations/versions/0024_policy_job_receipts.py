"""Scope question replay keys to the submitting employee and measure terminal time."""

from alembic import op

revision = "0024_policy_job_receipts"
down_revision = "0023_policy_stage_permissions"
branch_labels = depends_on = None


def upgrade():
    op.execute("""ALTER TABLE policy.job
      ADD COLUMN request_key text,
      ADD COLUMN request_digest text,
      ADD COLUMN finished_at timestamptz,
      ADD CONSTRAINT job_request_key_unique UNIQUE(owner_id, request_key),
      ADD CONSTRAINT job_request_digest_pair CHECK ((request_key IS NULL) = (request_digest IS NULL))""")


def downgrade():
    op.execute("""ALTER TABLE policy.job DROP COLUMN request_key,
                 DROP COLUMN request_digest, DROP COLUMN finished_at""")
