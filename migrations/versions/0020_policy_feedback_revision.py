"""Route employee feedback to the selected cited revision."""

from alembic import op

revision = "0020_policy_feedback_revision"
down_revision = "0019_policy_model_inputs"
branch_labels = depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE policy.feedback ADD COLUMN revision_id varchar(36) REFERENCES policy.revision"
    )


def downgrade():
    op.execute("ALTER TABLE policy.feedback DROP COLUMN revision_id")
