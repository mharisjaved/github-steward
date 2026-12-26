"""Real PostgreSQL 16 locks and commits, with function-isolated OAuth tables."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from tests.unit.oauth_fakes import FakeOAuthTransport

from github_steward.adapters.github.oauth import (
    GitHubOAuthConfiguration,
    GitHubOAuthHttpAdapter,
)
from github_steward.adapters.postgres.metadata import oauth_login_transaction as oauth
from github_steward.adapters.postgres.metadata import (
    operator_audit_event,
    operator_authorization,
    operator_session,
)
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.application.oauth_login import (
    OAuthLoginService,
    OAuthTransactionPolicy,
)
from github_steward.application.oauth_security import secret_digest
from github_steward.domain.operator_identity import OAuthTransactionStatus
from github_steward.ports.github_oauth import (
    GitHubOAuthTransport,
    OAuthError,
    OAuthFailure,
    OAuthSecret,
)

NOW = datetime(2026, 9, 8, tzinfo=UTC)
CODE = OAuthSecret("synthetic-oauth-code")


@dataclass
class ServerClock:
    value: datetime = NOW

    def now(self) -> datetime:
        return self.value


@pytest.fixture
def oauth_engine(postgres_engine: Engine) -> Iterator[Engine]:
    # Each case owns its schema, inside the established disposable database.
    # No dependence on another file's committed rows or test execution order.
    schema = "oauth_case_" + uuid4().hex
    with postgres_engine.begin() as connection:
        assert (
            int(connection.scalar(sa.text("SHOW server_version_num")) or 0) // 10000
            == 16
        )
        connection.execute(sa.schema.CreateSchema(schema))
    engine = postgres_engine.execution_options(schema_translate_map={None: schema})
    try:
        with engine.begin() as connection:
            oauth.create(connection)
        yield engine
    finally:
        with postgres_engine.begin() as connection:
            connection.execute(sa.schema.DropSchema(schema, cascade=True))


def service(
    engine: Engine,
    *,
    clock: ServerClock | None = None,
    transport: GitHubOAuthTransport | None = None,
    policy: OAuthTransactionPolicy | None = None,
) -> OAuthLoginService:
    return OAuthLoginService(
        unit_of_work_factory=lambda: PostgresUnitOfWork(engine),
        clock=clock if clock is not None else ServerClock(),
        transport=transport if transport is not None else FakeOAuthTransport(),
        policy=policy,
    )


def test_persisted_rows_are_digest_only(oauth_engine: Engine) -> None:
    fake = FakeOAuthTransport()
    app = service(oauth_engine, transport=fake)
    start = app.start()
    identity = app.resolve_callback(
        state=start.state, verifier=start.verifier, code=CODE
    )
    with oauth_engine.connect() as connection:
        row = dict(connection.execute(sa.select(oauth)).mappings().one())
    assert row["state_digest"] == secret_digest(start.state)
    assert row["pkce_verifier_digest"] == secret_digest(start.verifier)
    assert row["status"] == "CONSUMED" and row["consumed_at"] == NOW
    assert set(row) == {
        "oauth_transaction_id",
        "state_digest",
        "pkce_verifier_digest",
        "status",
        "created_at",
        "expires_at",
        "consumed_at",
    }
    persisted = repr(row)
    for secret in (
        start.state.reveal(),
        start.verifier.reveal(),
        CODE.reveal(),
        "synthetic-access-token",
        "synthetic-refresh-token",
    ):
        assert secret not in persisted
    assert asdict(identity) == {
        "github_user_id": 42,
        "login_snapshot": "synthetic-login",
    }
    assert fake.exchange_calls == fake.user_calls == 1


def test_http_identity_resolution_never_persists_any_oauth_credential(
    oauth_engine: Engine,
) -> None:
    tables = (operator_authorization, operator_session, operator_audit_event)
    with oauth_engine.begin() as connection:
        for table in tables:
            table.create(connection)
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        body = (
            b'{"access_token":"synthetic-access-token","token_type":"bearer",'
            b'"refresh_token":"synthetic-refresh-token"}'
            if request.method == "POST"
            else b'{"id":42,"login":"synthetic-login","type":"User"}'
        )
        return httpx.Response(200, stream=httpx.ByteStream(body))

    adapter = GitHubOAuthHttpAdapter(
        GitHubOAuthConfiguration(
            "synthetic-client-id",
            OAuthSecret("synthetic-client-secret"),
            "https://operator.example/auth/github/callback",
        ),
        transport_factory=lambda: httpx.MockTransport(handle),
    )
    app = service(oauth_engine, transport=adapter)
    start = app.start()
    identity = app.resolve_callback(
        state=start.state, verifier=start.verifier, code=CODE
    )
    assert identity.github_user_id == 42
    assert calls == ["/login/oauth/access_token", "/user"]
    with oauth_engine.connect() as connection:
        for table in tables:
            assert connection.scalar(sa.select(sa.func.count()).select_from(table)) == 0
        persisted = repr(connection.execute(sa.select(oauth)).mappings().all())
    for raw in (
        start.state.reveal(),
        start.verifier.reveal(),
        CODE.reveal(),
        "synthetic-access-token",
        "synthetic-refresh-token",
        "synthetic-client-secret",
    ):
        assert raw not in persisted


@pytest.mark.parametrize("reason", ["expired", "verifier", "unknown", "consumed"])
def test_invalid_transactions_fail_without_cleanup_or_exchange(
    oauth_engine: Engine,
    reason: str,
) -> None:
    clock, fake = ServerClock(), FakeOAuthTransport()
    app = service(oauth_engine, clock=clock, transport=fake)
    start = app.start()
    state, verifier = start.state, start.verifier
    if reason == "expired":
        # DB expiry is authoritative even though the caller retains both secrets.
        with oauth_engine.begin() as connection:
            connection.execute(
                oauth.update().values(expires_at=NOW + timedelta(seconds=1))
            )
        clock.value += timedelta(seconds=2)
    elif reason == "verifier":
        verifier = OAuthSecret("synthetic-wrong-verifier")
    elif reason == "unknown":
        state = OAuthSecret("synthetic-unknown-state")
    else:
        app.consume(state=state, verifier=verifier)
        # Crash-equivalent: durable consume succeeded, no exchange ever ran.
        app = service(oauth_engine, clock=clock, transport=fake)
    with pytest.raises(OAuthError) as caught:
        app.resolve_callback(state=state, verifier=verifier, code=CODE)
    assert caught.value.outcome is OAuthFailure.INVALID_TRANSACTION
    assert fake.exchange_calls == fake.user_calls == 0
    with oauth_engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(oauth)) == 1


def test_exact_expiry_boundary_is_inclusive(oauth_engine: Engine) -> None:
    clock = ServerClock()
    app = service(oauth_engine, clock=clock)
    start = app.start()
    clock.value += timedelta(seconds=600)
    with PostgresUnitOfWork(oauth_engine) as unit:
        assert unit.oauth_transactions.cleanup(now=clock.now(), limit=256) == 0
        assert unit.oauth_transactions.count_pending(now=clock.now()) == 1
    app.consume(state=start.state, verifier=start.verifier)


def test_two_concurrent_callbacks_only_one_durable_exchange_eligibility(
    oauth_engine: Engine,
) -> None:
    start = service(oauth_engine).start()

    def assert_committed() -> None:
        # Another connection must see CONSUMED before any exchange starts.
        with oauth_engine.connect() as connection:
            assert connection.scalar(sa.select(oauth.c.status)) == "CONSUMED"

    fake = FakeOAuthTransport(on_exchange=assert_committed)
    gate = Barrier(2)

    def race() -> str:
        gate.wait(timeout=5)
        try:
            service(oauth_engine, transport=fake).resolve_callback(
                state=start.state,
                verifier=start.verifier,
                code=CODE,
            )
            return "success"
        except OAuthError as exc:
            return exc.outcome.value

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: race(), range(2)))
    assert sorted(results) == ["invalid_oauth_transaction", "success"]
    assert fake.exchange_calls == fake.user_calls == 1
    with oauth_engine.connect() as connection:
        assert connection.scalar(sa.select(oauth.c.status)) == "CONSUMED"


def test_abandoned_logins_cannot_block_a_new_login(oauth_engine: Engine) -> None:
    clock = ServerClock()
    policy = OAuthTransactionPolicy(maximum_pending=3)
    app = service(oauth_engine, clock=clock, policy=policy)
    abandoned = []
    for _ in range(3):
        abandoned.append(app.start())
        clock.value += timedelta(seconds=1)

    wanted = app.start()
    identity = app.resolve_callback(
        state=wanted.state, verifier=wanted.verifier, code=CODE
    )
    assert identity.github_user_id == 42

    # Only the oldest was dropped; the two newer ones still work.
    for index, start in enumerate(abandoned):
        if index == 0:
            with pytest.raises(OAuthError) as error:
                app.consume(state=start.state, verifier=start.verifier)
            assert error.value.outcome is OAuthFailure.INVALID_TRANSACTION
        else:
            app.consume(state=start.state, verifier=start.verifier)


def test_logins_being_completed_are_not_dropped(oauth_engine: Engine) -> None:
    policy = OAuthTransactionPolicy(maximum_pending=1)
    app = service(oauth_engine, policy=policy)
    completing = app.start()
    with PostgresUnitOfWork(oauth_engine) as unit:
        assert unit.oauth_transactions.get_by_state_digest(
            secret_digest(completing.state), lock=True
        )
        with pytest.raises(OAuthError) as error:
            app.start()
        assert error.value.outcome is OAuthFailure.CAPACITY_EXHAUSTED
    app.consume(state=completing.state, verifier=completing.verifier)


def test_concurrent_capacity_is_serialized(oauth_engine: Engine) -> None:
    maximum, contenders = 3, 12
    policy = OAuthTransactionPolicy(maximum_pending=maximum)
    gate = Barrier(contenders)

    def race() -> str:
        gate.wait(timeout=10)
        try:
            service(oauth_engine, policy=policy).start()
            return "success"
        except OAuthError as exc:
            return exc.outcome.value

    with ThreadPoolExecutor(max_workers=contenders) as pool:
        results = list(pool.map(lambda _: race(), range(contenders)))
    assert results == ["success"] * contenders
    with oauth_engine.connect() as connection:
        count = connection.scalar(
            sa.select(sa.func.count())
            .select_from(oauth)
            .where(oauth.c.status == "PENDING")
        )
    assert count == maximum


def test_cleanup_is_bounded_and_respects_consumed_retention(
    oauth_engine: Engine,
) -> None:
    app = service(oauth_engine)
    seed = app.start()
    with PostgresUnitOfWork(oauth_engine) as unit:
        template = unit.oauth_transactions.get_by_state_digest(
            secret_digest(seed.state)
        )
        assert template is not None
        old = NOW - timedelta(seconds=4000)
        for number in range(9):
            consumed = number >= 5
            unit.oauth_transactions.insert(
                replace(
                    template,
                    oauth_transaction_id=uuid4(),
                    state_digest=f"{number:064x}",
                    created_at=old,
                    expires_at=old + timedelta(seconds=600),
                    status=OAuthTransactionStatus.CONSUMED
                    if consumed
                    else OAuthTransactionStatus.PENDING,
                    consumed_at=old if consumed else None,
                )
            )
        unit.oauth_transactions.mark_consumed(template.oauth_transaction_id, now=NOW)
        unit.commit()
    for expected in (3, 3, 3, 0):
        with PostgresUnitOfWork(oauth_engine) as unit:
            before = unit.oauth_transactions.get_by_state_digest(
                secret_digest(seed.state)
            )
            assert (
                before is not None and before.status is OAuthTransactionStatus.CONSUMED
            )
            assert unit.oauth_transactions.cleanup(now=NOW, limit=3) == expected
            unit.commit()
    with pytest.raises(OAuthError, match="invalid_oauth_transaction"):
        app.consume(state=seed.state, verifier=seed.verifier)
    with PostgresUnitOfWork(oauth_engine) as unit:
        assert (
            unit.oauth_transactions.cleanup(now=NOW + timedelta(seconds=3600), limit=3)
            == 0
        )
        assert (
            unit.oauth_transactions.cleanup(now=NOW + timedelta(seconds=3601), limit=3)
            == 1
        )
        unit.commit()
    with pytest.raises(OAuthError, match="invalid_oauth_transaction"):
        app.consume(state=seed.state, verifier=seed.verifier)


@pytest.mark.parametrize("stage", ["exchange", "user"])
def test_transport_failure_never_resurrects_consumed_state(
    oauth_engine: Engine,
    stage: str,
) -> None:
    fake = FakeOAuthTransport(fail_at=stage)
    app = service(oauth_engine, transport=fake)
    start = app.start()
    with pytest.raises(OAuthError):
        app.resolve_callback(state=start.state, verifier=start.verifier, code=CODE)
    with pytest.raises(OAuthError, match="invalid_oauth_transaction"):
        app.resolve_callback(state=start.state, verifier=start.verifier, code=CODE)
    assert fake.exchange_calls == 1
    assert fake.user_calls == (1 if stage == "user" else 0)
