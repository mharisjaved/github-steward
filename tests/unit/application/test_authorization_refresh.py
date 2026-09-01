"""Network-free verified authorization writer and CAS behavior."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import pytest

from github_steward.application.authorization_refresh import (
    ApplyVerifiedAuthorizationObservation,
    AuthorizationRefreshConflict,
)
from github_steward.domain.github_authorization import (
    GitHubPermissionLevel,
    InstallationAccount,
    InstallationAccountType,
    InstallationObservationV1,
    RepositoryAuthorizationV1,
    RepositoryPermissions,
    RepositoryRoute,
    RepositorySelection,
)
from github_steward.domain.runtime import (
    VerifiedAuthorizationRefresh,
    VerifiedInstallationFacts,
    VerifiedRepositoryRelationship,
)
from github_steward.ports.github_authorization import (
    GitHubAuthorizationUnitOfWorkFactory,
)

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


def _permissions() -> RepositoryPermissions:
    return RepositoryPermissions(*([GitHubPermissionLevel.READ] * 4))


def _current(repository_id: int = 760_001) -> RepositoryAuthorizationV1:
    observation = InstallationObservationV1(
        "11111111-1111-4111-8111-111111111111",
        860_001,
        99,
        InstallationAccount(44, InstallationAccountType.ORGANIZATION),
        RepositorySelection.SELECTED,
        _permissions(),
        False,
        None,
        NOW,
        "a" * 64,
    )
    return RepositoryAuthorizationV1.derive(
        repository_id=repository_id,
        authorization_version=1,
        installation=observation,
        installation_id=860_001,
        route=RepositoryRoute("owner", "repository"),
        installation_account_id=44,
        repository_selected=True,
        route_verified=True,
        granted_permissions=_permissions(),
        updated_at=NOW,
    )


def _facts(repository_id: int = 760_001) -> VerifiedAuthorizationRefresh:
    return VerifiedAuthorizationRefresh(
        VerifiedInstallationFacts(
            860_001,
            99,
            InstallationAccount(44, InstallationAccountType.ORGANIZATION),
            _permissions(),
            RepositorySelection.SELECTED,
            None,
            NOW,
            "b" * 64,
        ),
        (
            VerifiedRepositoryRelationship(
                repository_id,
                RepositoryRoute("owner", "repository"),
                1,
                False,
                860_001,
                44,
                _permissions(),
                "c" * 64,
            ),
        ),
    )


class _Repository:
    def __init__(self, *, cas: bool = True) -> None:
        self.current = _current()
        self.cas = cas
        self.observations: list[InstallationObservationV1] = []

    def get_repository_authorization(
        self, repository_id: int
    ) -> RepositoryAuthorizationV1 | None:
        return self.current if repository_id == self.current.repository_id else None

    def append_installation_observation(
        self, observation: InstallationObservationV1
    ) -> None:
        self.observations.append(observation)

    def compare_and_swap_repository_authorization(
        self,
        *,
        expected_authorization_version: int,
        replacement: RepositoryAuthorizationV1,
    ) -> bool:
        if (
            not self.cas
            or self.current.authorization_version != expected_authorization_version
        ):
            return False
        self.current = replacement
        return True


class _Unit:
    def __init__(self, repository: _Repository) -> None:
        self.github_authorization = repository
        self.committed = False

    def __enter__(self) -> _Unit:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        return None


class _Factory:
    def __init__(self, repository: _Repository) -> None:
        self.repository = repository

    def __call__(self) -> _Unit:
        return _Unit(self.repository)


def _factory(repository: _Repository) -> GitHubAuthorizationUnitOfWorkFactory:
    return cast(GitHubAuthorizationUnitOfWorkFactory, _Factory(repository))


def test_verified_writer_is_network_free_and_preserves_cas() -> None:
    repository = _Repository()
    writer = ApplyVerifiedAuthorizationObservation(
        unit_of_work_factory=_factory(repository),
        observation_id_factory=lambda: UUID("22222222-2222-4222-8222-222222222222"),
    )
    result = writer.apply(_facts())
    assert result.materially_changed_repository_ids == (760_001,)
    assert repository.current.authorization_version == 2
    assert repository.current.capability.value == "REPOSITORY_NOT_SELECTED"
    assert not repository.current.write_enabled
    assert len(repository.observations) == 1
    source = (
        inspect.getsource(inspect.getmodule(writer).__class__)
        if False
        else inspect.getsource(ApplyVerifiedAuthorizationObservation)
    )
    assert "http" not in source.casefold()
    assert "control_plane" not in source


def test_newly_discovered_repository_is_not_auto_authorized_and_conflict_fails() -> (
    None
):
    repository = _Repository()
    writer = ApplyVerifiedAuthorizationObservation(
        unit_of_work_factory=_factory(repository)
    )
    with pytest.raises(AuthorizationRefreshConflict, match="unknown local"):
        writer.apply(_facts(repository_id=999_999))
    assert repository.current.repository_id == 760_001
    assert repository.current.authorization_version == 1

    conflict = _Repository(cas=False)
    with pytest.raises(AuthorizationRefreshConflict, match="compare-and-swap"):
        ApplyVerifiedAuthorizationObservation(
            unit_of_work_factory=_factory(conflict)
        ).apply(_facts())
