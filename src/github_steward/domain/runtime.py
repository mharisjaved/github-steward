"""Typed GitHub refresh authority and deterministic runtime contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid5

from github_steward.domain.canonical import MAX_SAFE_INTEGER
from github_steward.domain.errors import DomainValidationError
from github_steward.domain.github_authorization import (
    InstallationAccount,
    RepositoryPermissions,
    RepositoryRoute,
    RepositorySelection,
)

GITHUB_PROVIDER: Final = "github"
SCHEDULER_NAMESPACE: Final = UUID("70e5bc13-5370-50e5-b849-0d4581581a0b")
RUNTIME_METRIC_NAMES: Final = frozenset(
    {
        "work_claimed",
        "work_succeeded",
        "work_retried",
        "work_failed",
        "lease_renewals",
        "lease_recoveries",
        "refresh_requested",
        "refresh_coalesced",
        "refresh_materialized",
        "dirty_during_run_follow_up",
        "repository_scans",
        "pr_refresh_demand",
        "primary_rate_limit",
        "secondary_rate_limit",
        "rate_limit_delay",
        "authorization_refresh",
        "authorization_drift",
        "route_mismatch",
        "scheduler_lag",
        "oldest_work_age",
    }
)


class GitHubWorkType(StrEnum):
    REFRESH_GITHUB_PULL_REQUEST = "REFRESH_GITHUB_PULL_REQUEST"
    REFRESH_GITHUB_REPOSITORY = "REFRESH_GITHUB_REPOSITORY"
    REFRESH_GITHUB_AUTHORIZATION = "REFRESH_GITHUB_AUTHORIZATION"


class WorkOrigin(StrEnum):
    DELIVERY = "DELIVERY"
    SCHEDULED_REFRESH = "SCHEDULED_REFRESH"


class RefreshTargetKind(StrEnum):
    PULL_REQUEST = "PULL_REQUEST"
    REPOSITORY = "REPOSITORY"
    AUTHORIZATION = "AUTHORIZATION"


class RuntimeFailureClass(StrEnum):
    TRANSIENT_TRANSPORT = "TRANSIENT_TRANSPORT"
    UPSTREAM_5XX = "UPSTREAM_5XX"
    PRIMARY_RATE_LIMIT = "PRIMARY_RATE_LIMIT"
    SECONDARY_RATE_LIMIT = "SECONDARY_RATE_LIMIT"
    AUTHENTICATION_FAILURE = "AUTHENTICATION_FAILURE"
    AUTHORIZATION_FAILURE = "AUTHORIZATION_FAILURE"
    ROUTE_MISMATCH = "ROUTE_MISMATCH"
    SCHEMA_FAILURE = "SCHEMA_FAILURE"
    COMPLETENESS_FAILURE = "COMPLETENESS_FAILURE"
    CEILING_FAILURE = "CEILING_FAILURE"
    COHERENCE_FAILURE = "COHERENCE_FAILURE"


class MaterializationDisposition(StrEnum):
    MATERIALIZED = "MATERIALIZED"
    COALESCED = "COALESCED"


def _positive(value: int | None, name: str) -> int:
    if (
        value is None
        or isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        or value > MAX_SAFE_INTEGER
    ):
        raise DomainValidationError(f"{name} must be a positive integer")
    return value


def _optional_positive(value: int | None, name: str) -> None:
    if value is not None:
        _positive(value, name)


def _generation(value: int | None, name: str) -> None:
    if value is not None and (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > MAX_SAFE_INTEGER
    ):
        raise DomainValidationError(f"{name} must be a nonnegative integer")


def _utc(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
        raise DomainValidationError(f"{name} must be timezone-aware UTC")
    return value


@dataclass(frozen=True, slots=True)
class RefreshTarget:
    """One semantic scheduler target; null is absence and zero is invalid."""

    target_kind: RefreshTargetKind
    repository_id: int | None = None
    pull_number: int | None = None
    installation_id: int | None = None
    provider: str = GITHUB_PROVIDER

    def __post_init__(self) -> None:
        if self.provider != GITHUB_PROVIDER:
            raise DomainValidationError("refresh target provider must be github")
        if not isinstance(self.target_kind, RefreshTargetKind):
            raise DomainValidationError("refresh target kind was invalid")
        _optional_positive(self.repository_id, "repository_id")
        _optional_positive(self.pull_number, "pull_number")
        _optional_positive(self.installation_id, "installation_id")
        expected = {
            RefreshTargetKind.PULL_REQUEST: (True, True, False),
            RefreshTargetKind.REPOSITORY: (True, False, False),
            RefreshTargetKind.AUTHORIZATION: (False, False, True),
        }[self.target_kind]
        actual = (
            self.repository_id is not None,
            self.pull_number is not None,
            self.installation_id is not None,
        )
        if actual != expected:
            raise DomainValidationError("refresh target identity shape was invalid")

    @property
    def work_type(self) -> GitHubWorkType:
        return {
            RefreshTargetKind.PULL_REQUEST: GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST,
            RefreshTargetKind.REPOSITORY: GitHubWorkType.REFRESH_GITHUB_REPOSITORY,
            RefreshTargetKind.AUTHORIZATION: GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION,
        }[self.target_kind]

    @property
    def semantic_key(self) -> str:
        if self.target_kind is RefreshTargetKind.PULL_REQUEST:
            return f"{self.provider}:pr:{self.repository_id}:{self.pull_number}"
        if self.target_kind is RefreshTargetKind.REPOSITORY:
            return f"{self.provider}:repository:{self.repository_id}"
        return f"{self.provider}:authorization:{self.installation_id}"

    @property
    def scheduled_refresh_id(self) -> str:
        return str(uuid5(SCHEDULER_NAMESPACE, self.semantic_key))


@dataclass(frozen=True, slots=True)
class GitHubWorkIdentity:
    """Trusted typed execution identity for delivery and scheduler origins."""

    work_record_id: str
    provider: str
    work_type: GitHubWorkType
    repository_id: int | None
    pull_number: int | None
    installation_id: int | None
    origin: WorkOrigin
    refresh_generation: int | None

    def __post_init__(self) -> None:
        try:
            UUID(self.work_record_id)
        except (TypeError, ValueError) as exc:
            raise DomainValidationError("work_record_id must be a UUID") from exc
        if self.provider != GITHUB_PROVIDER:
            raise DomainValidationError("work provider must be github")
        if not isinstance(self.work_type, GitHubWorkType):
            raise DomainValidationError("work type was invalid")
        if not isinstance(self.origin, WorkOrigin):
            raise DomainValidationError("work origin was invalid")
        _optional_positive(self.repository_id, "repository_id")
        _optional_positive(self.pull_number, "pull_number")
        _optional_positive(self.installation_id, "installation_id")
        _generation(self.refresh_generation, "refresh_generation")
        if self.origin is WorkOrigin.DELIVERY:
            if self.refresh_generation is not None:
                raise DomainValidationError("delivery work cannot have a generation")
        elif self.refresh_generation is None:
            raise DomainValidationError("scheduler work requires a generation")
        RefreshTarget(
            target_kind={
                GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST: RefreshTargetKind.PULL_REQUEST,
                GitHubWorkType.REFRESH_GITHUB_REPOSITORY: RefreshTargetKind.REPOSITORY,
                GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION: (
                    RefreshTargetKind.AUTHORIZATION
                ),
            }[self.work_type],
            repository_id=self.repository_id,
            pull_number=self.pull_number,
            installation_id=self.installation_id,
        )

    @property
    def target(self) -> RefreshTarget:
        return RefreshTarget(
            target_kind={
                GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST: RefreshTargetKind.PULL_REQUEST,
                GitHubWorkType.REFRESH_GITHUB_REPOSITORY: RefreshTargetKind.REPOSITORY,
                GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION: (
                    RefreshTargetKind.AUTHORIZATION
                ),
            }[self.work_type],
            repository_id=self.repository_id,
            pull_number=self.pull_number,
            installation_id=self.installation_id,
        )


def scheduled_work_record_id(scheduled_refresh_id: str, generation: int) -> str:
    try:
        UUID(scheduled_refresh_id)
    except (TypeError, ValueError) as exc:
        raise DomainValidationError("scheduled_refresh_id must be a UUID") from exc
    _generation(generation, "generation")
    return str(uuid5(SCHEDULER_NAMESPACE, f"work:{scheduled_refresh_id}:{generation}"))


@dataclass(frozen=True, slots=True)
class ScheduledRefreshV1:
    scheduled_refresh_id: str
    target: RefreshTarget
    requested_generation: int
    materialized_generation: int
    settled_generation: int
    next_due_at: datetime
    not_before_at: datetime
    version: int
    last_success_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.scheduled_refresh_id != self.target.scheduled_refresh_id:
            raise DomainValidationError("scheduled refresh identity was not canonical")
        for name, value in (
            ("requested_generation", self.requested_generation),
            ("materialized_generation", self.materialized_generation),
            ("settled_generation", self.settled_generation),
            ("version", self.version),
        ):
            _generation(value, name)
        if not (
            self.settled_generation
            <= self.materialized_generation
            <= self.requested_generation
        ):
            raise DomainValidationError("scheduler generation invariant was violated")
        _utc(self.next_due_at, "next_due_at")
        _utc(self.not_before_at, "not_before_at")
        if self.last_success_at is not None:
            _utc(self.last_success_at, "last_success_at")


@dataclass(frozen=True, slots=True)
class VerifiedInstallationFacts:
    installation_id: int
    app_id: int
    account: InstallationAccount
    permissions: RepositoryPermissions
    repository_selection: RepositorySelection
    suspended_at: datetime | None
    observed_at: datetime
    response_digest: str

    def __post_init__(self) -> None:
        _positive(self.installation_id, "installation_id")
        _positive(self.app_id, "app_id")
        _utc(self.observed_at, "observed_at")
        if self.suspended_at is not None:
            _utc(self.suspended_at, "suspended_at")
            if self.suspended_at > self.observed_at:
                raise DomainValidationError("suspension followed observation")
        if (
            not isinstance(self.response_digest, str)
            or len(self.response_digest) != 64
            or any(c not in "0123456789abcdef" for c in self.response_digest)
        ):
            raise DomainValidationError("response digest must be lowercase SHA-256")


@dataclass(frozen=True, slots=True)
class VerifiedRepositoryRelationship:
    repository_id: int
    route: RepositoryRoute
    expected_authorization_version: int
    selected: bool
    installation_id: int
    installation_account_id: int
    permissions: RepositoryPermissions
    response_digest: str

    def __post_init__(self) -> None:
        _positive(self.repository_id, "repository_id")
        _generation(
            self.expected_authorization_version,
            "expected_authorization_version",
        )
        _positive(self.installation_id, "installation_id")
        _positive(self.installation_account_id, "installation_account_id")
        if not isinstance(self.selected, bool):
            raise DomainValidationError("selected must be boolean")
        if (
            not isinstance(self.response_digest, str)
            or len(self.response_digest) != 64
            or any(c not in "0123456789abcdef" for c in self.response_digest)
        ):
            raise DomainValidationError("response digest must be lowercase SHA-256")


@dataclass(frozen=True, slots=True)
class VerifiedAuthorizationRefresh:
    installation: VerifiedInstallationFacts
    repositories: tuple[VerifiedRepositoryRelationship, ...]

    def __post_init__(self) -> None:
        identities = [item.repository_id for item in self.repositories]
        if identities != sorted(set(identities)):
            raise DomainValidationError(
                "authorization repositories must be unique and ordered"
            )


@dataclass(frozen=True, slots=True)
class RateLimitHeaders:
    limit: int | None = None
    remaining: int | None = None
    reset_epoch: int | None = None
    resource: str | None = None
    retry_after_seconds: int | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("limit", self.limit),
            ("remaining", self.remaining),
            ("reset_epoch", self.reset_epoch),
            ("retry_after_seconds", self.retry_after_seconds),
        ):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise DomainValidationError(f"{name} must be nonnegative")


def rate_limit_not_before(
    *,
    status_code: int,
    headers: RateLimitHeaders,
    now: datetime,
    retry_number: int = 0,
    maximum_backoff_seconds: int = 900,
) -> tuple[RuntimeFailureClass, datetime] | None:
    """Classify GitHub limits and compute a deterministic no-busy-retry floor."""

    checked_now = _utc(now, "rate_limit_now")
    if status_code not in {403, 429}:
        return None
    if headers.remaining == 0 and headers.reset_epoch is not None:
        reset = datetime.fromtimestamp(headers.reset_epoch, tz=UTC)
        return RuntimeFailureClass.PRIMARY_RATE_LIMIT, max(checked_now, reset)
    if headers.retry_after_seconds is not None:
        return (
            RuntimeFailureClass.SECONDARY_RATE_LIMIT,
            checked_now + timedelta(seconds=headers.retry_after_seconds),
        )
    if headers.reset_epoch is not None:
        reset = datetime.fromtimestamp(headers.reset_epoch, tz=UTC)
        if reset > checked_now:
            return RuntimeFailureClass.SECONDARY_RATE_LIMIT, reset
    delay = min(maximum_backoff_seconds, 60 * (2 ** min(retry_number, 4)))
    return RuntimeFailureClass.SECONDARY_RATE_LIMIT, checked_now + timedelta(
        seconds=delay
    )


@dataclass(slots=True)
class RuntimeMetrics:
    """Dependency-free project-owned counters and gauges."""

    counters: dict[str, int] = field(default_factory=dict)
    gauges: dict[str, float] = field(default_factory=dict)

    def increment(self, name: str, amount: int = 1) -> None:
        if amount < 0:
            raise ValueError("metric increments must be nonnegative")
        self.counters[name] = self.counters.get(name, 0) + amount

    def gauge(self, name: str, value: float) -> None:
        self.gauges[name] = value


@dataclass(slots=True)
class RuntimeHealth:
    worker_loop_alive: bool = False
    reconciler_loop_alive: bool = False
    database_last_success: datetime | None = None
    last_claim_at: datetime | None = None
    last_success_at: datetime | None = None
    last_recovery_at: datetime | None = None
    oldest_available_work_age: float = 0.0
    scheduler_lag: float = 0.0
