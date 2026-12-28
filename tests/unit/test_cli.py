"""CLI stdout/stderr and configuration-secrecy contracts."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from github_steward import cli
from github_steward.application.public_acquisition import AcquisitionResult
from github_steward.domain.acquisition import (
    AcquisitionError,
    AcquisitionOutcome,
    RepositoryTarget,
)
from github_steward.domain.operator_identity import (
    OperatorAuthorizationStatus,
    OperatorAuthorizationV1,
    OperatorCapability,
)


@pytest.mark.parametrize("action", ["grant", "revoke", "list"])
def test_operator_cli_uses_local_service_and_disposes_engine_without_transport(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    now = datetime(2026, 9, 8, tzinfo=UTC)
    facts = OperatorAuthorizationV1(
        42,
        OperatorCapability.READ_ONLY_OPERATOR,
        OperatorAuthorizationStatus.ACTIVE,
        1,
        now,
        None,
        now,
    )
    calls: list[str] = []

    class Engine:
        def dispose(self) -> None:
            calls.append("dispose")

    class Service:
        def __init__(self, **kwargs: object) -> None:
            assert set(kwargs) == {"unit_of_work_factory", "clock"}

        def grant(self, github_user_id: int) -> OperatorAuthorizationV1:
            assert github_user_id == 42
            calls.append("grant")
            return facts

        def revoke(self, github_user_id: int) -> OperatorAuthorizationV1:
            assert github_user_id == 42
            calls.append("revoke")
            return facts

        def list(self) -> tuple[OperatorAuthorizationV1, ...]:
            calls.append("list")
            return (facts,)

    monkeypatch.setenv(
        "GITHUB_STEWARD_DATABASE_URL", "postgresql+psycopg://unused/local"
    )
    monkeypatch.setattr(sa, "create_engine", lambda *args, **kwargs: Engine())
    monkeypatch.setattr(cli, "OperatorAdminService", Service)
    monkeypatch.setattr(
        cli, "PublicGitHubRestClient", lambda: pytest.fail("no transport")
    )
    args = ["operator", action]
    if action != "list":
        args += ["--github-user-id", "42"]
    assert cli.main(args) == 0
    assert calls == [action, "dispose"]
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    value = output["operators"][0] if action == "list" else output["operator"]
    assert value["github_user_id"] == 42
    assert value["capability"] == "READ_ONLY_OPERATOR"
    assert captured.err == "" and captured.out.count("\n") == 1


@pytest.mark.parametrize("command", ["grant", "revoke"])
@pytest.mark.parametrize("value", ["0", "-1", "abc", "1.5", str(2**63)])
def test_operator_rejects_invalid_ids_before_any_runtime(
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    value: str,
) -> None:
    monkeypatch.setattr(cli, "_run_operator", lambda *args: pytest.fail("must not run"))
    with pytest.raises(SystemExit) as error:
        cli.main(["operator", command, "--github-user-id", value])
    assert error.value.code == 2


def test_operator_configuration_failure_does_not_expose_exception(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*args: object) -> dict[str, object]:
        raise sa.exc.OperationalError(
            "secret-dsn", {"secret": "value"}, Exception("secret")
        )

    monkeypatch.setattr(cli, "_run_operator", fail)
    assert cli.main(["operator", "list"]) == 1
    output = capsys.readouterr()
    assert json.loads(output.out) == {"outcome": "PERSISTENCE_FAILURE"}
    assert "secret" not in output.err


@pytest.mark.parametrize(
    "address",
    [
        None,
        "",
        "no address",
        "postgresql://operator:secret@127.0.0.1/steward",
        "postgresql+psycopg://operator:first@half:secret@127.0.0.1:1/steward",
        "postgresql+psycopg://operator:secret@127.0.0.1:port/steward",
    ],
)
@pytest.mark.parametrize(
    "command",
    [
        "operator list",
        "check-public-pr --owner o --repo r --pull 1",
        "acquire-public-pr --owner o --repo r --pull 1",
    ],
)
def test_a_missing_or_wrong_database_setting_is_named(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    address: str | None,
) -> None:
    if address is None:
        monkeypatch.delenv("GITHUB_STEWARD_DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("GITHUB_STEWARD_DATABASE_URL", address)
    assert cli.main(command.split()) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["outcome"] == "PERSISTENCE_FAILURE"
    assert "GITHUB_STEWARD_DATABASE_URL" in output.err
    assert "secret" not in output.err


def test_operator_requires_database_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_STEWARD_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="is required"):
        cli._run_operator("list", None)


def _result() -> AcquisitionResult:
    return AcquisitionResult(
        AcquisitionOutcome.ACQUIRED,
        "Harry5174/github-steward",
        1,
        "a" * 40,
        "b" * 64,
        "github-public-pr:77:1:" + "b" * 64,
        {"files": 1, "commits": 1, "reviews": 0, "check_runs": 1},
        "CREATED",
        (),
    )


def test_cli_success_is_one_concise_stdout_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_run", lambda _: _result())
    assert (
        cli.main(
            [
                "acquire-public-pr",
                "--owner",
                "Harry5174",
                "--repo",
                "github-steward",
                "--pull",
                "1",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    assert output["outcome"] == "ACQUIRED"
    assert output["completeness"] == "COMPLETE"
    assert captured.err == ""
    assert captured.out.count("\n") == 1


def test_cli_failure_has_safe_json_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(_: object) -> AcquisitionResult:
        raise AcquisitionError(AcquisitionOutcome.NOT_FOUND, "public PR not found")

    monkeypatch.setattr(cli, "_run", fail)
    assert (
        cli.main(["acquire-public-pr", "--owner", "o", "--repo", "r", "--pull", "1"])
        == 1
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "outcome": "NOT_FOUND",
        "pull_request_number": 1,
        "repository": "o/r",
    }
    assert captured.err == "public PR not found\n"


def test_cli_rejects_bad_target_without_running(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_run", lambda _: pytest.fail("must not run"))
    assert (
        cli.main(
            ["acquire-public-pr", "--owner", "bad/name", "--repo", "r", "--pull", "1"]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out)["outcome"] == "MALFORMED_RESPONSE"


def test_run_requires_database_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEWARD_DATABASE_URL", raising=False)
    with pytest.raises(AcquisitionError) as raised:
        cli._run(RepositoryTarget("o", "r", 1))
    assert raised.value.outcome is AcquisitionOutcome.PERSISTENCE_FAILURE


def test_run_composes_bounded_client_and_disposes_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_STEWARD_DATABASE_URL", "postgresql+psycopg://local")

    class Engine:
        disposed = False

        def dispose(self) -> None:
            self.disposed = True

    class Client:
        entered = False
        exited = False

        def __enter__(self) -> Client:
            self.entered = True
            return self

        def __exit__(self, *args: object) -> None:
            self.exited = True
            return None

    engine = Engine()
    client = Client()
    monkeypatch.setattr(sa, "create_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(cli, "PublicGitHubRestClient", lambda: client)
    monkeypatch.setattr(cli, "SyntheticReceiptService", lambda **kwargs: object())

    class Service:
        def __init__(self, **kwargs: object) -> None:
            assert kwargs["github"] is client

        def acquire(self, target: RepositoryTarget) -> AcquisitionResult:
            assert target.full_name == "o/r"
            return _result()

    monkeypatch.setattr(cli, "PublicPullRequestAcquisitionService", Service)
    assert cli._run(RepositoryTarget("o", "r", 1)) == _result()
    assert client.entered
    assert client.exited
    assert engine.disposed
