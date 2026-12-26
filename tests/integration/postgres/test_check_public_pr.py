"""The one command, from fake public GitHub to a saved answer in PostgreSQL."""

from __future__ import annotations

import json
from collections.abc import Callable
from itertools import count

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from tests.github_wire import HEAD, FakeGitHub, check_run, commit_status, review

from github_steward import cli
from github_steward.adapters.github.public_rest import PublicGitHubRestClient
from github_steward.adapters.postgres.metadata import (
    preparedness_assessment,
    preparedness_profile,
)
from github_steward.application.public_assessment import REASON_MEANINGS
from github_steward.domain.preparedness import PreparednessReasonCode

# Saved answers for one pull request are ordered, so every test needs its own.
REPOSITORY_IDS = count(910_000)

type Run = Callable[..., tuple[int, dict[str, object], str]]


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub(next(REPOSITORY_IDS))


@pytest.fixture
def run(
    github: FakeGitHub,
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Run:
    monkeypatch.setenv("GITHUB_STEWARD_DATABASE_URL", postgres_database_url)
    monkeypatch.setattr(
        cli,
        "PublicGitHubRestClient",
        lambda: PublicGitHubRestClient(transport=github.transport()),
    )

    def call(*extra: str) -> tuple[int, dict[str, object], str]:
        command = ["check-public-pr", "--owner", "example", "--repo", "project"]
        code = cli.main([*command, "--pull", "7", *extra])
        captured = capsys.readouterr()
        assert captured.out.count("\n") == 1
        return code, json.loads(captured.out), captured.err

    return call


def _codes(output: dict[str, object]) -> list[str]:
    reasons = output["reasons"]
    assert isinstance(reasons, list)
    return [item["code"] for item in reasons]


def _count(engine: Engine, table: sa.Table) -> int:
    with engine.connect() as connection:
        return connection.scalar(sa.select(sa.func.count()).select_from(table)) or 0


def test_ready_answer_is_saved_and_can_be_repeated(
    run: Run, postgres_engine: Engine
) -> None:
    before = _count(postgres_engine, preparedness_assessment)
    profiles = _count(postgres_engine, preparedness_profile)
    code, output, error = run()
    assert (code, output["answer"], output["reasons"], error) == (0, "ready", [], "")
    assert output["saved"] is True
    assert output["head_sha"] == HEAD
    assert output["rules"] == "everything that reported"
    assert output["checks"] == [{"name": "lint", "outcome": "SATISFIED"}]
    assert output["statuses"] == [{"name": "docs", "outcome": "SATISFIED"}]
    code, again, _ = run()
    assert (code, again["answer"]) == (0, "ready")
    assert again["assessment_id"] != output["assessment_id"]
    assert _count(postgres_engine, preparedness_assessment) == before + 2
    assert _count(postgres_engine, preparedness_profile) == profiles + 1


def test_failed_and_running_checks_are_not_ready(run: Run, github: FakeGitHub) -> None:
    github.set_runs(
        check_run(1, "lint", conclusion="failure"),
        check_run(2, "tests", status="in_progress", conclusion=None),
    )
    github.statuses = [commit_status(1, "docs", "failure")]
    code, output, _ = run()
    assert (code, output["answer"]) == (0, "not ready")
    assert _codes(output) == [
        "REQUIRED_CHECK_PENDING",
        "REQUIRED_CHECK_UNSUCCESSFUL",
        "REQUIRED_STATUS_FAILURE",
    ]


@pytest.mark.parametrize("status", ["requested", "waiting", "pending"])
def test_a_check_that_has_not_started_counts_as_running(
    run: Run, github: FakeGitHub, status: str
) -> None:
    github.set_runs(check_run(1, "deploy", status=status, conclusion=None))
    _, output, _ = run()
    assert _codes(output) == ["REQUIRED_CHECK_PENDING"]
    github.set_runs(check_run(1, "deploy", status="queued", conclusion=None))
    _, output, _ = run()
    assert _codes(output) == ["REQUIRED_CHECK_PENDING"]


@pytest.mark.parametrize(
    ("conclusion", "answer"), [("skipped", "ready"), ("success", "cannot tell")]
)
def test_only_a_skipped_check_may_end_before_it_starts(
    run: Run, github: FakeGitHub, conclusion: str, answer: str
) -> None:
    # Seen on python/cpython and astral-sh/ruff on 2026-12-26, one second apart.
    skipped = check_run(2, "report", conclusion=conclusion)
    skipped["started_at"] = "2026-12-26T10:01:01Z"
    github.set_runs(check_run(1, "lint"), skipped)
    _, output, _ = run()
    assert output["answer"] == answer


@pytest.mark.parametrize(
    ("other", "answer", "codes"),
    [("failure", "cannot tell", ["CHECK_AMBIGUITY"]), ("skipped", "ready", [])],
)
def test_a_skipped_check_with_odd_times_cannot_hide_a_failure(
    run: Run, github: FakeGitHub, other: str, answer: str, codes: list[str]
) -> None:
    first = check_run(1, "lint", conclusion=other)
    skipped = check_run(2, "lint", conclusion="skipped")
    first["started_at"] = "2026-12-26T10:01:00Z"
    skipped["started_at"] = "2026-12-26T10:01:01Z"
    github.set_runs(first, skipped)
    _, output, _ = run()
    assert output["answer"] == answer
    assert _codes(output) == codes


def test_a_check_that_finishes_later_turns_the_answer_to_ready(
    run: Run, github: FakeGitHub
) -> None:
    github.set_runs(check_run(1, "lint", status="in_progress", conclusion=None))
    _, output, _ = run()
    assert _codes(output) == ["REQUIRED_CHECK_PENDING"]
    github.set_runs(check_run(1, "lint"))
    _, output, _ = run()
    assert (output["answer"], output["reasons"]) == ("ready", [])


def test_a_dismissed_objection_no_longer_blocks(run: Run, github: FakeGitHub) -> None:
    github.reviews = [review(1, 5, "CHANGES_REQUESTED")]
    _, output, _ = run()
    assert _codes(output) == ["CURRENT_HEAD_CHANGES_REQUESTED"]
    github.reviews = [review(1, 5, "DISMISSED")]
    _, output, _ = run()
    assert (output["answer"], output["reasons"]) == ("ready", [])


def test_a_dismissal_clears_only_its_own_reviewer(run: Run, github: FakeGitHub) -> None:
    github.reviews = [
        review(1, 5, "CHANGES_REQUESTED"),
        review(2, 6, "DISMISSED", minute=1),
    ]
    _, output, _ = run()
    assert _codes(output) == ["CURRENT_HEAD_CHANGES_REQUESTED"]


def test_nothing_reported_cannot_be_told(run: Run, github: FakeGitHub) -> None:
    # Seen on cli/cli on 2026-12-26: no failure is not the same as a pass.
    github.set_runs()
    github.statuses = []
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (0, "cannot tell", True)
    assert _codes(output) == ["NO_CHECKS_REPORTED"]
    code, output, _ = run("--require-check", "15368:lint")
    assert (code, output["answer"]) == (0, "not ready")
    assert _codes(output) == ["REQUIRED_CHECK_MISSING"]


def test_a_draft_without_checks_cannot_be_told(run: Run, github: FakeGitHub) -> None:
    github.set_runs()
    github.statuses = []
    github.pull["draft"] = True
    _, output, _ = run()
    assert output["answer"] == "cannot tell"
    assert _codes(output) == ["NO_CHECKS_REPORTED"]


def test_one_passed_status_is_enough_to_tell(run: Run, github: FakeGitHub) -> None:
    github.set_runs()
    _, output, _ = run()
    assert output["answer"] == "ready"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [("draft", True, "PR_DRAFT"), ("state", "closed", "PR_CLOSED")],
)
def test_draft_and_closed_are_not_ready(
    run: Run, github: FakeGitHub, field: str, value: object, reason: str
) -> None:
    github.pull[field] = value
    _, output, _ = run()
    assert (output["answer"], _codes(output)) == ("not ready", [reason])


