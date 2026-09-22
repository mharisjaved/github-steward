"""The test runner never renders a credential-bearing database failure."""

import traceback
from typing import cast

import pytest
import tests.postgres_safety as postgres_safety
from sqlalchemy.engine import Engine
from sqlalchemy.exc import ArgumentError, OperationalError
from tests.postgres_safety import (
    LocalTestDatabaseUnavailable,
    safe_database_connection,
    safe_database_url,
)

SYNTHETIC_SECRET = "synthetic-db-password"
SYNTHETIC_DSN = (
    "postgresql+psycopg://synthetic-user:synthetic-db-password@"
    "127.0.0.1:5432/synthetic-database"
)


class FailingEngine:
    def connect(self) -> None:
        raise OperationalError(
            "connect",
            {"dsn": SYNTHETIC_DSN, "password": SYNTHETIC_SECRET},
            RuntimeError(f"authentication failed: {SYNTHETIC_DSN}"),
        )


def test_authentication_failure_has_credential_free_rendered_output() -> None:
    with (
        pytest.raises(LocalTestDatabaseUnavailable) as caught,
        safe_database_connection(cast(Engine, FailingEngine())),
    ):
        pytest.fail("unreachable")
    output = "".join(traceback.format_exception(caught.value))
    assert str(caught.value) == "local test database unavailable"
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert SYNTHETIC_SECRET not in output
    assert SYNTHETIC_DSN not in output
    assert "synthetic-user:" not in output


def test_invalid_url_has_credential_free_rendered_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject(_: str) -> None:
        raise ArgumentError(f"invalid database URL: {SYNTHETIC_DSN}")

    monkeypatch.setattr(postgres_safety, "make_url", reject)
    with pytest.raises(LocalTestDatabaseUnavailable) as caught:
        safe_database_url(SYNTHETIC_DSN)
    output = "".join(traceback.format_exception(caught.value))
    assert str(caught.value) == "local test database configuration is invalid"
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert SYNTHETIC_SECRET not in output
    assert SYNTHETIC_DSN not in output
