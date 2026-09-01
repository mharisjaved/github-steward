"""Fail-closed GitHub App read credential broker."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import NoReturn, cast

from github_steward.domain.acquisition import GITHUB_PROVIDER
from github_steward.domain.github_authorization import (
    AuthorizationCapability,
    GitHubPermissionLevel,
    InstallationAccount,
    InstallationAccountType,
    InstallationObservationV1,
    RepositoryAuthorizationV1,
    RepositoryPermissions,
    RepositorySelection,
)
from github_steward.domain.processing import require_utc_datetime
from github_steward.domain.runtime import (
    GitHubWorkType,
    VerifiedAuthorizationRefresh,
    VerifiedInstallationFacts,
    VerifiedRepositoryRelationship,
)
from github_steward.ports.clock import Clock
from github_steward.ports.github_app import (
    READ_PERMISSIONS,
    GitHubAppControlPlanePort,
    GitHubControlPlaneResponse,
    InstallationTokenRequest,
    InstallationTokenResponse,
)
from github_steward.ports.github_authorization import (
    BrokerWorkIdentity,
    GitHubAuthorizationUnitOfWorkFactory,
    MintReadTokenGrant,
    RuntimeBrokerError,
    RuntimeBrokerFailureKind,
)
from github_steward.ports.secrets import OpaqueBearerToken

from .cache import ReadTokenCache, TokenCacheKey


class BrokerFailureCode(StrEnum):
    """Secret-free failure classification for the local broker protocol."""

    INVALID_WORK_ID = "INVALID_WORK_ID"
    WORK_NOT_FOUND = "WORK_NOT_FOUND"
    WORK_NOT_AUTHORIZED = "WORK_NOT_AUTHORIZED"
    AUTHORIZATION_NOT_FOUND = "AUTHORIZATION_NOT_FOUND"
    AUTHORIZATION_DENIED = "AUTHORIZATION_DENIED"
    INSTALLATION_NOT_FOUND = "INSTALLATION_NOT_FOUND"
    INSTALLATION_MISMATCH = "INSTALLATION_MISMATCH"
    TOKEN_RESPONSE_REJECTED = "TOKEN_RESPONSE_REJECTED"
    AUTHORIZATION_CHANGED = "AUTHORIZATION_CHANGED"
    UPSTREAM_FAILURE = "UPSTREAM_FAILURE"


class CredentialBrokerError(RuntimeBrokerError):
    """A credential-free failure safe for a bounded local response."""

    def __init__(self, code: BrokerFailureCode, message: str) -> None:
        self.code = code
        super().__init__(_failure_kind(code), message)


def _failure_kind(code: BrokerFailureCode) -> RuntimeBrokerFailureKind:
    if code is BrokerFailureCode.UPSTREAM_FAILURE:
        return RuntimeBrokerFailureKind.TRANSIENT
    if code in {
        BrokerFailureCode.AUTHORIZATION_NOT_FOUND,
        BrokerFailureCode.AUTHORIZATION_DENIED,
        BrokerFailureCode.INSTALLATION_NOT_FOUND,
        BrokerFailureCode.INSTALLATION_MISMATCH,
        BrokerFailureCode.TOKEN_RESPONSE_REJECTED,
        BrokerFailureCode.AUTHORIZATION_CHANGED,
    }:
        return RuntimeBrokerFailureKind.AUTHORIZATION
    return RuntimeBrokerFailureKind.TERMINAL


MintReadTokenResult = MintReadTokenGrant


_PERMISSIONS_DIGEST = hashlib.sha256(
    json.dumps(
        dict(READ_PERMISSIONS),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
).hexdigest()


class GitHubReadCredentialBroker:
    """Resolve trusted work and mint only an exact one-repository read token."""

    def __init__(
        self,
        *,
        unit_of_work_factory: GitHubAuthorizationUnitOfWorkFactory,
        control_plane: GitHubAppControlPlanePort,
        clock: Clock,
        cache: ReadTokenCache | None = None,
        expected_app_id: int | None = None,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._control_plane = control_plane
        self._clock = clock
        self._cache = ReadTokenCache() if cache is None else cache
        if expected_app_id is not None and (
            isinstance(expected_app_id, bool)
            or not isinstance(expected_app_id, int)
            or expected_app_id < 1
        ):
            raise ValueError("expected_app_id must be a positive integer")
        self._expected_app_id = expected_app_id

    def MintReadToken(self, work_record_id: str) -> MintReadTokenResult:
        """Mint or safely reuse a read token from only a trusted work identity."""

        if not isinstance(work_record_id, str) or work_record_id == "":
            raise CredentialBrokerError(
                BrokerFailureCode.INVALID_WORK_ID,
                "work_record_id must be a non-empty string",
            )
        try:
            work = self._load_work(work_record_id)
        except (TypeError, ValueError) as exc:
            raise CredentialBrokerError(
                BrokerFailureCode.INVALID_WORK_ID,
                "work_record_id was not a canonical trusted identity",
            ) from exc
        if work is None:
            raise CredentialBrokerError(
                BrokerFailureCode.WORK_NOT_FOUND,
                "trusted work record was not found",
            )
        self._require_eligible_work(work)
        repository_id = work.repository_id
        if repository_id is None:
            raise CredentialBrokerError(
                BrokerFailureCode.WORK_NOT_AUTHORIZED,
                "work did not identify a repository",
            )
        authorization = self._load_authorization(repository_id)
        if authorization is None:
            raise CredentialBrokerError(
                BrokerFailureCode.AUTHORIZATION_NOT_FOUND,
                "repository authorization was not found",
            )
        self._require_authorized(authorization, repository_id)
        observation = self._load_observation(authorization.installation_observation_id)
        if observation is None:
            raise CredentialBrokerError(
                BrokerFailureCode.INSTALLATION_NOT_FOUND,
                "installation observation was not found",
            )
        self._require_installation(authorization, observation)

        key = TokenCacheKey(
            installation_id=authorization.installation_id,
            repository_id=authorization.repository_id,
            authorization_version=authorization.authorization_version,
            permissions_digest=_PERMISSIONS_DIGEST,
        )
        now = require_utc_datetime(self._clock.now(), "broker_now")
        cached = self._cache.get(key, now=now)
        if cached is not None:
            self._require_unchanged(authorization)
            return MintReadTokenResult(
                cached.token,
                authorization.repository_id,
                authorization.authorization_version,
                cached.expires_at,
            )

        try:
            response = self._control_plane.create_installation_token(
                installation_id=authorization.installation_id,
                request=InstallationTokenRequest(authorization.repository_id),
            )
        except Exception as exc:
            raise CredentialBrokerError(
                BrokerFailureCode.UPSTREAM_FAILURE,
                "installation token creation failed",
            ) from exc
        validation_now = require_utc_datetime(
            self._clock.now(), "broker_validation_now"
        )
        expires_at = self._validate_token_response(
            response,
            repository_id=authorization.repository_id,
            now=validation_now,
        )
        self._require_unchanged(authorization)
        self._cache.put(
            key,
            token=response.token,
            expires_at=expires_at,
        )
        return MintReadTokenResult(
            response.token,
            authorization.repository_id,
            authorization.authorization_version,
            expires_at,
        )

    def ObserveAuthorization(self, work_record_id: str) -> VerifiedAuthorizationRefresh:
        """Observe only broker-derived installation and known-repository facts."""

        if not isinstance(work_record_id, str) or work_record_id == "":
            raise CredentialBrokerError(
                BrokerFailureCode.INVALID_WORK_ID,
                "work_record_id must be a non-empty string",
            )
        expected_app_id = self._expected_app_id
        if expected_app_id is None:
            raise CredentialBrokerError(
                BrokerFailureCode.WORK_NOT_AUTHORIZED,
                "authorization observation authority was not configured",
            )
        try:
            work = self._load_work(work_record_id)
        except (TypeError, ValueError) as exc:
            raise CredentialBrokerError(
                BrokerFailureCode.INVALID_WORK_ID,
                "work_record_id was not a canonical trusted identity",
            ) from exc
        if (
            work is None
            or work.provider != GITHUB_PROVIDER
            or work.work_type is not GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION
            or work.installation_id is None
        ):
            raise CredentialBrokerError(
                BrokerFailureCode.WORK_NOT_AUTHORIZED,
                "work was not eligible for authorization observation",
            )
        installation_id = work.installation_id
        known = self._load_installation_authorizations(installation_id)
        try:
            installation_response = self._control_plane.get_installation(
                installation_id
            )
            observed_at = require_utc_datetime(
                self._clock.now(), "authorization_observed_at"
            )
            installation = _verified_installation(
                installation_response,
                observed_at=observed_at,
                expected_installation_id=installation_id,
                expected_app_id=expected_app_id,
            )
            relationships: list[VerifiedRepositoryRelationship] = []
            for authorization in known:
                response = self._control_plane.get_repository_installation(
                    owner=authorization.route.owner,
                    repository=authorization.route.repository,
                )
                relationships.append(
                    _verified_relationship(
                        response,
                        authorization=authorization,
                        installation=installation,
                        expected_app_id=expected_app_id,
                        observed_at=observed_at,
                    )
                )
        except CredentialBrokerError:
            raise
        except Exception as exc:
            raise CredentialBrokerError(
                BrokerFailureCode.UPSTREAM_FAILURE,
                "authorization observation failed",
            ) from exc
        return VerifiedAuthorizationRefresh(installation, tuple(relationships))

    def InvalidateReadToken(self, work_record_id: str) -> None:
        """Invalidate only the repository derived from one trusted eligible work."""

        try:
            work = self._load_work(work_record_id)
        except (TypeError, ValueError) as exc:
            raise CredentialBrokerError(
                BrokerFailureCode.INVALID_WORK_ID,
                "work_record_id was not a canonical trusted identity",
            ) from exc
        if work is None:
            raise CredentialBrokerError(
                BrokerFailureCode.WORK_NOT_FOUND,
                "trusted work record was not found",
            )
        self._require_eligible_work(work)
        repository_id = work.repository_id
        if repository_id is None:
            raise CredentialBrokerError(
                BrokerFailureCode.WORK_NOT_AUTHORIZED,
                "work did not identify a repository",
            )
        self._cache.invalidate_repository(repository_id)

    def _load_work(self, work_record_id: str) -> BrokerWorkIdentity | None:
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.github_authorization.get_work_identity(work_record_id)

    def _load_authorization(
        self,
        repository_id: int,
    ) -> RepositoryAuthorizationV1 | None:
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.github_authorization.get_repository_authorization(
                repository_id
            )

    def _load_observation(
        self,
        observation_id: str,
    ) -> InstallationObservationV1 | None:
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.github_authorization.get_installation_observation(
                observation_id
            )

    def _load_installation_authorizations(
        self, installation_id: int
    ) -> tuple[RepositoryAuthorizationV1, ...]:
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.github_authorization.list_repository_authorizations(
                installation_id
            )

    @staticmethod
    def _require_eligible_work(work: BrokerWorkIdentity) -> None:
        if (
            work.provider != GITHUB_PROVIDER
            or work.work_type
            not in {
                GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST,
                GitHubWorkType.REFRESH_GITHUB_REPOSITORY,
            }
            or work.repository_id is None
            or work.repository_id < 1
        ):
            raise CredentialBrokerError(
                BrokerFailureCode.WORK_NOT_AUTHORIZED,
                "work record is not eligible for GitHub read credentials",
            )

    @staticmethod
    def _require_authorized(
        authorization: RepositoryAuthorizationV1,
        expected_repository_id: int,
    ) -> None:
        if (
            authorization.repository_id != expected_repository_id
            or authorization.capability is not AuthorizationCapability.AUTHORIZED_READ
            or authorization.write_enabled
        ):
            raise CredentialBrokerError(
                BrokerFailureCode.AUTHORIZATION_DENIED,
                "repository read authorization was denied",
            )

    @staticmethod
    def _require_installation(
        authorization: RepositoryAuthorizationV1,
        observation: InstallationObservationV1,
    ) -> None:
        read = GitHubPermissionLevel.READ
        permission_values = (
            observation.permissions.metadata,
            observation.permissions.pull_requests,
            observation.permissions.checks,
            observation.permissions.statuses,
            authorization.granted_permissions.metadata,
            authorization.granted_permissions.pull_requests,
            authorization.granted_permissions.checks,
            authorization.granted_permissions.statuses,
        )
        if (
            observation.observation_id != authorization.installation_observation_id
            or observation.installation_id != authorization.installation_id
            or observation.account.account_id != authorization.installation_account_id
            or observation.suspended
            or observation.repository_selection
            not in {RepositorySelection.ALL, RepositorySelection.SELECTED}
            or not authorization.repository_selected
            or not authorization.route_verified
            or any(value is not read for value in permission_values)
        ):
            raise CredentialBrokerError(
                BrokerFailureCode.INSTALLATION_MISMATCH,
                "installation facts did not authorize the repository read",
            )

    def _require_unchanged(self, expected: RepositoryAuthorizationV1) -> None:
        current = self._load_authorization(expected.repository_id)
        if (
            current is None
            or current.authorization_version != expected.authorization_version
            or current.capability is not AuthorizationCapability.AUTHORIZED_READ
            or current.write_enabled
        ):
            self._cache.invalidate_repository(expected.repository_id)
            raise CredentialBrokerError(
                BrokerFailureCode.AUTHORIZATION_CHANGED,
                "repository authorization changed during token minting",
            )

    @staticmethod
    def _validate_token_response(
        response: object,
        *,
        repository_id: int,
        now: datetime,
    ) -> datetime:
        if not isinstance(response, InstallationTokenResponse):
            _reject_token()
        if not isinstance(response.token, OpaqueBearerToken):
            _reject_token()
        expires_at = _expiry(response.expires_at)
        if expires_at <= now:
            _reject_token()
        if response.permissions != READ_PERMISSIONS:
            _reject_token()
        if response.repository_ids is not None and response.repository_ids != (
            repository_id,
        ):
            _reject_token()
        if response.repository_selection is not None and (
            response.repository_selection != RepositorySelection.SELECTED.value
        ):
            _reject_token()
        return expires_at


def _expiry(value: str) -> datetime:
    if not isinstance(value, str) or value == "" or value != value.strip():
        _reject_token()
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        _reject_token()
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        _reject_token()
    return parsed.astimezone(UTC)


def _reject_token() -> NoReturn:
    raise CredentialBrokerError(
        BrokerFailureCode.TOKEN_RESPONSE_REJECTED,
        "installation token response failed validation",
    )


def _verified_installation(
    response: GitHubControlPlaneResponse,
    *,
    observed_at: datetime,
    expected_installation_id: int,
    expected_app_id: int,
) -> VerifiedInstallationFacts:
    value = _control_mapping(response, accepted=(200,))
    installation_id = _positive_fact(value.get("id"), "installation id")
    app_id = _positive_fact(value.get("app_id"), "application id")
    if installation_id != expected_installation_id or app_id != expected_app_id:
        raise CredentialBrokerError(
            BrokerFailureCode.INSTALLATION_MISMATCH,
            "installation facts did not match broker authority",
        )
    account_value = value.get("account")
    if not isinstance(account_value, Mapping):
        _reject_observation("installation account was malformed")
    account_id = _positive_fact(account_value.get("id"), "account id")
    account_type_value = account_value.get("type")
    selection_value = value.get("repository_selection")
    if not isinstance(account_type_value, str) or not isinstance(selection_value, str):
        _reject_observation("installation authority vocabulary was invalid")
    try:
        account_type = InstallationAccountType(account_type_value)
        selection = RepositorySelection(selection_value)
    except (TypeError, ValueError) as exc:
        raise CredentialBrokerError(
            BrokerFailureCode.INSTALLATION_MISMATCH,
            "installation authority vocabulary was invalid",
        ) from exc
    suspended_at = _optional_github_time(value.get("suspended_at"))
    permissions = _fact_permissions(value.get("permissions"))
    return VerifiedInstallationFacts(
        installation_id=installation_id,
        app_id=app_id,
        account=InstallationAccount(account_id, account_type),
        permissions=permissions,
        repository_selection=selection,
        suspended_at=suspended_at,
        observed_at=observed_at,
        response_digest=response.raw_sha256,
    )


def _verified_relationship(
    response: GitHubControlPlaneResponse,
    *,
    authorization: RepositoryAuthorizationV1,
    installation: VerifiedInstallationFacts,
    expected_app_id: int,
    observed_at: datetime,
) -> VerifiedRepositoryRelationship:
    if response.status_code == 404:
        _control_mapping(response, accepted=(404,))
        return VerifiedRepositoryRelationship(
            repository_id=authorization.repository_id,
            route=authorization.route,
            expected_authorization_version=authorization.authorization_version,
            selected=False,
            installation_id=installation.installation_id,
            installation_account_id=installation.account.account_id,
            permissions=installation.permissions,
            response_digest=response.raw_sha256,
        )
    facts = _verified_installation(
        response,
        observed_at=observed_at,
        expected_installation_id=installation.installation_id,
        expected_app_id=expected_app_id,
    )
    return VerifiedRepositoryRelationship(
        repository_id=authorization.repository_id,
        route=authorization.route,
        expected_authorization_version=authorization.authorization_version,
        selected=True,
        installation_id=facts.installation_id,
        installation_account_id=facts.account.account_id,
        permissions=facts.permissions,
        response_digest=response.raw_sha256,
    )


def _control_mapping(
    response: GitHubControlPlaneResponse, *, accepted: tuple[int, ...]
) -> Mapping[str, object]:
    if (
        not isinstance(response, GitHubControlPlaneResponse)
        or response.status_code not in accepted
        or not isinstance(response.value, Mapping)
        or not isinstance(response.raw_sha256, str)
        or len(response.raw_sha256) != 64
        or any(c not in "0123456789abcdef" for c in response.raw_sha256)
    ):
        _reject_observation("control-plane response was malformed")
    return cast(Mapping[str, object], response.value)


def _positive_fact(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        _reject_observation(f"{label} was malformed")
    return value


def _fact_permissions(value: object) -> RepositoryPermissions:
    if not isinstance(value, Mapping) or set(value) != {
        "metadata",
        "pull_requests",
        "checks",
        "statuses",
    }:
        _reject_observation("installation permissions were malformed")
    converted: dict[str, GitHubPermissionLevel] = {}
    for name, level in value.items():
        if not isinstance(name, str):
            _reject_observation("installation permission name was malformed")
        try:
            converted[name] = GitHubPermissionLevel(level)
        except (TypeError, ValueError) as exc:
            raise CredentialBrokerError(
                BrokerFailureCode.INSTALLATION_MISMATCH,
                "installation permission exceeded the read ceiling",
            ) from exc
    return RepositoryPermissions(
        metadata=converted["metadata"],
        pull_requests=converted["pull_requests"],
        checks=converted["checks"],
        statuses=converted["statuses"],
    )


def _optional_github_time(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _reject_observation("suspended_at was malformed")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise CredentialBrokerError(
            BrokerFailureCode.INSTALLATION_MISMATCH,
            "suspended_at was malformed",
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        _reject_observation("suspended_at was not UTC")
    return parsed.astimezone(UTC)


def _reject_observation(message: str) -> NoReturn:
    raise CredentialBrokerError(BrokerFailureCode.INSTALLATION_MISMATCH, message)
