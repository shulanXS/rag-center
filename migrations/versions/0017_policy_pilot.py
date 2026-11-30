"""Add employee policy pilot tables. Existing documents start outside the published catalog."""

from alembic import op

revision = "0017_policy_pilot"
down_revision = "0016_drop_tenant_plan"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE SCHEMA policy;
        CREATE TABLE policy.employee (
            subject text PRIMARY KEY, display_name text NOT NULL,
            active boolean NOT NULL DEFAULT true, publisher boolean NOT NULL DEFAULT false
        );
        CREATE TABLE policy.membership (
            subject text REFERENCES policy.employee ON DELETE CASCADE,
            group_name text NOT NULL, PRIMARY KEY(subject, group_name)
        );
        CREATE TABLE policy.library (
            kb_id varchar(36) PRIMARY KEY REFERENCES knowledge_bases,
            group_name text NOT NULL, allowed_endpoints text[] NOT NULL DEFAULT '{}'
        );
        CREATE TABLE policy.service_key (
            digest text PRIMARY KEY, subject text NOT NULL REFERENCES policy.employee,
            scopes text[] NOT NULL
        );
        CREATE TABLE policy.session (
            digest text PRIMARY KEY, subject text NOT NULL REFERENCES policy.employee,
            expires_at timestamptz NOT NULL
        );
        CREATE TABLE policy.login (
            digest text PRIMARY KEY, verifier text NOT NULL, nonce text NOT NULL,
            expires_at timestamptz NOT NULL
        );
        CREATE TABLE policy.revision (
            id varchar(36) PRIMARY KEY REFERENCES documents,
            kb_id varchar(36) NOT NULL REFERENCES policy.library,
            policy_code text NOT NULL, audience text NOT NULL, owner_id text NOT NULL REFERENCES policy.employee,
            source text NOT NULL, effective_from date NOT NULL, effective_until date,
            state text NOT NULL DEFAULT 'draft' CHECK (state IN ('draft','published','withdrawn')),
            indexed boolean NOT NULL DEFAULT false, projected_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            CHECK(effective_until IS NULL OR effective_until > effective_from)
        );
        CREATE INDEX revision_lookup ON policy.revision(kb_id, policy_code, audience, state);
        CREATE TABLE policy.job (
            id uuid PRIMARY KEY, owner_id text NOT NULL REFERENCES policy.employee,
            question text NOT NULL, travel_date date NOT NULL, grade text,
            state text NOT NULL DEFAULT 'pending', inputs varchar(36)[] NOT NULL DEFAULT '{}',
            result jsonb, lease uuid, lease_until timestamptz, attempts int NOT NULL DEFAULT 0,
            created_at timestamptz NOT NULL DEFAULT now(), started_at timestamptz
        );
        CREATE TABLE policy.delivery (
            job_id uuid PRIMARY KEY REFERENCES policy.job ON DELETE CASCADE,
            due_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE TABLE policy.feedback (
            id uuid PRIMARY KEY, job_id uuid NOT NULL REFERENCES policy.job,
            reporter text NOT NULL REFERENCES policy.employee, category text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        );
    """)


def downgrade():
    op.execute("DROP SCHEMA policy CASCADE")
