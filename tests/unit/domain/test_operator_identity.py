"""Durable identity invariants and a closed, credential-free field inventory."""

from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from github_steward.domain.errors import DomainValidationError
from github_steward.domain.operator_identity import (
    OAuthLoginTransactionV1,
    OAuthTransactionStatus,
    OperatorAuditEventV1,
    OperatorAuditKind,
    OperatorAuditResult,
    OperatorAuthorizationStatus,
    OperatorAuthorizationV1,
    OperatorCapability,
    OperatorSessionV1,
)

NOW = datetime(2026, 9, 8, tzinfo=UTC)
AUTH = OperatorAuthorizationV1(
    42,
    OperatorCapability.READ_ONLY_OPERATOR,
    OperatorAuthorizationStatus.ACTIVE,
    1,
    NOW,
    None,
    NOW,
)
OAUTH = OAuthLoginTransactionV1(
    uuid4(),
    "a" * 64,
    "b" * 64,
    OAuthTransactionStatus.PENDING,
    NOW,
    NOW + timedelta(seconds=600),
)
SESSION = OperatorSessionV1(
    uuid4(),
    "c" * 64,
    42,
    1,
    "d" * 64,
    NOW,
    NOW,
    NOW + timedelta(minutes=30),
    NOW + timedelta(hours=8),
    None,
    1,
)


@pytest.mark.parametrize("value", [0, -1, True, "42", 1.2, 2**63])
@pytest.mark.parametrize(
    "model,field",
    [
        (AUTH, "github_user_id"),
        (AUTH, "version"),
        (SESSION, "github_user_id"),
        (SESSION, "version"),
        (SESSION, "authorization_version"),
    ],
)
def test_positive_numeric_values(model: Any, field: str, value: Any) -> None:
    with pytest.raises(DomainValidationError):
        replace(model, **{field: value})


@pytest.mark.parametrize(
    "changes",
    [
        {"capability": "ADMIN"},
        {"capability": "READ_ONLY_OPERATOR"},
        {"status": "ACTIVE"},
        {"revoked_at": NOW},
        {"status": OperatorAuthorizationStatus.REVOKED},
        {"updated_at": NOW.replace(tzinfo=None)},
    ],
)
def test_authorization_invariants(changes: dict[str, Any]) -> None:
    with pytest.raises(DomainValidationError):
        replace(AUTH, **changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "PENDING"},
        {"consumed_at": NOW},
        {"status": OAuthTransactionStatus.CONSUMED},
        {"expires_at": NOW},
        {"expires_at": NOW - timedelta(seconds=1)},
        {"expires_at": NOW + timedelta(seconds=601)},
        {"state_digest": "raw-state"},
        {"pkce_verifier_digest": "x" * 64},
    ],
)
def test_oauth_invariants(changes: dict[str, Any]) -> None:
    with pytest.raises(DomainValidationError):
        replace(OAUTH, **changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"idle_expires_at": NOW - timedelta(seconds=1)},
        {"absolute_expires_at": NOW - timedelta(seconds=1)},
        {"absolute_expires_at": NOW + timedelta(seconds=1)},
        {"session_token_digest": "raw-token"},
        {"csrf_token_digest": "raw-csrf"},
        {"last_seen_at": NOW.replace(tzinfo=None)},
    ],
)
def test_session_invariants(changes: dict[str, Any]) -> None:
    with pytest.raises(DomainValidationError):
        replace(SESSION, **changes)


def test_valid_transitions_and_expiry_boundaries() -> None:
    assert replace(AUTH, status=OperatorAuthorizationStatus.REVOKED, revoked_at=NOW)
    assert replace(OAUTH, status=OAuthTransactionStatus.CONSUMED, consumed_at=NOW)
    assert replace(SESSION, idle_expires_at=NOW, absolute_expires_at=NOW)


@pytest.mark.parametrize(
    "model,field",
    [
        (AUTH, "granted_at"),
        (AUTH, "updated_at"),
        (OAUTH, "created_at"),
        (OAUTH, "expires_at"),
        (SESSION, "created_at"),
        (SESSION, "last_seen_at"),
        (SESSION, "idle_expires_at"),
        (SESSION, "absolute_expires_at"),
    ],
)
def test_required_timestamps_cannot_be_none(model: Any, field: str) -> None:
    with pytest.raises(DomainValidationError):
        replace(model, **{field: None})


@pytest.mark.parametrize(
    "model,expected",
    [
        (
            OAuthLoginTransactionV1,
            "oauth_transaction_id state_digest pkce_verifier_digest status created_at expires_at consumed_at",
        ),
        (
            OperatorAuthorizationV1,
            "github_user_id capability status version granted_at revoked_at updated_at",
        ),
        (
            OperatorSessionV1,
            "session_id session_token_digest github_user_id authorization_version csrf_token_digest created_at last_seen_at idle_expires_at absolute_expires_at revoked_at version",
        ),
        (
            OperatorAuditEventV1,
            "audit_event_id event_kind occurred_at result github_user_id session_id repository_id pull_number authorization_version",
        ),
    ],
)
def test_exact_safe_field_inventory(model: Any, expected: str) -> None:
    assert {field.name for field in fields(model)} == set(expected.split())


def test_audit_metadata_is_bounded() -> None:
    event = OperatorAuditEventV1(
        uuid4(), OperatorAuditKind.LOGOUT, NOW, OperatorAuditResult.SUCCEEDED
    )
    for changes in (
        {"result": "secret"},
        {"event_kind": "secret"},
        {"github_user_id": -1},
        {"session_id": "bearer"},
    ):
        with pytest.raises(DomainValidationError):
            replace(event, **changes)
