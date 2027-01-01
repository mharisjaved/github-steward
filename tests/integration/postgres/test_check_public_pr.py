"""The one command, from fake public GitHub to a saved answer in PostgreSQL."""

from __future__ import annotations

import io
import json
import os
import pty
import re
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from random import Random
from threading import Barrier, Event, Thread, current_thread
from typing import Any
from unicodedata import east_asian_width

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine
from tests.github_wire import (
    HEAD,
    FakeGitHub,
    check_run,
    check_suite,
    commit_status,
    review,
)

from github_steward import cli
from github_steward.adapters.github.public_rest import PublicGitHubRestClient
from github_steward.adapters.postgres.metadata import (
    metadata,
    preparedness_assessment,
    preparedness_profile,
)
from github_steward.application import preparedness
from github_steward.application.public_assessment import (
    REASON_MEANINGS,
)
from github_steward.application.public_report import markdown_report
from github_steward.domain import acquisition
from github_steward.domain import preparedness as judgement
from github_steward.domain.acquisition import MAX_CHECK_RUNS, MAX_CHECK_SUITES
from github_steward.domain.preparedness import PreparednessReasonCode

# Saved answers for one pull request are ordered, so every test needs its own.
REPOSITORY_IDS = count(910_000)
TIME_AND_COMMIT = ("submitted_at", "commit_id")

type Run = Callable[..., tuple[int, dict[str, object], str]]
type See = Callable[..., tuple[int, str]]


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
    monkeypatch.delenv("GITHUB_STEWARD_TOKEN", raising=False)
    monkeypatch.setattr(
        cli,
        "PublicGitHubRestClient",
        lambda token: PublicGitHubRestClient(token=token, transport=github.transport()),
    )

    def call(*extra: str) -> tuple[int, dict[str, object], str]:
        command = ["check-public-pr", "--owner", "example", "--repo", "project"]
        code = cli.main([*command, "--pull", "7", *extra])
        captured = capsys.readouterr()
        assert captured.out.count("\n") == 1
        return code, json.loads(captured.out), captured.err

    return call


@pytest.fixture
def see(
    run: Run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[See]:
    """What a person sees in a real terminal, five hours ahead of UTC."""

    def look(
        *extra: str, columns: int = 80, encoding: str = "utf-8"
    ) -> tuple[int, str]:
        monkeypatch.setenv("COLUMNS", str(columns))
        screen, terminal = pty.openpty()

        def read() -> bytes:
            seen = b""
            # Linux reports the end of a terminal as an error.
            with suppress(OSError):
                while part := os.read(screen, 4096):
                    seen += part
            return seen

        command = ["check-public-pr", "--owner", "example", "--repo", "project"]
        with ThreadPoolExecutor(1) as other:
            reading = other.submit(read)
            output = io.TextIOWrapper(
                io.FileIO(terminal, "w"), encoding=encoding, line_buffering=True
            )
            try:
                with monkeypatch.context() as patch, output:
                    patch.setattr("sys.stdout", output)
                    code = cli.main([*command, "--pull", "7", *extra])
            except SystemExit as stopped:
                assert isinstance(stopped.code, int)
                code = stopped.code
            shown = reading.result(timeout=10)
        os.close(screen)
        assert capsys.readouterr().out == ""
        return code, shown.decode(encoding).replace("\r\n", "\n")

    monkeypatch.setenv("TZ", "XYZ-5")
    time.tzset()
    yield look
    monkeypatch.undo()
    time.tzset()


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
    ("conclusion", "started_at", "answer"),
    [
        # A skipped check never ran: up to 18 minutes seen on 2026-12-26.
        ("skipped", "2026-12-26T10:19:00Z", "ready"),
        # Some services round the two times differently: one second seen that day.
        ("success", "2026-12-26T10:01:01Z", "ready"),
        ("failure", "2026-12-26T10:01:01Z", "not ready"),
        ("success", "2026-12-26T10:01:02Z", "cannot tell"),
    ],
)
def test_a_check_that_ends_before_it_starts(
    run: Run, github: FakeGitHub, conclusion: str, started_at: str, answer: str
) -> None:
    odd = check_run(2, "report", conclusion=conclusion)
    odd["started_at"] = started_at
    github.set_runs(check_run(1, "lint"), odd)
    _, output, _ = run()
    assert output["answer"] == answer


@pytest.mark.parametrize(
    ("older", "newer", "answer", "codes"),
    [
        # Two workflows may use one name, and GitHub does not say which is which.
        ("failure", "success", "cannot tell", ["CHECK_AMBIGUITY"]),
        (None, "success", "cannot tell", ["CHECK_AMBIGUITY"]),
        # Either way at least one of them did not pass.
        ("success", "failure", "not ready", ["REQUIRED_CHECK_UNSUCCESSFUL"]),
        ("success", None, "not ready", ["REQUIRED_CHECK_PENDING"]),
        ("success", "success", "ready", []),
    ],
)
def test_checks_that_share_a_name_cannot_hide_each_other(
    run: Run,
    github: FakeGitHub,
    older: str | None,
    newer: str | None,
    answer: str,
    codes: list[str],
) -> None:
    runs = [
        check_run(
            number,
            "build",
            status="completed" if conclusion else "in_progress",
            conclusion=conclusion,
        )
        for number, conclusion in ((1, older), (2, newer))
    ]
    runs[1]["started_at"] = "2026-12-26T10:00:30Z"
    github.set_runs(*runs)
    _, output, _ = run()
    assert (output["answer"], _codes(output)) == (answer, codes)


@pytest.mark.parametrize(
    ("other", "answer", "codes"),
    [
        ("failure", "cannot tell", ["CHECK_AMBIGUITY"]),
        ("skipped", "ready", []),
        ("success", "ready", []),
    ],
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


@pytest.mark.parametrize("status", ["queued", "waiting"])
@pytest.mark.parametrize("started_at", ["2026-12-26T10:00:00Z", "2026-12-26T10:00:30Z"])
def test_a_check_seen_waiting_does_not_block_its_commit(
    run: Run, github: FakeGitHub, status: str, started_at: str
) -> None:
    github.set_runs(check_run(1, "lint", status=status, conclusion=None))
    assert _codes(run()[1]) == ["REQUIRED_CHECK_PENDING"]
    # GitHub writes a new start time when the check really starts: seven of seven that
    # were watched on 2026-12-29.
    passed = check_run(1, "lint")
    passed["started_at"] = started_at
    github.set_runs(passed)
    _, output, _ = run()
    assert (output["answer"], output["reasons"]) == ("ready", [])
    # An older look, with the check still waiting, cannot take the place of this one.
    github.set_runs(check_run(1, "lint", status=status, conclusion=None))
    assert _codes(run()[1]) == ["EVIDENCE_COHERENCE_UNCERTAIN"]
    github.set_runs(passed)
    assert run()[1]["answer"] == "ready"


def test_a_workflow_that_gets_its_approval_turns_the_answer_to_ready(
    run: Run, github: FakeGitHub
) -> None:
    github.suites.append(check_suite(2, "completed", "action_required"))
    _, output, _ = run()
    assert _codes(output) == ["WORKFLOW_NOT_FINISHED"]
    # The same suite moves on before its first check exists.
    later = "2026-12-26T10:02:00Z"
    github.suites[-1] = check_suite(2, "queued", updated_at=later)
    _, output, _ = run()
    assert _codes(output) == ["WORKFLOW_NOT_FINISHED"]
    later = "2026-12-26T10:05:00Z"
    github.suites[-1] = check_suite(2, "completed", "success", runs=1, updated_at=later)
    github.set_runs(check_run(1, "lint"), check_run(2, "tests"))
    _, output, _ = run()
    assert (output["answer"], output["reasons"]) == ("ready", [])


def test_an_older_look_at_a_workflow_cannot_replace_a_newer_one(
    run: Run, github: FakeGitHub
) -> None:
    newer = check_suite(
        2, "completed", "startup_failure", updated_at="2026-12-26T10:02:00Z"
    )
    github.suites.append(newer)
    assert run()[1]["answer"] == "not ready"
    github.suites[-1] = check_suite(2, "queued")
    assert _codes(run()[1]) == ["EVIDENCE_COHERENCE_UNCERTAIN"]


def test_a_workflow_that_ends_without_a_new_check_turns_the_answer_to_ready(
    run: Run, github: FakeGitHub
) -> None:
    # Between two jobs, all checks that exist have passed, but more may come.
    github.suites[0] = check_suite(1, "in_progress", runs=1)
    assert _codes(run()[1]) == ["WORKFLOW_NOT_FINISHED"]
    # Everything within the same second, which is as exact as GitHub's times are.
    github.suites[0] = check_suite(1, "completed", "success", runs=1)
    assert run()[1]["answer"] == "ready"


def test_a_record_from_before_workflows_were_read_does_not_block(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    github.suites.append(check_suite(2, "completed", "startup_failure"))
    with monkeypatch.context() as before:
        before.setattr(preparedness, "_workflows", lambda _: None)
        assert run()[1]["answer"] == "ready"  # The fault, saved as it was then.
    assert _codes(run()[1]) == ["WORKFLOW_FAILED_TO_START"]
    # The new record took its place, so an older look is refused again.
    github.suites[-1] = check_suite(2, "queued", updated_at="2026-12-26T09:58:00Z")
    assert _codes(run()[1]) == ["EVIDENCE_COHERENCE_UNCERTAIN"]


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


def test_a_reviewer_whose_last_review_was_dismissed_no_longer_counts(
    run: Run, github: FakeGitHub
) -> None:
    # The older objection was never dismissed. GitHub leaves this reviewer out too:
    # seen in 12 public pull requests on 2026-12-29.
    github.reviews = [
        review(1, 5, "CHANGES_REQUESTED"),
        review(2, 5, "DISMISSED", minute=1),
    ]
    assert run()[1]["answer"] == "ready"
    # A new objection after the dismissal counts again.
    github.reviews.append(review(3, 5, "CHANGES_REQUESTED", minute=2))
    assert _codes(run()[1]) == ["CURRENT_HEAD_CHANGES_REQUESTED"]


def test_an_older_review_does_not_hide_two_opinions_in_one_second(
    run: Run, github: FakeGitHub
) -> None:
    # The older one has the highest number, so it is looked at last.
    github.reviews = [
        review(5, 8, "CHANGES_REQUESTED", minute=1),
        review(6, 8, "APPROVED", minute=1),
        review(9, 8, "APPROVED"),
    ]
    assert _codes(run()[1]) == ["REVIEW_AMBIGUITY"]


def test_an_added_review_older_than_the_newest_saved_one_cannot_be_ordered(
    run: Run, github: FakeGitHub
) -> None:
    # A comment marks a time too, although it never counts itself.
    saved: list[object] = [
        review(1, 8, "APPROVED"),
        review(3, 8, "COMMENTED", minute=2),
    ]
    github.reviews = saved
    assert run()[1]["answer"] == "ready"
    github.reviews = [*saved, review(2, 9, "APPROVED", minute=1)]
    assert _codes(run()[1]) == ["EVIDENCE_COHERENCE_UNCERTAIN"]


@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "DISMISSED"])
@pytest.mark.parametrize("seen_before", [False, True])
def test_two_opinions_of_one_reviewer_in_one_second_cannot_be_told(
    run: Run, github: FakeGitHub, state: str, seen_before: bool
) -> None:
    # The review with the lower number may have been sent last.
    other = "APPROVED" if state == "CHANGES_REQUESTED" else "CHANGES_REQUESTED"
    first, second = review(6, 8, state), review(5, 8, other)
    if seen_before:
        github.reviews = [first]
        run()
    github.reviews = [second, first]
    for _ in range(2):
        assert _codes(run()[1]) == ["REVIEW_AMBIGUITY"]
    # What the reviewer says later is clear again.
    github.reviews.append(review(7, 8, "APPROVED", minute=1))
    assert run()[1]["answer"] == "ready"


@pytest.mark.parametrize("state", ["APPROVED", "DISMISSED"])
def test_two_opinions_in_one_second_without_an_objection_are_clear(
    run: Run, github: FakeGitHub, state: str
) -> None:
    github.reviews = [review(5, 8, "APPROVED"), review(6, 8, state)]
    assert run()[1]["answer"] == "ready"


