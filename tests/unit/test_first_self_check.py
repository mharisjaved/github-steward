"""The bugs that the first self-check found, tried through the real command.

See docs/findings.md. Only the network and the database are
replaced. Some cases passed before the fixes too. They are here so that a fix does not
go too far.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import sqlalchemy as sa
from tests.contract.test_preparedness_properties import PipelineFakeUnit, PipelineState
from tests.github_wire import FakeGitHub, check_run, check_suite
from tests.unit.test_action_files import _run as run_script

from github_steward import cli
from github_steward.adapters.github.public_rest import PublicGitHubRestClient
from github_steward.ports.persistence import PointerCreateOutcome

NEWER = "c" * 40

type Answer = Callable[[httpx.Request], httpx.Response]
type Run = Callable[..., tuple[int, dict[str, object]]]


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def run(
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Run:
    def unit(_: object) -> PipelineFakeUnit:
        fake = PipelineFakeUnit(PipelineState())
        fake.pointers = SimpleNamespace(  # type: ignore[assignment]
            get=lambda **_: None,
            create_if_absent=lambda _: PointerCreateOutcome.CREATED,
        )
        return fake

    connection = SimpleNamespace(execute=lambda _: None)
    engine = SimpleNamespace(
        connect=lambda: nullcontext(connection), dispose=lambda: None
    )
    monkeypatch.setenv("GITHUB_STEWARD_DATABASE_URL", "postgresql+psycopg://unused/x")
    monkeypatch.delenv("GITHUB_STEWARD_TOKEN", raising=False)
    monkeypatch.setattr(sa, "create_engine", lambda *_, **__: engine)
    monkeypatch.setattr(cli, "PostgresUnitOfWork", unit)
    monkeypatch.setattr(
        cli,
        "PublicGitHubRestClient",
        lambda token: PublicGitHubRestClient(token=token, transport=github.transport()),
    )

    def call(*extra: str, pull: str = "7") -> tuple[int, dict[str, object]]:
        command = ["check-public-pr", "--owner", "example", "--repo", "project"]
        try:
            code = cli.main([*command, "--pull", pull, *extra])
        except SystemExit as stopped:  # argparse: wrong arguments
            assert isinstance(stopped.code, int)
            return stopped.code, {}
        return code, json.loads(capsys.readouterr().out)

    return call


def _replace(github: FakeGitHub, answer: Answer) -> None:
    github._answer = answer  # type: ignore[method-assign, assignment]


def _codes(output: dict[str, object]) -> list[str]:
    reasons = output["reasons"]
    assert isinstance(reasons, list)
    return [item["code"] for item in reasons]


# 1. A workflow that never started shows no check at all


@pytest.mark.parametrize(
    ("status", "conclusion", "answer", "codes"),
    [
        ("completed", "startup_failure", "not ready", ["WORKFLOW_FAILED_TO_START"]),
        ("completed", "failure", "not ready", ["WORKFLOW_FAILED_TO_START"]),
        ("completed", "timed_out", "not ready", ["WORKFLOW_FAILED_TO_START"]),
        ("completed", "action_required", "not ready", ["WORKFLOW_NOT_FINISHED"]),
        ("queued", None, "not ready", ["WORKFLOW_NOT_FINISHED"]),
        ("pending", None, "not ready", ["WORKFLOW_NOT_FINISHED"]),
        ("completed", "cancelled", "cannot tell", ["WORKFLOW_AMBIGUITY"]),
        ("completed", "something_new", "cannot tell", ["WORKFLOW_AMBIGUITY"]),
        ("someday", None, "cannot tell", ["WORKFLOW_AMBIGUITY"]),
        ("completed", "success", "ready", []),
        ("completed", "skipped", "ready", []),
    ],
)
def test_1_a_workflow_without_checks_is_never_taken_for_a_pass(
    run: Run,
    github: FakeGitHub,
    status: str,
    conclusion: str | None,
    answer: str,
    codes: list[str],
) -> None:
    github.suites.append(check_suite(2, status, conclusion))
    _, output = run()
    assert (output["answer"], _codes(output)) == (answer, codes)


def test_1_a_workflow_between_two_jobs_is_not_a_pass(
    run: Run, github: FakeGitHub
) -> None:
    github.suites.append(check_suite(2, "in_progress", runs=1))
    _, output = run()
    assert (output["answer"], _codes(output)) == (
        "not ready",
        ["WORKFLOW_NOT_FINISHED"],
    )


@pytest.mark.parametrize(
    ("conclusion", "answer"),
    [
        ("action_required", "not ready"),
        ("startup_failure", "not ready"),
        ("failure", "cannot tell"),
        ("cancelled", "cannot tell"),
    ],
)
def test_1_one_passed_check_cannot_hide_a_workflow_that_did_not_pass(
    run: Run, github: FakeGitHub, conclusion: str, answer: str
) -> None:
    github.suites.append(check_suite(2, "completed", conclusion, runs=1))
    assert run()[1]["answer"] == answer


def test_1_a_finished_workflow_is_judged_by_its_checks(
    run: Run, github: FakeGitHub
) -> None:
    github.suites.append(check_suite(2, "completed", "failure", runs=1))
    github.set_runs(check_run(1, "lint"), check_run(2, "tests", conclusion="failure"))
    _, output = run()
    assert _codes(output) == ["REQUIRED_CHECK_UNSUCCESSFUL"]


def test_1_the_empty_suites_of_other_apps_do_not_count(
    run: Run, github: FakeGitHub
) -> None:
    github.suites.append(check_suite(2, "queued", app_id=254))
    assert run()[1]["answer"] == "ready"


def test_1_with_named_checks_only_those_count(run: Run, github: FakeGitHub) -> None:
    github.suites.append(check_suite(2, "completed", "startup_failure"))
    assert run("--require-check", "15368:lint")[1]["answer"] == "ready"


def test_1_a_waiting_workflow_is_named_even_when_nothing_else_reported(
    run: Run, github: FakeGitHub
) -> None:
    github.set_runs()
    github.statuses = []
    github.suites.append(check_suite(2, "completed", "action_required"))
    _, output = run()
    assert (output["answer"], _codes(output)) == (
        "not ready",
        ["WORKFLOW_NOT_FINISHED"],
    )


def test_1_a_workflow_on_the_second_page_is_found(run: Run, github: FakeGitHub) -> None:
    github.suites = [check_suite(500 + index, app_id=254) for index in range(100)]
    github.suites.append(check_suite(2, "completed", "startup_failure"))
    _, output = run()
    assert (output["answer"], len(github.requests)) == ("not ready", 21)


# 3. A commit pushed while Steward reads


def _push_after_request(github: FakeGitHub, number: int, *, checks_move: bool) -> None:
    """The branch moves on; the new commit's check is queued and may then start."""

    normal = github._answer
    looks = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal looks
        if len(github.requests) == number:
            github.pull["head"] = {"sha": NEWER}
            github.pull["updated_at"] = "2026-12-26T10:05:00Z"
            github.pull["commits"] = 2
            github.commits.append({"sha": NEWER})
        if NEWER not in request.url.path:
            return normal(request)
        github.requests.append(request.url.path)
        if request.url.path.endswith("/check-suites"):
            suite = check_suite(9, runs=1, head_sha=NEWER)
            return httpx.Response(200, json={"total_count": 1, "check_suites": [suite]})
        if request.url.path.endswith("/statuses"):
            return httpx.Response(200, json=[])
        looks += 1
        # Look 1 is in the first try. Looks 2 and 3 are the two passes of the second.
        started = checks_move and looks == 3
        status = "in_progress" if started else "queued"
        new = check_run(9, "checks", status=status, conclusion=None)
        new["head_sha"] = NEWER
        return httpx.Response(200, json={"total_count": 1, "check_runs": [new]})

    _replace(github, answer)


