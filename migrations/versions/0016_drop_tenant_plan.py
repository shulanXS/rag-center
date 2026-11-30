"""Drop the tenant plan column.

``tenants.plan`` was the billing key of a tiered deployment: it acted as
a ceiling on the retrieve profiles, it granted the evidence build and the
Research flow, and it decided the rate limits. None of that survived the
three-tier refactor:

* the tiers are the whole configuration, and every tenant may pick any
  of them;
* the evidence build and the Research flow are stages of the ``quality``
  tier, not purchasable features;
* the rate limits and the KB budgets are deployment settings.

The column is therefore dead. It was kept for one release so the code
could stop reading it before the schema stopped carrying it.

Revision ID: 0016_drop_tenant_plan
Revises: 0015_schema_generation_split
Create Date: 2026-10-25
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
# NOTE: Alembic stores the revision id in a ``VARCHAR(32)`` column, so
# the identifier must not exceed 32 characters.
revision: str = "0016_drop_tenant_plan"
down_revision: str | None = "0015_schema_generation_split"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("tenants") as batch_op:
        batch_op.drop_column("plan")


def downgrade() -> None:
    # A tenant's plan cannot be recovered, so the restored column gets
    # the same default a fresh tenant used to receive.
    with op.batch_alter_table("tenants") as batch_op:
        batch_op.add_column(
            sa.Column("plan", sa.String(length=32), nullable=False, server_default="free")
        )
