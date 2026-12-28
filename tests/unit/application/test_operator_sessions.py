"""Operator login, authentication, reauthentication, and maintenance contracts."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import cast
from uuid import UUID

import pytest
from tests.unit.domain.test_github_authorization import (
    authorization as repository_authority,
)

from github_steward.application.operator_sessions import (
    AuthenticatedOperatorSession,
    OperatorLoginService,
    OperatorSessionAuthenticator,
    OperatorSessionError,
    OperatorSessionFailure,
    OperatorSessionMaintenanceService,
    OperatorSessionPolicy,
)
from github_steward.application.protected_posts import (
    ManualRefreshService,
    ProtectedOperatorPosts,
    ProtectedPostError,
    ProtectedPostFailure,
    csrf_proof,
)
from github_steward.application.session_security import (
    BrowserSecret,
    browser_secret_digest,
)
from github_steward.domain.github_authorization import RepositoryAuthorizationV1
from github_steward.domain.operator_identity import (
    OperatorAuditEventV1,
    OperatorAuditKind,
    OperatorAuthorizationStatus,
    OperatorAuthorizationV1,
    OperatorCapability,
    OperatorSessionV1,
)
from github_steward.domain.runtime import (
    MaterializationDisposition,
    RefreshTarget,
    RefreshTargetKind,
)
from github_steward.ports.github_oauth import VerifiedGitHubUserIdentity
from github_steward.ports.operator_identity import (
    ManualRefreshUnitOfWork,
    OperatorIdentityUnitOfWork,
)
from github_steward.ports.persistence import ObservationPointer, ObservationVersionId
from github_steward.ports.runtime import RefreshRequestResult

NOW = datetime(2026, 9, 20, 12, tzinfo=UTC)


def authorization(
    github_user_id: int = 42,
    *,
    status: OperatorAuthorizationStatus = OperatorAuthorizationStatus.ACTIVE,
    version: int = 1,
) -> OperatorAuthorizationV1:
    return OperatorAuthorizationV1(
        github_user_id,
        OperatorCapability.READ_ONLY_OPERATOR,
        status,
        version,
        NOW,
        NOW if status is OperatorAuthorizationStatus.REVOKED else None,
        NOW,
    )


class MemoryIdentityUnit:
    def __init__(self) -> None:
        self.authorizations: dict[int, OperatorAuthorizationV1] = {}
        self.sessions: dict[UUID, OperatorSessionV1] = {}
        self.events: list[OperatorAuditEventV1] = []
        self.calls: list[str] = []
        self.fail_audit = False
        self.committed = False
        self.operator_authorizations = self
        self.operator_sessions = self
        self.operator_audits = self
        self._snapshot: object = None

    def __enter__(self) -> MemoryIdentityUnit:
        self.committed = False
        self._snapshot = deepcopy((self.sessions, self.events))
        self.calls.append("enter")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if not self.committed:
            sessions, events = cast(
                tuple[dict[UUID, OperatorSessionV1], list[OperatorAuditEventV1]],
                self._snapshot,
            )
            self.sessions, self.events = sessions, events
        self.calls.append("exit_error" if exc_type else "exit")

    def commit(self) -> None:
        self.calls.append("commit")
        self.committed = True

    def lock(self, github_user_id: int) -> OperatorAuthorizationV1 | None:
        self.calls.append(f"authorization_lock:{github_user_id}")
        return self.authorizations.get(github_user_id)

    def get(
        self, identifier: int | UUID, *, lock: bool = False
    ) -> OperatorAuthorizationV1 | OperatorSessionV1 | None:
        if isinstance(identifier, UUID):
            self.calls.append("session_get_lock" if lock else "session_get")
            return self.sessions.get(identifier)
        self.calls.append(f"authorization_get:{identifier}")
        return self.authorizations.get(identifier)

    def create(self, value: OperatorSessionV1) -> None:
        self.calls.append("session_create")
        self.sessions[value.session_id] = value

    def get_by_token_digest(
        self, digest: str, *, lock: bool = False
    ) -> OperatorSessionV1 | None:
        self.calls.append("token_lookup_lock" if lock else "token_lookup")
        return next(
            (
                session
                for session in self.sessions.values()
                if session.session_token_digest == digest
            ),
            None,
        )

    def revoke(self, session_id: UUID, *, now: datetime) -> bool:
        self.calls.append("session_revoke")
        current = self.sessions.get(session_id)
        if current is None or current.revoked_at is not None:
            return False
        self.sessions[session_id] = replace(
            current, revoked_at=now, version=current.version + 1
        )
        return True

    def touch(
        self,
        session_id: UUID,
        *,
        expected_version: int,
        last_seen_at: datetime,
        idle_expires_at: datetime,
    ) -> bool:
        self.calls.append("session_touch")
        current = self.sessions[session_id]
        if current.version != expected_version or current.revoked_at is not None:
            return False
        self.sessions[session_id] = replace(
            current,
            last_seen_at=last_seen_at,
            idle_expires_at=idle_expires_at,
            version=current.version + 1,
        )
        return True

    def cleanup(self, *, now: datetime, limit: int, retention_seconds: int) -> int:
        self.calls.append("cleanup")
        return 0

    def append(self, event: OperatorAuditEventV1) -> None:
        self.calls.append("audit")
        if self.fail_audit:
            raise RuntimeError("synthetic audit failure with secret material")
        self.events.append(event)


class Clock:
    def __init__(self) -> None:
        self.value = NOW

    def now(self) -> datetime:
        return self.value


def services(
    unit: MemoryIdentityUnit,
    clock: Clock | None = None,
) -> tuple[
    OperatorLoginService,
    OperatorSessionAuthenticator,
    OperatorSessionMaintenanceService,
    Clock,
]:
    current_clock = clock or Clock()
    factory = lambda: cast(OperatorIdentityUnitOfWork, unit)  # noqa: E731
    return (
        OperatorLoginService(unit_of_work_factory=factory, clock=current_clock),
        OperatorSessionAuthenticator(unit_of_work_factory=factory, clock=current_clock),
        OperatorSessionMaintenanceService(
            unit_of_work_factory=factory, clock=current_clock
        ),
        current_clock,
    )


@pytest.mark.parametrize(
    "current",
    [None, authorization(status=OperatorAuthorizationStatus.REVOKED, version=4)],
)
def test_verified_unknown_or_revoked_identity_is_denied_and_audited(
    current: OperatorAuthorizationV1 | None,
) -> None:
    unit = MemoryIdentityUnit()
    if current is not None:
        unit.authorizations[42] = current
    login, _, _, _ = services(unit)

    with pytest.raises(OperatorSessionError) as caught:
        login.login(VerifiedGitHubUserIdentity(42, "rename-does-not-matter"))

    assert caught.value.outcome is OperatorSessionFailure.NOT_AUTHORIZED
    assert unit.sessions == {}
    assert len(unit.events) == 1
    assert unit.events[0].event_kind is OperatorAuditKind.LOGIN_DENIED_NOT_AUTHORIZED
    assert unit.events[0].github_user_id == 42


def test_denial_audit_failure_is_generic_and_rolls_back() -> None:
    unit = MemoryIdentityUnit()
    unit.fail_audit = True
    login, _, _, _ = services(unit)

    with pytest.raises(OperatorSessionError) as caught:
        login.login(VerifiedGitHubUserIdentity(42, "synthetic-login"))

    assert caught.value.outcome is OperatorSessionFailure.PERSISTENCE_FAILED
    assert caught.value.__context__ is None
    assert unit.sessions == {} and unit.events == []


def test_active_numeric_identity_creates_digest_only_session_and_success_audit() -> (
    None
):
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, authenticator, _, _ = services(unit)

    first = login.login(VerifiedGitHubUserIdentity(42, "old-name"))
    second = login.login(VerifiedGitHubUserIdentity(42, "new-name"))

    persisted = tuple(unit.sessions.values())
    assert len(persisted) == 2
    assert first.session_token.reveal() != second.session_token.reveal()
    assert first.csrf_token.reveal() != second.csrf_token.reveal()
    assert {row.session_token_digest for row in persisted} == {
        browser_secret_digest(first.session_token),
        browser_secret_digest(second.session_token),
    }
    assert {row.csrf_token_digest for row in persisted} == {
        browser_secret_digest(first.csrf_token),
        browser_secret_digest(second.csrf_token),
    }
    durable = repr(persisted) + repr(unit.events)
    for raw in (
        first.session_token.reveal(),
        first.csrf_token.reveal(),
        second.session_token.reveal(),
        second.csrf_token.reveal(),
    ):
        assert raw not in durable
    assert authenticator.authenticate(first.session_token) is not None
    assert [event.event_kind for event in unit.events] == [
        OperatorAuditKind.LOGIN_SUCCEEDED,
        OperatorAuditKind.LOGIN_SUCCEEDED,
    ]
    assert "authorization_lock:42" in unit.calls
    assert "old-name" not in durable and "new-name" not in durable


@pytest.mark.parametrize("invalidity", ["idle", "absolute", "revoked", "version"])
def test_authentication_rejects_every_durable_invalidity(invalidity: str) -> None:
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, authenticator, _, clock = services(unit)
    created = login.login(VerifiedGitHubUserIdentity(42, "synthetic-login"))
    row = next(iter(unit.sessions.values()))
    if invalidity == "idle":
        clock.value = row.idle_expires_at + timedelta(microseconds=1)
    elif invalidity == "absolute":
        unit.sessions[row.session_id] = replace(
            row,
            idle_expires_at=row.absolute_expires_at,
        )
        clock.value = row.absolute_expires_at + timedelta(microseconds=1)
    elif invalidity == "revoked":
        unit.sessions[row.session_id] = replace(row, revoked_at=NOW)
    else:
        unit.authorizations[42] = authorization(version=2)

    assert authenticator.authenticate(created.session_token) is None


def test_regrant_does_not_revive_old_session() -> None:
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization(version=4)
    login, authenticator, _, _ = services(unit)
    created = login.login(VerifiedGitHubUserIdentity(42, "synthetic-login"))
    unit.authorizations[42] = authorization(version=5)
    assert authenticator.authenticate(created.session_token) is None


def test_structural_authentication_is_write_free_and_maintenance_is_bounded() -> None:
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, authenticator, maintenance, clock = services(unit)
    created = login.login(VerifiedGitHubUserIdentity(42, "synthetic-login"))
    unit.calls.clear()

    authenticated = authenticator.authenticate(created.session_token)
    assert authenticated is not None
    assert unit.calls == ["enter", "token_lookup", "authorization_get:42", "exit"]

    unit.calls.clear()
    assert maintenance.maintain(authenticated) is not None
    assert "session_touch" not in unit.calls and "commit" not in unit.calls
    clock.value += timedelta(seconds=300)
    maintained = maintenance.maintain(authenticated)
    assert maintained is not None
    assert unit.calls.count("session_touch") == 1
    assert maintained.idle_expires_at <= maintained.absolute_expires_at
    unit.calls.clear()
    assert maintenance.maintain(maintained) is not None
    assert "session_touch" not in unit.calls


def test_a_failed_reading_is_an_error_without_its_details_and_no_sign_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, authenticator, maintenance, _ = services(unit)
    created = login.login(VerifiedGitHubUserIdentity(42, "synthetic-login"))
    authenticated = authenticator.authenticate(created.session_token)
    assert authenticated is not None

    def fail(self: MemoryIdentityUnit) -> MemoryIdentityUnit:
        raise RuntimeError("synthetic-secret")

    monkeypatch.setattr(MemoryIdentityUnit, "__enter__", fail)
    with pytest.raises(OperatorSessionError) as reading:
        authenticator.authenticate(created.session_token)
    with pytest.raises(OperatorSessionError) as updating:
        maintenance.maintain(authenticated)
    for error in (reading.value, updating.value):
        assert "synthetic-secret" not in str(error)
        assert error.__context__ is None and error.__cause__ is None


def test_successful_reauthentication_revokes_only_valid_presented_session() -> None:
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, _, _, _ = services(unit)
    old = login.login(VerifiedGitHubUserIdentity(42, "synthetic-login"))
    other = login.login(VerifiedGitHubUserIdentity(42, "synthetic-login"))

    fresh = login.login(
        VerifiedGitHubUserIdentity(42, "renamed-login"),
        presented_session_token=old.session_token,
    )

    by_digest = {row.session_token_digest: row for row in unit.sessions.values()}
    assert by_digest[browser_secret_digest(old.session_token)].revoked_at == NOW
    assert by_digest[browser_secret_digest(other.session_token)].revoked_at is None
    assert by_digest[browser_secret_digest(fresh.session_token)].revoked_at is None


def test_reauthentication_audit_failure_rolls_back_old_revoke_and_new_session() -> None:
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, _, _, _ = services(unit)
    old = login.login(VerifiedGitHubUserIdentity(42, "synthetic-login"))
    before = deepcopy(unit.sessions)
    unit.fail_audit = True

    with pytest.raises(OperatorSessionError) as caught:
        login.login(
            VerifiedGitHubUserIdentity(42, "synthetic-login"),
            presented_session_token=old.session_token,
        )

    assert caught.value.outcome is OperatorSessionFailure.PERSISTENCE_FAILED
    assert unit.sessions == before


@pytest.mark.parametrize(
    "values",
    [
        {"absolute_lifetime_seconds": 0},
        {"idle_lifetime_seconds": 28801},
        {"maintenance_interval_seconds": 1801},
        {"cleanup_batch_size": 1001},
        {"expired_or_revoked_retention_seconds": True},
    ],
)
def test_policy_rejects_unsafe_values(values: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        OperatorSessionPolicy(**values)


def test_protected_transaction_orders_locks_revoke_audit_commit_without_maintenance() -> (
    None
):
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, _, _, clock = services(unit)
    created = login.login(VerifiedGitHubUserIdentity(42, "synthetic"))
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: cast(OperatorIdentityUnitOfWork, unit), clock=clock
    )
    unit.calls.clear()
    posts.logout(
        csrf_proof(created.session_token, created.csrf_token, created.csrf_token)
    )
    assert unit.calls == [
        "enter",
        "token_lookup",
        "authorization_lock:42",
        "session_get_lock",
        "session_revoke",
        "audit",
        "commit",
        "exit",
    ]


def test_protected_boundary_can_continue_in_same_transaction_and_rolls_back_on_failure() -> (
    None
):
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, _, _, clock = services(unit)
    created = login.login(VerifiedGitHubUserIdentity(42, "synthetic"))
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: cast(OperatorIdentityUnitOfWork, unit), clock=clock
    )
    proof = csrf_proof(created.session_token, created.csrf_token, created.csrf_token)
    before = deepcopy(unit.sessions)

    def failing_mutation(
        transaction: OperatorIdentityUnitOfWork,
        authenticated: AuthenticatedOperatorSession,
    ) -> None:
        assert transaction is cast(OperatorIdentityUnitOfWork, unit)
        assert authenticated.session_id == created.session_id
        transaction.operator_sessions.revoke(authenticated.session_id, now=NOW)
        raise RuntimeError("synthetic-CSRF-session-DSN-secret")

    with pytest.raises(ProtectedPostError) as caught:
        posts.execute(proof, failing_mutation)
    assert caught.value.outcome is ProtectedPostFailure.PERSISTENCE_FAILED
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert "synthetic" not in repr(caught.value)
    assert unit.sessions == before


def test_csrf_uses_constant_time_raw_and_digest_comparisons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hmac

    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, _, _, clock = services(unit)
    created = login.login(VerifiedGitHubUserIdentity(42, "synthetic"))
    original = hmac.compare_digest
    comparisons: list[tuple[int, int]] = []

    def compare(a: str, b: str) -> bool:
        comparisons.append((len(a), len(b)))
        return original(a, b)

    monkeypatch.setattr(hmac, "compare_digest", compare)
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: cast(OperatorIdentityUnitOfWork, unit), clock=clock
    )
    posts.logout(
        csrf_proof(created.session_token, created.csrf_token, created.csrf_token)
    )
    assert comparisons == [(43, 43), (64, 64), (64, 64)]
    with pytest.raises(ProtectedPostError) as caught:
        csrf_proof(created.session_token, created.csrf_token, BrowserSecret("wrong"))
    assert caught.value.outcome is ProtectedPostFailure.INVALID_CSRF
    assert "wrong" not in str(caught.value)


class ManualResources:
    def __init__(self, unit: MemoryIdentityUnit) -> None:
        self.unit = unit
        self.authority: RepositoryAuthorizationV1 | None = repository_authority()
        self.known = True
        self.targets: list[RefreshTarget] = []

    def lock_repository_authorization(
        self, repository_id: int
    ) -> RepositoryAuthorizationV1 | None:
        self.unit.calls.append("repository_lock")
        assert repository_id == 901
        return self.authority

    def get(self, *, entity_kind: str, entity_id: str) -> ObservationPointer | None:
        self.unit.calls.append("local_pull")
        assert entity_kind == "github_pull_request" and entity_id == "901:17"
        if not self.known:
            return None
        return ObservationPointer(
            entity_kind=entity_kind,
            entity_id=entity_id,
            observation_version_id=ObservationVersionId("local-version"),
            ordering_key={},
            pointer_version=0,
            updated_at=NOW,
        )

    def request_refresh(
        self, target: RefreshTarget, *, now: datetime, next_due_at: datetime
    ) -> RefreshRequestResult:
        self.unit.calls.append("scheduler")
        assert now == next_due_at == NOW
        self.targets.append(target)
        return RefreshRequestResult(
            target.scheduled_refresh_id,
            1,
            MaterializationDisposition.MATERIALIZED,
            None,
        )


class ManualIdentityUnit(MemoryIdentityUnit):
    def __init__(self) -> None:
        super().__init__()
        resources = ManualResources(self)
        self.github_authorization = resources
        self.pointers = resources
        self.refresh_scheduler = resources


@pytest.mark.parametrize("pull", [False, True])
@pytest.mark.parametrize(
    "case", ["valid", "missing", "unauthorized", "write_enabled", "unknown_pull"]
)
def test_manual_refresh_application_requires_current_authority_and_known_target(
    pull: bool, case: str
) -> None:
    unit = ManualIdentityUnit()
    unit.authorizations[42] = authorization()
    login, _, _, clock = services(unit)
    created = login.login(VerifiedGitHubUserIdentity(42, "synthetic"))
    service = ManualRefreshService(
        unit_of_work_factory=lambda: cast(ManualRefreshUnitOfWork, unit), clock=clock
    )
    resources = unit.github_authorization
    if case == "missing":
        resources.authority = None
    elif case == "unauthorized":
        resources.authority = repository_authority(repository_selected=False)
    elif case == "write_enabled":
        assert resources.authority is not None
        object.__setattr__(resources.authority, "write_enabled", True)
    elif case == "unknown_pull":
        resources.known = False
    unit.calls.clear()
    before_audits = list(unit.events)
    proof = csrf_proof(created.session_token, created.csrf_token, created.csrf_token)
    if case == "valid" or (case == "unknown_pull" and not pull):
        service.refresh(proof, 901, 17 if pull else None)
        assert unit.calls == [
            "enter",
            "token_lookup",
            "authorization_lock:42",
            "session_get_lock",
            "repository_lock",
            *(["local_pull"] if pull else []),
            "scheduler",
            "audit",
            "commit",
            "exit",
        ]
        assert resources.targets[0].target_kind is (
            RefreshTargetKind.PULL_REQUEST if pull else RefreshTargetKind.REPOSITORY
        )
        assert unit.events[-1].event_kind is (
            OperatorAuditKind.PR_REFRESH_REQUESTED
            if pull
            else OperatorAuditKind.REPOSITORY_REFRESH_REQUESTED
        )
        assert unit.events[-1].pull_number == (17 if pull else None)
    else:
        with pytest.raises(ProtectedPostError) as caught:
            service.refresh(proof, 901, 17 if pull else None)
        assert caught.value.outcome is ProtectedPostFailure.RESOURCE_NOT_FOUND
        assert resources.targets == [] and unit.events == before_audits
        assert "commit" not in unit.calls and "session_touch" not in unit.calls
