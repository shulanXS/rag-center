"""Managed publications, reviewed evidence, import receipts and immutable originals."""

from alembic import op

revision = "0021_policy_handover"
down_revision = "0020_policy_feedback_revision"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    CREATE EXTENSION IF NOT EXISTS btree_gist;
    ALTER TABLE policy.revision ADD CONSTRAINT policy_no_effective_overlap EXCLUDE USING gist
      (kb_id WITH =, policy_code WITH =, audience WITH =, daterange(effective_from,effective_until,'[)') WITH &&)
      WHERE (state='published');
    ALTER TABLE policy.revision DROP COLUMN indexed;
    ALTER TABLE policy.revision ADD COLUMN reviewed_by text REFERENCES policy.employee;
    ALTER TABLE policy.section ADD COLUMN rule jsonb;
    ALTER TABLE policy.evidence_use ADD COLUMN spans jsonb NOT NULL DEFAULT '[]';
    ALTER TABLE policy.job ADD COLUMN facts jsonb NOT NULL DEFAULT '{}';
    CREATE TABLE policy.publication_event(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
      revision_id varchar(36) REFERENCES policy.revision, actor text REFERENCES policy.employee,
      action text NOT NULL, previous_id varchar(36), previous_end date, effective_date date,
      created_at timestamptz NOT NULL DEFAULT now());
    CREATE TABLE policy.import_receipt(kb_id varchar(36) REFERENCES policy.library, actor text REFERENCES policy.employee,
      key text, fingerprint text NOT NULL, revision_id varchar(36) REFERENCES policy.revision, PRIMARY KEY(kb_id,actor,key));
    CREATE TABLE policy.original(revision_id varchar(36) PRIMARY KEY REFERENCES policy.revision,
      filename text NOT NULL, sha256 text NOT NULL, raw bytea NOT NULL);
    CREATE INDEX policy_job_active_by_owner ON policy.job(owner_id) WHERE state IN ('pending','running');
    """)


def downgrade():
    op.execute("""DROP TABLE policy.original,policy.import_receipt,policy.publication_event;
    DROP INDEX policy.policy_job_active_by_owner;
    ALTER TABLE policy.revision DROP CONSTRAINT policy_no_effective_overlap, DROP COLUMN reviewed_by,
      ADD COLUMN indexed boolean NOT NULL DEFAULT true;
    ALTER TABLE policy.section DROP COLUMN rule;
    ALTER TABLE policy.evidence_use DROP COLUMN spans;
    ALTER TABLE policy.job DROP COLUMN facts;""")