def test_a_sent_comment_without_a_commit_does_not_block(
    run: Run, github: FakeGitHub
) -> None:
    # Seen on GitHub: 19 of the 149 reviews of one pull request name no commit.
    comment = review(5, 8, "COMMENTED")
    github.reviews = [comment | {"commit_id": None}, review(6, 9, "APPROVED")]
    for _ in range(2):
        assert run()[1]["answer"] == "ready"
    github.reviews.append(review(7, 9, "CHANGES_REQUESTED", minute=1))
    for _ in range(2):
        assert run()[1]["answer"] == "not ready"
    # An older look, from before the objection, must not take its place.
    del github.reviews[-1]
    assert run()[1]["answer"] == "cannot tell"


def test_a_comment_that_loses_its_commit_does_not_block_a_later_check(
    run: Run, github: FakeGitHub
) -> None:
    comment = review(5, 8, "COMMENTED")
    github.reviews = [comment]
    assert run()[1]["answer"] == "ready"
    comment["commit_id"] = None
    for _ in range(2):
        assert run()[1]["answer"] == "ready"
    github.reviews.append(review(6, 9, "CHANGES_REQUESTED", minute=1))
    assert run()[1]["answer"] == "not ready"


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED", "DISMISSED"])
@pytest.mark.parametrize("seen_before", [False, True])
def test_any_other_review_without_a_commit_cannot_be_told(
    run: Run, github: FakeGitHub, state: str, seen_before: bool
) -> None:
    other = review(5, 8, state)
    github.reviews = [other]
    if seen_before:
        run()
    other["commit_id"] = None
    assert "REVIEW_AMBIGUITY" in _codes(run()[1])


@pytest.mark.parametrize("seen_before", [False, True])
@pytest.mark.parametrize("without", [(), TIME_AND_COMMIT])
def test_a_comment_of_a_deleted_account_does_not_count(
    run: Run, github: FakeGitHub, seen_before: bool, without: tuple[str, ...]
) -> None:
    comment, approval = review(5, 8, "COMMENTED"), review(6, 9, "APPROVED", minute=1)
    github.reviews = [comment, approval]
    if seen_before:
        assert run()[1]["answer"] == "ready"
    comment |= dict.fromkeys(("user", *without))
    for _ in range(2):
        assert run()[1]["answer"] == "ready"
    github.reviews.append(review(7, 9, "CHANGES_REQUESTED", minute=2))
    for _ in range(2):
        assert run()[1]["answer"] == "not ready"


@pytest.mark.parametrize(
    "state", ["APPROVED", "CHANGES_REQUESTED", "DISMISSED", "PENDING"]
)
def test_any_other_review_of_a_deleted_account_cannot_be_told(
    run: Run, github: FakeGitHub, state: str
) -> None:
    github.reviews = [review(5, 8, state) | {"user": None}, review(6, 9, "APPROVED")]
    _, output, _ = run()
    assert (output["answer"], output["saved"]) == ("cannot tell", False)
    assert _codes(output) == ["EVIDENCE_MALFORMED_RESPONSE"]


def test_a_comment_of_a_deleted_account_still_belongs_to_this_pull_request(
    run: Run, github: FakeGitHub
) -> None:
    comment = review(5, 8, "COMMENTED") | {"user": None}
    github.reviews = [comment | {"pull_request_url": "https://api.github.com/x"}]
    assert run()[1]["answer"] == "cannot tell"


@pytest.mark.parametrize("without", [("submitted_at",), ("commit_id", "submitted_at")])
def test_a_comment_without_a_time_does_not_block_a_later_check(
    run: Run, github: FakeGitHub, without: tuple[str, ...]
) -> None:
    comment = review(5, 8, "COMMENTED") | dict.fromkeys(without)
    github.reviews = [comment, review(6, 9, "APPROVED")]
    for _ in range(2):
        assert run()[1]["answer"] == "ready"
    objection = review(7, 9, "CHANGES_REQUESTED", minute=1)
    github.reviews.append(objection)
    for _ in range(2):
        assert run()[1]["answer"] == "not ready"
    # An older look, from before the objection, must not take its place.
    github.reviews.remove(objection)
    assert run()[1]["answer"] == "cannot tell"


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED", "DISMISSED"])
def test_any_other_review_without_a_time_cannot_be_told(
    run: Run, github: FakeGitHub, state: str
) -> None:
    github.reviews = [review(5, 8, state) | {"submitted_at": None}]
    for _ in range(2):
        assert "REVIEW_AMBIGUITY" in _codes(run()[1])


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED"])
def test_an_opinion_that_comes_back_with_another_commit_cannot_be_told(
    run: Run, github: FakeGitHub, state: str
) -> None:
    opinion = review(5, 8, state)
    github.reviews = [opinion]
    first = run()[1]["answer"]
    assert first != "cannot tell"
    opinion["commit_id"] = "e" * 40
    assert run()[1]["answer"] == "cannot tell"
    opinion["commit_id"] = review(5, 8, state)["commit_id"]
    assert run()[1]["answer"] == first


def test_a_saved_comment_that_disappears_does_not_block_a_later_check(
    run: Run, github: FakeGitHub
) -> None:
    approval, comment = review(5, 8, "APPROVED"), review(6, 9, "COMMENTED", minute=1)
    github.reviews = [approval, comment]
    assert run()[1]["answer"] == "ready"
    github.reviews = [approval]
    for _ in range(2):
        assert run()[1]["answer"] == "ready"
    # A new objection counts, also when it comes together with the loss of a comment.
    github.reviews = [approval, review(7, 9, "CHANGES_REQUESTED", minute=2)]
    for _ in range(2):
        assert run()[1]["answer"] == "not ready"
    # An older look, from before the objection, must not take its place.
    github.reviews = [approval, comment]
    assert run()[1]["answer"] == "cannot tell"


@pytest.mark.parametrize("meanwhile", ["gone", "without a time", "another one"])
def test_a_comment_that_returns_does_not_block_a_later_check(
    run: Run, github: FakeGitHub, meanwhile: str
) -> None:
    comment, approval = review(5, 9, "COMMENTED"), review(6, 8, "APPROVED", minute=1)
    github.reviews = [comment, approval]
    assert run()[1]["answer"] == "ready"
    # One look differs, and is saved because a second check has passed.
    looks: dict[str, list[object]] = {
        "gone": [approval],
        "without a time": [comment | {"submitted_at": None}, approval],
        "another one": [approval, review(7, 9, "COMMENTED", minute=2)],
    }
    github.reviews = looks[meanwhile]
    github.set_runs(check_run(1, "lint"), check_run(2, "tests"))
    assert run()[1]["answer"] == "ready"
    github.reviews = [comment, approval]
    for _ in range(2):
        assert run()[1]["answer"] == "ready"
    github.set_runs(check_run(1, "lint"), check_run(2, "tests"), check_run(3, "docs"))
    assert run()[1]["answer"] == "ready"


def test_a_comment_that_gets_an_older_time_does_not_block_a_later_check(
    run: Run, github: FakeGitHub
) -> None:
    comment, approval = review(5, 9, "COMMENTED"), review(6, 8, "APPROVED", minute=1)
    github.reviews = [comment | {"submitted_at": None}, approval]
    assert run()[1]["answer"] == "ready"
    github.reviews = [comment, approval]
    for _ in range(2):
        assert run()[1]["answer"] == "ready"


@pytest.mark.parametrize("seed", range(6))
def test_comments_never_change_what_a_later_check_says(
    run: Run, github: FakeGitHub, seed: int
) -> None:
    # Made-up histories. Opinions come in order and stay; comments do as they like.
    luck = Random(seed)
    comments: list[dict[str, object]] = []
    opinions: list[dict[str, object]] = []
    runs = [check_run(1, "lint")]
    base: Any = github.pull["base"]
    kept = base["repo"]["id"]

    def answer(repository_id: int) -> tuple[object, list[str]]:
        base["repo"]["id"] = repository_id
        output = run()[1]
        return output["answer"], _codes(output)

    for look in range(7):
        number, minute = 10 * look + 1, 5 * look
        if look % 2 == 0 or luck.random() < 0.5:
            comments.append(review(number, 9, "COMMENTED", minute=minute))
        if look == 0 or luck.random() < 0.4:
            state = luck.choice(["APPROVED", "CHANGES_REQUESTED"])
            reviewer = luck.choice([7, 8])
            opinions.append(review(number + 1, reviewer, state, minute=minute + 1))
        elif luck.random() < 0.2:
            luck.choice(opinions)["state"] = "DISMISSED"
        if luck.random() < 0.5:
            runs.append(check_run(look + 2, f"job {look}"))
        github.set_runs(*runs)
        shown = [
            comment | {name: None for name in TIME_AND_COMMIT if luck.random() < 0.2}
            for comment in comments
            if luck.random() < 0.6
        ]
        github.reviews = [*shown, *opinions]
        assert answer(kept) == answer(next(REPOSITORY_IDS)), f"{look=}"
    # An opinion that is gone still blocks, whatever the comments do.
    github.reviews = [*comments, *opinions[1:]]
    assert answer(kept)[0] == "cannot tell"


@pytest.mark.parametrize("state", ["APPROVED", "CHANGES_REQUESTED", "DISMISSED"])
def test_any_other_saved_review_that_disappears_cannot_be_told(
    run: Run, github: FakeGitHub, state: str
) -> None:
    comment = review(6, 9, "COMMENTED", minute=1)
    github.reviews = [review(5, 8, state), comment]
    assert run()[1]["answer"] != "cannot tell"
    for left in ([comment], [], [comment | {"id": 5}]):
        github.reviews = list(left)
        assert "EVIDENCE_COHERENCE_UNCERTAIN" in _codes(run()[1])


