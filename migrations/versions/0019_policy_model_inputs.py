"""Record per-stage evidence and destination without duplicating source bodies."""

from alembic import op

revision = "0019_policy_model_inputs"
down_revision = "0018_policy_source_sections"
branch_labels = depends_on = None


def upgrade():
    op.execute("""CREATE TABLE policy.evidence_use(
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        job_id uuid NOT NULL REFERENCES policy.job ON DELETE CASCADE,
        attempt uuid NOT NULL, stage text NOT NULL, endpoint text NOT NULL,
        revisions varchar(36)[] NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX evidence_use_job ON policy.evidence_use(job_id,id);""")


def downgrade():
    op.execute("DROP TABLE policy.evidence_use")
