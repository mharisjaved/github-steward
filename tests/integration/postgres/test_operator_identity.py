"""GS-I8 identity persistence, local administration, and atomicity on PostgreSQL."""

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Barrier
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError
from tests.postgres_safety import operator_audit_truncate_allowed

from github_steward import cli
from github_steward.adapters.postgres.metadata import (
    oauth_login_transaction as oauth,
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
)
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.application.operator_admin import OperatorAdminService
from github_steward.domain.operator_identity import (
    OAuthLoginTransactionV1,
    OAuthTransactionStatus,
    OperatorAuditEventV1,
    OperatorAuditKind,
    OperatorAuditResult,
    OperatorAuthorizationStatus,
    OperatorAuthorizationV1,
    OperatorCapability,
    OperatorSessionV1,
)

NOW = datetime(2026, 9, 8, tzinfo=UTC)
AUTH = OperatorAuthorizationV1(
    42,
    OperatorCapability.READ_ONLY_OPERATOR,
    OperatorAuthorizationStatus.ACTIVE,
    1,
    NOW,
    None,
    NOW,
)


class FixedClock:
    def now(self) -> datetime:
        return NOW


def _service(engine: Engine) -> OperatorAdminService:
    return OperatorAdminService(
        unit_of_work_factory=lambda: PostgresUnitOfWork(engine), clock=FixedClock()
    )


def _oauth() -> OAuthLoginTransactionV1:
    return OAuthLoginTransactionV1(
        uuid4(),
        sha256(uuid4().bytes).hexdigest(),
        "b" * 64,
        OAuthTransactionStatus.PENDING,
        NOW,
        NOW + timedelta(seconds=600),
    )


def _session(identifier: int = 1) -> OperatorSessionV1:
    return OperatorSessionV1(
        UUID(int=identifier),
        sha256(str(identifier).encode()).hexdigest(),
        42,
        1,
        "d" * 64,
        NOW,
        NOW,
        NOW + timedelta(minutes=30),
        NOW + timedelta(hours=8),
        None,
        1,
    )


@pytest.fixture(autouse=True)
def identity_tables(postgres_engine: Engine) -> Iterator[None]:
    # Only the established harness's disposable database is used.
    with (
        postgres_engine.begin() as connection,
        operator_audit_truncate_allowed(connection),
    ):
        connection.exec_driver_sql(
            "TRUNCATE oauth_login_transaction, operator_session, operator_authorization, operator_audit_event"
        )
    yield


def _audit_count(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.scalar(sa.select(sa.func.count()).select_from(audit)) or 0
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"state_digest": "raw-state"},
        {"pkce_verifier_digest": "g" * 64},
        {"expires_at": NOW},
        {"expires_at": NOW - timedelta(seconds=1)},
        {"expires_at": NOW + timedelta(seconds=601)},
        {"status": "UNKNOWN"},
        {"consumed_at": NOW},
        {"status": "CONSUMED"},
    ],
)
def test_oauth_constraints(postgres_engine: Engine, changes: dict[str, Any]) -> None:
    with pytest.raises(IntegrityError), postgres_engine.begin() as connection:
        connection.execute(oauth.insert().values(**(asdict(_oauth()) | changes)))


@pytest.mark.parametrize(
    "changes",
    [
        {"github_user_id": 0},
        {"github_user_id": -1},
        {"version": 0},
        {"capability": "ADMIN"},
        {"status": "UNKNOWN"},
        {"revoked_at": NOW},
        {"status": "REVOKED"},
    ],
)
def test_authorization_constraints(
    postgres_engine: Engine, changes: dict[str, Any]
) -> None:
    with pytest.raises(IntegrityError), postgres_engine.begin() as connection:
        connection.execute(authorization.insert().values(**(asdict(AUTH) | changes)))


@pytest.mark.parametrize(
    "changes",
    [
        {"authorization_version": 0},
        {"version": 0},
        {"github_user_id": 99},
        {"session_token_digest": "raw-token"},
        {"csrf_token_digest": "raw-csrf"},
        {"idle_expires_at": NOW - timedelta(seconds=1)},
        {"absolute_expires_at": NOW - timedelta(seconds=1)},
        {"absolute_expires_at": NOW + timedelta(seconds=1)},
    ],
)
def test_session_constraints(postgres_engine: Engine, changes: dict[str, Any]) -> None:
    _service(postgres_engine).grant(42)
    with pytest.raises(IntegrityError), postgres_engine.begin() as connection:
        connection.execute(sessions.insert().values(**(asdict(_session()) | changes)))


