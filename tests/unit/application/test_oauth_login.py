"""Cryptography, application ordering and redacted error contracts."""

import base64
import hashlib
import pickle
import secrets
import traceback
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from tests.unit.oauth_fakes import FakeOAuthTransport

from github_steward.application.oauth_login import (
    OAuthLoginService,
    OAuthTransactionPolicy,
)
from github_steward.application.oauth_security import (
    generate_secret,
    pkce_challenge,
    secret_digest,
)
from github_steward.domain.operator_identity import (
    OAuthLoginTransactionV1,
    OAuthTransactionStatus,
)
from github_steward.ports.github_oauth import OAuthError, OAuthFailure, OAuthSecret
from github_steward.ports.operator_identity import OperatorIdentityUnitOfWork

NOW = datetime(2026, 9, 8, tzinfo=UTC)
STATE = OAuthSecret("synthetic-state")
VERIFIER = OAuthSecret("synthetic-verifier")
CODE = OAuthSecret("synthetic-oauth-code")


class FixedClock:
    def now(self) -> datetime:
        return NOW


def _setup() -> tuple[OAuthLoginService, MagicMock, FakeOAuthTransport]:
    unit = MagicMock()
    unit.__enter__.return_value = unit
    unit.oauth_transactions.count_pending.return_value = 0
    unit.oauth_transactions.get_by_state_digest.return_value = OAuthLoginTransactionV1(
        uuid4(),
        secret_digest(STATE),
        secret_digest(VERIFIER),
        OAuthTransactionStatus.PENDING,
        NOW,
        NOW + timedelta(seconds=600),
    )
    unit.oauth_transactions.mark_consumed.return_value = True
    fake = FakeOAuthTransport(on_exchange=lambda: unit.commit.assert_called_once())
    service = OAuthLoginService(
        unit_of_work_factory=lambda: cast(OperatorIdentityUnitOfWork, unit),
        clock=FixedClock(),
        transport=fake,
    )
    return service, unit, fake


def test_csprng_uses_256_bits_for_state_and_verifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sizes: list[int | None] = []
    original = secrets.token_bytes

    def record(nbytes: int | None = None) -> bytes:
        sizes.append(nbytes)
        return original(nbytes)

    monkeypatch.setattr(secrets, "token_bytes", record)
    service, unit, _ = _setup()
    attempts = [service.start() for _ in range(32)]
    assert sizes == [32] * 64
    assert len({a.state.reveal() for a in attempts}) == 32
    assert len({a.verifier.reveal() for a in attempts}) == 32
    for result in attempts:
        for value in (result.state, result.verifier):
            raw = value.reveal()
            assert len(raw) == 43 and "=" not in raw
            assert len(base64.urlsafe_b64decode(raw + "=")) == 32
            assert set(raw) <= set(
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
            )
            assert raw not in repr(result) and raw not in str(result)
        assert result.code_challenge_method == "S256"
    persisted = unit.oauth_transactions.insert.call_args.args[0]
    assert persisted.state_digest == secret_digest(attempts[-1].state)
    assert persisted.pkce_verifier_digest == secret_digest(attempts[-1].verifier)
    assert attempts[-1].state.reveal() not in repr(asdict(persisted))


def test_rfc7636_appendix_b_exact_s256() -> None:
    verifier = OAuthSecret("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
    assert pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert (
        secret_digest(verifier)
        == hashlib.sha256(verifier.reveal().encode("ascii")).hexdigest()
    )


def test_secret_redacts_and_rejects_serialization() -> None:
    value = generate_secret()
    assert value.reveal() not in str(value) + repr(value)
    with pytest.raises(TypeError, match="cannot be serialized"):
        pickle.dumps(value)
    for raw in ("non-ascii-\u2603", "x" * 1025):
        with pytest.raises(OAuthError, match="invalid_oauth_transaction") as error:
            secret_digest(OAuthSecret(raw))
        assert error.value.__context__ is None


def test_start_order_and_defaults() -> None:
    service, unit, _ = _setup()
    service.start()
    names = [call[0] for call in unit.mock_calls]
    assert names == [
        "__enter__",
        "oauth_transactions.serialize_capacity",
        "oauth_transactions.cleanup",
        "oauth_transactions.count_pending",
        "oauth_transactions.insert",
        "commit",
        "__exit__",
    ]
    unit.oauth_transactions.cleanup.assert_called_once_with(
        now=NOW, limit=256, consumed_retention_seconds=3600
    )
    assert OAuthTransactionPolicy().maximum_pending == 1024
    transaction = unit.oauth_transactions.insert.call_args.args[0]
    assert transaction.expires_at == NOW + timedelta(seconds=600)


def test_full_capacity_drops_the_oldest_pending_login_and_admits_the_new_one() -> None:
    service, unit, _ = _setup()
    unit.oauth_transactions.count_pending.return_value = 1024
    unit.oauth_transactions.evict_oldest_pending.return_value = 1
    service.start()
    unit.oauth_transactions.evict_oldest_pending.assert_called_once_with(
        now=NOW, limit=1
    )
    unit.oauth_transactions.insert.assert_called_once()
    unit.commit.assert_called_once()


def test_capacity_failure_is_typed_and_keeps_cleanup() -> None:
    service, unit, _ = _setup()
    unit.oauth_transactions.count_pending.return_value = 1024
    unit.oauth_transactions.evict_oldest_pending.return_value = 0
    with pytest.raises(OAuthError) as error:
        service.start()
    assert error.value.outcome is OAuthFailure.CAPACITY_EXHAUSTED
    unit.oauth_transactions.insert.assert_not_called()
    unit.commit.assert_called_once()


def test_exchange_follows_durable_commit_and_returns_only_identity() -> None:
    service, unit, fake = _setup()
    identity = service.resolve_callback(state=STATE, verifier=VERIFIER, code=CODE)
    assert asdict(identity) == {
        "github_user_id": 42,
        "login_snapshot": "synthetic-login",
    }
    assert fake.exchange_calls == fake.user_calls == 1
    unit.oauth_transactions.get_by_state_digest.assert_called_once_with(
        secret_digest(STATE), lock=True
    )


@pytest.mark.parametrize("stage", ["commit", "lock", "transport"])
def test_failure_boundaries_have_no_secret_exception_chain_or_logs(
    stage: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, unit, fake = _setup()
    leaked = " ".join(
        [
            "synthetic-access-token",
            CODE.reveal(),
            STATE.reveal(),
            VERIFIER.reveal(),
            "synthetic-client-secret",
            "Authorization: Bearer",
        ]
    )
    error = RuntimeError(leaked)
    if stage == "commit":
        unit.commit.side_effect = error
    elif stage == "lock":
        unit.oauth_transactions.get_by_state_digest.side_effect = error
    else:

        def fail() -> None:
            raise error

        fake._on_exchange = fail
    with pytest.raises(OAuthError) as caught:
        service.resolve_callback(state=STATE, verifier=VERIFIER, code=CODE)
    output = "".join(traceback.format_exception(caught.value)) + caplog.text
    for secret in leaked.split():
        assert secret not in output
    assert caught.value.__context__ is None
    if stage != "transport":
        assert fake.exchange_calls == 0


@pytest.mark.parametrize(
    "values",
    [
        {"ttl_seconds": 601},
        {"ttl_seconds": 0},
        {"maximum_pending": 0},
        {"maximum_pending": True},
        {"cleanup_batch_size": 1001},
        {"consumed_retention_seconds": 0},
    ],
)
def test_invalid_policy(values: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        OAuthTransactionPolicy(**values)
