"""Sprint 2 migration integrity, offline DDL, and identity-only boundaries."""

import ast
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from github_steward.adapters.postgres.metadata import metadata

ROOT = Path(__file__).parents[2]
BASELINE = "d04a2f4b0dddf8b0a017f42be96f16713e9c7724"
OLD_HASHES = {
    "0001_gs_i1_foundation.py": "5e4f4c239b9e20fb139ff401daae9b426433c445d52fa8add0229738311da1bb",
    "0002_gs_i2_durable_processing.py": "709e2854713bb322318e47f183d7df380644a003ce536c1df0a6a18a18223a15",
    "0003_gs_i4_preparedness.py": "5826576c658d61cc92ceaf19adb10deae91b90b64d28cb8261e2b09af49e7e8e",
    "0004_gs_i5_github_app_identity.py": "b3858e0159c61dae53f6f9118263cc09f33b3b223070d90ace8d8aefc5fb26d7",
    "0005_gs_i6_webhook_ingress.py": "3392f0307459a6af61274a7ec644a194b074e538a30856b83a600a5b70470a64",
    "0006_gs_i7_runtime_reconciliation.py": "318342c375001b2def73f48cbbc559867641cd6579aec8c0972442160de7c6b8",
}


def test_migrations_0001_through_0006_match_verified_start_and_baseline() -> None:
    manifest = ""
    for filename, digest in OLD_HASHES.items():
        path = f"migrations/versions/{filename}"
        content = (ROOT / path).read_bytes()
        assert sha256(content).hexdigest() == digest
        baseline = subprocess.run(
            ["git", "show", f"{BASELINE}:{path}"],
            cwd=ROOT,
            check=True,
            capture_output=True,
        ).stdout
        assert content == baseline
        manifest += f"{digest}  {path}\n"
    assert (
        sha256(manifest.encode()).hexdigest()
        == "d7adbfb8c7dd26e6998a4475210ff64141edb42b89ce56b12016f67449aa366c"
    )


def test_migration_offline_sql_and_frozen_metadata(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GS_TEST_DATABASE_URL", "postgresql+psycopg://unused/offline")
    command.upgrade(Config("alembic.ini"), "gs_i7_0006:gs_i8_0007", sql=True)
    output = capsys.readouterr().out
    assert output.count("CREATE TABLE") == 4
    for name in (
        "oauth_login_transaction",
        "operator_authorization",
        "operator_session",
        "operator_audit_event",
    ):
        assert f"CREATE TABLE {name}" in output
    assert "CREATE TRIGGER trg_operator_audit_event_reject_mutation" in output
    assert "BEFORE UPDATE OR DELETE ON operator_audit_event" in output
    assert "FOR EACH STATEMENT" in output
    command.downgrade(Config("alembic.ini"), "gs_i8_0007:gs_i7_0006", sql=True)
    assert capsys.readouterr().out.count("DROP TABLE") == 4
    path = ROOT / "migrations/versions/0007_gs_i8_operator_identity_surface.py"
    assert "github_steward" not in path.read_text()


def test_identity_schema_has_only_the_approved_columns() -> None:
    inventories = {
        "oauth_login_transaction": "oauth_transaction_id state_digest pkce_verifier_digest status created_at expires_at consumed_at",
        "operator_authorization": "github_user_id capability status version granted_at revoked_at updated_at",
        "operator_session": "session_id session_token_digest github_user_id authorization_version csrf_token_digest created_at last_seen_at idle_expires_at absolute_expires_at revoked_at version",
        "operator_audit_event": "audit_event_id event_kind occurred_at result github_user_id session_id repository_id pull_number authorization_version",
    }
    for name, inventory in inventories.items():
        assert set(metadata.tables[name].columns.keys()) == set(inventory.split())


def test_identity_inward_layers_have_no_web_or_transport_imports() -> None:
    for relative in (
        "domain/operator_identity.py",
        "ports/operator_identity.py",
        "application/operator_admin.py",
    ):
        tree = ast.parse((ROOT / "src/github_steward" / relative).read_text())
        imports = {
            node.module.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        imports |= {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        assert not imports & {"sqlalchemy", "starlette", "httpx", "jinja2", "socket"}
