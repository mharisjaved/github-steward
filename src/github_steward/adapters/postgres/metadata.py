"""All tables of the database.

A check uses seven of them. The other twelve are left from parts that were taken out. They
stay in this list, so that it still says what the database holds.
"""

from __future__ import annotations

from typing import Final

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

metadata = sa.MetaData()

_UUID = postgresql.UUID(as_uuid=True)
_TIMESTAMP = postgresql.TIMESTAMP(timezone=True)
_JSONB = postgresql.JSONB()
_NOW = sa.text("CURRENT_TIMESTAMP")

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


delivery_inbox = sa.Table(
    "delivery_inbox",
    metadata,
    sa.Column("delivery_id", _UUID, nullable=False),
    sa.Column("provider", sa.Text(), nullable=False),
    sa.Column("provider_delivery_id", sa.Text(), nullable=False),
    sa.Column("payload_digest", sa.Text(), nullable=False),
    sa.Column("raw_payload_digest", sa.Text(), nullable=True),
    sa.Column("received_at", _TIMESTAMP, nullable=False),
    sa.Column("payload_schema_id", sa.Text(), nullable=False),
    sa.Column("payload_schema_version", sa.Integer(), nullable=False),
    sa.Column("canonical_payload", _JSONB, nullable=False),
    sa.Column("payload_digest_format", sa.Text(), nullable=False),
    sa.PrimaryKeyConstraint("delivery_id", name="pk_delivery_inbox"),
    sa.UniqueConstraint(
        "provider",
        "provider_delivery_id",
        name="uq_delivery_inbox_provider_delivery",
    ),
    sa.CheckConstraint(
        "provider IN ('synthetic', 'github')",
        name="ck_delivery_inbox_provider_inventory",
    ),
    sa.CheckConstraint(
        "provider_delivery_id <> ''",
        name="ck_delivery_inbox_provider_delivery_id_nonempty",
    ),
    sa.CheckConstraint(
        "payload_digest ~ '^[0-9a-f]{64}$'",
        name="ck_delivery_inbox_payload_digest_sha256",
    ),
    sa.CheckConstraint(
        "raw_payload_digest IS NULL OR raw_payload_digest ~ '^[0-9a-f]{64}$'",
        name="ck_delivery_inbox_raw_payload_digest_sha256",
    ),
    sa.CheckConstraint(
        "(payload_schema_id = 'github-steward.github-webhook-delivery/v1' "
        "AND payload_schema_version = 1 AND provider = 'github' "
        "AND raw_payload_digest IS NOT NULL) OR "
        "(payload_schema_id <> 'github-steward.github-webhook-delivery/v1' "
        "AND raw_payload_digest IS NULL)",
        name="ck_delivery_inbox_webhook_raw_digest",
    ),
    sa.CheckConstraint(
        "payload_schema_id <> ''",
        name="ck_delivery_inbox_payload_schema_id_nonempty",
    ),
    sa.CheckConstraint(
        "payload_schema_version > 0",
        name="ck_delivery_inbox_payload_schema_version_positive",
    ),
    sa.CheckConstraint(
        "payload_digest_format = 'jcs-sha256/v1'",
        name="ck_delivery_inbox_payload_digest_format",
    ),
)

