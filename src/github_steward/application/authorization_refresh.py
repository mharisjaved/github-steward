"""Apply already-verified, secret-free authorization facts without networking."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID, uuid4

from github_steward.domain.github_authorization import (
    InstallationObservationV1,
    RepositoryAuthorizationV1,
)
from github_steward.domain.runtime import VerifiedAuthorizationRefresh
from github_steward.ports.github_authorization import (
    GitHubAuthorizationRepository,
    GitHubAuthorizationUnitOfWorkFactory,
)


class AuthorizationRefreshConflict(RuntimeError):
    """Verified facts raced a materially different authorization successor."""


@dataclass(frozen=True, slots=True)
class AuthorizationApplyResult:
    authorizations: tuple[RepositoryAuthorizationV1, ...]
    materially_changed_repository_ids: tuple[int, ...]
    idempotent_repository_ids: tuple[int, ...]


class AuthorizationApplyUnit(Protocol):
    @property
    def github_authorization(self) -> GitHubAuthorizationRepository: ...


class ApplyVerifiedAuthorizationObservation:
    """Append one observation and CAS only repositories already known locally."""

    def __init__(
        self,
        *,
        unit_of_work_factory: GitHubAuthorizationUnitOfWorkFactory,
        observation_id_factory: Callable[[], UUID] = uuid4,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._observation_id_factory = observation_id_factory

    def apply(self, facts: VerifiedAuthorizationRefresh) -> AuthorizationApplyResult:
        with self._unit_of_work_factory() as unit_of_work:
            result = self.apply_in_unit(facts, unit_of_work)
            unit_of_work.commit()
        return result

    def apply_in_unit(
        self,
        facts: VerifiedAuthorizationRefresh,
        unit_of_work: AuthorizationApplyUnit,
    ) -> AuthorizationApplyResult:
        """Apply facts in a caller-owned atomic completion transaction."""

        if not isinstance(facts, VerifiedAuthorizationRefresh):
            raise TypeError("facts must be VerifiedAuthorizationRefresh")
        observation = _observation(facts, self._observation_id_factory())
        replacements: list[RepositoryAuthorizationV1] = []
        changed: list[int] = []
        idempotent: list[int] = []
        repository = unit_of_work.github_authorization
        pending: list[tuple[int, RepositoryAuthorizationV1]] = []
        for relationship in facts.repositories:
            current = repository.get_repository_authorization(
                relationship.repository_id
            )
            if current is None:
                raise AuthorizationRefreshConflict(
                    "verified facts referenced an unknown local repository"
                )
            desired = RepositoryAuthorizationV1.derive(
                repository_id=relationship.repository_id,
                authorization_version=(relationship.expected_authorization_version + 1),
                installation=observation,
                installation_id=relationship.installation_id,
                route=relationship.route,
                installation_account_id=relationship.installation_account_id,
                repository_selected=relationship.selected,
                route_verified=relationship.selected,
                granted_permissions=relationship.permissions,
                updated_at=facts.installation.observed_at,
            )
            if current.authorization_version != (
                relationship.expected_authorization_version
            ):
                if _equivalent(current, desired):
                    replacements.append(current)
                    idempotent.append(current.repository_id)
                    continue
                raise AuthorizationRefreshConflict(
                    "repository authorization changed materially"
                )
            pending.append((current.authorization_version, desired))
            replacements.append(desired)
            if not _equivalent(current, desired):
                changed.append(current.repository_id)
        if pending:
            repository.append_installation_observation(observation)
        for expected, desired in pending:
            if not repository.compare_and_swap_repository_authorization(
                expected_authorization_version=expected,
                replacement=desired,
            ):
                raise AuthorizationRefreshConflict(
                    "repository authorization compare-and-swap conflicted"
                )
        return AuthorizationApplyResult(
            tuple(replacements), tuple(changed), tuple(idempotent)
        )


def _observation(
    facts: VerifiedAuthorizationRefresh, identifier: UUID
) -> InstallationObservationV1:
    installation = facts.installation
    material = "\n".join(
        [
            "github-authorization-refresh-v1",
            installation.response_digest,
            *(item.response_digest for item in facts.repositories),
        ]
    ).encode("ascii")
    return InstallationObservationV1(
        observation_id=str(identifier),
        installation_id=installation.installation_id,
        app_id=installation.app_id,
        account=installation.account,
        repository_selection=installation.repository_selection,
        permissions=installation.permissions,
        suspended=installation.suspended_at is not None,
        suspended_at=installation.suspended_at,
        observed_at=installation.observed_at,
        source_digest=hashlib.sha256(material).hexdigest(),
    )


def _equivalent(
    current: RepositoryAuthorizationV1, desired: RepositoryAuthorizationV1
) -> bool:
    return (
        current.repository_id == desired.repository_id
        and current.installation_id == desired.installation_id
        and current.route == desired.route
        and current.installation_account_id == desired.installation_account_id
        and current.repository_selected == desired.repository_selected
        and current.route_verified == desired.route_verified
        and current.granted_permissions == desired.granted_permissions
        and current.capability == desired.capability
        and not current.write_enabled
        and not desired.write_enabled
    )
