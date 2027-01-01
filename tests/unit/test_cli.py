"""CLI stdout/stderr and configuration-secrecy contracts."""

from __future__ import annotations

import json

import pytest

from github_steward import cli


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
        "check-public-pr --owner o --repo r --pull 1",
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
