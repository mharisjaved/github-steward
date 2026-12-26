"""Real PostgreSQL GS-I8 browser-session lifecycle and serialization proofs."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event, current_thread

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from tests.postgres_safety import operator_audit_truncate_allowed

from github_steward.adapters.postgres.metadata import (
    operator_audit_event as audit,
)
from github_steward.adapters.postgres.metadata import (
    operator_authorization as authorization,
)
from github_steward.adapters.postgres.metadata import operator_session as sessions
from github_steward.adapters.postgres.operator_identity import (
    PostgresOperatorAuditRepository,
    PostgresOperatorAuthorizationRepository,
)
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.application.operator_admin import OperatorAdminService
from github_steward.application.operator_sessions import (
    OperatorLoginService,
    OperatorSessionAuthenticator,
    OperatorSessionError,
    OperatorSessionFailure,
    OperatorSessionMaintenanceService,
    OperatorSessionPolicy,
)
from github_steward.application.session_security import browser_secret_digest
from github_steward.domain.operator_identity import OperatorAuditEventV1
from github_steward.ports.github_oauth import VerifiedGitHubUserIdentity

NOW = datetime(2026, 9, 20, 12, tzinfo=UTC)
IDENTITY = VerifiedGitHubUserIdentity(42, "synthetic-login")


class Clock:
    def __init__(self) -> None:
        self.value = NOW

    def now(self) -> datetime:
        return self.value


def admin(engine: Engine, clock: Clock) -> OperatorAdminService:
    return OperatorAdminService(
        unit_of_work_factory=lambda: PostgresUnitOfWork(engine), clock=clock
    )


def session_services(
    engine: Engine, clock: Clock
) -> tuple[
    OperatorLoginService,
    OperatorSessionAuthenticator,
    OperatorSessionMaintenanceService,
]:
    factory = lambda: PostgresUnitOfWork(engine)  # noqa: E731
    policy = OperatorSessionPolicy()
    return (
        OperatorLoginService(unit_of_work_factory=factory, clock=clock, policy=policy),
        OperatorSessionAuthenticator(unit_of_work_factory=factory, clock=clock),
        OperatorSessionMaintenanceService(
            unit_of_work_factory=factory, clock=clock, policy=policy
        ),
    )


@pytest.fixture(autouse=True)
def clean_identity_tables(postgres_engine: Engine) -> Iterator[None]:
    with (
        postgres_engine.begin() as connection,
        operator_audit_truncate_allowed(connection),
    ):
        connection.exec_driver_sql(
            "TRUNCATE oauth_login_transaction, operator_session, "
            "operator_authorization, operator_audit_event"
        )
    yield


def test_login_persists_only_fresh_digests_and_authenticates(
    postgres_engine: Engine,
) -> None:
    clock = Clock()
    admin(postgres_engine, clock).grant(42)
    login, authenticator, _ = session_services(postgres_engine, clock)

    first = login.login(VerifiedGitHubUserIdentity(42, "old-name"))
    second = login.login(VerifiedGitHubUserIdentity(42, "new-name"))

    assert first.session_token.reveal() != second.session_token.reveal()
    assert first.csrf_token.reveal() != second.csrf_token.reveal()
    with postgres_engine.connect() as connection:
        rows = connection.execute(sa.select(sessions)).mappings().all()
        events = (
            connection.execute(
                sa.select(audit.c.event_kind).order_by(audit.c.occurred_at)
            )
            .scalars()
            .all()
        )
    assert len(rows) == 2
    assert {row["session_token_digest"] for row in rows} == {
        browser_secret_digest(first.session_token),
        browser_secret_digest(second.session_token),
    }
    assert {row["csrf_token_digest"] for row in rows} == {
        browser_secret_digest(first.csrf_token),
        browser_secret_digest(second.csrf_token),
    }
    durable = repr(rows)
    for raw in (
        first.session_token.reveal(),
        first.csrf_token.reveal(),
        second.session_token.reveal(),
        second.csrf_token.reveal(),
    ):
        assert raw not in durable
    assert authenticator.authenticate(first.session_token) is not None
    assert events.count("LOGIN_SUCCEEDED") == 2


def test_unknown_and_revoked_verified_users_are_audited_without_session(
    postgres_engine: Engine,
) -> None:
    clock = Clock()
    login, _, _ = session_services(postgres_engine, clock)
    for expected_version in (None, 2):
        if expected_version is not None:
            service = admin(postgres_engine, clock)
            service.grant(42)
            service.revoke(42)
        with pytest.raises(OperatorSessionError) as caught:
            login.login(IDENTITY)
        assert caught.value.outcome is OperatorSessionFailure.NOT_AUTHORIZED
        with postgres_engine.connect() as connection:
            assert (
                connection.scalar(sa.select(sa.func.count()).select_from(sessions)) == 0
            )
            denial_result = connection.execute(
                sa.select(audit).where(
                    audit.c.event_kind == "LOGIN_DENIED_NOT_AUTHORIZED"
                )
            )
            denials = denial_result.mappings().all()
        assert any(
            denial["github_user_id"] == 42
            and denial["authorization_version"] == expected_version
            for denial in denials
        )


@pytest.mark.parametrize("denied", [True, False])
def test_mandatory_login_audit_failure_rolls_back_everything(
    postgres_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    denied: bool,
) -> None:
    clock = Clock()
    service = admin(postgres_engine, clock)
    if not denied:
        service.grant(42)
    before_audits = 0 if denied else 1
    append = PostgresOperatorAuditRepository.append

    def fail(
        self: PostgresOperatorAuditRepository, event: OperatorAuditEventV1
    ) -> None:
        append(self, event)
        append(self, event)

    monkeypatch.setattr(PostgresOperatorAuditRepository, "append", fail)
    login, _, _ = session_services(postgres_engine, clock)
    with pytest.raises(OperatorSessionError) as caught:
        login.login(IDENTITY)
    assert caught.value.outcome is OperatorSessionFailure.PERSISTENCE_FAILED
    assert caught.value.__context__ is None
    with postgres_engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(sessions)) == 0
        assert (
            connection.scalar(sa.select(sa.func.count()).select_from(audit))
            == before_audits
        )


def test_expiry_version_revocation_and_separate_bounded_maintenance(
    postgres_engine: Engine,
) -> None:
    clock = Clock()
    service = admin(postgres_engine, clock)
    service.grant(42)
    login, authenticator, maintenance = session_services(postgres_engine, clock)
    created = login.login(IDENTITY)
    authenticated = authenticator.authenticate(created.session_token)
    assert authenticated is not None

    with postgres_engine.connect() as connection:
        before = connection.execute(
            sa.select(sessions.c.last_seen_at, sessions.c.version)
        ).one()
    assert authenticator.authenticate(created.session_token) is not None
    with postgres_engine.connect() as connection:
        assert (
            connection.execute(
                sa.select(sessions.c.last_seen_at, sessions.c.version)
            ).one()
            == before
        )

    assert maintenance.maintain(authenticated) is not None
    with postgres_engine.connect() as connection:
        assert (
            connection.execute(
                sa.select(sessions.c.last_seen_at, sessions.c.version)
            ).one()
            == before
        )
    clock.value += timedelta(seconds=300)
    maintained = maintenance.maintain(authenticated)
    assert maintained is not None
    assert maintained.idle_expires_at <= maintained.absolute_expires_at
    with postgres_engine.connect() as connection:
        after = connection.execute(
            sa.select(sessions.c.last_seen_at, sessions.c.version)
        ).one()
    assert after != before
    assert maintenance.maintain(maintained) is not None
    with postgres_engine.connect() as connection:
        assert (
            connection.execute(
                sa.select(sessions.c.last_seen_at, sessions.c.version)
            ).one()
            == after
        )

    service.revoke(42)
    service.grant(42)
    assert authenticator.authenticate(created.session_token) is None


def test_idle_absolute_and_retention_cleanup_are_independent_of_validity(
    postgres_engine: Engine,
) -> None:
    clock = Clock()
    admin(postgres_engine, clock).grant(42)
    login, authenticator, maintenance = session_services(postgres_engine, clock)
    idle = login.login(IDENTITY)
    clock.value += timedelta(seconds=1801)
    assert authenticator.authenticate(idle.session_token) is None
    assert maintenance.cleanup() == 0
    with postgres_engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(sessions)) == 1

    clock.value += timedelta(seconds=604800)
    assert maintenance.cleanup() == 1
    with postgres_engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(sessions)) == 0

    clock.value = NOW
    absolute = login.login(IDENTITY)
    with postgres_engine.begin() as connection:
        connection.execute(
            sessions.update().values(
                idle_expires_at=NOW + timedelta(hours=8),
                absolute_expires_at=NOW + timedelta(hours=8),
            )
        )
    clock.value += timedelta(hours=8, microseconds=1)
    assert authenticator.authenticate(absolute.session_token) is None


def test_successful_reauth_replaces_only_presented_and_audit_failure_rolls_back(
    postgres_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    admin(postgres_engine, clock).grant(42)
    login, authenticator, _ = session_services(postgres_engine, clock)
    old = login.login(IDENTITY)
    other = login.login(IDENTITY)
    fresh = login.login(IDENTITY, presented_session_token=old.session_token)
    assert authenticator.authenticate(old.session_token) is None
    assert authenticator.authenticate(other.session_token) is not None
    assert authenticator.authenticate(fresh.session_token) is not None

    append = PostgresOperatorAuditRepository.append

    def fail(
        self: PostgresOperatorAuditRepository, event: OperatorAuditEventV1
    ) -> None:
        append(self, event)
        append(self, event)

    monkeypatch.setattr(PostgresOperatorAuditRepository, "append", fail)
    with pytest.raises(OperatorSessionError):
        login.login(IDENTITY, presented_session_token=other.session_token)
    assert authenticator.authenticate(other.session_token) is not None
    assert authenticator.authenticate(fresh.session_token) is not None


def test_login_lock_first_then_revoke_revokes_new_session(
    postgres_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    service = admin(postgres_engine, clock)
    service.grant(42)
    login, _, _ = session_services(postgres_engine, clock)
    login_locked, revoke_entered, allow_login = Event(), Event(), Event()
    original = PostgresOperatorAuthorizationRepository.lock

    def coordinated(
        self: PostgresOperatorAuthorizationRepository, github_user_id: int
    ) -> object:
        if current_thread().name.startswith("revoke"):
            revoke_entered.set()
        result = original(self, github_user_id)
        if current_thread().name.startswith("login"):
            login_locked.set()
            assert allow_login.wait(timeout=5)
        return result

    monkeypatch.setattr(PostgresOperatorAuthorizationRepository, "lock", coordinated)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="login") as login_pool,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="revoke") as revoke_pool,
    ):
        login_future = login_pool.submit(login.login, IDENTITY)
        assert login_locked.wait(timeout=5)
        revoke_future = revoke_pool.submit(service.revoke, 42)
        assert revoke_entered.wait(timeout=5)
        allow_login.set()
        created = login_future.result(timeout=5)
        revoked = revoke_future.result(timeout=5)
    assert revoked is not None
    with postgres_engine.connect() as connection:
        row = connection.execute(sa.select(sessions)).mappings().one()
    assert row["session_token_digest"] == browser_secret_digest(created.session_token)
    assert row["revoked_at"] is not None


def test_revoke_commit_first_then_login_creates_no_session(
    postgres_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    service = admin(postgres_engine, clock)
    service.grant(42)
    login, _, _ = session_services(postgres_engine, clock)
    revoke_locked, login_entered, allow_revoke = Event(), Event(), Event()
    original = PostgresOperatorAuthorizationRepository.lock

    def coordinated(
        self: PostgresOperatorAuthorizationRepository, github_user_id: int
    ) -> object:
        if current_thread().name.startswith("login"):
            login_entered.set()
        result = original(self, github_user_id)
        if current_thread().name.startswith("revoke"):
            revoke_locked.set()
            assert allow_revoke.wait(timeout=5)
        return result

    monkeypatch.setattr(PostgresOperatorAuthorizationRepository, "lock", coordinated)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="revoke") as revoke_pool,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="login") as login_pool,
    ):
        revoke_future = revoke_pool.submit(service.revoke, 42)
        assert revoke_locked.wait(timeout=5)
        login_future = login_pool.submit(login.login, IDENTITY)
        assert login_entered.wait(timeout=5)
        allow_revoke.set()
        assert revoke_future.result(timeout=5) is not None
        with pytest.raises(OperatorSessionError) as caught:
            login_future.result(timeout=5)
    assert caught.value.outcome is OperatorSessionFailure.NOT_AUTHORIZED
    with postgres_engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(sessions)) == 0
        status = connection.scalar(
            sa.select(authorization.c.status).where(
                authorization.c.github_user_id == 42
            )
        )
    assert status == "REVOKED"
