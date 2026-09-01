"""Ports for durable refresh scheduling and lease-owned execution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from github_steward.domain.runtime import (
    GitHubWorkIdentity,
    MaterializationDisposition,
    RefreshTarget,
    ScheduledRefreshV1,
)
from github_steward.ports.github_authorization import GitHubAuthorizationRepository
from github_steward.ports.persistence import UnitOfWork, WorkLease


@dataclass(frozen=True, slots=True)
class RefreshRequestResult:
    scheduled_refresh_id: str
    requested_generation: int
    disposition: MaterializationDisposition
    work_record_id: str | None


@dataclass(frozen=True, slots=True)
class ClaimedRefreshWork:
    identity: GitHubWorkIdentity
    lease: WorkLease
    attempt_number: int


class RefreshSchedulerRepository(Protocol):
    def request_refresh(
        self,
        target: RefreshTarget,
        *,
        now: datetime,
        next_due_at: datetime,
    ) -> RefreshRequestResult: ...

    def claim_next(
        self, *, owner: str, now: datetime, lease_seconds: int
    ) -> ClaimedRefreshWork | None: ...

    def renew(
        self, *, work: ClaimedRefreshWork, now: datetime, lease_seconds: int
    ) -> ClaimedRefreshWork | None: ...

    def complete_success(self, *, work: ClaimedRefreshWork, now: datetime) -> bool: ...

    def complete_retry(
        self,
        *,
        work: ClaimedRefreshWork,
        now: datetime,
        not_before_at: datetime,
    ) -> bool: ...

    def complete_terminal(self, *, work: ClaimedRefreshWork, now: datetime) -> bool: ...

    def recover_expired(self, *, now: datetime, limit: int) -> int: ...

    def request_due(
        self,
        *,
        now: datetime,
        repository_interval_seconds: int,
        installation_interval_seconds: int,
        limit: int,
    ) -> int: ...

    def get(self, target: RefreshTarget) -> ScheduledRefreshV1 | None: ...

    def list_tracked_pull_numbers(
        self, repository_id: int, *, maximum: int
    ) -> tuple[int, ...]: ...


class RuntimeUnitOfWork(UnitOfWork, Protocol):
    @property
    def refresh_scheduler(self) -> RefreshSchedulerRepository: ...

    @property
    def github_authorization(self) -> GitHubAuthorizationRepository: ...


class RuntimeUnitOfWorkFactory(Protocol):
    def __call__(self) -> RuntimeUnitOfWork: ...