def test_named_requirements_replace_the_default_rule(
    run: Run, github: FakeGitHub
) -> None:
    github.set_runs(check_run(1, "lint"), check_run(2, "slow", conclusion="failure"))
    _, output, _ = run("--require-check", "15368:lint", "--require-status", "Docs")
    assert output["answer"] == "ready"
    assert output["rules"] == "named requirements"
    _, output, _ = run("--require-check", "15368:absent")
    assert (output["answer"], _codes(output)) == (
        "not ready",
        ["REQUIRED_CHECK_MISSING"],
    )


def test_a_change_during_reading_cannot_be_told(run: Run, github: FakeGitHub) -> None:
    answer = github._answer

    def moving(request: httpx.Request) -> httpx.Response:
        github.pull["updated_at"] = f"2026-12-26T10:00:{len(github.requests):02d}Z"
        return answer(request)

    github._answer = moving  # type: ignore[method-assign]
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_UNSTABLE"]


def test_a_renamed_repository_is_named_as_such(run: Run, github: FakeGitHub) -> None:
    # Seen on encode/starlette, now Kludex/starlette, on 2026-12-26.
    github._answer = lambda _: httpx.Response(  # type: ignore[method-assign, assignment]
        301, headers={"Location": "https://api.github.com/repositories/1/pulls/7"}
    )
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_ROUTE_FAILURE"]
    assert "renamed or moved" in str(output["detail"])


def test_rate_limit_says_when_to_retry(run: Run, github: FakeGitHub) -> None:
    github._answer = lambda _: httpx.Response(  # type: ignore[method-assign, assignment]
        403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1798291883"}
    )
    code, output, _ = run()
    assert (code, output["answer"]) == (1, "cannot tell")
    assert _codes(output) == ["EVIDENCE_RATE_LIMITED"]
    assert output["retry_at"] == "2026-12-26T13:31:23+00:00"


def test_database_trouble_is_reported_before_any_request_and_hides_the_url(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "GITHUB_STEWARD_DATABASE_URL",
        "postgresql+psycopg://someone:hidden-value@127.0.0.1:1/none",
    )
    code, output, error = run()
    assert (code, output) == (1, {"outcome": "PERSISTENCE_FAILURE"})
    assert "hidden-value" not in error
    assert github.requests == []


def test_every_reason_has_a_plain_meaning() -> None:
    assert set(REASON_MEANINGS) == set(PreparednessReasonCode)


@pytest.mark.parametrize("value", ["lint", "0:lint", "x:lint", "15368:"])
def test_malformed_required_check_is_a_usage_error(run: Run, value: str) -> None:
    with pytest.raises(SystemExit) as raised:
        run("--require-check", value)
    assert raised.value.code == 2