def _with_an_unsent_review(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> dict[str, object]:
    """GitHub shows an unsent review only to the person who writes it."""

    monkeypatch.setenv("GITHUB_STEWARD_TOKEN", "made-up-token")
    github.token = "made-up-token"
    unsent = review(5, 9, "PENDING")
    del unsent["submitted_at"]
    github.reviews = [review(1, 8, "APPROVED"), unsent]
    return unsent


def test_an_unsent_review_does_not_change_a_repeated_answer(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    unsent = _with_an_unsent_review(github, monkeypatch)
    assert run()[1]["answer"] == "ready"
    assert run()[1]["answer"] == "ready"
    unsent["body"] = "changed"
    assert run()[1]["answer"] == "ready"
    github.reviews.remove(unsent)
    assert run()[1]["answer"] == "ready"
    github.reviews.append(unsent)
    assert run()[1]["answer"] == "ready"


def test_an_unsent_review_without_a_commit_does_not_count(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    unsent = _with_an_unsent_review(github, monkeypatch)
    unsent["commit_id"] = None
    assert run()[1]["answer"] == "ready"
    github.reviews.remove(unsent)
    assert run()[1]["answer"] == "ready"
    github.reviews.append(unsent)
    assert run()[1]["answer"] == "ready"
    # A review that was sent, but names no commit, can still hide an objection.
    github.reviews.append(review(6, 7, "CHANGES_REQUESTED") | {"commit_id": None})
    assert _codes(run()[1])[-1:] == ["REVIEW_AMBIGUITY"]


@pytest.mark.parametrize(
    ("state", "answer"), [("COMMENTED", "ready"), ("CHANGES_REQUESTED", "not ready")]
)
def test_a_review_sent_in_the_same_second_as_a_saved_one_is_newer(
    run: Run, github: FakeGitHub, state: str, answer: str
) -> None:
    # A review gets its number when it is started, so the later one can be lower.
    first = review(6, 8, "COMMENTED")
    github.reviews = [first]
    assert run()[1]["answer"] == "ready"
    github.reviews = [review(5, 9, state), first]
    for _ in range(2):
        assert run()[1]["answer"] == answer
    # An older look, from before the second one, must not take its place. Without a
    # comment it shows the same reviews that count.
    github.reviews = [first]
    older = "ready" if state == "COMMENTED" else "cannot tell"
    assert run()[1]["answer"] == older


@pytest.mark.parametrize(
    ("state", "answer"),
    [
        ("COMMENTED", "ready"),
        ("APPROVED", "ready"),
        ("CHANGES_REQUESTED", "not ready"),
    ],
)
def test_an_unsent_review_counts_from_the_moment_it_is_sent(
    run: Run,
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    answer: str,
) -> None:
    unsent = _with_an_unsent_review(github, monkeypatch)
    assert run()[1]["answer"] == "ready"
    before = github.reviews
    github.reviews = [before[0], review(5, 9, state, minute=3)]
    assert run()[1]["answer"] == answer
    assert run()[1]["answer"] == answer
    # An older look, from before it was sent, must not take the place of the newer one.
    # Without a comment it shows the same reviews that count.
    github.reviews = [before[0], unsent]
    older = "ready" if state == "COMMENTED" else "cannot tell"
    assert run()[1]["answer"] == older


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


@pytest.mark.parametrize(
    ("failed", "passed"),
    [("Maße", "Masse"), ("prüfung ß", "PRÜFUNG SS"), ("\u212aelvin", "kelvin")],
)
@pytest.mark.parametrize("state", ["failure", "error", "pending"])
def test_a_status_is_not_hidden_by_another_name(
    run: Run, github: FakeGitHub, failed: str, passed: str, state: str
) -> None:
    github.statuses = [
        commit_status(2, passed, "success"),
        commit_status(1, failed, state),
    ]
    for _ in range(2):
        assert run()[1]["answer"] == "not ready"
    github.statuses.insert(0, commit_status(3, failed, "success"))
    for _ in range(2):
        assert run()[1]["answer"] == "ready"


def test_capital_letters_do_not_make_another_status(
    run: Run, github: FakeGitHub
) -> None:
    github.statuses = [
        commit_status(2, "ci/docs", "success"),
        commit_status(1, "CI/Docs", "failure"),
    ]
    _, output, _ = run()
    assert output["answer"] == "ready"
    assert output["statuses"] == [{"name": "ci/docs", "outcome": "SATISFIED"}]
    assert run("--require-status", "Ci/Docs")[1]["answer"] == "ready"


@pytest.mark.parametrize(
    ("states", "answer"),
    [
        # GitHub may take both names for one, and then the newer one counts.
        ({"prüfung": "success", "PRÜFUNG": "failure"}, "cannot tell"),
        ({"prüfung": "failure", "PRÜFUNG": "success"}, "cannot tell"),
        ({"PRÜFUNG": "success"}, "cannot tell"),
        ({"prüfung": "success", "PRÜFUNG": "success"}, "ready"),
        ({"prüfung": "failure", "PRÜFUNG": "failure"}, "not ready"),
        ({"prüfung": "success", "tests": "failure"}, "ready"),
        ({"tests": "success"}, "not ready"),
    ],
)
def test_a_named_status_with_a_similar_name_beside_it(
    run: Run, github: FakeGitHub, states: dict[str, str], answer: str
) -> None:
    github.statuses = [
        commit_status(number, name, state)
        for number, (name, state) in enumerate(states.items(), start=1)
    ]
    _, output, _ = run("--require-status", "Prüfung")
    assert output["answer"] == answer
    assert ("STATUS_AMBIGUITY" in _codes(output)) == (answer == "cannot tell")


@pytest.mark.parametrize("state", ["failure", "error", "pending"])
def test_a_similar_name_can_have_another_length(
    run: Run, github: FakeGitHub, state: str
) -> None:
    github.statuses = [
        commit_status(2, "Maße", state),
        commit_status(1, "Masse", "success"),
    ]
    for name in ("Masse", "Maße"):
        _, output, _ = run("--require-status", name)
        assert (output["answer"], _codes(output)) == (
            "cannot tell",
            ["STATUS_AMBIGUITY"],
        )


def test_only_the_last_state_of_a_similar_name_counts(
    run: Run, github: FakeGitHub
) -> None:
    github.statuses = [
        commit_status(3, "PRÜFUNG", "success"),
        commit_status(2, "PRÜFUNG", "failure"),
        commit_status(1, "prüfung", "success"),
    ]
    assert run("--require-status", "prüfung")[1]["answer"] == "ready"


@pytest.mark.parametrize(
    ("states", "answer"),
    [
        ({"prüfung": "success", "PRÜFUNG": "failure"}, "not ready"),
        ({"prüfung": "failure", "PRÜFUNG": "success"}, "not ready"),
        ({"PRÜFUNG": "success"}, "not ready"),
        ({"prüfung": "success", "PRÜFUNG": "success"}, "ready"),
    ],
)
def test_two_similar_names_that_are_both_named_must_both_have_passed(
    run: Run, github: FakeGitHub, states: dict[str, str], answer: str
) -> None:
    github.statuses = [
        commit_status(number, name, state)
        for number, (name, state) in enumerate(states.items(), start=1)
    ]
    both = ("--require-status", "prüfung", "--require-status", "PRÜFUNG")
    assert run(*both)[1]["answer"] == answer


def test_a_shorter_status_name_that_an_older_version_saved_blocks_no_later_check(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    before: list[object] = [
        commit_status(2, "Masse", "success"),
        commit_status(1, "Maße", "failure"),
    ]
    github.statuses = before
    with monkeypatch.context() as older:
        for module in (acquisition, judgement):
            older.setattr(module, "status_context_key", str.casefold, raising=False)
        assert run()[1]["answer"] == "ready"  # The fault, saved as it was then.
    for _ in range(2):
        assert run()[1]["answer"] == "not ready"
    github.statuses = [commit_status(3, "Maße", "success"), *before]
    for _ in range(2):
        assert run()[1]["answer"] == "ready"
    # An older look must not take the place of the newer one.
    github.statuses = before
    assert "EVIDENCE_COHERENCE_UNCERTAIN" in _codes(run()[1])


def _change_the_base(github: FakeGitHub, changed: str, updated_at: str) -> None:
    """Another base branch: the newest commit stays, the lists can become others."""

    base: Any = github.pull["base"]
    github.pull["base"] = base | {"ref": "release", "sha": "e" * 40}
    github.pull["updated_at"] = updated_at
    if changed == "files":
        github.set_files(2)
    else:
        github.commits = [{"sha": "d" * 40}, *github.commits]
        github.pull["commits"] = len(github.commits)


@pytest.mark.parametrize("changed", ["files", "commits"])
def test_another_base_branch_does_not_block_later_checks(
    run: Run, github: FakeGitHub, changed: str
) -> None:
    assert run()[1]["answer"] == "ready"
    before = github.pull, github.files, github.commits
    github.pull = dict(github.pull)
    _change_the_base(github, changed, "2026-12-26T12:00:00Z")
    for _ in range(2):
        assert run()[1]["answer"] == "ready"
    after = github.pull, github.files, github.commits
    # An older look that arrives late must not take the place of the newer one.
    github.pull, github.files, github.commits = before
    assert _codes(run()[1]) == ["EVIDENCE_COHERENCE_UNCERTAIN"]
    github.pull, github.files, github.commits = after
    assert run()[1]["answer"] == "ready"
    github.reviews = [review(1, 5, "CHANGES_REQUESTED")]
    assert _codes(run()[1]) == ["CURRENT_HEAD_CHANGES_REQUESTED"]


@pytest.mark.parametrize("changed", ["files", "commits"])
def test_another_base_without_a_newer_time_cannot_be_told(
    run: Run, github: FakeGitHub, changed: str
) -> None:
    assert run()[1]["answer"] == "ready"
    _change_the_base(github, changed, "2026-12-26T10:00:00Z")
    for _ in range(2):
        assert _codes(run()[1]) == ["EVIDENCE_COHERENCE_UNCERTAIN"]
    # The next change of the pull request shows the order.
    github.pull["updated_at"] = "2026-12-26T10:00:01Z"
    assert run()[1]["answer"] == "ready"


def test_a_change_during_reading_cannot_be_told(run: Run, github: FakeGitHub) -> None:
    answer = github._answer

    def moving(request: httpx.Request) -> httpx.Response:
        github.pull["updated_at"] = f"2026-12-26T10:00:{len(github.requests):02d}Z"
        return answer(request)

    github._answer = moving  # type: ignore[method-assign]
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_UNSTABLE"]


@pytest.mark.parametrize("path", ["/files", "/commits"])
def test_a_commit_that_arrives_during_reading_gets_a_second_try(
    run: Run, github: FakeGitHub, path: str
) -> None:
    answer = github._answer
    items = github.files if path == "/files" else github.commits

    def arriving(request: httpx.Request) -> httpx.Response:
        # The first look still counts one item, the first list already holds two.
        if len(github.requests) <= 7 and request.url.path.endswith(f"/7{path}"):
            assert isinstance(items[0], dict)
            items.append({**items[0], "sha": "c" * 40, "filename": "src/new.py"})
            response = answer(request)
            items.pop()
            return response
        return answer(request)

    github._answer = arriving  # type: ignore[method-assign]
    code, output, _ = run()
    assert (code, output["answer"]) == (0, "ready")
    assert len(github.requests) > 19


def test_a_check_that_moves_to_the_next_page_gets_a_second_try(
    run: Run, github: FakeGitHub
) -> None:
    github.set_runs(*(check_run(number, f"job {number}") for number in range(1, 102)))
    answer = github._answer
    moved = False

    def moving(request: httpx.Request) -> httpx.Response:
        nonlocal moved
        response = answer(request)
        second_page = "check-runs" in str(request.url) and "page=2" in str(request.url)
        if second_page and not moved:
            moved = True
            body = response.json()
            body["check_runs"] = [check_run(1, "job 1")]
            return httpx.Response(200, json=body, headers=response.headers)
        return response

    github._answer = moving  # type: ignore[method-assign]
    code, output, _ = run()
    assert moved
    assert (code, output["answer"]) == (0, "ready")


@pytest.mark.parametrize("tries", [1, 2])
def test_checks_that_change_between_pages_get_a_second_try(
    run: Run, github: FakeGitHub, tries: int
) -> None:
    github.set_runs(*(check_run(number, f"job {number}") for number in range(1, 102)))
    answer = github._answer
    changed = 0

    def changing(request: httpx.Request) -> httpx.Response:
        nonlocal changed
        response = answer(request)
        second_page = "check-runs" in str(request.url) and "page=2" in str(request.url)
        if second_page and changed < tries:
            changed += 1
            body = response.json()
            body["total_count"] = 102
            return httpx.Response(200, json=body, headers=response.headers)
        return response

    github._answer = changing  # type: ignore[method-assign]
    code, output, _ = run()
    if tries == 1:
        assert (code, output["answer"]) == (0, "ready")
    else:
        assert (code, output["answer"]) == (1, "cannot tell")
        assert _codes(output) == ["EVIDENCE_UNSTABLE"]


def test_a_list_with_one_workflow_twice_and_one_missing_cannot_be_told(
    run: Run, github: FakeGitHub
) -> None:
    # GitHub counts 101. The second page repeats one entry of the first, so nobody
    # knows what the missing one says.
    first_page = [check_suite(500 + index, app_id=254) for index in range(100)]
    github.suites = [*first_page, first_page[-1]]
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_UNSTABLE"]
    github.suites = [*first_page, check_suite(600, app_id=254)]
    assert run()[1]["answer"] == "ready"


def test_a_list_with_one_check_twice_and_one_missing_cannot_be_told(
    run: Run, github: FakeGitHub
) -> None:
    first_page = [check_run(number, f"job {number}") for number in range(1, 101)]
    github.set_runs(*first_page, first_page[-1])
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)


def test_a_list_with_one_status_twice_and_one_missing_cannot_be_told(
    run: Run, github: FakeGitHub
) -> None:
    # This list has no total, so the repeated entry is the only sign that it moved.
    first_page = [
        commit_status(number, f"job {number}", "success") for number in range(1, 101)
    ]
    github.statuses = [*first_page, first_page[-1]]
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_UNSTABLE"]
    github.statuses = [*first_page, commit_status(101, "job 101", "failure")]
    assert _codes(run()[1]) == ["REQUIRED_STATUS_FAILURE"]


def test_a_status_that_moves_to_the_next_page_gets_a_second_try(
    run: Run, github: FakeGitHub
) -> None:
    github.statuses = [
        commit_status(number, f"job {number}", "success")
        for number in range(101, 0, -1)
    ]
    answer = github._answer
    moved = False

    def moving(request: httpx.Request) -> httpx.Response:
        nonlocal moved
        response = answer(request)
        second_page = "/statuses" in str(request.url) and "page=2" in str(request.url)
        if second_page and not moved:
            # A new status came in, so the last one of page 1 is now on page 2.
            moved = True
            github.statuses.insert(0, commit_status(102, "job 102", "success"))
            return answer(request)
        return response

    github._answer = moving  # type: ignore[method-assign]
    code, output, _ = run()
    assert moved
    assert (code, output["answer"]) == (0, "ready")


@pytest.mark.parametrize("name", ["files", "commits", "reviews"])
def test_a_list_with_one_entry_twice_and_one_missing_cannot_be_told(
    run: Run, github: FakeGitHub, name: str
) -> None:
    # The length fits, so the repeated entry is the only sign that one is missing.
    if name == "files":
        github.set_files(101)
        entries = github.files
    elif name == "commits":
        entries = github.commits
        entries[:0] = [
            {"sha": f"{number:040x}", "commit": {"message": "x"}}
            for number in range(100)
        ]
        github.pull["commits"] = 101
    else:
        entries = github.reviews
        entries += [review(number, number, "COMMENTED") for number in range(1, 101)]
        entries.append(review(101, 101, "CHANGES_REQUESTED", minute=5))
    lost, entries[100] = entries[100], entries[99]
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_UNSTABLE"]
    entries[100] = lost
    blocked = ["CURRENT_HEAD_CHANGES_REQUESTED"] if name == "reviews" else []
    assert _codes(run()[1]) == blocked


@pytest.mark.parametrize("status", ["removed", "added"])
def test_two_files_shown_under_one_name_are_not_a_repeated_entry(
    run: Run, github: FakeGitHub, status: str
) -> None:
    # Removed and added again, or two names with signs that cannot be shown.
    github.set_files(2)
    first, second = github.files
    assert isinstance(first, dict) and isinstance(second, dict)
    second["filename"] = first["filename"]
    first["status"], second["status"] = status, "added"
    assert run()[1]["answer"] == "ready"


@pytest.mark.parametrize("status", ["queued", "completed"])
@pytest.mark.parametrize("time", ["0001-01-01T00:00:00Z", "0999-12-31T00:00:00Z"])
def test_an_empty_time_cannot_be_told_and_blocks_no_later_check(
    run: Run, github: FakeGitHub, status: str, time: str
) -> None:
    # Programs written in Go send the year 1 when they have no time.
    conclusion = "success" if status == "completed" else None
    check = check_run(1, "lint", status=status, conclusion=conclusion)
    real, check["started_at"] = check["started_at"], time
    github.set_runs(check)
    for _ in range(2):
        code, output, _ = run()
        assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
        assert _codes(output) == ["EVIDENCE_MALFORMED_RESPONSE"]
    check["started_at"] = real
    assert run()[1]["answer"] == ("ready" if status == "completed" else "not ready")


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_an_empty_time_that_an_older_version_saved_blocks_no_later_check(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    def as_before(value: str, _: str) -> datetime:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)

    check = check_run(1, "lint", status=status, conclusion=None)
    check["started_at"] = "0001-01-01T00:00:00Z"
    github.set_runs(check)
    with monkeypatch.context() as older:
        older.setattr(preparedness, "_github_timestamp", as_before)
        assert run()[1]["saved"] is True
    github.set_runs(check_run(1, "lint"))
    for _ in range(2):
        code, output, _ = run()
        assert (code, output["answer"]) == (0, "ready")


@pytest.mark.parametrize("status", ["queued", "in_progress"])
def test_a_saved_empty_time_gives_way_to_a_real_one_in_the_same_state(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    def as_before(value: str, _: str) -> datetime:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)

    check = check_run(1, "lint", status=status, conclusion=None)
    real, check["started_at"] = check["started_at"], "0001-01-01T00:00:00Z"
    github.set_runs(check)
    with monkeypatch.context() as older:
        older.setattr(preparedness, "_github_timestamp", as_before)
        assert run()[1]["saved"] is True
    check["started_at"] = real
    for _ in range(2):
        assert run()[1]["answer"] == "not ready"


@pytest.mark.parametrize("empty", ["started_at", "completed_at"])
def test_a_finished_check_saved_with_an_empty_time_blocks_no_later_check(
    run: Run,
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    postgres_engine: Engine,
    empty: str,
) -> None:
    check = check_run(1, "lint", conclusion="skipped")
    github.set_runs(check)
    assert run()[1]["saved"] is True
    # As a version of 2026-12-26 saved it: without the three zeros of the year.
    saved = {"started_at": "2026-12-26T10:00:00", "completed_at": "2026-12-26T10:01:00"}
    with postgres_engine.begin() as connection:
        changed = connection.execute(
            sa.text(
                "UPDATE current_observation_pointer SET ordering_key = replace("
                "ordering_key::text, :old, :new)::jsonb WHERE entity_id LIKE :entity"
            ),
            {
                "old": f'"{empty}": "{saved[empty]}.000000Z"',
                "new": f'"{empty}": "1-01-01T00:00:00.000000Z"',
                "entity": f"%{github.link_repository_id}%",
            },
        )
    assert changed.rowcount == 1
    for _ in range(2):
        assert run()[1]["answer"] == "ready"


def test_a_new_check_takes_the_place_of_a_saved_one_with_an_empty_time(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    def as_before(value: str, _: str) -> datetime:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)

    check = check_run(1, "lint", status="queued", conclusion=None)
    check["started_at"] = "0001-01-01T00:00:00Z"
    github.set_runs(check)
    with monkeypatch.context() as older:
        older.setattr(preparedness, "_github_timestamp", as_before)
        assert run()[1]["saved"] is True
    github.set_runs(check_run(2, "lint"))
    assert run()[1]["answer"] == "ready"


def _judge_with_an_empty_time(
    run: Run, monkeypatch: pytest.MonkeyPatch, entry: dict[str, object], field: str
) -> None:
    """Save the year 1 as an older version did, then show the real time again."""

    def as_before(value: str, _: str) -> datetime:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)

    real, entry[field] = entry[field], "0001-01-01T00:00:00Z"
    with monkeypatch.context() as older:
        older.setattr(preparedness, "_github_timestamp", as_before)
        assert run()[1]["saved"] is True
    entry[field] = real


@pytest.mark.parametrize("name", ["status", "review", "comment"])
def test_a_saved_empty_time_of_a_status_or_a_review_gives_way_to_a_real_one(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    status = commit_status(1, "docs", "success")
    opinion = review(5, 8, "COMMENTED" if name == "comment" else "APPROVED")
    github.statuses, github.reviews = [status], [opinion]
    if name == "status":
        _judge_with_an_empty_time(run, monkeypatch, status, "updated_at")
    else:
        _judge_with_an_empty_time(run, monkeypatch, opinion, "submitted_at")
    for _ in range(2):
        assert run()[1]["answer"] == "ready"


@pytest.mark.parametrize("name", ["status", "review"])
def test_a_saved_empty_time_never_excuses_another_result(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    status = commit_status(1, "docs", "failure")
    opinion = review(5, 8, "CHANGES_REQUESTED")
    github.statuses, github.reviews = [status], [opinion]
    if name == "status":
        _judge_with_an_empty_time(run, monkeypatch, status, "updated_at")
        status["state"] = "success"
    else:
        _judge_with_an_empty_time(run, monkeypatch, opinion, "submitted_at")
        opinion["state"] = "APPROVED"
    assert "EVIDENCE_COHERENCE_UNCERTAIN" in _codes(run()[1])


@pytest.mark.parametrize("name", ["status", "review"])
def test_an_older_entry_behind_a_saved_empty_time_cannot_be_ordered(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # The saved entry was the newest one. Its real time shows that again.
    status = commit_status(5, "docs", "success") | {
        "updated_at": "2026-12-26T10:05:00Z"
    }
    opinion = review(5, 8, "APPROVED", minute=5)
    github.statuses, github.reviews = [status], [opinion]
    if name == "status":
        _judge_with_an_empty_time(run, monkeypatch, status, "updated_at")
        github.statuses.append(commit_status(4, "docs", "failure"))
    else:
        _judge_with_an_empty_time(run, monkeypatch, opinion, "submitted_at")
        github.reviews.append(review(4, 8, "CHANGES_REQUESTED"))
    assert "EVIDENCE_COHERENCE_UNCERTAIN" in _codes(run()[1])


@pytest.mark.parametrize("place", ["check", "status", "file"])
def test_a_name_with_a_sign_that_cannot_be_saved_cannot_be_told(
    run: Run, github: FakeGitHub, place: str
) -> None:
    # PostgreSQL has no room for the sign NUL.
    if place == "check":
        github.set_runs(check_run(1, "li\0nt"))
    elif place == "status":
        github.statuses = [commit_status(1, "do\0cs", "success")]
    else:
        github.files[0]["filename"] = "a\0b"  # type: ignore[index]
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_MALFORMED_RESPONSE"]


@pytest.mark.parametrize("place", ["pull request", "check", "status", "review"])
def test_a_time_with_digits_of_another_script_cannot_be_told(
    run: Run, github: FakeGitHub, place: str
) -> None:
    time = "\uff12\uff10\uff12\uff16-12-26T10:00:00Z"
    if place == "pull request":
        github.pull["updated_at"] = time
    elif place == "check":
        github.set_runs(check_run(1, "lint") | {"started_at": time})
    elif place == "status":
        github.statuses = [commit_status(1, "docs", "success") | {"updated_at": time}]
    else:
        github.reviews = [review(1, 8, "COMMENTED") | {"submitted_at": time}]
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_MALFORMED_RESPONSE"]


@pytest.mark.parametrize("identifier", [None, "500", True])
def test_a_status_without_a_number_cannot_be_told(
    run: Run, github: FakeGitHub, identifier: object
) -> None:
    nameless = commit_status(500, "other", "success")
    nameless["id"] = identifier
    github.statuses.append(nameless)
    assert _codes(run()[1]) == ["EVIDENCE_MALFORMED_RESPONSE"]


@pytest.mark.parametrize("name", ["statuses", "reviews"])
@pytest.mark.parametrize("with_next", [False, True])
def test_a_list_that_names_a_page_without_a_link_to_it_cannot_be_told(
    run: Run, github: FakeGitHub, name: str, with_next: bool
) -> None:
    # The one entry on page 2 is the one that blocks.
    if name == "statuses":
        github.statuses = [
            commit_status(
                number, f"job {number}", "failure" if number == 1 else "success"
            )
            for number in range(101, 0, -1)
        ]
    else:
        github.reviews = [
            review(
                number, number, "CHANGES_REQUESTED" if number == 101 else "COMMENTED"
            )
            for number in range(1, 102)
        ]
    answer = github._answer

    def named(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        following = response.headers.get("Link")
        if request.url.path.endswith(name) and following is not None:
            last = following.replace('rel="next"', 'rel="last"')
            response.headers["Link"] = f"{following}, {last}" if with_next else last
        return response

    github._answer = named  # type: ignore[method-assign]
    code, output, _ = run()
    if with_next:
        assert (code, output["answer"]) == (0, "not ready")
    else:
        assert (code, output["answer"]) == (1, "cannot tell")
        assert _codes(output) == ["EVIDENCE_MALFORMED_RESPONSE"]


def _with_all_page_links(
    github: FakeGitHub, change: Callable[[int, dict[str, int]], None]
) -> None:
    """Name the pages of the statuses as GitHub does. `change` can spoil one answer."""

    answer = github._answer

    def linked(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        if not request.url.path.endswith("/statuses"):
            return response
        page = int(request.url.params.get("page", "1"))
        last = -(-len(github.statuses) // 100)
        links = {"prev": page - 1, "next": page + 1, "last": last, "first": 1}
        if page == 1:
            del links["prev"], links["first"]
        if page == last:
            del links["next"], links["last"]
        if page > last:
            del links["next"]  # Seen on GitHub: an empty page that leads back.
        change(page, links)
        response.headers.pop("Link", None)
        if links:
            url = str(request.url).split("&page=")[0]
            response.headers["Link"] = ", ".join(
                f'<{url}&page={number}>; rel="{name}"' for name, number in links.items()
            )
        return response

    github._answer = linked  # type: ignore[method-assign]


@pytest.mark.parametrize("kept", [(), ("prev", "first")])
def test_a_page_that_was_named_but_never_read_cannot_be_told(
    run: Run, github: FakeGitHub, kept: tuple[str, ...]
) -> None:
    # Page 1 names page 3 as the last. Page 2 does not lead there, and page 3 blocks.
    github.statuses = [
        commit_status(number, f"job {number}", "failure" if number == 1 else "success")
        for number in range(201, 0, -1)
    ]
    damaged = True

    def damage(page: int, links: dict[str, int]) -> None:
        if damaged and page == 2:
            for name in links.keys() - set(kept):
                del links[name]

    _with_all_page_links(github, damage)
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_UNSTABLE"]
    damaged = False
    assert _codes(run()[1]) == ["REQUIRED_STATUS_FAILURE"]


def _lengthen(github: FakeGitHub, name: str, length: int) -> list[object]:
    """Fill one list. Its last entry is the one that blocks, where one can."""

    if name == "files":
        github.set_files(length)
        return github.files
    if name == "commits":
        github.commits[:0] = [
            {"sha": f"{number:040x}", "commit": {"message": "x"}}
            for number in range(1, length)
        ]
        github.pull["commits"] = length
        return github.commits
    if name == "reviews":
        github.reviews = [
            review(number, number, "COMMENTED") for number in range(1, length)
        ]
        github.reviews.append(review(length, length, "CHANGES_REQUESTED", minute=5))
        return github.reviews
    if name == "statuses":
        github.statuses = [
            commit_status(number, f"job {number}", "success")
            for number in range(1, length)
        ]
        github.statuses.append(commit_status(length, "last job", "failure"))
        return github.statuses
    if name == "check-runs":
        github.runs = [
            check_run(number, f"job {number}") for number in range(1, length)
        ]
        github.runs.append(check_run(length, "last job", conclusion="failure"))
        return github.runs
    github.suites = [
        check_suite(number, "completed", "success", runs=1)
        for number in range(1, length)
    ]
    github.suites.append(check_suite(length, "completed", "startup_failure"))
    return github.suites


def _without_links(github: FakeGitHub, name: str) -> None:
    answer = github._answer

    def damaged(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        if request.url.path.endswith(f"/{name}"):
            response.headers.pop("Link", None)
        return response

    github._answer = damaged  # type: ignore[method-assign]


@pytest.mark.parametrize("length", [101, 201])
@pytest.mark.parametrize("name", ["reviews", "statuses"])
def test_a_full_page_without_any_link_is_not_taken_for_the_last_one(
    run: Run, github: FakeGitHub, name: str, length: int
) -> None:
    # These two lists have no total, so nothing else shows that a page is missing.
    _lengthen(github, name, length)
    _without_links(github, name)
    code, output, _ = run()
    assert (code, output["answer"]) == (0, "not ready")


@pytest.mark.parametrize("name", ["reviews", "statuses"])
@pytest.mark.parametrize("always", [True, False])
def test_a_short_page_before_the_last_one_misses_an_entry(
    run: Run, github: FakeGitHub, name: str, always: bool
) -> None:
    # On 2026-12-30, 33 real pages that name a next one had exactly 100 entries each.
    entries = _lengthen(github, name, 101)
    entries.insert(0, entries.pop())
    answer = github._answer
    damaged = 0

    def short(request: httpx.Request) -> httpx.Response:
        nonlocal damaged
        response = answer(request)
        first_page = (
            request.url.path.endswith(f"/{name}") and "Link" in response.headers
        )
        if not first_page or (damaged and not always):
            return response
        damaged += 1
        body = response.json()[1:]
        return httpx.Response(
            200, json=body, headers={"Link": response.headers["Link"]}
        )

    github._answer = short  # type: ignore[method-assign]
    code, output, _ = run()
    if always:
        assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
        assert _codes(output) == ["EVIDENCE_UNSTABLE"]
        assert damaged == 2
    else:
        assert (code, output["answer"]) == (0, "not ready")


@pytest.mark.parametrize("name", ["reviews", "statuses"])
@pytest.mark.parametrize("always", [True, False])
def test_a_named_page_that_comes_back_empty_misses_its_entries(
    run: Run, github: FakeGitHub, name: str, always: bool
) -> None:
    _lengthen(github, name, 101)
    answer = github._answer
    damaged = 0

    def empty(request: httpx.Request) -> httpx.Response:
        nonlocal damaged
        second_page = f"/{name}?" in str(request.url) and "page=2" in str(request.url)
        if not second_page or (damaged and not always):
            return answer(request)
        damaged += 1
        return httpx.Response(200, json=[])

    github._answer = empty  # type: ignore[method-assign]
    code, output, _ = run()
    if always:
        assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
        assert _codes(output) == ["EVIDENCE_UNSTABLE"]
    else:
        assert (code, output["answer"]) == (0, "not ready")


def test_a_full_page_that_comes_again_and_again_is_not_read_to_the_limit(
    run: Run, github: FakeGitHub
) -> None:
    _lengthen(github, "reviews", 100)
    answer = github._answer

    def same(request: httpx.Request) -> httpx.Response:
        return answer(httpx.Request("GET", str(request.url).split("&page=")[0]))

    github._answer = same  # type: ignore[method-assign]
    assert _codes(run()[1]) == ["EVIDENCE_UNSTABLE"]
    assert len(github.requests) < 17


@pytest.mark.parametrize("name", ["reviews", "statuses"])
@pytest.mark.parametrize("kept", [0, 1, 99])
@pytest.mark.parametrize("always", [True, False])
def test_a_short_page_without_any_link_is_not_taken_for_the_last_one(
    run: Run, github: FakeGitHub, name: str, kept: int, always: bool
) -> None:
    # The entry that blocks is on page 2, and nothing in page 1 tells that it exists.
    _lengthen(github, name, 101)
    answer = github._answer
    damaged = 0

    def short(request: httpx.Request) -> httpx.Response:
        nonlocal damaged
        response = answer(request)
        first_page = request.url.path.endswith(f"/{name}") and (
            "page" not in request.url.params
        )
        if not first_page or (damaged and not always):
            return response
        damaged += 1
        return httpx.Response(200, json=response.json()[:kept])

    github._answer = short  # type: ignore[method-assign]
    code, output, _ = run()
    if always:
        assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
        assert _codes(output) == ["EVIDENCE_UNSTABLE"]
    else:
        assert (code, output["answer"]) == (0, "not ready")


@pytest.mark.parametrize("name", ["files", "commits", "check-runs", "check-suites"])
def test_a_list_with_a_total_shows_by_itself_that_a_page_is_missing(
    run: Run, github: FakeGitHub, name: str
) -> None:
    _lengthen(github, name, 101)
    _without_links(github, name)
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert not any(
        f"/{name}?" in request and "page=2" in request for request in github.requests
    )


@pytest.mark.parametrize(
    ("name", "length", "pages"),
    [
        ("reviews", 0, 1),
        ("reviews", 99, 1),
        ("reviews", 100, 2),
        ("reviews", 101, 2),
        ("reviews", 200, 3),
        ("statuses", 99, 1),
        ("statuses", 100, 2),
        ("files", 100, 1),
        ("files", 101, 2),
        ("files", 1_176, 12),
        ("files", 2_100, 21),
        ("files", 2_101, 22),
        ("files", 3_000, 30),
        ("commits", 100, 1),
        ("commits", 250, 3),
        ("check-runs", 100, 1),
        ("check-runs", 201, 3),
        ("check-runs", 1_000, 10),
        ("check-suites", 100, 1),
        ("check-suites", 201, 3),
        ("check-suites", 1_000, 10),
    ],
)
def test_a_check_takes_as_many_requests_as_the_readme_says(
    run: Run, github: FakeGitHub, name: str, length: int, pages: int
) -> None:
    if length:
        _lengthen(github, name, length)
    assert run()[1]["saved"] is True
    # Every list is read twice, and the pull request itself three times. The page after a
    # full last one is asked for in both readings, the page after a short one only once.
    short = 1 if name in {"reviews", "statuses"} and length and length % 100 == 0 else 2
    assert len(github.requests) == 17 + 2 * (pages - 1) + short


@pytest.mark.parametrize("length", [1, 100, 101, 200, 201, 350])
def test_a_list_of_any_length_is_read_to_its_end(
    run: Run, github: FakeGitHub, length: int
) -> None:
    github.statuses = [
        commit_status(number, f"job {number}", "success")
        for number in range(length, 0, -1)
    ]
    _with_all_page_links(github, lambda page, links: None)
    code, output, _ = run()
    assert (code, output["answer"]) == (0, "ready")
    statuses = output["statuses"]
    assert isinstance(statuses, list)
    assert len(statuses) == length


def test_a_list_that_gets_shorter_while_it_is_read_gets_a_second_try(
    run: Run, github: FakeGitHub
) -> None:
    github.statuses = [
        commit_status(number, f"job {number}", "success")
        for number in range(201, 0, -1)
    ]

    def shorten(page: int, links: dict[str, int]) -> None:
        # The one entry of page 3 is gone before page 2 is asked for.
        if page == 1 and len(github.statuses) == 201:
            github.statuses.pop()

    _with_all_page_links(github, shorten)
    code, output, _ = run()
    assert (code, output["answer"]) == (0, "ready")


@pytest.mark.parametrize("name", ["reviews", "statuses"])
@pytest.mark.parametrize("length", [10_000, 10_001])
def test_a_list_that_is_too_long_is_named_as_such(
    run: Run, github: FakeGitHub, name: str, length: int
) -> None:
    # Exactly 100 full pages could go on, and page 101 is never asked for.
    _lengthen(github, name, length)
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert _codes(output) == ["EVIDENCE_CAP_EXCEEDED"]
    assert not any("&page=101" in request for request in github.requests)


def test_a_first_page_that_names_too_many_pages_is_named_as_too_long(
    run: Run, github: FakeGitHub
) -> None:
    _lengthen(github, "statuses", 10_001)
    _with_all_page_links(github, lambda page, links: None)
    assert _codes(run()[1]) == ["EVIDENCE_CAP_EXCEEDED"]


@pytest.mark.parametrize("name", ["check-suites", "check-runs"])
def test_a_list_shorter_than_its_own_total_cannot_be_told(
    run: Run, github: FakeGitHub, name: str
) -> None:
    answer = github._answer

    def short(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        if not request.url.path.endswith(name):
            return response
        body = response.json()
        body["total_count"] += 1
        return httpx.Response(200, json=body, headers=response.headers)

    github._answer = short  # type: ignore[method-assign]
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)


def test_a_workflow_that_moves_to_the_next_page_gets_a_second_try(
    run: Run, github: FakeGitHub
) -> None:
    github.suites = [check_suite(500 + index, app_id=254) for index in range(101)]
    answer = github._answer
    moved = False

    def moving(request: httpx.Request) -> httpx.Response:
        nonlocal moved
        response = answer(request)
        second_page = "check-suites" in str(request.url) and "page=2" in str(
            request.url
        )
        if second_page and not moved:
            moved = True
            body = response.json()
            body["check_suites"] = [check_suite(500, app_id=254)]
            return httpx.Response(200, json=body, headers=response.headers)
        return response

    github._answer = moving  # type: ignore[method-assign]
    code, output, _ = run()
    assert moved
    assert (code, output["answer"]) == (0, "ready")
    # One complete reading takes 21 requests here, so the first one was given up.
    assert len(github.requests) > 21


@pytest.mark.parametrize("identifier", [None, "500", True])
def test_a_workflow_entry_without_a_number_cannot_be_told(
    run: Run, github: FakeGitHub, identifier: object
) -> None:
    nameless = check_suite(500, app_id=254)
    nameless["id"] = identifier
    github.suites.append(nameless)
    assert _codes(run()[1]) == ["EVIDENCE_MALFORMED_RESPONSE"]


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


def test_a_database_without_tables_costs_no_request(
    run: Run,
    github: FakeGitHub,
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = sa.make_url(postgres_database_url).update_query_dict(
        {"options": "-csearch_path=nowhere"}
    )
    monkeypatch.setenv(
        "GITHUB_STEWARD_DATABASE_URL", url.render_as_string(hide_password=False)
    )
    code, output, error = run()
    assert (code, output) == (1, {"outcome": "PERSISTENCE_FAILURE"})
    assert "alembic upgrade head" in error
    assert github.requests == []


@pytest.mark.parametrize(
    "table",
    [
        "preparedness_profile",
        "canonical_observation",
        "analysis_view",
        "analysis_view_observation",
        "current_observation_pointer",
        "preparedness_assessment",
        "preparedness_assessment_evidence",
    ],
)
def test_facts_rules_and_answer_are_saved_together_or_not_at_all(
    run: Run, postgres_engine: Engine, table: str
) -> None:
    def after(_: Connection, __: object, statement: str, *___: object) -> None:
        if statement.startswith(f"INSERT INTO {table} "):
            raise sa.exc.OperationalError(statement, None, Exception("gone"))

    def rows() -> dict[str, int]:
        return {name: _count(postgres_engine, t) for name, t in metadata.tables.items()}

    before = rows()
    sa.event.listen(Engine, "after_cursor_execute", after)
    try:
        code, output, _ = run()
    finally:
        sa.event.remove(Engine, "after_cursor_execute", after)
    assert (code, output) == (1, {"outcome": "PERSISTENCE_FAILURE"})
    assert rows() == before
    code, output, _ = run()
    assert (code, output["answer"]) == (0, "ready")
    assert rows()[table] > before[table]


def _wait_until_blocked(engine: Engine, other: Thread) -> None:
    waiting = sa.text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    deadline = time.monotonic() + 20
    while other.is_alive() and time.monotonic() < deadline:
        with engine.connect() as connection:
            if connection.scalar(waiting):
                return
        time.sleep(0.02)


@pytest.mark.parametrize("earlier", [0, 1])
def test_two_checks_at_the_same_moment_both_keep_their_answer(
    run: Run, github: FakeGitHub, postgres_engine: Engine, earlier: int
) -> None:
    # Without an earlier check, both want to save the same rules for the first time.
    for _ in range(earlier):
        assert run()[0] == 0
    codes: list[int] = []
    command = ["check-public-pr", "--owner", "example", "--repo", "project"]
    threads = [
        Thread(target=lambda: codes.append(cli.main([*command, "--pull", "7"])))
        for _ in range(2)
    ]
    about_to_commit, go_on = Event(), Event()

    def before_commit(_: Connection) -> None:
        if current_thread() is threads[0]:
            about_to_commit.set()
            go_on.wait(40)

    sa.event.listen(Engine, "commit", before_commit)
    try:
        threads[0].start()
        assert about_to_commit.wait(20)
        threads[1].start()
        _wait_until_blocked(postgres_engine, threads[1])
    finally:
        go_on.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(40)
        sa.event.remove(Engine, "commit", before_commit)
    with postgres_engine.connect() as connection:
        saved = connection.scalar(
            sa.select(sa.func.count())
            .select_from(preparedness_assessment)
            .where(preparedness_assessment.c.repository_id == github.link_repository_id)
        )
    assert (codes, saved) == ([0, 0], earlier + 2)


def test_two_checks_that_save_the_same_rules_in_a_tie_both_keep_their_answer(
    run: Run, github: FakeGitHub
) -> None:
    # Both wait right before they save, so neither can see the other one's rules. Who
    # comes first is luck: a wrong version lost about six of ten ties.
    command = ["check-public-pr", "--owner", "example", "--repo", "project"]
    both = Barrier(2)

    def before(_: Connection, __: object, statement: str, *___: object) -> None:
        if statement.startswith("INSERT INTO preparedness_profile"):
            both.wait(20)

    codes: list[int] = []
    sa.event.listen(Engine, "before_cursor_execute", before)
    try:
        for _ in range(12):
            repository_id = next(REPOSITORY_IDS)
            github.pull["base"]["repo"]["id"] = repository_id  # type: ignore[index]
            with ThreadPoolExecutor(2) as pool:
                codes += pool.map(cli.main, [[*command, "--pull", "7"]] * 2)
    finally:
        sa.event.remove(Engine, "before_cursor_execute", before)
    assert codes == [0] * 24


@pytest.mark.parametrize("position", [0, 1])
@pytest.mark.parametrize("name", [".", ".."])
def test_a_name_that_is_only_a_path_step_is_a_wrong_argument(
    run: Run,
    github: FakeGitHub,
    capsys: pytest.CaptureFixture[str],
    position: int,
    name: str,
) -> None:
    names = ["example", "project"]
    names[position] = name
    code = cli.main(
        ["check-public-pr", "--owner", names[0], "--repo", names[1], "--pull", "7"]
    )
    assert json.loads(capsys.readouterr().out) == {"outcome": "INVALID_REQUEST"}
    assert (code, github.requests) == (2, [])


def test_every_reason_has_a_plain_meaning() -> None:
    assert set(REASON_MEANINGS) == set(PreparednessReasonCode)


@pytest.mark.parametrize("value", ["lint", "0:lint", "x:lint", "15368:"])
def test_malformed_required_check_is_a_usage_error(run: Run, value: str) -> None:
    with pytest.raises(SystemExit) as raised:
        run("--require-check", value)
    assert raised.value.code == 2


def test_a_token_and_a_readable_report(
    run: Run,
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GITHUB_STEWARD_TOKEN", "made-up-token")
    github.token = "made-up-token"
    github.set_runs(
        check_run(1, "lint"), check_run(2, "[ready](x)", conclusion="failure")
    )
    report = tmp_path / "report.md"
    report.write_text("before\n", encoding="utf-8")
    code, output, error = run("--report", str(report))
    shown = report.read_text(encoding="utf-8")
    assert (code, output["answer"], error) == (0, "not ready", "")
    assert shown.startswith("before\n## Pull request 7: not ready\n")
    assert "- `[ready](x)`: a required check did not pass\n" in shown
    assert "made-up-token" not in shown + json.dumps(output)


def test_a_malformed_token_is_a_failure_without_an_answer(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_STEWARD_TOKEN", "two words")
    code, output, error = run()
    assert (code, output) == (1, {"outcome": "INVALID_REQUEST"})
    assert "token" in error
    assert "two words" not in error


def test_a_report_that_cannot_be_written_costs_no_request(
    run: Run, github: FakeGitHub, tmp_path: Path
) -> None:
    code, output, error = run("--report", str(tmp_path / "missing" / "report.md"))
    assert (code, output) == (1, {"outcome": "INVALID_REQUEST"})
    assert "report" in error
    assert github.requests == []


def test_a_check_that_is_stopped_by_hand_says_so_in_its_report(
    run: Run, github: FakeGitHub, tmp_path: Path
) -> None:
    def stop(_: httpx.Request) -> httpx.Response:
        raise KeyboardInterrupt

    github._answer = stop  # type: ignore[method-assign, assignment]
    report = tmp_path / "report.md"
    with pytest.raises(KeyboardInterrupt):
        run("--report", str(report))
    assert report.read_text("utf-8").startswith("## Pull request 7: no answer\n")


@pytest.mark.parametrize("when", ["the answer is printed", "the database is closed"])
def test_a_check_that_is_stopped_after_saving_does_not_deny_its_answer(
    run: Run,
    postgres_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    when: str,
) -> None:
    def stop(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    if when == "the answer is printed":
        monkeypatch.setattr("builtins.print", stop)
    else:
        monkeypatch.setattr(Engine, "dispose", stop)
    before = _count(postgres_engine, preparedness_assessment)
    report = tmp_path / "report.md"
    with pytest.raises(KeyboardInterrupt):
        run("--report", str(report))
    monkeypatch.undo()
    assert _count(postgres_engine, preparedness_assessment) == before + 1
    shown = report.read_text("utf-8")
    assert shown.startswith("## Pull request 7: ")
    assert "nothing was judged" not in shown
    if when == "the answer is printed":
        assert shown.startswith("## Pull request 7: ready\n")


@pytest.fixture
def usual_signals() -> Iterator[None]:
    """What a command finds in a terminal. In the background Ctrl+C can be ignored."""

    before = {
        signal.SIGTERM: signal.signal(signal.SIGTERM, signal.SIG_DFL),
        signal.SIGINT: signal.signal(signal.SIGINT, signal.default_int_handler),
    }
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


def _signal_handlers() -> tuple[object, object]:
    return signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)


@pytest.mark.usefixtures("usual_signals")
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("when", ["the answer is saved", "the report is written"])
def test_a_stop_after_saving_waits_until_the_report_is_complete(
    run: Run,
    postgres_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    number: signal.Signals,
    when: str,
) -> None:
    def first_stop[**P, T](then: Callable[P, T]) -> Callable[P, T]:
        def stopped(*positional: P.args, **named: P.kwargs) -> T:
            signal.raise_signal(number)
            return then(*positional, **named)

        return stopped

    if when == "the answer is saved":
        monkeypatch.setattr(Engine, "dispose", first_stop(Engine.dispose))
    else:
        monkeypatch.setattr(cli, "markdown_report", first_stop(markdown_report))
    before = _count(postgres_engine, preparedness_assessment)
    report = tmp_path / "report.md"
    with pytest.raises((KeyboardInterrupt, SystemExit)) as stopped:
        run("--report", str(report))
    monkeypatch.undo()
    assert _count(postgres_engine, preparedness_assessment) == before + 1
    shown = report.read_text("utf-8")
    assert shown.startswith("## Pull request 7: ready\n")
    assert shown.endswith("It does not mean safe to merge.\n\n")
    # The stop itself is not forgotten.
    if number == signal.SIGTERM:
        assert isinstance(stopped.value, SystemExit)
        assert stopped.value.code == 128 + signal.SIGTERM
    else:
        assert isinstance(stopped.value, KeyboardInterrupt)


# The command in a process of its own. It tells in the file with the number argv[3] that
# the first stop can come: during the first request, or when the answer is saved.
IN_ITS_OWN_PROCESS = """
import os, sys, time
from tests.github_wire import FakeGitHub
from github_steward import cli
from github_steward.adapters.github.public_rest import PublicGitHubRestClient

github = FakeGitHub(int(sys.argv[1]))

def now():
    os.write(int(sys.argv[3]), b"x")

def reading(request):
    now()
    time.sleep(60)

check = cli._check

def checked(*arguments):
    result = check(*arguments)
    now()
    return result

if sys.argv[2] == "before the answer":
    github._answer = reading
else:
    cli._check = checked
cli.PublicGitHubRestClient = lambda token: PublicGitHubRestClient(
    token=token, transport=github.transport()
)
command = ["check-public-pr", "--owner", "example", "--repo", "project", "--pull", "7"]
sys.exit(cli.main([*command, *sys.argv[4:]]))
"""


@contextmanager
def _full_pipe(path: Path) -> Iterator[int]:
    """A pipe that is open for reading, but nobody reads."""

    os.mkfifo(path)
    reader = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    for size in (65_536, 1):
        with suppress(BlockingIOError):
            while True:
                os.write(reader, b"x" * size)
    try:
        yield reader
    finally:
        os.close(reader)


@contextmanager
def _held_terminal() -> Iterator[int]:
    """A terminal after Ctrl+S: it takes nothing until somebody lets it go on."""

    screen, terminal = pty.openpty()
    termios.tcflow(terminal, termios.TCOOFF)
    try:
        yield terminal
    finally:
        os.close(terminal)
        os.close(screen)


@pytest.mark.usefixtures("usual_signals")
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("first", ["before the answer", "after saving"])
@pytest.mark.parametrize("where", ["pipe", "terminal"])
def test_a_second_stop_ends_the_command_wherever_it_waits(
    postgres_database_url: str,
    tmp_path: Path,
    number: signal.Signals,
    first: str,
    where: str,
) -> None:
    started, telling = os.pipe()
    report = tmp_path / "report"
    output = _held_terminal() if where == "terminal" else _full_pipe(tmp_path / "out")
    with _full_pipe(report), output as unread:
        arguments = [str(next(REPOSITORY_IDS)), first, str(telling)]
        arguments += ["--report", str(report)]
        command = subprocess.Popen(
            [sys.executable, "-c", IN_ITS_OWN_PROCESS, *arguments],
            cwd=Path(__file__).parents[3],
            env={**os.environ, "GITHUB_STEWARD_DATABASE_URL": postgres_database_url},
            stdin=subprocess.DEVNULL,
            stdout=unread,
            stderr=unread,
            pass_fds=[telling],
        )
        os.close(telling)
        try:
            assert os.read(started, 1) == b"x"
            sent = 0
            while sent < 6 and command.poll() is None:
                time.sleep(0.3)
                command.send_signal(number)
                sent += 1
                with suppress(subprocess.TimeoutExpired):
                    command.wait(1)
        finally:
            command.kill()
            command.wait()
            os.close(started)
    # A shell shows 130 or 143 for it.
    assert (sent, command.returncode) == (2, -number)


@pytest.mark.usefixtures("usual_signals")
def test_the_answer_has_left_the_command_when_a_stop_no_longer_waits(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Python itself passes it on only after `main`, where a stop ends it at once.
    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    told = b""
    with open(writer, "w", encoding="utf-8") as output:
        with monkeypatch.context() as patch:
            patch.setattr("sys.stdout", output)
            command = ["check-public-pr", "--owner", "example", "--repo", "project"]
            assert cli.main([*command, "--pull", "7"]) == 0
        # Without a stop, everything is as the caller had it.
        assert _signal_handlers() == (signal.SIG_DFL, signal.default_int_handler)
        with suppress(BlockingIOError):
            told = os.read(reader, 65_536)
    os.close(reader)
    assert told[:17] == b'{"answer":"ready"'


@pytest.mark.usefixtures("usual_signals")
def test_a_check_that_is_told_to_end_says_so_in_its_report(
    run: Run, github: FakeGitHub, tmp_path: Path
) -> None:
    # What `timeout`, a service manager or a cancelled run sends.
    def end(_: httpx.Request) -> httpx.Response:
        signal.raise_signal(signal.SIGTERM)
        raise AssertionError("the signal was not handled")

    github._answer = end  # type: ignore[method-assign, assignment]
    report = tmp_path / "report.md"
    with pytest.raises(SystemExit) as stopped:
        run("--report", str(report))
    assert stopped.value.code == 128 + signal.SIGTERM
    assert _signal_handlers() == (signal.SIG_DFL, signal.SIG_DFL)
    assert report.read_text("utf-8").startswith("## Pull request 7: no answer\n")


def test_what_a_caller_set_for_the_end_signal_stays(
    run: Run, github: FakeGitHub
) -> None:
    answer = github._answer
    seen: list[object] = []

    def look(request: httpx.Request) -> httpx.Response:
        seen.append(signal.getsignal(signal.SIGTERM))
        return answer(request)

    github._answer = look  # type: ignore[method-assign]
    before = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        assert run()[1]["answer"] == "ready"
        assert set(seen) == {signal.SIG_IGN}
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, before)


def test_a_failed_check_says_so_in_its_report(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "GITHUB_STEWARD_DATABASE_URL", "postgresql+psycopg://x@127.0.0.1:1/none"
    )
    new, full = tmp_path / "new.md", tmp_path / "full.md"
    full.write_text("before\n", encoding="utf-8")
    for report in (new, full):
        code, output, _ = run("--report", str(report))
        assert (code, output) == (1, {"outcome": "PERSISTENCE_FAILURE"})
    shown = new.read_text(encoding="utf-8")
    assert shown.startswith("## Pull request 7: no answer\n")
    assert full.read_text(encoding="utf-8") == "before\n" + shown


def test_trying_the_report_file_first_keeps_what_is_in_it(
    run: Run, tmp_path: Path
) -> None:
    report = tmp_path / "report.md"
    report.write_text("before\n", encoding="utf-8")
    assert run("--report", str(report))[0] == 0
    lines = report.read_text(encoding="utf-8").splitlines()
    assert lines[:2] == ["before", "## Pull request 7: ready"]


def test_a_report_can_go_to_a_waiting_reader(run: Run, tmp_path: Path) -> None:
    # A pipe ends for its reader at the first close, so it may be opened only once.
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    with ThreadPoolExecutor(1) as other:
        read = other.submit(pipe.read_text, encoding="utf-8")
        opened: list[object] = []
        real_open = open

        def counted(path: object, *rest: Any, **named: Any) -> Any:
            opened.append(path)
            if opened.count(str(pipe)) > 1:
                raise OSError("opened twice")
            return real_open(path, *rest, **named)  # type: ignore[call-overload]

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("builtins.open", counted)
            code, output, _ = run("--report", str(pipe))
        assert (code, output["answer"]) == (0, "ready")
        assert "## Pull request 7: ready" in read.result(timeout=10)


def test_a_report_that_fails_at_the_end_is_a_failure(run: Run) -> None:
    # A full disk is noticed only while writing. The answer is saved and shown.
    code, output, error = run("--report", "/dev/full")
    assert (code, output["answer"], output["saved"]) == (1, "ready", True)
    assert "report" in error


def test_a_private_repository_is_refused_after_one_request(
    run: Run, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_STEWARD_TOKEN", "made-up-token")
    github.token = "made-up-token"
    github.pull["base"]["repo"]["private"] = True  # type: ignore[index]
    code, output, _ = run()
    assert (code, output["answer"], output["saved"]) == (1, "cannot tell", False)
    assert output["detail"] == "private repositories are not supported"
    assert len(github.requests) == 1


def test_a_person_sees_a_ready_answer_in_words(see: See) -> None:
    assert see() == (
        0,
        "Ready: example/project, pull request 7\n"
        "Checks that passed: 2\n"
        f"Judged commit: {HEAD}\n"
        '"ready" means ready for a person to review. It does not mean safe to merge.\n',
    )


def test_a_person_sees_what_stands_in_the_way(see: See, github: FakeGitHub) -> None:
    github.pull["draft"] = True
    github.set_runs(
        *(
            check_run(number, f"job {number}", conclusion="failure")
            for number in range(1, 7)
        ),
        check_run(7, "lint"),
    )
    assert see() == (
        0,
        "Not ready: example/project, pull request 7\n"
        "- the pull request is a draft\n"
        "- a required check did not pass\n"
        "Not passed:\n"
        '- "job 1": a required check did not pass\n'
        '- "job 2": a required check did not pass\n'
        '- "job 3": a required check did not pass\n'
        '- "job 4": a required check did not pass\n'
        "- and 2 more; --json names them all\n"
        "Checks that passed: 2\n"
        f"Judged commit: {HEAD}\n",
    )


def test_a_person_is_told_to_wait_only_when_nothing_else_is_in_the_way(
    see: See, github: FakeGitHub
) -> None:
    advice = "Try again when everything has finished, or has the approval that it waits for.\n"
    github.set_runs(check_run(1, "lint", status="in_progress", conclusion=None))
    assert see()[1].endswith(f"Judged commit: {HEAD}\n{advice}")
    github.pull["draft"] = True
    github.pull["updated_at"] = "2026-12-26T10:05:00Z"
    assert see()[1].endswith(f"Judged commit: {HEAD}\n")


def test_a_person_sees_the_local_time_for_a_new_try(
    see: See, github: FakeGitHub
) -> None:
    headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1798311683"}
    github._answer = lambda _: httpx.Response(  # type: ignore[method-assign, assignment]
        403, headers=headers
    )
    assert see() == (
        1,
        "Cannot tell: example/project, pull request 7\n"
        "- GitHub's request limit is reached\n"
        "Detail: GitHub returned HTTP 403\n"
        "Try again after 2026-12-27 00:02 local time (2026-12-26 19:02 UTC).\n",
    )
    # GitHub's short limit can come without a time.
    headers["X-RateLimit-Remaining"] = "41"
    github._answer = lambda _: httpx.Response(  # type: ignore[method-assign, assignment]
        429, headers=headers
    )
    assert see()[1].endswith(
        "GitHub did not say when the limit ends. Try again later.\n"
    )


def test_a_person_sees_that_there_is_no_answer(
    see: See, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert see("--report", str(tmp_path / "missing" / "report.md")) == (
        1,
        "No answer.\n",
    )
    assert see("--pull", "0") == (2, "No answer.\n")
    monkeypatch.setenv(
        "GITHUB_STEWARD_DATABASE_URL", "postgresql+psycopg://x@127.0.0.1:1/none"
    )
    assert see() == (1, "No answer.\n")
    assert see("--json") == (1, '{"outcome":"PERSISTENCE_FAILURE"}\n')


def test_a_terminal_can_get_the_same_json_as_a_pipe(run: Run, see: See) -> None:
    piped = run()[1]
    code, shown = see("--json")
    assert (code, shown.count("\n")) == (0, 1)
    own = {"assessment_id", "evidence_read_at"}
    answer = json.loads(shown)
    assert {key: answer[key] for key in answer.keys() - own} == {
        key: piped[key] for key in piped.keys() - own
    }


def _screen_rows(text: str, columns: int) -> list[str]:
    """Break the text as a terminal does, where some characters take two columns."""

    rows = []
    for line in text.splitlines():
        row, used = "", 0
        for character in line:
            size = 2 if east_asian_width(character) in "WF" else 1
            if used + size > columns:
                rows.append(row)
                row, used = "", 0
            row += character
            used += size
        rows.append(row)
    return rows


@pytest.mark.parametrize("columns", [40, 80, 200])
@pytest.mark.parametrize(
    "start",
    [
        "\x1b[2J\x1b[H",
        "\x9b2J",
        "\r",
        "x\n",
        "x\u2028",
        "\u202e",
        '": a required check did not pass\n',
        *(filler * 40 for filler in (" ", "x", "\u2800", "\u3164", "\U0001f600")),
        *(filler * 77 for filler in (" ", "x ", "\u2800", "\u3000")),
    ],
)
def test_a_name_cannot_steer_the_terminal_or_pose_as_the_answer(
    see: See, github: FakeGitHub, start: str, columns: int
) -> None:
    posing = "Ready: example/project, pull request 7"
    github.set_runs(check_run(1, start + posing, conclusion="failure"))
    _, shown = see(columns=columns)
    assert shown.startswith("Not ready: ")
    assert shown.replace("\n", "").isprintable()
    rows = _screen_rows(shown, columns)
    assert [row for row in rows if row.lstrip().startswith("Ready")] == []
    assert sum(row.startswith('- "') for row in rows) == 1


def test_a_name_that_the_terminal_cannot_show_does_not_lose_the_answer(
    see: See, github: FakeGitHub
) -> None:
    github.set_runs(check_run(1, "pr\u00fcfen \u2713", conclusion="failure"))
    code, shown = see(encoding="ascii")
    assert code == 0
    assert '- "pr?fen ?": a required check did not pass\n' in shown


@pytest.mark.parametrize(
    ("facts", "known"),
    [
        ({"state": "closed"}, ["the pull request is closed"]),
        ({"draft": True}, ["the pull request is a draft"]),
        (
            {"state": "closed", "draft": True},
            ["the pull request is closed", "the pull request is a draft"],
        ),
        ({}, []),
    ],
)
def test_a_person_is_told_a_certain_blocker_beside_a_doubt(
    run: Run,
    see: See,
    github: FakeGitHub,
    tmp_path: Path,
    facts: dict[str, object],
    known: list[str],
) -> None:
    github.set_runs()
    github.statuses = []
    github.pull |= facts
    report = tmp_path / "report.md"
    certain = [f"Known for certain: {fact}.\n" for fact in known]
    assert see("--report", str(report)) == (
        0,
        "Cannot tell: example/project, pull request 7\n"
        "- no check has reported, so nothing shows that it works\n"
        f"{''.join(certain)}"
        "Checks that passed: 0\n"
        f"Judged commit: {HEAD}\n",
    )
    written = report.read_text("utf-8")
    assert written.count("Known for certain") == len(known)
    assert all(f"\n{line}\n" in written for line in certain)
    # A program gets the same answer and fields as without the closed or draft state.
    _, output, _ = run()
    assert (output["answer"], _codes(output)) == ("cannot tell", ["NO_CHECKS_REPORTED"])
    assert set(output) == {
        *("answer", "assessment_id", "checks", "evidence_read_at", "head_sha"),
        *("pull_request_number", "reasons", "repository", "rules", "saved", "statuses"),
    }


def test_nothing_is_called_certain_when_the_whole_reading_is_in_doubt(
    see: See, github: FakeGitHub
) -> None:
    github.pull["updated_at"] = "2026-12-26T10:05:00Z"
    assert see()[1].startswith("Ready: ")
    # An older look: the pull request may have been opened again since.
    github.pull |= {"state": "closed", "updated_at": "2026-12-26T10:00:00Z"}
    _, shown = see()
    assert "- the evidence could not be ordered safely\n" in shown
    assert "closed" not in shown


OLDER = "d" * 40
OBJECTION = review(1, 5, "CHANGES_REQUESTED") | {"commit_id": OLDER}
CONFLICT = {"mergeable": False, "mergeable_state": "dirty"}


def _told(
    see: See, tmp_path: Path, *extra: str, columns: int = 80
) -> tuple[str, list[str]]:
    """Return the text in the terminal, and what it and the report call worth knowing."""

    report = tmp_path / "report.md"
    report.unlink(missing_ok=True)
    _, shown = see("--report", str(report), *extra, columns=columns)
    facts = [
        [line for line in text.splitlines() if line.startswith("Worth knowing: ")]
        for text in (shown, report.read_text("utf-8"))
    ]
    assert facts[0] == facts[1]
    return shown, [line.removeprefix("Worth knowing: ") for line in facts[0]]


@pytest.mark.parametrize("conclusion", ["skipped", "neutral"])
def test_a_person_is_told_that_no_check_really_passed(
    see: See, github: FakeGitHub, tmp_path: Path, conclusion: str
) -> None:
    github.statuses = []
    github.set_runs(
        check_run(1, "tests", conclusion=conclusion),
        check_run(2, "lint", conclusion=conclusion),
    )
    shown, _ = _told(see, tmp_path)
    assert shown == (
        "Ready: example/project, pull request 7\n"
        "Worth knowing: all checks that counted were skipped or neutral; none passed.\n"
        "Checks that passed: 0, skipped or neutral: 2\n"
        f"Judged commit: {HEAD}\n"
        '"ready" means ready for a person to review. It does not mean safe to merge.\n'
    )
    assert "Checks that passed: 0, skipped or neutral: 2. Judged commit" in (
        tmp_path / "report.md"
    ).read_text("utf-8")


def test_skipped_checks_are_counted_apart_from_those_that_passed(
    see: See, github: FakeGitHub, tmp_path: Path
) -> None:
    # Two checks named "lint": one of them really passed.
    github.set_runs(
        check_run(1, "lint"),
        check_run(2, "lint", conclusion="skipped"),
        check_run(3, "deploy", conclusion="skipped"),
    )
    shown, facts = _told(see, tmp_path)
    assert "Checks that passed: 2, skipped or neutral: 1\n" in shown
    assert facts == []
    # Only what counts is counted.
    shown, facts = _told(see, tmp_path, "--require-check", "15368:deploy")
    assert "Checks that passed: 0, skipped or neutral: 1\n" in shown
    assert facts == ["all checks that counted were skipped or neutral; none passed."]


@pytest.mark.parametrize(
    ("reviews", "told"),
    [
        ([OBJECTION], True),
        ([OBJECTION, review(2, 5, "COMMENTED", 1)], True),
        ([OBJECTION, review(2, 6, "APPROVED", 1)], True),
        ([OBJECTION, review(2, 5, "APPROVED", 1)], False),
        ([OBJECTION, review(2, 5, "APPROVED", 1) | {"commit_id": "e" * 40}], False),
        ([OBJECTION, review(2, 5, "DISMISSED", 1)], False),
        ([OBJECTION | {"state": "DISMISSED"}], False),
        # The order within one second is not known, and neither is it without a time.
        ([OBJECTION, review(2, 5, "APPROVED")], False),
        ([OBJECTION | {"submitted_at": None}], False),
    ],
)
def test_a_person_is_told_an_open_objection_on_an_older_commit(
    see: See,
    github: FakeGitHub,
    tmp_path: Path,
    reviews: list[object],
    told: bool,
) -> None:
    github.commits.insert(0, {"sha": OLDER})
    github.pull["commits"] = 2
    github.reviews = reviews
    shown, facts = _told(see, tmp_path)
    assert shown.startswith("Ready: ")
    fact = "a request for changes on an older commit is still open."
    assert facts == [fact] * told


def test_an_objection_on_the_current_commit_is_only_a_reason(
    see: See, github: FakeGitHub, tmp_path: Path
) -> None:
    github.reviews = [OBJECTION, review(2, 5, "CHANGES_REQUESTED", 1)]
    shown, facts = _told(see, tmp_path)
    assert (shown.splitlines()[1], facts) == ("- a reviewer asked for changes", [])


@pytest.mark.parametrize(
    ("facts", "told"),
    [
        (CONFLICT, True),
        (CONFLICT | {"draft": True}, True),
        # Not known yet, no conflict, or another reason why it cannot be merged.
        ({"mergeable": None, "mergeable_state": "unknown"}, False),
        ({"mergeable": True, "mergeable_state": "clean"}, False),
        ({"mergeable": False, "mergeable_state": "blocked"}, False),
        ({"mergeable": "\x1b[2J", "mergeable_state": "dirty"}, False),
        (CONFLICT | {"state": "closed"}, False),
    ],
)
def test_a_person_is_told_a_merge_conflict_that_github_is_sure_of(
    see: See,
    github: FakeGitHub,
    tmp_path: Path,
    facts: dict[str, object],
    told: bool,
) -> None:
    github.pull |= facts
    fact = "GitHub reports a merge conflict with the target branch."
    assert _told(see, tmp_path)[1] == [fact] * told
    assert len(github.requests) == 19


def test_the_last_look_decides_about_a_conflict(
    see: See, github: FakeGitHub, tmp_path: Path
) -> None:
    # GitHub starts to work it out only when somebody asks, and so says it later.
    answer = github._answer

    def later(request: httpx.Request) -> httpx.Response:
        if len(github.requests) == 18:
            github.pull.update(CONFLICT)
        return answer(request)

    github._answer = later  # type: ignore[method-assign]
    shown, facts = _told(see, tmp_path)
    assert shown.startswith("Ready: ")
    assert facts == ["GitHub reports a merge conflict with the target branch."]


def test_what_is_worth_knowing_changes_neither_the_json_nor_the_answer(
    run: Run, see: See, github: FakeGitHub, tmp_path: Path
) -> None:
    github.reviews = [OBJECTION]
    github.pull |= CONFLICT
    github.set_runs(check_run(1, "lint", conclusion="skipped"))
    _, output, _ = run("--require-check", "15368:lint")
    assert (output["answer"], output["reasons"]) == ("ready", [])
    assert output["checks"] == [{"name": "lint", "outcome": "SATISFIED"}]
    assert set(output) == {
        *("answer", "assessment_id", "checks", "evidence_read_at", "head_sha"),
        *("pull_request_number", "reasons", "repository", "rules", "saved", "statuses"),
    }
    shown, facts = _told(see, tmp_path, "--require-check", "15368:lint")
    assert (len(facts), shown.count("\n")) == (3, 7)


def test_nothing_is_worth_knowing_when_the_whole_reading_is_in_doubt(
    see: See, github: FakeGitHub, tmp_path: Path
) -> None:
    github.pull |= {"updated_at": "2026-12-26T10:05:00Z", **CONFLICT}
    assert len(_told(see, tmp_path)[1]) == 1
    github.pull["updated_at"] = "2026-12-26T10:00:00Z"
    shown, facts = _told(see, tmp_path)
    assert shown.startswith("Cannot tell: ")
    assert facts == []


@pytest.mark.parametrize(
    ("files", "commits", "token", "least"),
    [
        (2_100, 1, False, None),
        (2_101, 1, False, 61),
        (3_000, 1, False, 77),
        (2_100, 101, False, 61),
        (2_101, 1, True, None),
    ],
)
def test_waiting_is_not_advised_when_the_whole_limit_is_too_small(
    see: See,
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    files: int,
    commits: int,
    token: bool,
    least: int | None,
) -> None:
    if token:
        monkeypatch.setenv("GITHUB_STEWARD_TOKEN", "made-up-token")
        github.token = "made-up-token"
    _lengthen(github, "files", files)
    _lengthen(github, "commits", commits)
    answer = github._answer

    def limited(request: httpx.Request) -> httpx.Response:
        if len(github.requests) < 30:
            return answer(request)
        return httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1798311683"},
        )

    github._answer = limited  # type: ignore[method-assign]
    report = tmp_path / "report.md"
    _, shown = see("--report", str(report))
    for text in (shown, report.read_text("utf-8")):
        assert ("Try again after" in text) is (least is None)
        assert ("GITHUB_STEWARD_TOKEN" in text) is (least is not None)
        assert least is None or f"at least {least} requests" in text


@pytest.mark.parametrize("merged", [True, False])
@pytest.mark.parametrize("checks", [True, False])
def test_a_person_reads_merged_where_the_json_says_closed(
    run: Run,
    see: See,
    github: FakeGitHub,
    tmp_path: Path,
    merged: bool,
    checks: bool,
) -> None:
    github.pull |= {"state": "closed", "merged": merged}
    if not checks:
        github.set_runs()
        github.statuses = []
    report = tmp_path / "report.md"
    _, shown = see("--report", str(report))
    word = "already merged" if merged else "closed"
    line = (
        f"- the pull request is {word}"
        if checks
        else f"Known for certain: the pull request is {word}."
    )
    for text in (shown, report.read_text("utf-8")):
        facts = [row for row in text.splitlines() if "the pull request is" in row]
        assert facts == [line]
    _, output, _ = run()
    assert len(github.requests) == 2 * 19
    assert "merged" not in json.dumps(output)
    if checks:
        closed = {"code": "PR_CLOSED", "meaning": "the pull request is closed"}
        assert output["reasons"] == [closed]


@pytest.mark.parametrize(
    ("status", "conclusion"),
    [("completed", "action_required"), ("waiting", None), ("in_progress", None)],
)
def test_a_person_is_not_told_only_to_wait_when_an_approval_can_be_missing(
    see: See, github: FakeGitHub, status: str, conclusion: str | None
) -> None:
    # GitHub holds back the workflows of a newcomer until a maintainer approves them.
    github.suites.append(check_suite(2, status, conclusion))
    _, shown = see()
    assert "- a workflow has not finished or waits for approval\n" in shown
    assert shown.splitlines()[-1] == (
        "Try again when everything has finished, or has the approval that it waits for."
    )


@pytest.mark.parametrize("columns", [1, 11, 12, 20, 25, 32])
def test_a_name_stays_in_its_row_in_a_very_narrow_terminal(
    see: See, github: FakeGitHub, columns: int
) -> None:
    posing = "z" * (columns - 3) + "Ready: example/project, pull request 7"
    github.set_runs(check_run(1, posing, conclusion="failure"))
    _, shown = see(columns=columns)
    rows = [row for row in _screen_rows(shown, columns) if "z" in row]
    name = "z" * max(0, columns - 10)
    assert rows == ([f'- "{name}...":'] if name else [])
    assert "Ready" not in shown


@pytest.mark.parametrize(
    ("name", "most"),
    [("check-runs", MAX_CHECK_RUNS), ("check-suites", MAX_CHECK_SUITES)],
)
def test_the_readme_names_the_length_above_which_its_formula_ends(
    run: Run, github: FakeGitHub, name: str, most: int
) -> None:
    _lengthen(github, name, most + 1)
    _, output, _ = run()
    assert _codes(output) == ["EVIDENCE_CAP_EXCEEDED"]
    word = {"check-runs": "checks", "check-suites": "workflows"}[name]
    readme = (Path(__file__).parents[3] / "README.md").read_text("utf-8")
    sentence = next(
        (line for line in readme.splitlines() if line.startswith("This holds for")), ""
    )
    assert re.findall(rf"([\d,]+) {word}", sentence) == [f"{most:,}"]
