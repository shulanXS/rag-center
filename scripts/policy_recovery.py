"""Dump the local pilot and compare the restored database against the exported snapshot."""

import hashlib
import json
import os
import subprocess
from pathlib import Path
from tempfile import mkdtemp
from uuid import uuid4

import psycopg
from psycopg import sql

from scripts.policy_pilot import STATE, env


def fingerprint(conn):
    # Only digests and counts leave the database; include full rows and source sections.
    tables = conn.execute(
        "SELECT schemaname,tablename FROM pg_tables WHERE schemaname IN ('policy','public') ORDER BY 1,2"
    ).fetchall()
    result = {}
    for schema, table in tables:
        query = sql.SQL(
            "SELECT count(*),md5(coalesce(string_agg(rowhash,'' ORDER BY rowhash),'')) FROM (SELECT md5(to_jsonb(t)::text) AS rowhash FROM {}.{} AS t) AS digests"
        ).format(sql.Identifier(schema), sql.Identifier(table))
        result[schema + "." + table] = conn.execute(query).fetchone()
    return result


def main():
    target = env()["DATABASE_URL"].replace("+psycopg", "")
    uid = "policy_restore_" + uuid4().hex
    directory = STATE / "backups"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    archive = Path(mkdtemp(prefix="recovery-", dir=directory)) / "policy.dump"
    pg = dict(
        os.environ,
        PGHOST="127.0.0.1",
        PGPORT="18767",
        PGUSER="postgres",
        PGPASSWORD="synthetic-local-only",
    )
    with psycopg.connect(target) as source:
        source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        snap = source.execute("SELECT pg_export_snapshot()").fetchone()[0]
        subprocess.run(
            ["pg_dump", "-Fc", "--snapshot", snap, "-f", str(archive), "policy_pilot"],
            env=pg,
            check=True,
        )
        reference = fingerprint(source)
    archive.chmod(0o600)
    with archive.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    archive.with_name("SHA256SUMS").write_text(checksum + "  policy.dump\n")
    subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=archive.parent, check=True)
    with psycopg.connect(target, autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(uid)))
        try:
            subprocess.run(
                ["pg_restore", "--exit-on-error", "--no-owner", "-d", uid, str(archive)],
                env=pg,
                check=True,
            )
            with psycopg.connect(target.rsplit("/", 1)[0] + "/" + uid) as restored:
                if fingerprint(restored) != reference:
                    raise RuntimeError("Restored database mismatch")
        finally:
            control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(uid)))
    report = Path("eval/reports/policy-pilot/recovery.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        json.dumps(
            {"sha256": checksum, "restored_tables": len(reference), "snapshot_match": True},
            indent=2,
        )
        + "\n"
    )
    print(f"Restored {len(reference)} matching tables. Private archive: {archive}")


if __name__ == "__main__":
    main()
