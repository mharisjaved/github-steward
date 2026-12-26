"""Real database zero-mutation, logout atomicity, and lock-wait proofs."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from http.cookies import SimpleCookie
from threading import Event
from time import monotonic
from typing import Protocol, cast
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine
from starlette.types import ASGIApp
from tests.integration.postgres.test_github_authorization_postgres import (
    _authorization,
    _installation,
    _new_repository_id,
)
from tests.integration.postgres.test_operator_sessions import (
    IDENTITY,
    NOW,
    Clock,
    admin,
    session_services,
)
from tests.integration.web.test_operator_auth import (
    FakeOAuthLogin,
    assert_browser_headers,
    configuration,
    cookie_headers,
    web_client,
)
from tests.integration.web.test_protected_posts import (
    REJECTIONS,
    application,
    assert_cleared,
    request_case,
)
from tests.postgres_safety import operator_audit_truncate_allowed

from github_steward.adapters.github.oauth import GitHubOAuthHttpAdapter
from github_steward.adapters.postgres.github_authorization import (
    PostgresGitHubAuthorizationRepository,
)
from github_steward.adapters.postgres.metadata import (
    analysis_view,
    canonical_observation,
    current_observation_pointer,
    installation_observation,
    metadata,
    preparedness_assessment,
    preparedness_profile,
    repository_authorization,
    scheduled_refresh,
    work_record,
)
from github_steward.adapters.postgres.metadata import (
    operator_audit_event as audit,
)
from github_steward.adapters.postgres.metadata import (
    operator_authorization as authorization,
)
from github_steward.adapters.postgres.metadata import (
    operator_session as sessions,
)
from github_steward.adapters.postgres.operator_identity import (
    PostgresOperatorAuditRepository,
    PostgresOperatorAuthorizationRepository,
    PostgresOperatorSessionRepository,
)
from github_steward.adapters.postgres.operator_surface import (
    PostgresOperatorSurfaceReader,
)
from github_steward.adapters.postgres.runtime import PostgresRefreshSchedulerRepository
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.adapters.web.browser_security import (
    CSRF_COOKIE,
    OAUTH_PKCE_COOKIE,
    OAUTH_STATE_COOKIE,
    SESSION_COOKIE,
)
from github_steward.adapters.web.operator_auth import create_operator_web_app
from github_steward.application.oauth_login import OAuthLoginService
from github_steward.application.oauth_security import pkce_challenge
from github_steward.application.operator_sessions import NewOperatorSession
from github_steward.application.operator_surface import OperatorSurfaceService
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
    OperatorAuthorizationV1,
    OperatorSessionV1,
)
from github_steward.domain.runtime import (
    MaterializationDisposition,
)
from github_steward.ports.github_oauth import OAuthSecret
from github_steward.ports.runtime import RefreshRequestResult

SYNTHETIC_FAILURE_CREDENTIALS = (
    "synthetic-db-password",
    "postgresql://user:synthetic-db-password@localhost/db",
    "synthetic-client-secret",
    "synthetic-browser-code",
    "synthetic-access-token",
    "Bearer synthetic-authorization-header",
    "synthetic-installation-token",
    "synthetic-app-jwt",
    "synthetic-private-key",
)


INVALID_SESSIONS = (
    "nonexistent",
    "idle_expired",
    "absolute_expired",
    "revoked",
    "authorization_version",
    "authorization_revoked",
)


class ConnectedRepository(Protocol):
    _connection: Connection


@dataclass
class ManualSetup:
    app: ASGIApp
    service: ManualRefreshService
    created: NewOperatorSession
    repository_id: int
    clock: Clock
    owned_repositories: list[int]

    def path(self, pull: bool) -> str:
        suffix = "/pulls/17" if pull else ""
        return f"/repositories/{self.repository_id}{suffix}/refresh"


@pytest.fixture
def manual_setup(postgres_engine: Engine) -> Iterator[ManualSetup]:
    clock = Clock()
    admin(postgres_engine, clock).grant(42)
    login, authenticator, maintenance = session_services(postgres_engine, clock)
    created = login.login(IDENTITY)
    repository_id = _new_repository_id()
    installation = _installation()
    with PostgresUnitOfWork(postgres_engine) as unit:
        unit.github_authorization.append_installation_observation(installation)
        assert unit.github_authorization.compare_and_swap_repository_authorization(
            expected_authorization_version=0,
            replacement=_authorization(
                installation, repository_id=repository_id, version=1
            ),
        )
        unit.commit()
    with postgres_engine.begin() as connection:
        version = uuid4()
        connection.execute(
            canonical_observation.insert().values(
                observation_version_id=version,
                entity_kind="github_pull_request",
                entity_id=f"{repository_id}:17",
                schema_id="github-steward/coherent-analysis-view/v1",
                schema_version=1,
                observed_at=NOW,
                canonical_payload={
                    "anchor": {
                        "repository_id": repository_id,
                        "pull_number": 17,
                        "head_sha": "a" * 40,
                        "state": "open",
                    }
                },
                digest_format="jcs-sha256/v1",
                digest_value="a" * 64,
            )
        )
        connection.execute(
            current_observation_pointer.insert().values(
                entity_kind="github_pull_request",
                entity_id=f"{repository_id}:17",
                observation_version_id=version,
                ordering_key={"sealed": NOW.isoformat()},
                pointer_version=0,
                updated_at=NOW,
            )
        )
    service = ManualRefreshService(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine), clock=clock
    )
    app = create_operator_web_app(
        configuration=configuration(),
        oauth_login=cast(OAuthLoginService, FakeOAuthLogin()),
        operator_login=login,
        authenticator=authenticator,
        operator_surface=OperatorSurfaceService(
            reader=PostgresOperatorSurfaceReader(postgres_engine), clock=clock
        ),
        manual_refresh=service,
        session_maintenance=maintenance,
    )
    clock.value = NOW + timedelta(seconds=600)
    setup = ManualSetup(app, service, created, repository_id, clock, [repository_id])
    try:
        yield setup
    finally:
        # Retire this fixture's authority with the required version increment.
        # Authorization deletion and immutable-observation mutation stay forbidden.
        with postgres_engine.begin() as connection:
            owned_targets = sa.select(scheduled_refresh.c.scheduled_refresh_id).where(
                scheduled_refresh.c.repository_id.in_(setup.owned_repositories)
            )
            connection.execute(
                work_record.delete().where(
                    work_record.c.scheduled_refresh_id.in_(owned_targets)
                )
            )
            connection.execute(
                scheduled_refresh.delete().where(
                    scheduled_refresh.c.repository_id.in_(setup.owned_repositories)
                )
            )
            connection.execute(
                repository_authorization.update()
                .where(
                    repository_authorization.c.repository_id.in_(
                        setup.owned_repositories
                    )
                )
                .values(
                    repository_selected=False,
                    capability="REPOSITORY_NOT_SELECTED",
                    authorization_version=repository_authorization.c.authorization_version
                    + 1,
                )
            )
            connection.execute(
                current_observation_pointer.delete().where(
                    current_observation_pointer.c.entity_kind == "github_pull_request",
                    current_observation_pointer.c.entity_id == f"{repository_id}:17",
                )
            )


@pytest.mark.parametrize("pull", [False, True])
def test_manual_refresh_same_root_order_coalescing_and_no_inline_acquisition(
    postgres_engine: Engine,
    manual_setup: ManualSetup,
    monkeypatch: pytest.MonkeyPatch,
    pull: bool,
) -> None:
    import httpx

    from github_steward.adapters.github.authenticated_rest import (
        AuthenticatedGitHubEvidenceAdapter,
    )
    from github_steward.adapters.github.oauth import GitHubOAuthHttpAdapter
    from github_steward.infrastructure.broker.credential_broker import (
        GitHubReadCredentialBroker,
    )

    forbidden: list[str] = []

    def no_external(*args: object, **kwargs: object) -> None:
        forbidden.append("external")
        raise AssertionError("manual refresh crossed acquisition boundary")

    monkeypatch.setattr(GitHubOAuthHttpAdapter, "exchange_and_resolve", no_external)
    monkeypatch.setattr(AuthenticatedGitHubEvidenceAdapter, "__init__", no_external)
    monkeypatch.setattr(GitHubReadCredentialBroker, "MintReadToken", no_external)
    monkeypatch.setattr(GitHubReadCredentialBroker, "ObserveAuthorization", no_external)
    monkeypatch.setattr(httpx.Client, "send", no_external)

    calls: list[tuple[str, int, int]] = []
    results: list[RefreshRequestResult] = []

    def trace(cls: type, method: str, name: str) -> None:
        original: Callable[..., object] = getattr(cls, method)

        def traced(
            self: ConnectedRepository, *args: object, **kwargs: object
        ) -> object:
            connection = self._connection
            assert (
                connection.in_transaction()
                and connection.get_nested_transaction() is None
            )
            calls.append(
                (
                    name,
                    id(connection),
                    int(connection.scalar(sa.text("SELECT txid_current()"))),
                )
            )
            result = original(self, *args, **kwargs)
            if isinstance(result, RefreshRequestResult):
                results.append(result)
            return result

        monkeypatch.setattr(cls, method, traced)

    trace(PostgresOperatorAuthorizationRepository, "lock", "operator")
    trace(PostgresOperatorSessionRepository, "get", "session")
    trace(
        PostgresGitHubAuthorizationRepository,
        "lock_repository_authorization",
        "repository",
    )
    trace(PostgresRefreshSchedulerRepository, "request_refresh", "scheduler")
    trace(PostgresOperatorAuditRepository, "append", "audit")
    body, headers = request_case("valid", manual_setup.created)
    before = snapshot(postgres_engine)
    for _ in range(2):
        response = web_client(manual_setup.app).post(
            manual_setup.path(pull), content=body, headers=headers
        )
        assert response.status_code == 303
        assert response.headers["location"] == manual_setup.path(pull).removesuffix(
            "/refresh"
        )
        assert_browser_headers(response)
    assert forbidden == []
    for batch in (calls[:5], calls[5:]):
        assert [item[0] for item in batch] == [
            "operator",
            "session",
            "repository",
            "scheduler",
            "audit",
        ]
        assert len({item[1:] for item in batch}) == 1
    assert calls[0][2] != calls[5][2]
    assert [item.disposition for item in results] == [
        MaterializationDisposition.MATERIALIZED,
        MaterializationDisposition.COALESCED,
    ]
    assert [item.requested_generation for item in results] == [1, 2]
    with postgres_engine.connect() as connection:
        target = (
            connection.execute(
                sa.select(scheduled_refresh).where(
                    scheduled_refresh.c.repository_id == manual_setup.repository_id
                )
            )
            .mappings()
            .one()
        )
        assert target["target_kind"] == ("PULL_REQUEST" if pull else "REPOSITORY")
        assert target["pull_number"] == (17 if pull else None)
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(work_record)
                .where(
                    work_record.c.scheduled_refresh_id == target["scheduled_refresh_id"]
                )
            )
            == 1
        )
        events = (
            connection.execute(
                sa.select(audit).where(
                    audit.c.repository_id == manual_setup.repository_id
                )
            )
            .mappings()
            .all()
        )
        assert len(events) == 2
        assert all(
            event["event_kind"]
            == ("PR_REFRESH_REQUESTED" if pull else "REPOSITORY_REFRESH_REQUESTED")
            for event in events
        )
        assert all(
            event["session_id"] == manual_setup.created.session_id
            and event["github_user_id"] == 42
            and event["authorization_version"] == 1
            for event in events
        )
    after = snapshot(postgres_engine)
    assert after["operator_session"] == before["operator_session"]
    assert after["repository_authorization"] == before["repository_authorization"]


@pytest.mark.parametrize("pull", [False, True])
@pytest.mark.parametrize(
    "case",
    (
        *REJECTIONS,
        *INVALID_SESSIONS,
        "unknown_repository",
        "unauthorized_repository",
        "stale_page",
        "write_enabled",
        "unknown_pr",
        "cross_repository_pr",
    ),
)
def test_manual_refresh_rejection_has_zero_database_mutation(
    postgres_engine: Engine,
    manual_setup: ManualSetup,
    monkeypatch: pytest.MonkeyPatch,
    pull: bool,
    case: str,
) -> None:
    path = manual_setup.path(pull)
    body, headers = request_case(case, manual_setup.created)
    with postgres_engine.begin() as connection:
        if case == "nonexistent":
            connection.execute(sessions.delete())
        elif case == "idle_expired":
            manual_setup.clock.value = manual_setup.created.idle_expires_at
        elif case == "absolute_expired":
            manual_setup.clock.value = manual_setup.created.absolute_expires_at
        elif case == "revoked":
            connection.execute(sessions.update().values(revoked_at=NOW, version=2))
        elif case == "authorization_version":
            connection.execute(authorization.update().values(version=2))
        elif case == "authorization_revoked":
            connection.execute(
                authorization.update().values(
                    status="REVOKED", revoked_at=NOW, version=2
                )
            )
        elif case in {"unauthorized_repository", "stale_page"}:
            if case == "stale_page":
                page = web_client(manual_setup.app).get(
                    path.removesuffix("/refresh"), headers=headers
                )
                assert page.status_code == 200 and 'method="POST"' in page.text
            connection.execute(
                repository_authorization.update()
                .where(
                    repository_authorization.c.repository_id
                    == manual_setup.repository_id
                )
                .values(
                    repository_selected=False,
                    capability="REPOSITORY_NOT_SELECTED",
                    authorization_version=2,
                )
            )
        elif case == "unknown_repository":
            path = path.replace(str(manual_setup.repository_id), "999999999999")
        elif case in {"unknown_pr", "cross_repository_pr"}:
            # #17 exists only in the fixture repository; a second authorized repo
            # must not inherit it. Repository refresh itself remains valid.
            if case == "cross_repository_pr":
                installation = _installation()
                other_id = _new_repository_id()
                manual_setup.owned_repositories.append(other_id)
                with PostgresUnitOfWork(postgres_engine) as unit:
                    unit.github_authorization.append_installation_observation(
                        installation
                    )
                    assert unit.github_authorization.compare_and_swap_repository_authorization(
                        expected_authorization_version=0,
                        replacement=_authorization(
                            installation, repository_id=other_id, version=1
                        ),
                    )
                    unit.commit()
                path = f"/repositories/{other_id}/pulls/17/refresh"
            else:
                path = f"/repositories/{manual_setup.repository_id}/pulls/999/refresh"
        elif case == "write_enabled":
            # The database CHECK prohibits this state; emulate corrupt persistence
            # at the existing adapter return seam without weakening that constraint.
            original = (
                PostgresGitHubAuthorizationRepository.lock_repository_authorization
            )

            def corrupt(
                self: PostgresGitHubAuthorizationRepository, repository_id: int
            ) -> RepositoryAuthorizationV1 | None:
                value = original(self, repository_id)
                assert value is not None
                object.__setattr__(value, "write_enabled", True)
                return value

            monkeypatch.setattr(
                PostgresGitHubAuthorizationRepository,
                "lock_repository_authorization",
                corrupt,
            )
    before = snapshot(postgres_engine)
    response = web_client(manual_setup.app).post(path, content=body, headers=headers)
    expected = 401 if case in INVALID_SESSIONS else 403 if case in REJECTIONS else 404
    assert response.status_code == expected
    assert snapshot(postgres_engine) == before
    assert "location" not in response.headers
    assert_browser_headers(response)


@pytest.mark.parametrize("pull", [False, True])
def test_manual_refresh_audit_failure_rolls_back_scheduler_and_work(
    postgres_engine: Engine,
    manual_setup: ManualSetup,
    monkeypatch: pytest.MonkeyPatch,
    pull: bool,
) -> None:
    original = PostgresOperatorAuditRepository.append

    def fail(
        self: PostgresOperatorAuditRepository, event: OperatorAuditEventV1
    ) -> None:
        original(self, event)
        original(self, event)  # Real SQL failure after scheduler + work + audit INSERT.

    monkeypatch.setattr(PostgresOperatorAuditRepository, "append", fail)
    before = snapshot(postgres_engine)
    body, headers = request_case("valid", manual_setup.created)
    response = web_client(manual_setup.app).post(
        manual_setup.path(pull), content=body, headers=headers
    )
    assert response.status_code == 503 and response.content == b""
    assert snapshot(postgres_engine) == before


@pytest.mark.parametrize("pull", [False, True])
@pytest.mark.parametrize("authority", ["operator", "repository", "session"])
@pytest.mark.parametrize("refresh_first", [False, True])
def test_manual_refresh_serializes_with_authority_loss_using_postgres_lock_waits(
    postgres_engine: Engine,
    manual_setup: ManualSetup,
    monkeypatch: pytest.MonkeyPatch,
    pull: bool,
    authority: str,
    refresh_first: bool,
) -> None:
    first_locked, second_entered, release = Event(), Event(), Event()
    pids: list[int] = []
    cls, method = {
        "operator": (PostgresOperatorAuthorizationRepository, "lock"),
        "repository": (
            PostgresGitHubAuthorizationRepository,
            "lock_repository_authorization",
        ),
        "session": (PostgresOperatorSessionRepository, "get"),
    }[authority]
    original: Callable[..., object] = getattr(cls, method)

    def synchronized(
        self: ConnectedRepository, *args: object, **kwargs: object
    ) -> object:
        connection = self._connection
        pid = int(connection.scalar(sa.text("SELECT pg_backend_pid()")))
        first = not pids
        pids.append(pid)
        if not first:
            second_entered.set()
        result = original(self, *args, **kwargs)
        if first:
            first_locked.set()
            assert release.wait(timeout=10), "lock holder was not released"
        return result

    monkeypatch.setattr(cls, method, synchronized)

    def invalidate() -> None:
        if authority == "operator":
            admin(postgres_engine, manual_setup.clock).revoke(42)
            return
        with PostgresUnitOfWork(postgres_engine) as unit:
            if authority == "session":
                unit.operator_sessions.get(manual_setup.created.session_id, lock=True)
                assert unit.operator_sessions.revoke(
                    manual_setup.created.session_id, now=manual_setup.clock.now()
                )
            else:
                current = unit.github_authorization.lock_repository_authorization(
                    manual_setup.repository_id
                )
                assert current is not None
                installation = unit.github_authorization.get_installation_observation(
                    current.installation_observation_id
                )
                assert installation is not None
                replacement = RepositoryAuthorizationV1.derive(
                    repository_id=current.repository_id,
                    authorization_version=current.authorization_version + 1,
                    installation=installation,
                    installation_id=current.installation_id,
                    route=current.route,
                    installation_account_id=current.installation_account_id,
                    repository_selected=False,
                    route_verified=current.route_verified,
                    granted_permissions=current.granted_permissions,
                    updated_at=manual_setup.clock.now(),
                )
                assert (
                    unit.github_authorization.compare_and_swap_repository_authorization(
                        expected_authorization_version=current.authorization_version,
                        replacement=replacement,
                    )
                )
            unit.commit()

    body, headers = request_case("valid", manual_setup.created)

    def refresh() -> int:
        return (
            web_client(manual_setup.app)
            .post(manual_setup.path(pull), content=body, headers=headers)
            .status_code
        )

    before = snapshot(postgres_engine)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(refresh if refresh_first else invalidate)
        try:
            assert first_locked.wait(timeout=5)
            second = pool.submit(invalidate if refresh_first else refresh)
            assert second_entered.wait(timeout=5)
            blocked = False
            deadline = monotonic() + 5
            with postgres_engine.connect() as connection:
                while monotonic() < deadline:
                    blocked = bool(
                        connection.scalar(
                            sa.text("SELECT :first = ANY(pg_blocking_pids(:second))"),
                            {"first": pids[0], "second": pids[1]},
                        )
                    )
                    if blocked:
                        break
            assert blocked, (
                "the competing transaction must actually block on PostgreSQL"
            )
        finally:
            release.set()
        results = first.result(timeout=5), second.result(timeout=5)
    status = results[0] if refresh_first else results[1]
    assert status == (
        303 if refresh_first else 404 if authority == "repository" else 401
    )
    with postgres_engine.connect() as connection:
        refresh_audits = connection.scalar(
            sa.select(sa.func.count())
            .select_from(audit)
            .where(audit.c.repository_id == manual_setup.repository_id)
        )
        demands = connection.scalar(
            sa.select(sa.func.count())
            .select_from(scheduled_refresh)
            .where(scheduled_refresh.c.repository_id == manual_setup.repository_id)
        )
    assert refresh_audits == demands == int(refresh_first)
    if not refresh_first:
        after = snapshot(postgres_engine)
        assert after["scheduled_refresh"] == before["scheduled_refresh"]
        assert after["work_record"] == before["work_record"]


@pytest.fixture(autouse=True)
def fixture_state(postgres_engine: Engine) -> Iterator[None]:
    fixture_id = uuid4()
    with postgres_engine.begin() as connection:
        with operator_audit_truncate_allowed(connection):
            connection.exec_driver_sql(
                "TRUNCATE oauth_login_transaction, operator_session, "
                "operator_authorization, operator_audit_event"
            )
        connection.execute(
            scheduled_refresh.insert().values(
                scheduled_refresh_id=fixture_id,
                provider="github",
                target_kind="REPOSITORY",
                repository_id=985005,
                requested_generation=3,
                materialized_generation=2,
                settled_generation=1,
                next_due_at=NOW,
                not_before_at=NOW,
                version=7,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    yield
    with postgres_engine.begin() as connection:
        connection.execute(
            scheduled_refresh.delete().where(
                scheduled_refresh.c.scheduled_refresh_id == fixture_id
            )
        )


def snapshot(engine: Engine) -> dict[str, tuple[tuple[object, ...], ...]]:
    """Whole relevant rows, including versions, clocks, all audit and scheduler state."""
    with engine.connect() as connection:
        return {
            table.name: tuple(
                tuple(row)
                for row in connection.execute(
                    sa.select(table).order_by(*table.primary_key.columns)
                )
            )
            for table in (
                sessions,
                authorization,
                audit,
                scheduled_refresh,
                repository_authorization,
                work_record,
            )
        }


@pytest.mark.parametrize("case", (*REJECTIONS, *INVALID_SESSIONS))
def test_every_rejected_post_leaves_all_relevant_database_state_unchanged(
    postgres_engine: Engine,
    case: str,
) -> None:
    clock = Clock()
    admin(postgres_engine, clock).grant(42)
    login, authenticator, _ = session_services(postgres_engine, clock)
    created = login.login(IDENTITY)
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine), clock=clock
    )
    # Maintenance would be due if authentication accidentally performed it.
    clock.value = NOW + timedelta(seconds=600)
    with postgres_engine.begin() as connection:
        if case == "nonexistent":
            connection.execute(sessions.delete())
        elif case == "idle_expired":
            clock.value = created.idle_expires_at
        elif case == "absolute_expired":
            connection.execute(
                sessions.update().values(idle_expires_at=created.absolute_expires_at)
            )
            clock.value = created.absolute_expires_at
        elif case == "revoked":
            connection.execute(sessions.update().values(revoked_at=NOW, version=2))
        elif case == "authorization_version":
            connection.execute(authorization.update().values(version=2))
        elif case == "authorization_revoked":
            connection.execute(
                authorization.update().values(
                    status="REVOKED",
                    revoked_at=NOW,
                    version=2,
                )
            )
    before = snapshot(postgres_engine)
    assert before["scheduled_refresh"]
    body, headers = request_case(case, created)
    response = web_client(application(login, authenticator, posts)).post(
        "/logout", content=body, headers=headers
    )
    assert response.status_code == (401 if case in INVALID_SESSIONS else 403)
    assert snapshot(postgres_engine) == before
    assert response.content == b"" and "location" not in response.headers
    assert_browser_headers(response)
    if case in INVALID_SESSIONS:
        assert_cleared(cookie_headers(response))


def test_valid_logout_commits_one_revoke_and_bound_audit(
    postgres_engine: Engine,
) -> None:
    clock = Clock()
    admin(postgres_engine, clock).grant(42)
    login, authenticator, _ = session_services(postgres_engine, clock)
    created = login.login(IDENTITY)
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine), clock=clock
    )
    before = snapshot(postgres_engine)
    body, headers = request_case("valid", created)
    response = web_client(application(login, authenticator, posts)).post(
        "/logout", content=body, headers=headers
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert_cleared(cookie_headers(response))
    with postgres_engine.connect() as connection:
        row = connection.execute(sa.select(sessions)).mappings().one()
        event = (
            connection.execute(sa.select(audit).where(audit.c.event_kind == "LOGOUT"))
            .mappings()
            .one()
        )
    assert row["revoked_at"] == NOW and row["version"] == 2
    assert row["last_seen_at"] == NOW
    assert row["idle_expires_at"] == created.idle_expires_at
    assert event["session_id"] == created.session_id
    assert event["github_user_id"] == 42 and event["result"] == "SUCCEEDED"
    after = snapshot(postgres_engine)
    assert after["operator_authorization"] == before["operator_authorization"]
    assert after["scheduled_refresh"] == before["scheduled_refresh"]


def test_logout_audit_database_failure_rolls_back_and_retains_browser_cookies(
    postgres_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    admin(postgres_engine, clock).grant(42)
    login, authenticator, _ = session_services(postgres_engine, clock)
    created = login.login(IDENTITY)
    before = snapshot(postgres_engine)
    original = PostgresOperatorAuditRepository.append

    def fail(
        self: PostgresOperatorAuditRepository, event: OperatorAuditEventV1
    ) -> None:
        original(self, event)
        if event.event_kind is OperatorAuditKind.LOGOUT:
            original(self, event)  # Real unique violation after revoke + audit insert.

    monkeypatch.setattr(PostgresOperatorAuditRepository, "append", fail)
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine), clock=clock
    )
    body, headers = request_case("valid", created)
    response = web_client(application(login, authenticator, posts)).post(
        "/logout", content=body, headers=headers
    )
    assert response.status_code == 503 and cookie_headers(response) == []
    assert snapshot(postgres_engine) == before
    assert authenticator.authenticate(created.session_token) is not None
    proof = csrf_proof(created.session_token, created.csrf_token, created.csrf_token)
    with pytest.raises(ProtectedPostError) as caught:
        posts.logout(proof)
    assert caught.value.outcome is ProtectedPostFailure.PERSISTENCE_FAILED
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert snapshot(postgres_engine) == before
    output = response.text + repr(caught.value) + caplog.text
    assert created.csrf_token.reveal() not in output
    assert created.session_token.reveal() not in output


@pytest.mark.parametrize("changed", ["csrf", "authorization", "revoked", "expired"])
def test_transaction_revalidates_after_unlocked_identity_lookup(
    postgres_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
) -> None:
    clock = Clock()
    admin(postgres_engine, clock).grant(42)
    login, _, _ = session_services(postgres_engine, clock)
    created = login.login(IDENTITY)
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine), clock=clock
    )
    original = PostgresOperatorAuthorizationRepository.lock
    after_change: dict[str, tuple[tuple[object, ...], ...]] = {}

    def change_before_lock(
        self: PostgresOperatorAuthorizationRepository,
        github_user_id: int,
    ) -> OperatorAuthorizationV1 | None:
        with postgres_engine.begin() as connection:
            if changed == "csrf":
                connection.execute(sessions.update().values(csrf_token_digest="a" * 64))
            elif changed == "authorization":
                connection.execute(authorization.update().values(version=2))
            elif changed == "revoked":
                connection.execute(sessions.update().values(revoked_at=NOW))
            else:
                clock.value = created.idle_expires_at
        after_change.update(snapshot(postgres_engine))
        return original(self, github_user_id)

    monkeypatch.setattr(
        PostgresOperatorAuthorizationRepository, "lock", change_before_lock
    )
    proof = csrf_proof(created.session_token, created.csrf_token, created.csrf_token)
    with pytest.raises(ProtectedPostError) as caught:
        posts.logout(proof)
    expected = (
        ProtectedPostFailure.INVALID_CSRF
        if changed == "csrf"
        else ProtectedPostFailure.INVALID_SESSION
    )
    assert caught.value.outcome is expected
    assert snapshot(postgres_engine) == after_change


def test_concurrent_logout_observes_postgres_blocking_then_revoked_session(
    postgres_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    admin(postgres_engine, clock).grant(42)
    login, authenticator, _ = session_services(postgres_engine, clock)
    created = login.login(IDENTITY)
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine), clock=clock
    )
    app = application(login, authenticator, posts)
    body, headers = request_case("valid", created)
    first_locked, second_entered, release = Event(), Event(), Event()
    pids: list[int] = []
    observed_revoked: list[bool] = []
    original = PostgresOperatorAuthorizationRepository.lock
    original_session = PostgresOperatorSessionRepository.get

    def lock(
        self: PostgresOperatorAuthorizationRepository, github_user_id: int
    ) -> OperatorAuthorizationV1 | None:
        pid = int(self._connection.scalar(sa.text("SELECT pg_backend_pid()")) or 0)
        pids.append(pid)
        if len(pids) == 2:
            second_entered.set()
        result = original(self, github_user_id)
        if pid == pids[0]:
            first_locked.set()
            assert release.wait(timeout=10)
        return result

    def session_get(
        self: PostgresOperatorSessionRepository, session_id: UUID, *, lock: bool = False
    ) -> OperatorSessionV1 | None:
        result = original_session(self, session_id, lock=lock)
        if result is not None:
            observed_revoked.append(result.revoked_at is not None)
        return result

    monkeypatch.setattr(PostgresOperatorAuthorizationRepository, "lock", lock)
    monkeypatch.setattr(PostgresOperatorSessionRepository, "get", session_get)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            web_client(app).post, "/logout", content=body, headers=headers
        )
        try:
            assert first_locked.wait(timeout=5)
            second = pool.submit(
                web_client(app).post, "/logout", content=body, headers=headers
            )
            assert second_entered.wait(timeout=5)
            deadline = monotonic() + 5
            blocked = False
            with postgres_engine.connect() as connection:
                while monotonic() < deadline:
                    blocked = bool(
                        connection.scalar(
                            sa.text("SELECT :first = ANY(pg_blocking_pids(:second))"),
                            {"first": pids[0], "second": pids[1]},
                        )
                    )
                    if blocked:
                        break
            assert blocked, "second logout must actually wait on PostgreSQL lock"
        finally:
            release.set()
        responses = (first.result(timeout=5), second.result(timeout=5))
    assert [response.status_code for response in responses] == [303, 401]
    for response in responses:
        assert_cleared(cookie_headers(response))
    assert observed_revoked == [False, True]
    with postgres_engine.connect() as connection:
        assert connection.scalar(sa.select(sessions.c.version)) == 2
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(audit)
                .where(audit.c.event_kind == "LOGOUT")
            )
            == 1
        )


def test_nonexistent_tokens_have_identical_generic_responses(
    postgres_engine: Engine,
) -> None:
    clock = Clock()
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine), clock=clock
    )
    for token in ("synthetic-unknown-one", "synthetic-unknown-two"):
        proof = csrf_proof(
            BrowserSecret(token), BrowserSecret("csrf"), BrowserSecret("csrf")
        )
        with pytest.raises(ProtectedPostError) as caught:
            posts.logout(proof)
        assert caught.value.outcome is ProtectedPostFailure.INVALID_SESSION


def test_operator_surface_reads_only_current_authorized_postgres_truth(
    postgres_engine: Engine,
) -> None:
    observation_id = uuid4()
    version_id = uuid4()
    profile_id = uuid4()
    view_id = uuid4()
    assessment_id = uuid4()
    repository_id = 985005
    unauthorized_id = 985006
    pull_number = 17
    with postgres_engine.begin() as connection:
        connection.execute(
            installation_observation.insert().values(
                observation_id=observation_id,
                installation_id=7001,
                app_id=8001,
                account_id=9001,
                account_type="Organization",
                repository_selection="selected",
                permission_metadata="read",
                permission_pull_requests="read",
                permission_checks="read",
                permission_statuses="read",
                suspended=False,
                observed_at=NOW,
                source_digest="1" * 64,
            )
        )
        connection.execute(
            repository_authorization.insert(),
            [
                {
                    "repository_id": repository_id,
                    "authorization_version": 4,
                    "installation_id": 7001,
                    "installation_observation_id": observation_id,
                    "route_owner": "local-owner",
                    "route_repository": "local-repository",
                    "installation_account_id": 9001,
                    "repository_selected": True,
                    "route_verified": True,
                    "granted_metadata": "read",
                    "granted_pull_requests": "read",
                    "granted_checks": "read",
                    "granted_statuses": "read",
                    "capability": "AUTHORIZED_READ",
                    "write_enabled": False,
                    "updated_at": NOW,
                },
                {
                    "repository_id": unauthorized_id,
                    "authorization_version": 1,
                    "installation_id": 7001,
                    "installation_observation_id": observation_id,
                    "route_owner": "hidden-owner",
                    "route_repository": "hidden-repository",
                    "installation_account_id": 9001,
                    "repository_selected": False,
                    "route_verified": True,
                    "granted_metadata": "read",
                    "granted_pull_requests": "read",
                    "granted_checks": "read",
                    "granted_statuses": "read",
                    "capability": "REPOSITORY_NOT_SELECTED",
                    "write_enabled": False,
                    "updated_at": NOW,
                },
            ],
        )
        connection.execute(
            canonical_observation.insert().values(
                observation_version_id=version_id,
                entity_kind="github_pull_request",
                entity_id=f"{repository_id}:{pull_number}",
                schema_id="github-steward/coherent-analysis-view/v1",
                schema_version=1,
                observed_at=NOW,
                canonical_payload={
                    "anchor": {
                        "repository_id": repository_id,
                        "pull_number": pull_number,
                        "head_sha": "a" * 40,
                        "state": "open",
                    }
                },
                digest_format="jcs-sha256/v1",
                digest_value="2" * 64,
            )
        )
        connection.execute(
            current_observation_pointer.insert().values(
                entity_kind="github_pull_request",
                entity_id=f"{repository_id}:{pull_number}",
                observation_version_id=version_id,
                ordering_key={"sealed": NOW.isoformat()},
                pointer_version=0,
                updated_at=NOW,
            )
        )
        connection.execute(
            preparedness_profile.insert().values(
                profile_id=profile_id,
                profile_version=1,
                repository_id=repository_id,
                effective_from=NOW - timedelta(hours=1),
                schema_id="github-steward/preparedness-profile/v1",
                canonical_payload={"profile": "local"},
                digest_format="jcs-sha256/v1",
                digest_value="3" * 64,
            )
        )
        connection.execute(
            analysis_view.insert().values(
                analysis_view_id=view_id,
                schema_id="github-steward/coherent-analysis-view/v1",
                schema_version=1,
                canonical_payload={
                    "facets": {"check_runs": [], "reviews": [{"state": "APPROVED"}]}
                },
                digest_format="jcs-sha256/v1",
                digest_value="4" * 64,
            )
        )
        connection.execute(
            preparedness_assessment.insert().values(
                assessment_id=assessment_id,
                repository_id=repository_id,
                pull_number=pull_number,
                head_sha="a" * 40,
                profile_id=profile_id,
                profile_version=1,
                profile_digest_format="jcs-sha256/v1",
                profile_digest_value="3" * 64,
                analysis_view_id=view_id,
                analysis_view_digest_format="jcs-sha256/v1",
                analysis_view_digest_value="4" * 64,
                evidence_sealed_at=NOW,
                evaluated_at=NOW,
                verdict="INDETERMINATE",
                schema_id="github-steward/preparedness-assessment/v1",
                canonical_payload={"reason_codes": ["EVIDENCE_INCOMPLETE"]},
                digest_format="jcs-sha256/v1",
                digest_value="5" * 64,
            )
        )

    reader = PostgresOperatorSurfaceReader(postgres_engine)
    repositories = reader.list_repositories()
    assert [
        (item.repository_id, item.known_pull_request_count) for item in repositories
    ] == [(repository_id, 1)]
    assert repositories[0].refresh.requested_generation == 3
    assert repositories[0].refresh.settled_generation == 1
    assert reader.get_repository(unauthorized_id) is None
    page = reader.list_pull_requests(repository_id, limit=50, offset=0)
    assert page is not None
    pulls, total = page
    assert total == 1
    assert pulls[0].pull_number == pull_number
    assert pulls[0].head_sha == "a" * 40
    assert pulls[0].assessment is not None
    assert pulls[0].assessment.verdict == "INDETERMINATE"
    assert pulls[0].assessment.reason_codes == ("EVIDENCE_INCOMPLETE",)
    assert pulls[0].assessment.facet_summaries == (
        ("check_runs", "0 item(s)"),
        ("reviews", "1 item(s)"),
    )


@dataclass
class BrowserScenario:
    setup: ManualSetup
    calls: list[tuple[str, str]]
    fail_transport: bool = False

    def start(self, presented: str | None = None) -> tuple[str, dict[str, str]]:
        response = web_client(self.setup.app).get("/auth/github/start")
        assert response.status_code == 303
        assert_browser_headers(response)
        cookies = browser_cookies(response)
        assert set(cookies) == {OAUTH_STATE_COOKIE, OAUTH_PKCE_COOKIE}
        query = parse_qs(urlsplit(response.headers["location"]).query)
        assert query["state"] == [cookies[OAUTH_STATE_COOKIE]]
        assert query["code_challenge"] == [
            pkce_challenge(OAuthSecret(cookies[OAUTH_PKCE_COOKIE]))
        ]
        assert query["code_challenge_method"] == ["S256"]
        assert cookies[OAUTH_PKCE_COOKIE] not in response.headers["location"]
        if presented is not None:
            cookies[SESSION_COOKIE] = presented
        target = "/auth/github/callback?" + urlencode(
            {"code": "synthetic-browser-code", "state": cookies[OAUTH_STATE_COOKIE]}
        )
        return target, cookies

    def callback(self, target: str, cookies: dict[str, str]) -> httpx.Response:
        response = web_client(self.setup.app).get(
            target, headers=browser_headers(cookies)
        )
        assert_browser_headers(response)
        terminal = browser_cookies(response)
        assert terminal[OAUTH_STATE_COOKIE] == terminal[OAUTH_PKCE_COOKIE] == ""
        return response

    def login(self, presented: str | None = None) -> dict[str, str]:
        target, cookies = self.start(presented)
        response = self.callback(target, cookies)
        assert response.status_code == 303
        assert response.headers["location"] == "/repositories"
        result = browser_cookies(response)
        return {name: result[name] for name in (SESSION_COOKIE, CSRF_COOKIE)}


def browser_cookies(response: httpx.Response) -> dict[str, str]:
    result: dict[str, str] = {}
    for header in cookie_headers(response):
        parsed = SimpleCookie()
        parsed.load(header)
        assert len(parsed) == 1
        for name, value in parsed.items():
            assert value["secure"] and value["httponly"]
            assert value["samesite"].lower() == "lax"
            assert value["path"] == "/" and not value["domain"]
            if name in {OAUTH_STATE_COOKIE, OAUTH_PKCE_COOKIE}:
                assert 0 <= int(value["max-age"]) <= 600
            result[name] = value.value
    return result


def browser_headers(cookies: dict[str, str]) -> dict[str, str]:
    return {"cookie": "; ".join(f"{name}={value}" for name, value in cookies.items())}


def browser_post(
    setup: ManualSetup, cookies: dict[str, str], path: str
) -> httpx.Response:
    return web_client(setup.app).post(
        path,
        content=urlencode({"csrf_token": cookies[CSRF_COOKIE]}).encode(),
        headers=browser_headers(cookies)
        | {
            "origin": "https://operator.example",
            "content-type": "application/x-www-form-urlencoded",
        },
    )


def database_rows(engine: Engine) -> dict[str, list[dict[str, object]]]:
    """All application tables, including persisted assessments and credentials."""
    with engine.connect() as connection:
        return {
            table.name: [
                dict(row)
                for row in connection.execute(
                    sa.select(table).order_by(*table.primary_key.columns)
                ).mappings()
            ]
            for table in metadata.sorted_tables
        }


@pytest.fixture
def browser_scenario(
    postgres_engine: Engine, manual_setup: ManualSetup, monkeypatch: pytest.MonkeyPatch
) -> BrowserScenario:
    scenario = BrowserScenario(manual_setup, [])

    def no_network(*args: object, **kwargs: object) -> None:
        pytest.fail("real HTTP transport is forbidden in browser E2E")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)

    def handle(request: httpx.Request) -> httpx.Response:
        route = (request.method, str(request.url))
        scenario.calls.append(route)
        if scenario.fail_transport:
            raise RuntimeError("synthetic-access-token synthetic-client-secret")
        if route == ("POST", "https://github.com/login/oauth/access_token"):
            form = parse_qs(request.content.decode())
            assert form["code"] == ["synthetic-browser-code"]
            body = (
                b'{"access_token":"synthetic-access-token","token_type":"bearer",'
                b'"refresh_token":"synthetic-refresh-token"}'
            )
        else:
            assert route == ("GET", "https://api.github.com/user")
            assert request.headers["authorization"] == "Bearer synthetic-access-token"
            body = b'{"id":42,"login":"synthetic-login","type":"User"}'
        return httpx.Response(200, stream=httpx.ByteStream(body))

    config = configuration()
    transport = GitHubOAuthHttpAdapter(
        config.github_oauth, transport_factory=lambda: httpx.MockTransport(handle)
    )
    factory = lambda: PostgresUnitOfWork(postgres_engine)  # noqa: E731
    login, authenticator, maintenance = session_services(
        postgres_engine, manual_setup.clock
    )
    manual_setup.app = create_operator_web_app(
        configuration=config,
        oauth_login=OAuthLoginService(
            unit_of_work_factory=factory, clock=manual_setup.clock, transport=transport
        ),
        operator_login=login,
        authenticator=authenticator,
        protected_posts=ProtectedOperatorPosts(
            unit_of_work_factory=factory, clock=manual_setup.clock
        ),
        operator_surface=OperatorSurfaceService(
            reader=PostgresOperatorSurfaceReader(postgres_engine),
            clock=manual_setup.clock,
        ),
        manual_refresh=manual_setup.service,
        session_maintenance=maintenance,
    )
    return scenario


@pytest.mark.parametrize("pull", [False, True])
def test_browser_e2e_login_reads_refresh_logout_and_digest_only_persistence(
    postgres_engine: Engine, browser_scenario: BrowserScenario, pull: bool
) -> None:
    scenario, setup = browser_scenario, browser_scenario.setup
    before = database_rows(postgres_engine)
    response = web_client(setup.app).get("/login")
    assert response.status_code == 200
    assert_browser_headers(response)
    assert database_rows(postgres_engine) == before
    target, preauth = scenario.start("synthetic-attacker-chosen-session")
    response = scenario.callback(target, preauth)
    assert response.status_code == 303
    cookies = browser_cookies(response)
    cookies = {name: cookies[name] for name in (SESSION_COOKIE, CSRF_COOKIE)}
    assert len(set(cookies.values())) == 2
    assert not set(cookies.values()) & set(preauth.values())
    with postgres_engine.connect() as connection:
        row = (
            connection.execute(
                sa.select(sessions).where(
                    sessions.c.session_token_digest
                    == browser_secret_digest(BrowserSecret(cookies[SESSION_COOKIE]))
                )
            )
            .mappings()
            .one()
        )
        assert row["authorization_version"] == 1
        assert row["csrf_token_digest"] == browser_secret_digest(
            BrowserSecret(cookies[CSRF_COOKIE])
        )
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(audit)
                .where(
                    audit.c.event_kind == "LOGIN_SUCCEEDED",
                    audit.c.session_id == row["session_id"],
                )
            )
            == 1
        )
    for credential in (preauth[OAUTH_STATE_COOKIE], preauth[OAUTH_PKCE_COOKIE]):
        forged = cookies | {SESSION_COOKIE: credential}
        before = database_rows(postgres_engine)
        assert (
            web_client(setup.app)
            .get("/repositories", headers=browser_headers(forged))
            .headers["location"]
            == "/login"
        )
        assert database_rows(postgres_engine) == before
    assert len(scenario.calls) == 2
    paths = (
        "/",
        "/repositories",
        f"/repositories/{setup.repository_id}",
        f"/repositories/{setup.repository_id}/pulls",
        f"/repositories/{setup.repository_id}/pulls/17",
    )
    for path in paths:
        setup.clock.value += timedelta(seconds=301)
        before = database_rows(postgres_engine)
        response = web_client(setup.app).get(path, headers=browser_headers(cookies))
        assert response.status_code == (303 if path == "/" else 200)
        assert_browser_headers(response)
        assert cookies[SESSION_COOKIE] not in response.text + response.headers.get(
            "location", ""
        )
        after = database_rows(postgres_engine)
        before_sessions = before.pop("operator_session")
        after_sessions = after.pop("operator_session")
        assert before == after
        for old, new in zip(before_sessions, after_sessions, strict=True):
            if old["session_id"] != row["session_id"] or path == "/":
                assert new == old
            else:
                changed = {key for key in old if old[key] != new[key]}
                assert changed == {"last_seen_at", "idle_expires_at", "version"}
                assert new["version"] == cast(int, old["version"]) + 1
        # The same GET cannot write again within the maintenance interval.
        stable = database_rows(postgres_engine)
        assert (
            web_client(setup.app)
            .get(path, headers=browser_headers(cookies))
            .status_code
            == response.status_code
        )
        assert database_rows(postgres_engine) == stable
    response = browser_post(setup, cookies, setup.path(pull))
    assert response.status_code == 303
    assert_browser_headers(response)
    with postgres_engine.connect() as connection:
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(audit)
                .where(
                    audit.c.event_kind
                    == (
                        "PR_REFRESH_REQUESTED"
                        if pull
                        else "REPOSITORY_REFRESH_REQUESTED"
                    ),
                    audit.c.session_id == row["session_id"],
                )
            )
            == 1
        )
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(scheduled_refresh)
                .where(scheduled_refresh.c.repository_id == setup.repository_id)
            )
            == 1
        )
    response = browser_post(setup, cookies, "/logout")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert_cleared(cookie_headers(response))
    with postgres_engine.connect() as connection:
        assert (
            connection.scalar(
                sa.select(sessions.c.revoked_at).where(
                    sessions.c.session_id == row["session_id"]
                )
            )
            == setup.clock.now()
        )
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(audit)
                .where(
                    audit.c.event_kind == "LOGOUT",
                    audit.c.session_id == row["session_id"],
                )
            )
            == 1
        )
    before = database_rows(postgres_engine)
    assert browser_post(setup, cookies, "/logout").status_code == 401
    assert database_rows(postgres_engine) == before
    assert len(scenario.calls) == 2
    durable = repr(database_rows(postgres_engine))
    for secret in (
        *cookies.values(),
        *preauth.values(),
        "synthetic-browser-code",
        "synthetic-access-token",
        "synthetic-refresh-token",
        "synthetic-client-secret",
    ):
        assert secret not in durable


@pytest.mark.parametrize("denied", [False, True])
@pytest.mark.parametrize("audit_failure", [False, True])
def test_browser_callback_audit_atomicity_and_consumed_state(
    postgres_engine: Engine,
    browser_scenario: BrowserScenario,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    denied: bool,
    audit_failure: bool,
) -> None:
    scenario, setup = browser_scenario, browser_scenario.setup
    if denied:
        # A verified numeric user with no local authorization, not just a revoked one.
        with postgres_engine.begin() as connection:
            connection.execute(sessions.delete())
            connection.execute(authorization.delete())
    old = setup.created.session_token
    target, cookies = scenario.start(old.reveal())
    before = database_rows(postgres_engine)
    original = PostgresOperatorAuditRepository.append

    def fail(
        self: PostgresOperatorAuditRepository, event: OperatorAuditEventV1
    ) -> None:
        original(self, event)
        original(self, event)

    if audit_failure:
        monkeypatch.setattr(PostgresOperatorAuditRepository, "append", fail)
    response = scenario.callback(target, cookies)
    assert response.status_code == (503 if audit_failure else 403 if denied else 303)
    after = database_rows(postgres_engine)
    assert after["oauth_login_transaction"][0]["status"] == "CONSUMED"
    if audit_failure:
        before.pop("oauth_login_transaction")
        after.pop("oauth_login_transaction")
        assert before == after
    elif denied:
        assert after["operator_session"] == []
        assert (
            len(after["operator_audit_event"])
            == len(before["operator_audit_event"]) + 1
        )
        assert (
            sum(
                event["event_kind"] == "LOGIN_DENIED_NOT_AUTHORIZED"
                for event in after["operator_audit_event"]
            )
            == 1
        )
    if denied or audit_failure:
        assert set(browser_cookies(response)) == {OAUTH_STATE_COOKIE, OAUTH_PKCE_COOKIE}
    if audit_failure and not denied:
        _, authenticator, _ = session_services(postgres_engine, setup.clock)
        assert authenticator.authenticate(old) is not None
    output = response.text + caplog.text + repr(database_rows(postgres_engine))
    for secret in (
        *cookies.values(),
        "synthetic-browser-code",
        "synthetic-access-token",
        "synthetic-client-secret",
    ):
        assert secret not in output
    before_replay = database_rows(postgres_engine)
    assert scenario.callback(target, cookies).status_code == 503
    assert database_rows(postgres_engine) == before_replay
    assert len(scenario.calls) == 2


@pytest.mark.parametrize(
    "case",
    [
        "expired",
        "state_mismatch",
        "pkce_mismatch",
        "missing_cookie",
        "duplicate_cookie",
        "duplicate_pkce",
        "duplicate_code",
        "duplicate_state",
        "oversized_code",
        "oversized_state",
        "malformed_query",
        "replay",
    ],
)
def test_browser_durable_oauth_adversarial_inputs_never_create_extra_session(
    postgres_engine: Engine, browser_scenario: BrowserScenario, case: str
) -> None:
    scenario, setup = browser_scenario, browser_scenario.setup
    target, cookies = scenario.start()
    if case == "expired":
        setup.clock.value += timedelta(seconds=601)
    elif case == "state_mismatch":
        cookies[OAUTH_STATE_COOKIE] = "synthetic-wrong-state"
    elif case == "pkce_mismatch":
        cookies[OAUTH_PKCE_COOKIE] = "synthetic-wrong-verifier"
    elif case == "missing_cookie":
        del cookies[OAUTH_PKCE_COOKIE]
    elif case in {"duplicate_cookie", "duplicate_pkce"}:
        name = OAUTH_STATE_COOKIE if case == "duplicate_cookie" else OAUTH_PKCE_COOKIE
        cookies[name] += f"; {name}={cookies[name]}"
    elif case == "duplicate_code":
        target += "&code=synthetic-browser-code"
    elif case == "duplicate_state":
        target += "&state=" + cookies[OAUTH_STATE_COOKIE]
    elif case == "oversized_code":
        target = target.replace("synthetic-browser-code", "x" * 1025)
    elif case == "oversized_state":
        target = target.replace(cookies[OAUTH_STATE_COOKIE], "x" * 1025)
    elif case == "malformed_query":
        target += "&bad=%ZZ"
    elif case == "replay":
        assert scenario.callback(target, cookies).status_code == 303
    before = database_rows(postgres_engine)
    response = scenario.callback(target, cookies)
    assert response.status_code == (
        503 if case in {"expired", "pkce_mismatch", "replay"} else 400
    )
    assert database_rows(postgres_engine) == before
    assert len(scenario.calls) == (2 if case == "replay" else 0)


def test_browser_reauthentication_rotation_old_csrf_and_revoke_regrant(
    postgres_engine: Engine, browser_scenario: BrowserScenario
) -> None:
    scenario, setup = browser_scenario, browser_scenario.setup
    independent = setup.created.session_token
    first = scenario.login()
    target, preauth = scenario.start(first[SESSION_COOKIE])
    scenario.fail_transport = True
    before_failure = snapshot(postgres_engine)
    assert scenario.callback(target, preauth).status_code == 503
    assert snapshot(postgres_engine) == before_failure
    scenario.fail_transport = False
    second = scenario.login(first[SESSION_COOKIE])
    assert not set(first.values()) & set(second.values())
    _, authenticator, _ = session_services(postgres_engine, setup.clock)
    assert authenticator.authenticate(independent) is not None
    assert authenticator.authenticate(BrowserSecret(first[SESSION_COOKIE])) is None
    assert authenticator.authenticate(BrowserSecret(second[SESSION_COOKIE])) is not None
    before = database_rows(postgres_engine)
    assert (
        browser_post(
            setup, second | {CSRF_COOKIE: first[CSRF_COOKIE]}, setup.path(False)
        ).status_code
        == 403
    )
    assert database_rows(postgres_engine) == before
    service = admin(postgres_engine, setup.clock)
    for transition in (service.revoke, service.grant):
        transition(42)
        before = database_rows(postgres_engine)
        for cookies in (first, second):
            for path in (
                "/",
                "/repositories",
                f"/repositories/{setup.repository_id}",
                f"/repositories/{setup.repository_id}/pulls",
                f"/repositories/{setup.repository_id}/pulls/17",
            ):
                response = web_client(setup.app).get(
                    path, headers=browser_headers(cookies)
                )
                assert (
                    response.status_code == 303
                    and response.headers["location"] == "/login"
                )
            for path in ("/logout", setup.path(False), setup.path(True)):
                assert browser_post(setup, cookies, path).status_code == 401
        assert database_rows(postgres_engine) == before
    fresh = scenario.login(second[SESSION_COOKIE])
    authenticated = authenticator.authenticate(BrowserSecret(fresh[SESSION_COOKIE]))
    assert authenticated is not None and authenticated.authorization_version == 3
    assert authenticator.authenticate(BrowserSecret(second[SESSION_COOKIE])) is None


@pytest.mark.parametrize(
    "case", ["unknown", "deauthorized", "cross_repository", "unknown_pr"]
)
def test_browser_persisted_repository_idor_is_generic_and_read_only(
    postgres_engine: Engine, browser_scenario: BrowserScenario, case: str
) -> None:
    scenario, setup = browser_scenario, browser_scenario.setup
    cookies = scenario.login()
    repository_id = setup.repository_id
    path = f"/repositories/{repository_id}/pulls/17"
    assert (
        web_client(setup.app).get(path, headers=browser_headers(cookies)).status_code
        == 200
    )
    if case == "deauthorized":
        with postgres_engine.begin() as connection:
            connection.execute(
                repository_authorization.update()
                .where(repository_authorization.c.repository_id == repository_id)
                .values(
                    repository_selected=False,
                    capability="REPOSITORY_NOT_SELECTED",
                    authorization_version=2,
                )
            )
    elif case == "unknown":
        repository_id = 999999999999
    elif case == "cross_repository":
        installation = _installation()
        repository_id = _new_repository_id()
        setup.owned_repositories.append(repository_id)
        with PostgresUnitOfWork(postgres_engine) as unit:
            unit.github_authorization.append_installation_observation(installation)
            assert unit.github_authorization.compare_and_swap_repository_authorization(
                expected_authorization_version=0,
                replacement=_authorization(
                    installation, repository_id=repository_id, version=1
                ),
            )
            unit.commit()
    paths = [
        f"/repositories/{repository_id}/pulls/{999 if case == 'unknown_pr' else 17}"
    ]
    if case in {"unknown", "deauthorized"}:
        paths += [
            f"/repositories/{repository_id}",
            f"/repositories/{repository_id}/pulls",
        ]
    before = database_rows(postgres_engine)
    for path in paths:
        response = web_client(setup.app).get(path, headers=browser_headers(cookies))
        assert response.status_code == 404 and response.content == b"Not found"
        assert_browser_headers(response)
    assert database_rows(postgres_engine) == before
    assert len(scenario.calls) == 2


@pytest.mark.parametrize(
    "hostile",
    [
        "<script>alert(1)</script>",
        "<img src=x onerror=alert(1)>",
        "javascript:",
        '"><svg/onload=alert(1)>',
        "&",
        "'",
        '"',
        "<",
        ">",
        "&lt;script&gt;",
    ],
)
def test_browser_hostile_persisted_presentation_values_are_escaped(
    postgres_engine: Engine, browser_scenario: BrowserScenario, hostile: str
) -> None:
    from html.parser import HTMLParser

    class SafeMarkup(HTMLParser):
        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            assert tag not in {"script", "img", "svg"}
            for name, value in attrs:
                assert not name.lower().startswith("on")
                assert value is None or not value.lower().startswith("javascript:")

    setup = browser_scenario.setup
    cookies = browser_scenario.login()
    with postgres_engine.begin() as connection:
        old = dict(
            connection.execute(
                sa.select(canonical_observation)
                .join(
                    current_observation_pointer,
                    current_observation_pointer.c.observation_version_id
                    == canonical_observation.c.observation_version_id,
                )
                .where(
                    current_observation_pointer.c.entity_id
                    == f"{setup.repository_id}:17"
                )
            )
            .mappings()
            .one()
        )
        old["observation_version_id"] = uuid4()
        old["canonical_payload"] = {
            "anchor": {
                "repository_id": setup.repository_id,
                "pull_number": 17,
                "head_sha": "a" * 40,
                "state": hostile,
            }
        }
        connection.execute(canonical_observation.insert().values(**old))
        connection.execute(
            current_observation_pointer.update()
            .where(
                current_observation_pointer.c.entity_id == f"{setup.repository_id}:17"
            )
            .values(
                observation_version_id=old["observation_version_id"], pointer_version=1
            )
        )
    expected = (
        hostile.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&#34;")
        .replace("'", "&#39;")
    )
    before = database_rows(postgres_engine)
    for path in (
        f"/repositories/{setup.repository_id}/pulls",
        f"/repositories/{setup.repository_id}/pulls/17",
    ):
        response = web_client(setup.app).get(path, headers=browser_headers(cookies))
        assert response.status_code == 200 and expected in response.text
        SafeMarkup().feed(response.text)
        assert "script-src 'none'" in response.headers["content-security-policy"]
        assert_browser_headers(response)
    assert database_rows(postgres_engine) == before


@pytest.mark.parametrize(
    "phase", ["authentication", "csrf", "repository_refresh", "pr_refresh", "callback"]
)
def test_browser_failure_surfaces_discard_synthetic_credentials(
    postgres_engine: Engine,
    browser_scenario: BrowserScenario,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    phase: str,
) -> None:
    setup = browser_scenario.setup
    cookies = browser_scenario.login()
    target, preauth = browser_scenario.start(cookies[SESSION_COOKIE])
    secrets = (*SYNTHETIC_FAILURE_CREDENTIALS, *cookies.values(), *preauth.values())
    leaked = " ".join(secrets)

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError(leaked)

    before = database_rows(postgres_engine)
    if phase == "authentication":
        monkeypatch.setattr(
            PostgresOperatorSessionRepository, "get_by_token_digest", fail
        )
        response = web_client(setup.app).get(
            "/repositories", headers=browser_headers(cookies)
        )
        assert response.status_code == 303 and response.headers["location"] == "/login"
    elif phase == "csrf":
        response = web_client(setup.app).post(
            setup.path(False),
            content=b"csrf_token=%FF" + leaked.encode(),
            headers=browser_headers(cookies)
            | {
                "origin": "https://operator.example",
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        assert response.status_code == 403
    else:
        monkeypatch.setattr(PostgresOperatorAuditRepository, "append", fail)
        response = (
            browser_scenario.callback(target, preauth)
            if phase == "callback"
            else browser_post(setup, cookies, setup.path(phase == "pr_refresh"))
        )
        assert response.status_code == 503
    after = database_rows(postgres_engine)
    if phase == "callback":
        before.pop("oauth_login_transaction")
        transactions = after.pop("oauth_login_transaction")
        assert all(row["status"] == "CONSUMED" for row in transactions)
    assert before == after
    diagnostics = ""
    if phase in {"repository_refresh", "pr_refresh"}:
        proof = csrf_proof(
            BrowserSecret(cookies[SESSION_COOKIE]),
            BrowserSecret(cookies[CSRF_COOKIE]),
            BrowserSecret(cookies[CSRF_COOKIE]),
        )
        with pytest.raises(ProtectedPostError) as caught:
            setup.service.refresh(
                proof, setup.repository_id, 17 if phase == "pr_refresh" else None
            )
        assert caught.value.__context__ is None and caught.value.__cause__ is None
        diagnostics = str(caught.getrepr(style="long", showlocals=False))
    surfaced = (
        response.text + repr(response.headers) + caplog.text + repr(after) + diagnostics
    )
    for secret in secrets:
        assert secret not in surfaced