@pytest.mark.parametrize("checks_move", [True, False])
def test_3_a_commit_pushed_while_reading_is_named_and_not_judged(
    run: Run, github: FakeGitHub, tmp_path: Path, checks_move: bool
) -> None:
    # False is the control: the checks of the new commit hold still.
    _push_after_request(github, 3, checks_move=checks_move)
    code, output = run()
    # The run was started for HEAD. The script gets the real answer of the command.
    done = run_script(
        tmp_path, answer=json.dumps(output), steward_code=code, newest=NEWER
    )
    assert done.code == 0
    assert "newer commit" in done.summary, f"{output=} {done.summary=}"
    assert done.answers == ""


# 4. When to try again


def _limited(github: FakeGitHub, status: int, headers: dict[str, str]) -> None:
    _replace(github, lambda _: httpx.Response(status, headers=headers))


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("with_hourly_headers", [False, True])
def test_4_a_short_limit_says_when_to_try_again(
    run: Run, github: FakeGitHub, status: int, with_hourly_headers: bool
) -> None:
    before = datetime.now(UTC)
    headers = {"Retry-After": "60"}
    if with_hourly_headers:
        # Requests are left in this hour, so its end says nothing about this limit.
        reset = int((before + timedelta(minutes=40)).timestamp())
        headers |= {"X-RateLimit-Remaining": "4000", "X-RateLimit-Reset": str(reset)}
    _limited(github, status, headers)
    _, output = run()
    assert _codes(output) == ["EVIDENCE_RATE_LIMITED"]
    assert "retry_at" in output, f"no time in {output}"
    wait = datetime.fromisoformat(str(output["retry_at"])) - before
    assert timedelta(seconds=59) <= wait <= timedelta(seconds=90)


