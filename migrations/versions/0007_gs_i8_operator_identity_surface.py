"""Add the four durable GS-I8 operator identity concepts.

Revision ID: gs_i8_0007
Revises: gs_i7_0006
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "gs_i8_0007"
down_revision: str | None = "gs_i7_0006"
branch_labels = None
depends_on = None

# Frozen migration-local schema; never import live application metadata.
metadata = sa.MetaData()
_UUID = postgresql.UUID(as_uuid=True)
_TIMESTAMP = postgresql.TIMESTAMP(timezone=True)

oauth_login_transaction = sa.Table(
    "oauth_login_transaction",
    metadata,
    sa.Column("oauth_transaction_id", _UUID, primary_key=True),
    sa.Column("state_digest", sa.String(64), nullable=False, unique=True),
    sa.Column("pkce_verifier_digest", sa.String(64), nullable=False),
    sa.Column("status", sa.Text(), nullable=False),
    sa.Column("created_at", _TIMESTAMP, nullable=False),
    sa.Column("expires_at", _TIMESTAMP, nullable=False),
    sa.Column("consumed_at", _TIMESTAMP),
    sa.CheckConstraint("state_digest ~ '^[0-9a-f]{64}$'", name="ck_oauth_state_digest"),
    sa.CheckConstraint(
        "pkce_verifier_digest ~ '^[0-9a-f]{64}$'", name="ck_oauth_pkce_digest"
    ),
    sa.CheckConstraint(
        "created_at < expires_at AND expires_at <= created_at + interval '600 seconds'",
        name="ck_oauth_lifetime",
    ),
    sa.CheckConstraint(
        "(status = 'PENDING' AND consumed_at IS NULL) OR (status = 'CONSUMED' AND consumed_at IS NOT NULL)",
        name="ck_oauth_status",
    ),
)
sa.Index(
    "ix_oauth_expiry",
    oauth_login_transaction.c.expires_at,
    oauth_login_transaction.c.oauth_transaction_id,
)

operator_authorization = sa.Table(
    "operator_authorization",
    metadata,
    sa.Column("github_user_id", sa.BigInteger(), primary_key=True, autoincrement=False),
    sa.Column("capability", sa.Text(), nullable=False),
    sa.Column("status", sa.Text(), nullable=False),
    sa.Column("version", sa.BigInteger(), nullable=False),
    sa.Column("granted_at", _TIMESTAMP, nullable=False),
    sa.Column("revoked_at", _TIMESTAMP),
    sa.Column("updated_at", _TIMESTAMP, nullable=False),
    sa.CheckConstraint("github_user_id > 0", name="ck_operator_user_id"),
    sa.CheckConstraint(
        "capability = 'READ_ONLY_OPERATOR'", name="ck_operator_capability"
    ),
    sa.CheckConstraint("version >= 1", name="ck_operator_version"),
    sa.CheckConstraint(
        "(status = 'ACTIVE' AND revoked_at IS NULL) OR (status = 'REVOKED' AND revoked_at IS NOT NULL)",
        name="ck_operator_status",
    ),
)

operator_session = sa.Table(
    "operator_session",
    metadata,
    sa.Column("session_id", _UUID, primary_key=True),
    sa.Column("session_token_digest", sa.String(64), nullable=False, unique=True),
    sa.Column(
        "github_user_id",
        sa.BigInteger(),
        sa.ForeignKey(
            "operator_authorization.github_user_id",
            name="fk_operator_session_authorization",
        ),
        nullable=False,
    ),
    sa.Column("authorization_version", sa.BigInteger(), nullable=False),
    sa.Column("csrf_token_digest", sa.String(64), nullable=False),
    sa.Column("created_at", _TIMESTAMP, nullable=False),
    sa.Column("last_seen_at", _TIMESTAMP, nullable=False),
    sa.Column("idle_expires_at", _TIMESTAMP, nullable=False),
    sa.Column("absolute_expires_at", _TIMESTAMP, nullable=False),
    sa.Column("revoked_at", _TIMESTAMP),
    sa.Column("version", sa.BigInteger(), nullable=False),
    sa.CheckConstraint(
        "session_token_digest ~ '^[0-9a-f]{64}$'", name="ck_session_digest"
    ),
    sa.CheckConstraint(
        "csrf_token_digest ~ '^[0-9a-f]{64}$'", name="ck_session_csrf_digest"
    ),
    sa.CheckConstraint(
        "authorization_version >= 1", name="ck_session_authority_version"
    ),
    sa.CheckConstraint("version >= 1", name="ck_session_version"),
    sa.CheckConstraint(
        "created_at <= idle_expires_at AND created_at <= absolute_expires_at AND idle_expires_at <= absolute_expires_at",
        name="ck_session_expiry",
    ),
)
sa.Index(
    "ix_operator_session_user_order",
    operator_session.c.github_user_id,
    operator_session.c.session_id,
)
sa.Index(
    "ix_operator_session_expiry",
    operator_session.c.idle_expires_at,
    operator_session.c.session_id,
)

operator_audit_event = sa.Table(
    "operator_audit_event",
    metadata,
    sa.Column("audit_event_id", _UUID, primary_key=True),
    sa.Column("event_kind", sa.Text(), nullable=False),
    sa.Column("occurred_at", _TIMESTAMP, nullable=False),
    sa.Column("result", sa.Text(), nullable=False),
    sa.Column("github_user_id", sa.BigInteger()),
    sa.Column("session_id", _UUID),
    sa.Column("repository_id", sa.BigInteger()),
    sa.Column("pull_number", sa.BigInteger()),
    sa.Column("authorization_version", sa.BigInteger()),
    sa.CheckConstraint(
        "event_kind IN ('OPERATOR_GRANTED', 'OPERATOR_REVOKED', 'LOGIN_SUCCEEDED', 'LOGIN_DENIED_NOT_AUTHORIZED', 'LOGOUT', 'REPOSITORY_REFRESH_REQUESTED', 'PR_REFRESH_REQUESTED')",
        name="ck_operator_audit_kind",
    ),
    sa.CheckConstraint(
        "result IN ('SUCCEEDED', 'DENIED')", name="ck_operator_audit_result"
    ),
    sa.CheckConstraint(
        "github_user_id IS NULL OR github_user_id > 0", name="ck_operator_audit_user"
    ),
    sa.CheckConstraint(
        "repository_id IS NULL OR repository_id > 0",
        name="ck_operator_audit_repository",
    ),
    sa.CheckConstraint(
        "pull_number IS NULL OR pull_number > 0", name="ck_operator_audit_pull"
    ),
    sa.CheckConstraint(
        "authorization_version IS NULL OR authorization_version >= 1",
        name="ck_operator_audit_version",
    ),
)
sa.Index(
    "ix_operator_audit_occurrence",
    operator_audit_event.c.occurred_at,
    operator_audit_event.c.audit_event_id,
)


def upgrade() -> None:
    metadata.create_all(op.get_bind(), checkfirst=False)
    op.execute("""
        CREATE TRIGGER trg_operator_audit_event_reject_mutation
        BEFORE UPDATE OR DELETE ON operator_audit_event
        FOR EACH STATEMENT
        EXECUTE FUNCTION gs_i1_reject_append_only_mutation()
    """)


def downgrade() -> None:
    metadata.drop_all(op.get_bind(), checkfirst=False)
