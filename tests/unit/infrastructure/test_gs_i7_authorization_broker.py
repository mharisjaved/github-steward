"""GS-I7 broker operation eligibility and secret-containment matrix."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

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
from github_steward.domain.runtime import GitHubWorkType, WorkOrigin
from github_steward.infrastructure.broker.credential_broker import (
    BrokerFailureCode,
    CredentialBrokerError,
    GitHubReadCredentialBroker,
)
from github_steward.ports.github_app import (
    READ_PERMISSIONS,
    GitHubControlPlaneResponse,
    InstallationTokenRequest,
    InstallationTokenResponse,
)
from github_steward.ports.github_authorization import BrokerWorkIdentity
from github_steward.ports.secrets import OpaqueBearerToken

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
REPOSITORY_ID = 750_001
INSTALLATION_ID = 850_001
APP_ID = 99


class _Clock:
    def now(self) -> datetime:
        return NOW


def _permissions() -> RepositoryPermissions:
    return RepositoryPermissions(
        GitHubPermissionLevel.READ,
        GitHubPermissionLevel.READ,
        GitHubPermissionLevel.READ,
        GitHubPermissionLevel.READ,
    )


def _authorization() -> tuple[InstallationObservationV1, RepositoryAuthorizationV1]:
    observation = InstallationObservationV1(
        observation_id=str(uuid4()),
        installation_id=INSTALLATION_ID,
        app_id=APP_ID,
        account=InstallationAccount(44, InstallationAccountType.ORGANIZATION),
        repository_selection=RepositorySelection.SELECTED,
        permissions=_permissions(),
        suspended=False,
        suspended_at=None,
        observed_at=NOW,
        source_digest="a" * 64,
    )
    authorization = RepositoryAuthorizationV1.derive(
        repository_id=REPOSITORY_ID,
        authorization_version=1,
        installation=observation,
        installation_id=INSTALLATION_ID,
        route=RepositoryRoute("owner", "repository"),
        installation_account_id=44,
        repository_selected=True,
        route_verified=True,
        granted_permissions=_permissions(),
        updated_at=NOW,
    )
    return observation, authorization


class _Repository:
    def __init__(self) -> None:
        self.observation, self.authorization = _authorization()
        self.identities: dict[str, BrokerWorkIdentity] = {}

    def get_work_identity(self, work_record_id: str) -> BrokerWorkIdentity | None:
        return self.identities.get(work_record_id)

    def get_repository_authorization(
        self, repository_id: int
    ) -> RepositoryAuthorizationV1 | None:
        return self.authorization if repository_id == REPOSITORY_ID else None

    def list_repository_authorizations(
        self, installation_id: int
    ) -> tuple[RepositoryAuthorizationV1, ...]:
        return (self.authorization,) if installation_id == INSTALLATION_ID else ()

    def get_installation_observation(
        self, observation_id: str
    ) -> InstallationObservationV1 | None:
        return (
            self.observation
            if observation_id == self.observation.observation_id
            else None
        )

    def append_installation_observation(
        self, observation: InstallationObservationV1
    ) -> None:
        raise AssertionError("broker must never write authorization state")

    def compare_and_swap_repository_authorization(
        self,
        *,
        expected_authorization_version: int,
        replacement: RepositoryAuthorizationV1,
    ) -> bool:
        raise AssertionError("broker must never write authorization state")


class _Unit:
    def __init__(self, repository: _Repository) -> None:
        self.github_authorization = repository

    def __enter__(self) -> _Unit:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None


class _Factory:
    def __init__(self, repository: _Repository) -> None:
        self.repository = repository

    def __call__(self) -> _Unit:
        return _Unit(self.repository)


class _ControlPlane:
    def __init__(self) -> None:
        self.installation_ids: list[int] = []
        self.routes: list[tuple[str, str]] = []
        self.token_requests: list[tuple[int, InstallationTokenRequest]] = []

    @staticmethod
    def _facts() -> dict[str, object]:
        return {
            "id": INSTALLATION_ID,
            "app_id": APP_ID,
            "account": {"id": 44, "type": "Organization"},
            "repository_selection": "selected",
            "permissions": dict(READ_PERMISSIONS),
            "suspended_at": None,
        }

    def get_installation(self, installation_id: int) -> GitHubControlPlaneResponse:
        self.installation_ids.append(installation_id)
        return GitHubControlPlaneResponse(self._facts(), "b" * 64)

    def get_repository_installation(
        self, *, owner: str, repository: str
    ) -> GitHubControlPlaneResponse:
        self.routes.append((owner, repository))
        return GitHubControlPlaneResponse(self._facts(), "c" * 64)

    def create_installation_token(
        self,
        *,
        installation_id: int,
        request: InstallationTokenRequest,
    ) -> InstallationTokenResponse:
        self.token_requests.append((installation_id, request))
        return InstallationTokenResponse(
            OpaqueBearerToken("synthetic-minted-read-token"),
            (NOW + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            READ_PERMISSIONS,
            (REPOSITORY_ID,),
            "selected",
        )


def _identity(
    work_type: GitHubWorkType,
    *,
    repository_id: int | None = None,
    pull_number: int | None = None,
    installation_id: int | None = None,
) -> BrokerWorkIdentity:
    return BrokerWorkIdentity(
        str(uuid4()),
        "github",
        work_type,
        repository_id,
        pull_number,
        installation_id,
        WorkOrigin.SCHEDULED_REFRESH,
        1,
    )


def test_exact_broker_operation_eligibility_matrix_and_scope_is_derived() -> None:
    repository = _Repository()
    pr = _identity(
        GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST,
        repository_id=REPOSITORY_ID,
        pull_number=17,
    )
    repo = _identity(
        GitHubWorkType.REFRESH_GITHUB_REPOSITORY,
        repository_id=REPOSITORY_ID,
    )
    auth = _identity(
        GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION,
        installation_id=INSTALLATION_ID,
    )
    arbitrary = BrokerWorkIdentity(str(uuid4()), "github", "ARBITRARY", 0, 0)
    repository.identities = {
        value.work_record_id: value for value in (pr, repo, auth, arbitrary)
    }
    control = _ControlPlane()
    broker = GitHubReadCredentialBroker(
        unit_of_work_factory=_Factory(repository),
        control_plane=control,
        clock=_Clock(),
        expected_app_id=APP_ID,
    )

    assert broker.MintReadToken(pr.work_record_id).repository_id == REPOSITORY_ID
    assert broker.MintReadToken(repo.work_record_id).repository_id == REPOSITORY_ID
    for denied in (auth, arbitrary):
        with pytest.raises(CredentialBrokerError) as captured:
            broker.MintReadToken(denied.work_record_id)
        assert captured.value.code is BrokerFailureCode.WORK_NOT_AUTHORIZED

    observed = broker.ObserveAuthorization(auth.work_record_id)
    assert observed.installation.installation_id == INSTALLATION_ID
    assert [item.repository_id for item in observed.repositories] == [REPOSITORY_ID]
    assert control.installation_ids == [INSTALLATION_ID]
    assert control.routes == [("owner", "repository")]
    assert set(inspect.signature(broker.ObserveAuthorization).parameters) == {
        "work_record_id"
    }
    with pytest.raises(TypeError):
        broker.ObserveAuthorization(  # type: ignore[call-arg]
            auth.work_record_id, installation_id=1
        )
    safe_material = repr(observed)
    assert "synthetic-minted-read-token" not in safe_material
    assert "private" not in safe_material.casefold()
    assert "bearer" not in safe_material.casefold()
    assert "jwt" not in safe_material.casefold()

    with pytest.raises(CredentialBrokerError) as captured:
        broker.ObserveAuthorization(repo.work_record_id)
    assert captured.value.code is BrokerFailureCode.WORK_NOT_AUTHORIZED
