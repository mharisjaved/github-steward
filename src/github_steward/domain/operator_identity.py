"""Credential-free durable operator identity and read-only authority."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from re import fullmatch
from uuid import UUID

from github_steward.domain.errors import DomainValidationError


def positive_id(value: int) -> None:
    if type(value) is not int or not 0 < value < 2**63:
        raise DomainValidationError(
            "identity and version values must be positive bigint"
        )


def _digest(value: str) -> None:
    if not isinstance(value, str) or fullmatch(r"[0-9a-f]{64}", value) is None:
        raise DomainValidationError("digest must be lowercase SHA-256 hex")


def _timestamps(*values: datetime) -> None:
    for value in values:
        if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
            raise DomainValidationError("timestamps must be UTC aware")


def _uuid(value: UUID) -> None:
    if not isinstance(value, UUID):
        raise DomainValidationError("internal identity must be a UUID")


class OAuthTransactionStatus(StrEnum):
    PENDING = "PENDING"
    CONSUMED = "CONSUMED"


class OperatorCapability(StrEnum):
    READ_ONLY_OPERATOR = "READ_ONLY_OPERATOR"


class OperatorAuthorizationStatus(StrEnum):
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"


class OperatorAuditKind(StrEnum):
    OPERATOR_GRANTED = "OPERATOR_GRANTED"
    OPERATOR_REVOKED = "OPERATOR_REVOKED"
    LOGIN_SUCCEEDED = "LOGIN_SUCCEEDED"
    LOGIN_DENIED_NOT_AUTHORIZED = "LOGIN_DENIED_NOT_AUTHORIZED"
    LOGOUT = "LOGOUT"
    REPOSITORY_REFRESH_REQUESTED = "REPOSITORY_REFRESH_REQUESTED"
    PR_REFRESH_REQUESTED = "PR_REFRESH_REQUESTED"


class OperatorAuditResult(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    DENIED = "DENIED"


@dataclass(frozen=True, slots=True)
class OAuthLoginTransactionV1:
    oauth_transaction_id: UUID
    state_digest: str
    pkce_verifier_digest: str
    status: OAuthTransactionStatus
    created_at: datetime
    expires_at: datetime
    consumed_at: datetime | None = None

    def __post_init__(self) -> None:
        _uuid(self.oauth_transaction_id)
        _digest(self.state_digest)
        _digest(self.pkce_verifier_digest)
        _timestamps(self.created_at, self.expires_at)
        if self.consumed_at is not None:
            _timestamps(self.consumed_at)
        if not isinstance(self.status, OAuthTransactionStatus):
            raise DomainValidationError("invalid OAuth transaction status")
        if (
            not self.created_at
            < self.expires_at
            <= self.created_at + timedelta(seconds=600)
        ):
            raise DomainValidationError(
                "OAuth lifetime must be positive and at most 600 seconds"
            )
        if (self.status is OAuthTransactionStatus.PENDING) != (
            self.consumed_at is None
        ):
            raise DomainValidationError("OAuth status and consumed_at disagree")


@dataclass(frozen=True, slots=True)
class OperatorAuthorizationV1:
    github_user_id: int
    capability: OperatorCapability
    status: OperatorAuthorizationStatus
    version: int
    granted_at: datetime
    revoked_at: datetime | None
    updated_at: datetime

    def __post_init__(self) -> None:
        positive_id(self.github_user_id)
        positive_id(self.version)
        if self.capability is not OperatorCapability.READ_ONLY_OPERATOR:
            raise DomainValidationError(
                "operator capability must be READ_ONLY_OPERATOR"
            )
        if not isinstance(self.status, OperatorAuthorizationStatus):
            raise DomainValidationError("invalid operator authorization status")
        _timestamps(self.granted_at, self.updated_at)
        if self.revoked_at is not None:
            _timestamps(self.revoked_at)
        if (self.status is OperatorAuthorizationStatus.ACTIVE) != (
            self.revoked_at is None
        ):
            raise DomainValidationError("authorization status and revoked_at disagree")


@dataclass(frozen=True, slots=True)
class OperatorSessionV1:
    session_id: UUID
    session_token_digest: str
    github_user_id: int
    authorization_version: int
    csrf_token_digest: str
    created_at: datetime
    last_seen_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    revoked_at: datetime | None
    version: int

    def __post_init__(self) -> None:
        _uuid(self.session_id)
        _digest(self.session_token_digest)
        _digest(self.csrf_token_digest)
        for value in (self.github_user_id, self.authorization_version, self.version):
            positive_id(value)
        _timestamps(
            self.created_at,
            self.last_seen_at,
            self.idle_expires_at,
            self.absolute_expires_at,
        )
        if self.revoked_at is not None:
            _timestamps(self.revoked_at)
        if not self.created_at <= self.idle_expires_at <= self.absolute_expires_at:
            raise DomainValidationError("session expiry ordering is invalid")


@dataclass(frozen=True, slots=True)
class OperatorAuditEventV1:
    """Closed metadata inventory: no arbitrary strings or JSON payload."""

    audit_event_id: UUID
    event_kind: OperatorAuditKind
    occurred_at: datetime
    result: OperatorAuditResult
    github_user_id: int | None = None
    session_id: UUID | None = None
    repository_id: int | None = None
    pull_number: int | None = None
    authorization_version: int | None = None

    def __post_init__(self) -> None:
        _uuid(self.audit_event_id)
        if self.session_id is not None:
            _uuid(self.session_id)
        if not isinstance(self.event_kind, OperatorAuditKind):
            raise DomainValidationError("invalid operator audit kind")
        if not isinstance(self.result, OperatorAuditResult):
            raise DomainValidationError("invalid operator audit result")
        _timestamps(self.occurred_at)
        for value in (
            self.github_user_id,
            self.repository_id,
            self.pull_number,
            self.authorization_version,
        ):
            if value is not None:
                positive_id(value)