scheduled_refresh = sa.Table(
    "scheduled_refresh",
    metadata,
    sa.Column("scheduled_refresh_id", _UUID, nullable=False),
    sa.Column("provider", sa.Text(), nullable=False),
    sa.Column("target_kind", sa.Text(), nullable=False),
    sa.Column("repository_id", sa.BigInteger(), nullable=True),
    sa.Column("pull_number", sa.BigInteger(), nullable=True),
    sa.Column("installation_id", sa.BigInteger(), nullable=True),
    sa.Column("requested_generation", sa.BigInteger(), nullable=False),
    sa.Column("materialized_generation", sa.BigInteger(), nullable=False),
    sa.Column("settled_generation", sa.BigInteger(), nullable=False),
    sa.Column("next_due_at", _TIMESTAMP, nullable=False),
    sa.Column("not_before_at", _TIMESTAMP, nullable=False),
    sa.Column("version", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    sa.Column("last_success_at", _TIMESTAMP, nullable=True),
    sa.Column("created_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.Column("updated_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint("scheduled_refresh_id", name="pk_scheduled_refresh"),
    sa.CheckConstraint("provider = 'github'", name="ck_scheduled_refresh_provider"),
    sa.CheckConstraint(
        "target_kind IN ('PULL_REQUEST', 'REPOSITORY', 'AUTHORIZATION')",
        name="ck_scheduled_refresh_target_kind_inventory",
    ),
    sa.CheckConstraint(
        "(target_kind = 'PULL_REQUEST' AND repository_id > 0 "
        "AND pull_number > 0 AND installation_id IS NULL) OR "
        "(target_kind = 'REPOSITORY' AND repository_id > 0 "
        "AND pull_number IS NULL AND installation_id IS NULL) OR "
        "(target_kind = 'AUTHORIZATION' AND repository_id IS NULL "
        "AND pull_number IS NULL AND installation_id > 0)",
        name="ck_scheduled_refresh_target_shape",
    ),
    sa.CheckConstraint(
        "settled_generation >= 0 "
        "AND settled_generation <= materialized_generation "
        "AND materialized_generation <= requested_generation",
        name="ck_scheduled_refresh_generation_order",
    ),
    sa.CheckConstraint("version >= 0", name="ck_scheduled_refresh_version"),
)
sa.Index(
    "uq_scheduled_refresh_pull_request_target",
    scheduled_refresh.c.provider,
    scheduled_refresh.c.repository_id,
    scheduled_refresh.c.pull_number,
    unique=True,
    postgresql_where=scheduled_refresh.c.target_kind == "PULL_REQUEST",
)
sa.Index(
    "uq_scheduled_refresh_repository_target",
    scheduled_refresh.c.provider,
    scheduled_refresh.c.repository_id,
    unique=True,
    postgresql_where=scheduled_refresh.c.target_kind == "REPOSITORY",
)
sa.Index(
    "uq_scheduled_refresh_authorization_target",
    scheduled_refresh.c.provider,
    scheduled_refresh.c.installation_id,
    unique=True,
    postgresql_where=scheduled_refresh.c.target_kind == "AUTHORIZATION",
)
sa.Index(
    "ix_scheduled_refresh_due",
    scheduled_refresh.c.next_due_at,
    scheduled_refresh.c.not_before_at,
    scheduled_refresh.c.settled_generation,
)

work_record = sa.Table(
    "work_record",
    metadata,
    sa.Column("work_record_id", _UUID, nullable=False),
    sa.Column("delivery_id", _UUID, nullable=True),
    sa.Column("scheduled_refresh_id", _UUID, nullable=True),
    sa.Column("refresh_generation", sa.BigInteger(), nullable=True),
    sa.Column("work_type", sa.Text(), nullable=False),
    sa.Column("state", sa.Text(), nullable=False),
    sa.Column("available_at", _TIMESTAMP, nullable=False),
    sa.Column("lease_owner", sa.Text(), nullable=True),
    sa.Column("lease_token", _UUID, nullable=True),
    sa.Column("lease_expires_at", _TIMESTAMP, nullable=True),
    sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("0")),
    sa.Column("created_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.Column("updated_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint("work_record_id", name="pk_work_record"),
    sa.ForeignKeyConstraint(
        ["delivery_id"],
        ["delivery_inbox.delivery_id"],
        name="fk_work_record_delivery",
    ),
    sa.ForeignKeyConstraint(
        ["scheduled_refresh_id"],
        ["scheduled_refresh.scheduled_refresh_id"],
        name="fk_work_record_scheduled_refresh",
    ),
    sa.UniqueConstraint("delivery_id", name="uq_work_record_delivery"),
    sa.UniqueConstraint(
        "scheduled_refresh_id",
        "refresh_generation",
        name="uq_work_record_scheduler_generation",
    ),
    sa.CheckConstraint(
        "work_type IN ('PROCESS_SYNTHETIC_OBSERVATION', "
        "'REFRESH_GITHUB_PULL_REQUEST', 'REFRESH_GITHUB_REPOSITORY', "
        "'REFRESH_GITHUB_AUTHORIZATION')",
        name="ck_work_record_work_type_inventory",
    ),
    sa.CheckConstraint(
        "state IN ('AVAILABLE', 'PROCESSING', 'RETRY_WAIT', 'SUCCEEDED', 'FAILED')",
        name="ck_work_record_state_inventory",
    ),
    sa.CheckConstraint("version >= 0", name="ck_work_record_version_nonnegative"),
    sa.CheckConstraint(
        "(delivery_id IS NOT NULL AND scheduled_refresh_id IS NULL "
        "AND refresh_generation IS NULL) OR "
        "(delivery_id IS NULL AND scheduled_refresh_id IS NOT NULL "
        "AND refresh_generation IS NOT NULL AND refresh_generation >= 0)",
        name="ck_work_record_origin_exactly_one",
    ),
    sa.CheckConstraint(
        "(state = 'PROCESSING' AND lease_owner IS NOT NULL "
        "AND lease_owner <> '' AND lease_token IS NOT NULL "
        "AND lease_expires_at IS NOT NULL) OR "
        "(state <> 'PROCESSING' AND lease_owner IS NULL "
        "AND lease_token IS NULL AND lease_expires_at IS NULL)",
        name="ck_work_record_state_lease_consistency",
    ),
)
sa.Index(
    "ix_work_record_available_state",
    work_record.c.state,
    work_record.c.available_at,
)
sa.Index(
    "ix_work_record_lease_expiry",
    work_record.c.lease_expires_at,
    postgresql_where=work_record.c.lease_expires_at.is_not(None),
)

work_attempt = sa.Table(
    "work_attempt",
    metadata,
    sa.Column("work_attempt_id", _UUID, nullable=False),
    sa.Column("work_record_id", _UUID, nullable=False),
    sa.Column("attempt_number", sa.Integer(), nullable=False),
    sa.Column("state", sa.Text(), nullable=False),
    sa.Column("started_at", _TIMESTAMP, nullable=True),
    sa.Column("completed_at", _TIMESTAMP, nullable=True),
    sa.PrimaryKeyConstraint("work_attempt_id", name="pk_work_attempt"),
    sa.ForeignKeyConstraint(
        ["work_record_id"],
        ["work_record.work_record_id"],
        name="fk_work_attempt_work_record",
    ),
    sa.UniqueConstraint(
        "work_record_id",
        "attempt_number",
        name="uq_work_attempt_work_number",
    ),
    sa.CheckConstraint(
        "attempt_number > 0",
        name="ck_work_attempt_number_positive",
    ),
    sa.CheckConstraint(
        "state IN ('STARTED', 'SUCCEEDED', 'RETRYABLE_FAILURE', "
        "'TERMINAL_FAILURE', 'ABANDONED')",
        name="ck_work_attempt_state_inventory",
    ),
    sa.CheckConstraint(
        "(state = 'STARTED' AND started_at IS NOT NULL AND completed_at IS NULL) "
        "OR (state <> 'STARTED' AND started_at IS NOT NULL "
        "AND completed_at IS NOT NULL)",
        name="ck_work_attempt_state_timestamp_consistency",
    ),
)
sa.Index("ix_work_attempt_state", work_attempt.c.state)

canonical_observation = sa.Table(
    "canonical_observation",
    metadata,
    sa.Column("observation_version_id", _UUID, nullable=False),
    sa.Column("entity_kind", sa.Text(), nullable=False),
    sa.Column("entity_id", sa.Text(), nullable=False),
    sa.Column("schema_id", sa.Text(), nullable=False),
    sa.Column("schema_version", sa.Integer(), nullable=False),
    sa.Column("observed_at", _TIMESTAMP, nullable=False),
    sa.Column("canonical_payload", _JSONB, nullable=False),
    sa.Column("digest_format", sa.Text(), nullable=False),
    sa.Column("digest_value", sa.Text(), nullable=False),
    sa.Column("created_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint(
        "observation_version_id",
        name="pk_canonical_observation",
    ),
    sa.UniqueConstraint(
        "entity_kind",
        "entity_id",
        "observation_version_id",
        name="uq_canonical_observation_entity_version",
    ),
    sa.CheckConstraint(
        "entity_kind <> ''",
        name="ck_canonical_observation_entity_kind_nonempty",
    ),
    sa.CheckConstraint(
        "entity_id <> ''",
        name="ck_canonical_observation_entity_id_nonempty",
    ),
    sa.CheckConstraint(
        "schema_id <> ''",
        name="ck_canonical_observation_schema_id_nonempty",
    ),
    sa.CheckConstraint(
        "schema_version > 0",
        name="ck_canonical_observation_schema_version_positive",
    ),
    sa.CheckConstraint(
        "digest_format = 'jcs-sha256/v1'",
        name="ck_canonical_observation_digest_format",
    ),
    sa.CheckConstraint(
        "digest_value ~ '^[0-9a-f]{64}$'",
        name="ck_canonical_observation_digest_value",
    ),
)
sa.Index(
    "ix_canonical_observation_entity_time",
    canonical_observation.c.entity_kind,
    canonical_observation.c.entity_id,
    canonical_observation.c.observed_at,
)

current_observation_pointer = sa.Table(
    "current_observation_pointer",
    metadata,
    sa.Column("entity_kind", sa.Text(), nullable=False),
    sa.Column("entity_id", sa.Text(), nullable=False),
    sa.Column("observation_version_id", _UUID, nullable=False),
    sa.Column("ordering_key", _JSONB, nullable=False),
    sa.Column(
        "pointer_version",
        sa.Integer(),
        nullable=False,
        server_default=sa.text("0"),
    ),
    sa.Column("updated_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint(
        "entity_kind",
        "entity_id",
        name="pk_current_observation_pointer",
    ),
    sa.ForeignKeyConstraint(
        ["entity_kind", "entity_id", "observation_version_id"],
        [
            "canonical_observation.entity_kind",
            "canonical_observation.entity_id",
            "canonical_observation.observation_version_id",
        ],
        name="fk_current_observation_pointer_entity_observation",
    ),
    sa.CheckConstraint(
        "entity_kind <> ''",
        name="ck_current_observation_pointer_entity_kind_nonempty",
    ),
    sa.CheckConstraint(
        "entity_id <> ''",
        name="ck_current_observation_pointer_entity_id_nonempty",
    ),
    sa.CheckConstraint(
        "pointer_version >= 0",
        name="ck_current_observation_pointer_version_nonnegative",
    ),
)
sa.Index(
    "ix_current_observation_pointer_version",
    current_observation_pointer.c.observation_version_id,
)

analysis_view = sa.Table(
    "analysis_view",
    metadata,
    sa.Column("analysis_view_id", _UUID, nullable=False),
    sa.Column("schema_id", sa.Text(), nullable=False),
    sa.Column("schema_version", sa.Integer(), nullable=False),
    sa.Column("canonical_payload", _JSONB, nullable=False),
    sa.Column("digest_format", sa.Text(), nullable=False),
    sa.Column("digest_value", sa.Text(), nullable=False),
    sa.Column("created_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint("analysis_view_id", name="pk_analysis_view"),
    sa.UniqueConstraint(
        "analysis_view_id",
        "digest_format",
        "digest_value",
        name="uq_analysis_view_exact_digest",
    ),
    sa.CheckConstraint(
        "schema_id <> ''",
        name="ck_analysis_view_schema_id_nonempty",
    ),
    sa.CheckConstraint(
        "schema_version > 0",
        name="ck_analysis_view_schema_version_positive",
    ),
    sa.CheckConstraint(
        "digest_format = 'jcs-sha256/v1'",
        name="ck_analysis_view_digest_format",
    ),
    sa.CheckConstraint(
        "digest_value ~ '^[0-9a-f]{64}$'",
        name="ck_analysis_view_digest_value",
    ),
)

analysis_view_observation = sa.Table(
    "analysis_view_observation",
    metadata,
    sa.Column("analysis_view_id", _UUID, nullable=False),
    sa.Column("observation_version_id", _UUID, nullable=False),
    sa.Column("facet_role_id", sa.Text(), nullable=False),
    sa.PrimaryKeyConstraint(
        "analysis_view_id",
        "observation_version_id",
        "facet_role_id",
        name="pk_analysis_view_observation",
    ),
    sa.ForeignKeyConstraint(
        ["analysis_view_id"],
        ["analysis_view.analysis_view_id"],
        name="fk_analysis_view_observation_view",
    ),
    sa.ForeignKeyConstraint(
        ["observation_version_id"],
        ["canonical_observation.observation_version_id"],
        name="fk_analysis_view_observation_observation",
    ),
    sa.CheckConstraint(
        "facet_role_id <> ''",
        name="ck_analysis_view_observation_facet_nonempty",
    ),
)
sa.Index(
    "ix_analysis_view_observation_version",
    analysis_view_observation.c.observation_version_id,
)

audit_event = sa.Table(
    "audit_event",
    metadata,
    sa.Column("audit_event_id", _UUID, nullable=False),
    sa.Column("event_kind", sa.Text(), nullable=False),
    sa.Column("actor_or_authority_id", sa.Text(), nullable=False),
    sa.Column("occurred_at", _TIMESTAMP, nullable=False),
    sa.Column("schema_id", sa.Text(), nullable=False),
    sa.Column("schema_version", sa.Integer(), nullable=False),
    sa.Column("canonical_payload", _JSONB, nullable=False),
    sa.Column("digest_format", sa.Text(), nullable=False),
    sa.Column("digest_value", sa.Text(), nullable=False),
    sa.Column("inserted_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint("audit_event_id", name="pk_audit_event"),
    sa.CheckConstraint(
        "event_kind <> ''",
        name="ck_audit_event_event_kind_nonempty",
    ),
    sa.CheckConstraint(
        "actor_or_authority_id <> ''",
        name="ck_audit_event_actor_nonempty",
    ),
    sa.CheckConstraint("schema_id <> ''", name="ck_audit_event_schema_id_nonempty"),
    sa.CheckConstraint(
        "schema_version > 0",
        name="ck_audit_event_schema_version_positive",
    ),
    sa.CheckConstraint(
        "digest_format = 'jcs-sha256/v1'",
        name="ck_audit_event_digest_format",
    ),
    sa.CheckConstraint(
        "digest_value ~ '^[0-9a-f]{64}$'",
        name="ck_audit_event_digest_value",
    ),
)
sa.Index("ix_audit_event_occurrence", audit_event.c.occurred_at)

preparedness_profile = sa.Table(
    "preparedness_profile",
    metadata,
    sa.Column("profile_id", _UUID, nullable=False),
    sa.Column("profile_version", sa.Integer(), nullable=False),
    sa.Column("repository_id", sa.BigInteger(), nullable=False),
    sa.Column("effective_from", _TIMESTAMP, nullable=False),
    sa.Column("predecessor_profile_id", _UUID, nullable=True),
    sa.Column("predecessor_profile_version", sa.Integer(), nullable=True),
    sa.Column("predecessor_digest_format", sa.Text(), nullable=True),
    sa.Column("predecessor_digest_value", sa.Text(), nullable=True),
    sa.Column("schema_id", sa.Text(), nullable=False),
    sa.Column("canonical_payload", _JSONB, nullable=False),
    sa.Column("digest_format", sa.Text(), nullable=False),
    sa.Column("digest_value", sa.Text(), nullable=False),
    sa.Column("created_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint(
        "profile_id",
        "profile_version",
        name="pk_preparedness_profile",
    ),
    sa.UniqueConstraint(
        "repository_id",
        "profile_id",
        "profile_version",
        name="uq_preparedness_profile_repository_identity",
    ),
    sa.UniqueConstraint(
        "repository_id",
        "profile_id",
        "profile_version",
        "digest_format",
        "digest_value",
        name="uq_preparedness_profile_exact_digest",
    ),
    sa.UniqueConstraint(
        "predecessor_profile_id",
        "predecessor_profile_version",
        name="uq_preparedness_profile_predecessor",
    ),
    sa.ForeignKeyConstraint(
        [
            "repository_id",
            "predecessor_profile_id",
            "predecessor_profile_version",
            "predecessor_digest_format",
            "predecessor_digest_value",
        ],
        [
            "preparedness_profile.repository_id",
            "preparedness_profile.profile_id",
            "preparedness_profile.profile_version",
            "preparedness_profile.digest_format",
            "preparedness_profile.digest_value",
        ],
        name="fk_preparedness_profile_predecessor",
    ),
    sa.CheckConstraint(
        "profile_version > 0",
        name="ck_preparedness_profile_version_positive",
    ),
    sa.CheckConstraint(
        "repository_id > 0",
        name="ck_preparedness_profile_repository_positive",
    ),
    sa.CheckConstraint(
        "(profile_version = 1 AND predecessor_profile_id IS NULL "
        "AND predecessor_profile_version IS NULL "
        "AND predecessor_digest_format IS NULL "
        "AND predecessor_digest_value IS NULL) OR "
        "(profile_version > 1 AND predecessor_profile_id = profile_id "
        "AND predecessor_profile_version = profile_version - 1 "
        "AND predecessor_digest_format = 'jcs-sha256/v1' "
        "AND predecessor_digest_value ~ '^[0-9a-f]{64}$')",
        name="ck_preparedness_profile_linear_identity",
    ),
    sa.CheckConstraint(
        "schema_id = 'github-steward/preparedness-profile/v1'",
        name="ck_preparedness_profile_schema",
    ),
    sa.CheckConstraint(
        "digest_format = 'jcs-sha256/v1'",
        name="ck_preparedness_profile_digest_format",
    ),
    sa.CheckConstraint(
        "digest_value ~ '^[0-9a-f]{64}$'",
        name="ck_preparedness_profile_digest_value",
    ),
)
sa.Index(
    "ix_preparedness_profile_repository_effective",
    preparedness_profile.c.repository_id,
    preparedness_profile.c.effective_from,
)
preparedness_assessment = sa.Table(
    "preparedness_assessment",
    metadata,
    sa.Column("assessment_id", _UUID, nullable=False),
    sa.Column("repository_id", sa.BigInteger(), nullable=False),
    sa.Column("pull_number", sa.BigInteger(), nullable=False),
    sa.Column("head_sha", sa.Text(), nullable=False),
    sa.Column("profile_id", _UUID, nullable=False),
    sa.Column("profile_version", sa.Integer(), nullable=False),
    sa.Column("profile_digest_format", sa.Text(), nullable=False),
    sa.Column("profile_digest_value", sa.Text(), nullable=False),
    sa.Column("analysis_view_id", _UUID, nullable=False),
    sa.Column("analysis_view_digest_format", sa.Text(), nullable=False),
    sa.Column("analysis_view_digest_value", sa.Text(), nullable=False),
    sa.Column("evidence_sealed_at", _TIMESTAMP, nullable=False),
    sa.Column("evaluated_at", _TIMESTAMP, nullable=False),
    sa.Column("verdict", sa.Text(), nullable=False),
    sa.Column("schema_id", sa.Text(), nullable=False),
    sa.Column("canonical_payload", _JSONB, nullable=False),
    sa.Column("digest_format", sa.Text(), nullable=False),
    sa.Column("digest_value", sa.Text(), nullable=False),
    sa.Column("created_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint("assessment_id", name="pk_preparedness_assessment"),
    sa.UniqueConstraint(
        "assessment_id",
        "analysis_view_id",
        name="uq_preparedness_assessment_view",
    ),
    sa.ForeignKeyConstraint(
        [
            "repository_id",
            "profile_id",
            "profile_version",
            "profile_digest_format",
            "profile_digest_value",
        ],
        [
            "preparedness_profile.repository_id",
            "preparedness_profile.profile_id",
            "preparedness_profile.profile_version",
            "preparedness_profile.digest_format",
            "preparedness_profile.digest_value",
        ],
        name="fk_preparedness_assessment_profile",
    ),
    sa.ForeignKeyConstraint(
        [
            "analysis_view_id",
            "analysis_view_digest_format",
            "analysis_view_digest_value",
        ],
        [
            "analysis_view.analysis_view_id",
            "analysis_view.digest_format",
            "analysis_view.digest_value",
        ],
        name="fk_preparedness_assessment_view",
    ),
    sa.CheckConstraint(
        "repository_id > 0",
        name="ck_preparedness_assessment_repository_positive",
    ),
    sa.CheckConstraint(
        "pull_number > 0",
        name="ck_preparedness_assessment_pull_positive",
    ),
    sa.CheckConstraint(
        "head_sha ~ '^[0-9a-f]{40}$'",
        name="ck_preparedness_assessment_head_sha",
    ),
    sa.CheckConstraint(
        "profile_version > 0",
        name="ck_preparedness_assessment_profile_version_positive",
    ),
    sa.CheckConstraint(
        "profile_digest_format = 'jcs-sha256/v1' "
        "AND profile_digest_value ~ '^[0-9a-f]{64}$'",
        name="ck_preparedness_assessment_profile_digest",
    ),
    sa.CheckConstraint(
        "analysis_view_digest_format = 'jcs-sha256/v1' "
        "AND analysis_view_digest_value ~ '^[0-9a-f]{64}$'",
        name="ck_preparedness_assessment_view_digest",
    ),
    sa.CheckConstraint(
        "verdict IN ('READY_FOR_HUMAN_REVIEW', 'NOT_READY', 'INDETERMINATE')",
        name="ck_preparedness_assessment_verdict_inventory",
    ),
    sa.CheckConstraint(
        "schema_id = 'github-steward/preparedness-assessment/v1'",
        name="ck_preparedness_assessment_schema",
    ),
    sa.CheckConstraint(
        "digest_format = 'jcs-sha256/v1'",
        name="ck_preparedness_assessment_digest_format",
    ),
    sa.CheckConstraint(
        "digest_value ~ '^[0-9a-f]{64}$'",
        name="ck_preparedness_assessment_digest_value",
    ),
)
sa.Index(
    "ix_preparedness_assessment_subject_time",
    preparedness_assessment.c.repository_id,
    preparedness_assessment.c.pull_number,
    preparedness_assessment.c.evaluated_at,
)

preparedness_assessment_evidence = sa.Table(
    "preparedness_assessment_evidence",
    metadata,
    sa.Column("assessment_id", _UUID, nullable=False),
    sa.Column("analysis_view_id", _UUID, nullable=False),
    sa.Column("observation_version_id", _UUID, nullable=False),
    sa.Column("facet_role_id", sa.Text(), nullable=False),
    sa.PrimaryKeyConstraint(
        "assessment_id",
        "observation_version_id",
        "facet_role_id",
        name="pk_preparedness_assessment_evidence",
    ),
    sa.ForeignKeyConstraint(
        ["assessment_id", "analysis_view_id"],
        [
            "preparedness_assessment.assessment_id",
            "preparedness_assessment.analysis_view_id",
        ],
        name="fk_preparedness_assessment_evidence_assessment",
    ),
    sa.ForeignKeyConstraint(
        ["analysis_view_id", "observation_version_id", "facet_role_id"],
        [
            "analysis_view_observation.analysis_view_id",
            "analysis_view_observation.observation_version_id",
            "analysis_view_observation.facet_role_id",
        ],
        name="fk_preparedness_assessment_evidence_view_observation",
    ),
    sa.CheckConstraint(
        "facet_role_id <> ''",
        name="ck_preparedness_assessment_evidence_facet_nonempty",
    ),
)
sa.Index(
    "ix_preparedness_assessment_evidence_observation",
    preparedness_assessment_evidence.c.observation_version_id,
)

installation_observation = sa.Table(
    "installation_observation",
    metadata,
    sa.Column("observation_id", _UUID, nullable=False),
    sa.Column("installation_id", sa.BigInteger(), nullable=False),
    sa.Column("app_id", sa.BigInteger(), nullable=False),
    sa.Column("account_id", sa.BigInteger(), nullable=False),
    sa.Column("account_type", sa.Text(), nullable=False),
    sa.Column("repository_selection", sa.Text(), nullable=False),
    sa.Column("permission_metadata", sa.Text(), nullable=False),
    sa.Column("permission_pull_requests", sa.Text(), nullable=False),
    sa.Column("permission_checks", sa.Text(), nullable=False),
    sa.Column("permission_statuses", sa.Text(), nullable=False),
    sa.Column("suspended", sa.Boolean(), nullable=False),
    sa.Column("suspended_at", _TIMESTAMP, nullable=True),
    sa.Column("observed_at", _TIMESTAMP, nullable=False),
    sa.Column("source_digest", sa.Text(), nullable=False),
    sa.Column("created_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint(
        "observation_id",
        name="pk_installation_observation",
    ),
    sa.CheckConstraint(
        "installation_id > 0",
        name="ck_installation_observation_installation_positive",
    ),
    sa.CheckConstraint(
        "app_id > 0",
        name="ck_installation_observation_app_positive",
    ),
    sa.CheckConstraint(
        "account_id > 0",
        name="ck_installation_observation_account_positive",
    ),
    sa.CheckConstraint(
        "account_type IN ('User', 'Organization')",
        name="ck_installation_observation_account_type_inventory",
    ),
    sa.CheckConstraint(
        "repository_selection IN ('all', 'selected')",
        name="ck_installation_observation_selection_inventory",
    ),
    sa.CheckConstraint(
        "permission_metadata IN ('none', 'read')",
        name="ck_installation_observation_metadata_permission",
    ),
    sa.CheckConstraint(
        "permission_pull_requests IN ('none', 'read')",
        name="ck_installation_observation_pull_requests_permission",
    ),
    sa.CheckConstraint(
        "permission_checks IN ('none', 'read')",
        name="ck_installation_observation_checks_permission",
    ),
    sa.CheckConstraint(
        "permission_statuses IN ('none', 'read')",
        name="ck_installation_observation_statuses_permission",
    ),
    sa.CheckConstraint(
        "(suspended AND suspended_at IS NOT NULL) OR "
        "(NOT suspended AND suspended_at IS NULL)",
        name="ck_installation_observation_suspension_consistency",
    ),
    sa.CheckConstraint(
        "suspended_at IS NULL OR suspended_at <= observed_at",
        name="ck_installation_observation_suspension_time",
    ),
    sa.CheckConstraint(
        "source_digest ~ '^[0-9a-f]{64}$'",
        name="ck_installation_observation_source_digest",
    ),
)
sa.Index(
    "ix_installation_observation_installation_time",
    installation_observation.c.installation_id,
    installation_observation.c.observed_at,
)

repository_authorization = sa.Table(
    "repository_authorization",
    metadata,
    sa.Column("repository_id", sa.BigInteger(), nullable=False),
    sa.Column("authorization_version", sa.Integer(), nullable=False),
    sa.Column("installation_id", sa.BigInteger(), nullable=False),
    sa.Column("installation_observation_id", _UUID, nullable=False),
    sa.Column("route_owner", sa.Text(), nullable=False),
    sa.Column("route_repository", sa.Text(), nullable=False),
    sa.Column("installation_account_id", sa.BigInteger(), nullable=False),
    sa.Column("repository_selected", sa.Boolean(), nullable=False),
    sa.Column("route_verified", sa.Boolean(), nullable=False),
    sa.Column("granted_metadata", sa.Text(), nullable=False),
    sa.Column("granted_pull_requests", sa.Text(), nullable=False),
    sa.Column("granted_checks", sa.Text(), nullable=False),
    sa.Column("granted_statuses", sa.Text(), nullable=False),
    sa.Column("capability", sa.Text(), nullable=False),
    sa.Column(
        "write_enabled",
        sa.Boolean(),
        nullable=False,
        server_default=sa.false(),
    ),
    sa.Column("updated_at", _TIMESTAMP, nullable=False),
    sa.PrimaryKeyConstraint(
        "repository_id",
        name="pk_repository_authorization",
    ),
    sa.ForeignKeyConstraint(
        ["installation_observation_id"],
        ["installation_observation.observation_id"],
        name="fk_repository_authorization_installation_observation",
    ),
    sa.CheckConstraint(
        "repository_id > 0",
        name="ck_repository_authorization_repository_positive",
    ),
    sa.CheckConstraint(
        "authorization_version > 0",
        name="ck_repository_authorization_version_positive",
    ),
    sa.CheckConstraint(
        "installation_id > 0",
        name="ck_repository_authorization_installation_positive",
    ),
    sa.CheckConstraint(
        "installation_account_id > 0",
        name="ck_repository_authorization_account_positive",
    ),
    sa.CheckConstraint(
        "route_owner <> '' AND route_repository <> ''",
        name="ck_repository_authorization_route_nonempty",
    ),
    sa.CheckConstraint(
        "granted_metadata IN ('none', 'read')",
        name="ck_repository_authorization_metadata_permission",
    ),
    sa.CheckConstraint(
        "granted_pull_requests IN ('none', 'read')",
        name="ck_repository_authorization_pull_requests_permission",
    ),
    sa.CheckConstraint(
        "granted_checks IN ('none', 'read')",
        name="ck_repository_authorization_checks_permission",
    ),
    sa.CheckConstraint(
        "granted_statuses IN ('none', 'read')",
        name="ck_repository_authorization_statuses_permission",
    ),
    sa.CheckConstraint(
        "capability IN ('AUTHORIZED_READ', 'INSTALLATION_SUSPENDED', "
        "'REPOSITORY_NOT_SELECTED', 'INSUFFICIENT_PERMISSIONS', "
        "'ROUTE_UNVERIFIED', 'INSTALLATION_MISMATCH')",
        name="ck_repository_authorization_capability_inventory",
    ),
    sa.CheckConstraint(
        "write_enabled = false",
        name="ck_repository_authorization_write_disabled",
    ),
)
sa.Index(
    "ix_repository_authorization_installation",
    repository_authorization.c.installation_id,
)

security_event = sa.Table(
    "security_event",
    metadata,
    sa.Column("security_event_id", _UUID, nullable=False),
    sa.Column("delivery_id", _UUID, nullable=False),
    sa.Column("event_kind", sa.Text(), nullable=False),
    sa.Column("occurred_at", _TIMESTAMP, nullable=False),
    sa.Column("schema_id", sa.Text(), nullable=False),
    sa.Column("schema_version", sa.Integer(), nullable=False),
    sa.Column("canonical_metadata", _JSONB, nullable=False),
    sa.Column("digest_format", sa.Text(), nullable=False),
    sa.Column("digest_value", sa.Text(), nullable=False),
    sa.Column("inserted_at", _TIMESTAMP, nullable=False, server_default=_NOW),
    sa.PrimaryKeyConstraint(
        "security_event_id",
        name="pk_security_event",
    ),
    sa.ForeignKeyConstraint(
        ["delivery_id"],
        ["delivery_inbox.delivery_id"],
        name="fk_security_event_delivery",
    ),
    sa.CheckConstraint(
        "event_kind IN ("
        "'WEBHOOK_DELIVERY_INTEGRITY_CONFLICT', "
        "'WEBHOOK_SIGNED_SCHEMA_INVALID', "
        "'WEBHOOK_SIGNED_IDENTITY_MISMATCH', "
        "'WEBHOOK_AUTHORIZATION_CONTEXT_MISMATCH', "
        "'WEBHOOK_PERMISSION_CEILING_MISMATCH')",
        name="ck_security_event_kind_inventory",
    ),
    sa.CheckConstraint(
        "schema_id = 'github-steward.security-event/v1'",
        name="ck_security_event_schema_id",
    ),
    sa.CheckConstraint(
        "schema_version = 1",
        name="ck_security_event_schema_version",
    ),
    sa.CheckConstraint(
        "jsonb_typeof(canonical_metadata) = 'object'",
        name="ck_security_event_metadata_object",
    ),
    sa.CheckConstraint(
        "octet_length(canonical_metadata::text) <= 4096",
        name="ck_security_event_metadata_bounded",
    ),
    sa.CheckConstraint(
        "digest_format = 'jcs-sha256/v1'",
        name="ck_security_event_digest_format",
    ),
    sa.CheckConstraint(
        "digest_value ~ '^[0-9a-f]{64}$'",
        name="ck_security_event_digest_value",
    ),
)
sa.Index(
    "ix_security_event_delivery_occurrence",
    security_event.c.delivery_id,
    security_event.c.occurred_at,
)

TABLE_NAMES: Final = (
    "oauth_login_transaction",
    "operator_authorization",
    "operator_session",
    "operator_audit_event",
    "delivery_inbox",
    "scheduled_refresh",
    "work_record",
    "work_attempt",
    "canonical_observation",
    "current_observation_pointer",
    "analysis_view",
    "analysis_view_observation",
    "audit_event",
    "preparedness_profile",
    "preparedness_assessment",
    "preparedness_assessment_evidence",
    "installation_observation",
    "repository_authorization",
    "security_event",
)
APPEND_ONLY_TABLE_NAMES: Final = (
    "operator_audit_event",
    "delivery_inbox",
    "canonical_observation",
    "analysis_view",
    "analysis_view_observation",
    "audit_event",
    "preparedness_profile",
    "preparedness_assessment",
    "preparedness_assessment_evidence",
    "installation_observation",
    "security_event",
)

assert tuple(metadata.tables) == TABLE_NAMES
