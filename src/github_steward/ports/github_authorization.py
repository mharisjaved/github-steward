"""Secret-free persistence ports for GitHub App repository authorization."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from github_steward.domain.github_authorization import (
    InstallationObservationV1,
    RepositoryAuthorizationV1,
)
from github_steward.domain.runtime import (
    GitHubWorkIdentity,
    GitHubWorkType,
    VerifiedAuthorizationRefresh,
    WorkOrigin,
)
from github_steward.ports.persistence import UnitOfWork
from github_steward.ports.secrets import OpaqueBearerToken


@dataclass(frozen=True, slots=True)
class BrokerWorkIdentity:
    """Trusted numeric GitHub work subject loaded from durable intake."""

    work_record_id: str
    provider: str
    work_type: str | GitHubWorkType
    repository_id: int | None
    pull_number: int | None
    installation_id: int | None = None
    origin: WorkOrigin = WorkOrigin.DELIVERY
    refresh_generation: int | None = None

    def __post_init__(self) -> None:
        try:
            work_type = GitHubWorkType(self.work_type)
        except ValueError:
            return
        object.__setattr__(self, "work_type", work_type)

    @property
    def typed(self) -> GitHubWorkIdentity:
        return GitHubWorkIdentity(
            work_record_id=self.work_record_id,
            provider=self.provider,
            work_type=GitHubWorkType(self.work_type),
            repository_id=self.repository_id,
            pull_number=self.pull_number,
            installation_id=self.installation_id,
            origin=self.origin,
            refresh_generation=self.refresh_generation,
        )


@dataclass(frozen=True, slots=True)
class MintReadTokenGrant:
    token: OpaqueBearerToken
    repository_id: int
    authorization_version: int
    expires_at: datetime


class RuntimeBrokerFailureKind(StrEnum):
    """Bounded application-facing broker failure policy."""

    TRANSIENT = "TRANSIENT"
    AUTHORIZATION = "AUTHORIZATION"
    TERMINAL = "TERMINAL"


class RuntimeBrokerError(RuntimeError):
    """Secret-free expected broker failure exposed through the runtime port."""

    def __init__(self, kind: RuntimeBrokerFailureKind, message: str) -> None:
        self.kind = kind
        super().__init__(message)


class RuntimeCredentialBroker(Protocol):
    def MintReadToken(self, work_record_id: str) -> MintReadTokenGrant: ...

    def ObserveAuthorization(
        self, work_record_id: str
    ) -> VerifiedAuthorizationRefresh: ...

    def InvalidateReadToken(self, work_record_id: str) -> None: ...


class GitHubAuthorizationRepository(Protocol):
    """Exact reads and guarded writes used by the credential broker."""

    def get_work_identity(self, work_record_id: str) -> BrokerWorkIdentity | None:
        """Load one work record and derive its stored numeric semantic subject."""

    def get_repository_authorization(
        self,
        repository_id: int,
    ) -> RepositoryAuthorizationV1 | None:
        """Load the current authorization for exactly one numeric repository."""

    def list_repository_authorizations(
        self, installation_id: int
    ) -> tuple[RepositoryAuthorizationV1, ...]:
        """Load bounded locally known repositories for one installation."""

    def get_installation_observation(
        self,
        observation_id: str,
    ) -> InstallationObservationV1 | None:
        """Load one exact immutable installation observation."""

    def append_installation_observation(
        self,
        observation: InstallationObservationV1,
    ) -> None:
        """Append a validated observation without exposing mutation operations."""

    def compare_and_swap_repository_authorization(
        self,
        *,
        expected_authorization_version: int,
        replacement: RepositoryAuthorizationV1,
    ) -> bool:
        """Create at expected zero or replace only the exact expected version."""


class GitHubAuthorizationUnitOfWork(UnitOfWork, Protocol):
    """Transaction boundary containing the cohesive authorization repository."""

    @property
    def github_authorization(self) -> GitHubAuthorizationRepository:
        """Return exact broker work and authorization persistence operations."""


class GitHubAuthorizationUnitOfWorkFactory(Protocol):
    """Create a fresh authorization transaction boundary."""

    def __call__(self) -> GitHubAuthorizationUnitOfWork:
        """Return an unentered authorization unit of work."""