def test_digest_uniqueness(postgres_engine: Engine) -> None:
    _service(postgres_engine).grant(42)
    transaction = _oauth()
    with PostgresUnitOfWork(postgres_engine) as unit:
        unit.oauth_transactions.insert(transaction)
        unit.operator_sessions.create(_session())
        unit.commit()
    with pytest.raises(IntegrityError), PostgresUnitOfWork(postgres_engine) as unit:
        unit.oauth_transactions.insert(
            replace(transaction, oauth_transaction_id=uuid4())
        )
    with pytest.raises(IntegrityError), PostgresUnitOfWork(postgres_engine) as unit:
        unit.operator_sessions.create(replace(_session(), session_id=uuid4()))


def test_session_catalog_and_persisted_row_contain_digests_only(
    postgres_engine: Engine,
) -> None:
    _service(postgres_engine).grant(42)
    expected = _session()
    with PostgresUnitOfWork(postgres_engine) as unit:
        unit.operator_sessions.create(expected)
        unit.commit()
    inspector = sa.inspect(postgres_engine)
    column_names = {
        column["name"] for column in inspector.get_columns("operator_session")
    }
    assert column_names == set(asdict(expected))
    assert not column_names & {
        "session_token",
        "raw_session_token",
        "csrf_token",
        "raw_csrf_token",
    }
    with postgres_engine.connect() as connection:
        persisted = dict(connection.execute(sa.select(sessions)).mappings().one())
    assert persisted["session_token_digest"] == expected.session_token_digest
    assert persisted["csrf_token_digest"] == expected.csrf_token_digest


@pytest.mark.parametrize(
    "operation",
    [
        "UPDATE operator_audit_event SET result = result",
        "DELETE FROM operator_audit_event",
    ],
)
def test_audit_mutations_fail_even_with_no_matching_rows(
    postgres_engine: Engine, operation: str
) -> None:
    with (
        pytest.raises(DBAPIError, match="append-only"),
        postgres_engine.begin() as connection,
    ):
        connection.exec_driver_sql(operation)
    _service(postgres_engine).grant(42)
    with (
        pytest.raises(DBAPIError, match="append-only"),
        postgres_engine.begin() as connection,
    ):
        connection.exec_driver_sql(operation)
    assert _audit_count(postgres_engine) == 1


def test_grant_revoke_regrant_and_old_session_version(postgres_engine: Engine) -> None:
    service = _service(postgres_engine)
    granted = service.grant(42)
    assert granted == AUTH
    assert service.grant(42) == granted
    assert _audit_count(postgres_engine) == 1
    with PostgresUnitOfWork(postgres_engine) as unit:
        unit.operator_authorizations.lock(42)
        for identifier in (3, 1, 2):
            unit.operator_sessions.create(_session(identifier))
        unit.commit()
    revoked = service.revoke(42)
    assert revoked is not None
    assert (revoked.status, revoked.version, revoked.revoked_at) == (
        OperatorAuthorizationStatus.REVOKED,
        2,
        NOW,
    )
    assert service.revoke(42) == revoked
    assert service.revoke(999) is None
    assert _audit_count(postgres_engine) == 2
    regranted = service.grant(42)
    assert (regranted.status, regranted.version, regranted.revoked_at) == (
        OperatorAuthorizationStatus.ACTIVE,
        3,
        None,
    )
    assert service.grant(42) == regranted
    assert _audit_count(postgres_engine) == 3
    with PostgresUnitOfWork(postgres_engine) as unit:
        assert unit.operator_sessions.list_active(42) == ()
        for identifier in (1, 2, 3):
            old = unit.operator_sessions.get_by_token_digest(
                _session(identifier).session_token_digest
            )
            assert old is not None
            assert old.revoked_at == NOW and old.version == 2
            assert old.authorization_version == 1 != regranted.version
    with postgres_engine.connect() as connection:
        assert set(
            connection.execute(
                sa.select(audit.c.event_kind, audit.c.authorization_version)
            ).tuples()
        ) == {("OPERATOR_GRANTED", 1), ("OPERATOR_REVOKED", 2), ("OPERATOR_GRANTED", 3)}


