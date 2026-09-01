"""Static GS-I7 authority, network, dependency, and no-write boundaries."""

from __future__ import annotations

import ast
from pathlib import Path

from github_steward.domain.runtime import RUNTIME_METRIC_NAMES
from github_steward.runtime import READ_WORKER_ROLE, RECONCILER_ROLE

ROOT = Path(__file__).parents[2]


def _source(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_named_roles_and_required_project_owned_metrics_are_present() -> None:
    assert (READ_WORKER_ROLE, RECONCILER_ROLE) == ("read-worker", "reconciler")
    assert {
        "work_claimed",
        "work_succeeded",
        "work_retried",
        "work_failed",
        "lease_renewals",
        "lease_recoveries",
        "refresh_requested",
        "refresh_coalesced",
        "refresh_materialized",
        "dirty_during_run_follow_up",
        "repository_scans",
        "pr_refresh_demand",
        "primary_rate_limit",
        "secondary_rate_limit",
        "rate_limit_delay",
        "authorization_refresh",
        "authorization_drift",
        "route_mismatch",
        "scheduler_lag",
        "oldest_work_age",
    } <= RUNTIME_METRIC_NAMES


def test_reconciler_and_authorization_writer_have_no_network_dependency() -> None:
    runtime_tree = ast.parse(_source("src/github_steward/application/runtime.py"))
    writer_tree = ast.parse(
        _source("src/github_steward/application/authorization_refresh.py")
    )
    imported = {
        alias.name
        for tree in (runtime_tree, writer_tree)
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imported.update(
        node.module or ""
        for tree in (runtime_tree, writer_tree)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    )
    assert not any(
        name.startswith(("httpx", "requests", "urllib", "socket")) for name in imported
    )
    assert not any("github_app" in name for name in imported)


def test_authenticated_data_plane_contains_get_only_no_write_methods() -> None:
    source = _source("src/github_steward/adapters/github/authenticated_rest.py")
    assert '"GET",' in source
    for method in ("POST", "PATCH", "PUT", "DELETE"):
        assert f'method="{method}"' not in source


def test_no_external_scheduler_or_metrics_dependency_was_added() -> None:
    project = _source("pyproject.toml").casefold()
    for forbidden in (
        "redis",
        "celery",
        "apscheduler",
        "rq",
        "kafka",
        "rabbitmq",
        "prometheus",
    ):
        assert forbidden not in project
