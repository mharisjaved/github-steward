"""Operator OAuth never joins the repository/broker credential data plane."""

import ast
import inspect
from dataclasses import fields
from pathlib import Path
from typing import cast, get_type_hints

import httpx
import pytest

from github_steward.adapters.github.authenticated_rest import (
    AuthenticatedGitHubEvidenceAdapter,
)
from github_steward.adapters.github.oauth import GitHubOAuthHttpAdapter
from github_steward.adapters.postgres.metadata import metadata
from github_steward.infrastructure.broker.unix_socket import (
    UnixBrokerProtocolError,
    _request,
)
from github_steward.ports.github_oauth import (
    GitHubOAuthTransport,
    OAuthSecret,
    VerifiedGitHubUserIdentity,
)
from github_steward.ports.secrets import OpaqueBearerToken

SRC = Path(__file__).parents[2] / "src" / "github_steward"
OAUTH_FILES = {
    "application/oauth_login.py",
    "application/oauth_security.py",
    "application/operator_sessions.py",
    "ports/github_oauth.py",
    "adapters/github/oauth.py",
}
OAUTH_COMPOSITION_FILES = {
    "adapters/web/browser_security.py",
    "adapters/web/operator_auth.py",
}


def imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    result = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    result.update(
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    )
    return result


def test_oauth_application_and_port_are_inward_and_technology_free() -> None:
    for relative in OAUTH_FILES - {"adapters/github/oauth.py"}:
        assert not any(
            name.startswith(
                (
                    "starlette",
                    "sqlalchemy",
                    "httpx",
                    "jinja2",
                    "github_steward.adapters",
                    "github_steward.infrastructure",
                )
            )
            for name in imports(SRC / relative)
        )


def test_operator_and_repository_import_graphs_do_not_intersect() -> None:
    for relative in OAUTH_FILES:
        source = (SRC / relative).read_text()
        for forbidden in (
            "OpaqueBearerToken",
            "github_steward.ports.secrets",
            "github_steward.ports.github_app",
            "authenticated_rest",
            "public_rest",
            "broker",
            "private_key",
            "jwt",
        ):
            assert forbidden not in source
    for path in SRC.rglob("*.py"):
        if path.relative_to(SRC).as_posix() in OAUTH_FILES | OAUTH_COMPOSITION_FILES:
            continue
        # No acquisition, worker, reconciler, installation transport or broker
        # can import OAuth credentials or invoke the transient identity adapter.
        assert not any(
            name.endswith(("github_oauth", "oauth_login", "oauth_security", ".oauth"))
            for name in imports(path)
        )


def test_client_secret_owned_only_by_oauth_adapter() -> None:
    owners: set[str] = set()
    for path in SRC.rglob("*.py"):
        identifiers = {
            node.id
            for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, ast.Name)
        }
        if "client_secret" in identifiers:
            owners.add(path.relative_to(SRC).as_posix())
    assert owners == {"adapters/github/oauth.py"}


def test_port_has_no_token_or_repository_return_surface() -> None:
    assert {
        name
        for name, value in vars(GitHubOAuthTransport).items()
        if not name.startswith("_") and callable(value)
    } == {"exchange_and_resolve"}
    assert (
        get_type_hints(GitHubOAuthTransport.exchange_and_resolve)["return"]
        is VerifiedGitHubUserIdentity
    )
    assert {field.name for field in fields(VerifiedGitHubUserIdentity)} == {
        "github_user_id",
        "login_snapshot",
    }
    assert {
        name
        for name, _ in inspect.getmembers(GitHubOAuthHttpAdapter, inspect.isfunction)
        if not name.startswith("_")
    } == {"exchange_and_resolve"}
    assert not issubclass(OAuthSecret, OpaqueBearerToken)


@pytest.mark.parametrize(
    "value",
    [
        OAuthSecret("synthetic-access-token"),
        VerifiedGitHubUserIdentity(42, "synthetic-login"),
    ],
)
def test_repository_adapter_rejects_operator_values_before_transport(
    value: object,
) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        pytest.fail("operator credential reached repository transport")

    with pytest.raises(ValueError, match="opaque installation token"):
        AuthenticatedGitHubEvidenceAdapter(
            authorization=cast(OpaqueBearerToken, value),
            repository_id=1,
            owner="synthetic-owner",
            repository="synthetic-repo",
            transport=httpx.MockTransport(never),
        )


@pytest.mark.parametrize(
    "field", ["access_token", "client_secret", "code", "code_verifier"]
)
def test_broker_wire_does_not_accept_oauth_credentials(field: str) -> None:
    with pytest.raises(UnixBrokerProtocolError, match="UNKNOWN_OR_MISSING_FIELD"):
        _request(
            {
                "version": 1,
                "work_record_id": "synthetic-work",
                field: "synthetic-secret",
            }
        )


def test_no_persistence_or_audit_secret_columns() -> None:
    forbidden = {
        "pkce_verifier",
        "code_verifier",
        "authorization_code",
        "access_token",
        "refresh_token",
        "client_secret",
        "authorization_header",
    }
    for table in metadata.tables.values():
        assert not {column.name for column in table.columns} & forbidden
    assert "state" not in metadata.tables["oauth_login_transaction"].columns


def test_identity_authority_uses_only_numeric_id() -> None:
    original = VerifiedGitHubUserIdentity(42, "old-name")
    renamed = VerifiedGitHubUserIdentity(42, "new-name")
    impostor = VerifiedGitHubUserIdentity(99, "old-name")
    assert original.github_user_id == renamed.github_user_id
    assert original.github_user_id != impostor.github_user_id
    source = (SRC / "application" / "oauth_login.py").read_text()
    assert "login_snapshot" not in source
