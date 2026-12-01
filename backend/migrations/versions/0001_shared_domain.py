"""Apply the shared and domain baseline, or adopt the verified bootstrap."""

from hashlib import sha256

from alembic import context, op

from backend.app.db import run
from backend.app.native import ROOT, FoundationError


revision = "0001_shared_domain"
down_revision = None

BASELINE = (
    ("shared/core.sql", "1d2137905afbf3312e38e50758fc75070b6aee87ec5f87194f198b8f47c9576d"),
    ("schema.sql", "cba1fb810ca47641fd0e6b1f7675bc6e344541b54ecfc6c724f220f7da86c568"),
)


def upgrade():
    connection = op.get_bind()
    schema = context.config.attributes["schema"]
    scripts = []
    for path, digest in BASELINE:
        # The bootstrap recorded LF source. Normalize Windows checkout newlines.
        source = (ROOT / path).read_bytes().replace(b"\r\n", b"\n")
        if sha256(source).hexdigest() != digest:
            raise FoundationError("BASELINE_CHANGED: create a versioned revision for schema changes")
        sql = source.decode("utf-8")
        scripts.append(sql[sql.index("BEGIN;") + len("BEGIN;"):sql.rindex("COMMIT;")])

    existing = run(connection, """
        SELECT to_regclass(format('%I.portfolio_schema_migrations', CAST(:schema AS text)))
    """, schema=schema).scalar_one()
    if existing is not None:
        recorded = run(connection, """
            SELECT shared_sha256, domain_sha256 FROM portfolio_schema_migrations
            WHERE revision = 'shared-domain-v1'
        """).one_or_none()
        if recorded != tuple(digest for _, digest in BASELINE):
            raise FoundationError("BASELINE_UNVERIFIED: existing bootstrap ledger does not match the baseline")
        return

    for sql in scripts:
        # DDL contains PostgreSQL format() placeholders and no driver parameters.
        connection.exec_driver_sql(sql, execution_options={"no_parameters": True})
    connection.exec_driver_sql("""
        CREATE TABLE portfolio_schema_migrations (
            revision text PRIMARY KEY, shared_sha256 text NOT NULL, domain_sha256 text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    run(connection, """
        INSERT INTO portfolio_schema_migrations (revision, shared_sha256, domain_sha256)
        VALUES ('shared-domain-v1', :shared, :domain)
    """, shared=BASELINE[0][1], domain=BASELINE[1][1])