@pytest.mark.parametrize("operation", ["grant", "regrant", "revoke"])
def test_audit_failure_rolls_back_all_mutations(
    postgres_engine: Engine, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    service = _service(postgres_engine)
    if operation != "grant":
        service.grant(42)
        with PostgresUnitOfWork(postgres_engine) as unit:
            unit.operator_sessions.create(_session())
            unit.operator_sessions.create(_session(2))
            unit.commit()
        if operation == "regrant":
            service.revoke(42)
    with PostgresUnitOfWork(postgres_engine) as unit:
        before = unit.operator_authorizations.get(42)
        before_sessions = unit.operator_sessions.list_active(42)
    audit_count = _audit_count(postgres_engine)
    append = PostgresOperatorAuditRepository.append

    def fail(
        self: PostgresOperatorAuditRepository, event: OperatorAuditEventV1
    ) -> None:
        # Fail an actual INSERT in PostgreSQL after the valid append. Both the
        # appended audit and all earlier identity writes must roll back.
        append(self, event)
        append(self, event)

    monkeypatch.setattr(PostgresOperatorAuditRepository, "append", fail)
    with pytest.raises(IntegrityError):
        service.revoke(42) if operation == "revoke" else service.grant(42)
    with PostgresUnitOfWork(postgres_engine) as unit:
        assert unit.operator_authorizations.get(42) == before
        assert unit.operator_sessions.list_active(42) == before_sessions
    assert _audit_count(postgres_engine) == audit_count


def test_oauth_consumption_and_bounded_cleanup(postgres_engine: Engine) -> None:
    first, second, third = _oauth(), _oauth(), _oauth()
    with PostgresUnitOfWork(postgres_engine) as unit:
        for item in (first, second, third):
            unit.oauth_transactions.insert(item)
        assert unit.oauth_transactions.count_pending(now=NOW) == 3
        assert (
            unit.oauth_transactions.get_by_state_digest(first.state_digest, lock=True)
            == first
        )
        assert unit.oauth_transactions.mark_consumed(
            first.oauth_transaction_id, now=NOW
        )
        assert not unit.oauth_transactions.mark_consumed(
            first.oauth_transaction_id, now=NOW
        )
        consumed = unit.oauth_transactions.get_by_state_digest(first.state_digest)
        assert consumed == replace(
            first, status=OAuthTransactionStatus.CONSUMED, consumed_at=NOW
        )
        assert unit.oauth_transactions.count_pending(now=NOW) == 2
        assert unit.oauth_transactions.cleanup(now=NOW, limit=1) == 0
        expiry = NOW + timedelta(seconds=600, microseconds=1)
        assert not unit.oauth_transactions.mark_consumed(
            second.oauth_transaction_id, now=expiry
        )
        assert unit.oauth_transactions.count_pending(now=expiry) == 0
        assert unit.oauth_transactions.cleanup(now=expiry, limit=2) == 2
        assert unit.oauth_transactions.cleanup(now=expiry, limit=2) == 0
        assert (
            unit.oauth_transactions.cleanup(now=NOW + timedelta(seconds=3601), limit=2)
            == 1
        )
        assert unit.oauth_transactions.get_by_state_digest("f" * 64) is None
        with pytest.raises(ValueError):
            unit.oauth_transactions.cleanup(now=expiry, limit=0)


def test_session_order_revocation_cleanup_and_shared_transaction(
    postgres_engine: Engine,
) -> None:
    _service(postgres_engine).grant(42)
    with PostgresUnitOfWork(postgres_engine) as unit:
        unit.operator_authorizations.lock(42)
        for identifier in (3, 1, 2):
            unit.operator_sessions.create(_session(identifier))
        locked = unit.operator_sessions.list_active(42, lock=True)
        assert [item.session_id.int for item in locked] == [1, 2, 3]
        assert (
            unit.operator_sessions.get_by_token_digest(
                _session().session_token_digest, lock=True
            )
            == _session()
        )
        assert unit.operator_sessions.revoke(UUID(int=1), now=NOW)
        assert not unit.operator_sessions.revoke(UUID(int=1), now=NOW)
        assert (
            unit.operator_sessions.cleanup(now=NOW, limit=1, retention_seconds=1) == 0
        )
        assert (
            unit.operator_sessions.cleanup(
                now=NOW + timedelta(seconds=2), limit=1, retention_seconds=1
            )
            == 1
        )
        assert (
            unit.operator_sessions.cleanup(
                now=NOW + timedelta(hours=1), limit=1, retention_seconds=1
            )
            == 1
        )
        with pytest.raises(ValueError):
            unit.operator_sessions.cleanup(now=NOW, limit=1001, retention_seconds=1)
        connections = [
            getattr(unit, name)._connection
            for name in (
                "operator_authorizations",
                "operator_sessions",
                "oauth_transactions",
                "operator_audits",
                "github_authorization",
                "refresh_scheduler",
            )
        ]
        assert all(connection is connections[0] for connection in connections)
        assert connections[0].get_isolation_level() == "READ COMMITTED"
        assert connections[0].get_transaction() is not None
    # No commit: inserts, revocations and cleanup all roll back.
    with PostgresUnitOfWork(postgres_engine) as unit:
        assert unit.operator_sessions.list_active(42) == ()


def test_authorization_and_session_locks_block_competing_writes(
    postgres_engine: Engine,
) -> None:
    _service(postgres_engine).grant(42)
    with PostgresUnitOfWork(postgres_engine) as unit:
        unit.operator_sessions.create(_session())
        unit.commit()
    with PostgresUnitOfWork(postgres_engine) as owner:
        owner.operator_authorizations.lock(42)
        owner.operator_sessions.list_active(42, lock=True)
        for statement in (
            authorization.update().values(updated_at=NOW),
            sessions.update().values(last_seen_at=NOW),
        ):
            with (
                pytest.raises(DBAPIError, match="lock timeout"),
                postgres_engine.begin() as contender,
            ):
                contender.exec_driver_sql("SET LOCAL lock_timeout = '100ms'")
                contender.execute(statement)


def test_concurrent_first_grants_produce_one_version_and_audit(
    postgres_engine: Engine,
) -> None:
    barrier = Barrier(3)

    def grant(_: int) -> OperatorAuthorizationV1:
        barrier.wait(timeout=5)
        return _service(postgres_engine).grant(42)

    with ThreadPoolExecutor(max_workers=3) as executor:
        results = list(executor.map(grant, range(3)))
    assert results == [AUTH] * 3
    assert _audit_count(postgres_engine) == 1


def test_cli_grant_revoke_list_without_github_transport(
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_STEWARD_DATABASE_URL", postgres_database_url)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("operator administration must never use GitHub transport")

    monkeypatch.setattr(cli, "PublicGitHubRestClient", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    for action, status, version in (
        ("grant", "ACTIVE", 1),
        ("grant", "ACTIVE", 1),
        ("revoke", "REVOKED", 2),
    ):
        assert cli.main(["operator", action, "--github-user-id", "42"]) == 0
        captured = capsys.readouterr()
        facts = json.loads(captured.out)["operator"]
        assert (facts["github_user_id"], facts["status"], facts["version"]) == (
            42,
            status,
            version,
        )
        assert captured.err == ""
    assert cli.main(["operator", "list"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert len(output["operators"]) == 1
    assert set(output["operators"][0]) == {
        "github_user_id",
        "capability",
        "status",
        "version",
        "granted_at",
        "revoked_at",
        "updated_at",
    }


@pytest.mark.parametrize("kind", list(OperatorAuditKind))
def test_audit_kind_roundtrip(postgres_engine: Engine, kind: OperatorAuditKind) -> None:
    event = OperatorAuditEventV1(
        uuid4(),
        kind,
        NOW,
        OperatorAuditResult.SUCCEEDED,
        github_user_id=42,
        session_id=uuid4(),
        repository_id=7,
        pull_number=1,
        authorization_version=3,
    )
    with PostgresUnitOfWork(postgres_engine) as unit:
        unit.operator_audits.append(event)
        unit.commit()
    with postgres_engine.connect() as connection:
        assert dict(connection.execute(sa.select(audit)).mappings().one()) == asdict(
            event
        )