@pytest.mark.parametrize("status", [403, 429])
def test_4_control_the_hourly_limit_says_when_to_try_again(
    run: Run, github: FakeGitHub, status: int
) -> None:
    _limited(
        github,
        status,
        {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1798291883"},
    )
    assert run()[1]["retry_at"] == "2026-12-26T13:31:23+00:00"


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize(
    ("remaining", "retry_at"),
    [
        # Requests are left, so the end of the hour says nothing about the short limit,
        # and it could be only seconds away.
        ("41", None),
        (None, None),
        ("0", "2026-12-26T13:31:23+00:00"),
    ],
)
def test_4_no_time_is_told_when_github_names_none(
    run: Run,
    github: FakeGitHub,
    status: int,
    remaining: str | None,
    retry_at: str | None,
) -> None:
    headers = {"X-RateLimit-Reset": "1798291883"}
    if remaining is not None:
        headers["X-RateLimit-Remaining"] = remaining
    message = {"message": "You have exceeded a secondary rate limit."}
    _replace(github, lambda _: httpx.Response(status, json=message, headers=headers))
    _, output = run()
    assert _codes(output) == ["EVIDENCE_RATE_LIMITED"]
    assert output.get("retry_at") == retry_at


@pytest.mark.parametrize(
    ("wait", "reset_in", "expected"),
    [(1800, 60, 1800), (60, 1800, 1800)],
    ids=["the named wait is longer", "the hour is longer"],
)
def test_4_when_both_limits_are_reached_the_later_time_is_told(
    run: Run, github: FakeGitHub, wait: int, reset_in: int, expected: int
) -> None:
    before = datetime.now(UTC)
    reset = int((before + timedelta(seconds=reset_in)).timestamp())
    _limited(
        github,
        403,
        {
            "Retry-After": str(wait),
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(reset),
        },
    )
    told = datetime.fromisoformat(str(run()[1]["retry_at"])) - before
    assert timedelta(seconds=expected - 1) <= told <= timedelta(seconds=expected + 30)


@pytest.mark.parametrize(
    "headers",
    [
        {"Retry-After": "9" * 30, "X-RateLimit-Reset": "1798291883"},
        {"Retry-After": "60", "X-RateLimit-Reset": "9" * 30},
    ],
)
def test_4_an_impossible_time_is_not_replaced_by_an_earlier_one(
    run: Run, github: FakeGitHub, headers: dict[str, str]
) -> None:
    _limited(github, 403, headers | {"X-RateLimit-Remaining": "0"})
    _, output = run()
    assert _codes(output) == ["EVIDENCE_RATE_LIMITED"]
    assert "retry_at" not in output


@pytest.mark.parametrize("status", [403, 429])
def test_4_a_limit_with_a_damaged_answer_still_says_when_to_try_again(
    run: Run, github: FakeGitHub, status: int
) -> None:
    headers = {"Retry-After": "60", "Content-Encoding": "gzip"}
    _replace(
        github,
        lambda _: httpx.Response(
            status, headers=headers, stream=httpx.ByteStream(b"not gzip")
        ),
    )
    _, output = run()
    assert _codes(output) == ["EVIDENCE_RATE_LIMITED"]
    assert "retry_at" in output


def test_4_control_a_damaged_answer_without_a_limit_is_only_damaged(
    run: Run, github: FakeGitHub
) -> None:
    headers = {"Content-Encoding": "gzip", "X-RateLimit-Remaining": "0"}
    _replace(
        github,
        lambda _: httpx.Response(
            200, headers=headers, stream=httpx.ByteStream(b"not gzip")
        ),
    )
    assert _codes(run()[1]) == ["EVIDENCE_MALFORMED_RESPONSE"]


# 5. Wrong arguments


@pytest.mark.parametrize(
    "extra",
    [
        ("--require-check", "15368:lint", "--require-check", "15368:lint"),
        ("--require-status", "docs", "--require-status", "Docs"),
    ],
)
def test_5_naming_a_requirement_twice_is_the_same_as_once(
    run: Run, github: FakeGitHub, extra: tuple[str, ...]
) -> None:
    code, output = run(*extra)
    seen = (code, output, len(github.requests))
    assert (code, output["answer"]) == (0, "ready"), f"{seen=}"


def test_5_pull_request_zero_is_a_wrong_argument(run: Run, github: FakeGitHub) -> None:
    code, output = run(pull="0")
    assert github.requests == []
    assert code == 2, f"{output=}"


def test_5_control_good_and_malformed_arguments(run: Run, github: FakeGitHub) -> None:
    assert run(pull="x")[0] == 2
    assert run("--require-check", "0:lint")[0] == 2
    assert github.requests == []
    code, output = run("--require-check", "15368:lint", "--require-status", "docs")
    assert (code, output["answer"]) == (0, "ready")
    assert len(github.requests) == 19
