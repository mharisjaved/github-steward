"""The files that let GitHub start Steward, run with a fake `gh` and a fake `uv`."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40
KEY = "made-up-key"
READY = '{"answer":"ready"}'


@dataclass(frozen=True)
class Outcome:
    code: int
    summary: str
    answers: str
    calls: str
    log: str


def _run(
    tmp_path: Path,
    *,
    number: str = "",
    branch: str = "work",
    pulls: tuple[tuple[int, str], ...] = ((12, SHA),),
    answer: str = READY,
    steward_code: int = 0,
    newest: str = SHA,
) -> Outcome:
    fakes = tmp_path / "bin"
    fakes.mkdir()
    calls = tmp_path / "calls"
    calls.touch()
    (tmp_path / "pulls.json").write_text(
        json.dumps([{"number": n, "head": {"sha": sha}} for n, sha in pulls])
    )
    (tmp_path / "answer.json").write_text(answer)
    for name, action in {
        "gh": (
            f"case \"$*\" in *pulls/*) echo '{newest}'; [[ -n '{newest}' ]];; "
            f"*) cat '{tmp_path}/pulls.json';; esac"
        ),
        "uv": (
            'printf REPORT >"${@: -1}"; '
            f"cat '{tmp_path}/answer.json'; exit {steward_code}"
        ),
    }.items():
        fake = fakes / name
        fake.write_text(
            f"#!/bin/bash\nprintf '%s\\n' \"{name} $*\" >>'{calls}'\n{action}\n"
        )
        fake.chmod(0o755)
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "workflow_run": {
                    "head_sha": SHA,
                    "head_branch": branch,
                    "head_repository": {"owner": {"login": "someone"}},
                }
            }
        )
    )
    summary, answers = tmp_path / "summary.md", tmp_path / "answers.jsonl"
    summary.touch()
    answers.touch()
    done = subprocess.run(
        [str(ROOT / "ops/run-on-github.sh")],
        cwd=tmp_path,
        env={
            "PATH": f"{fakes}:{os.environ['PATH']}",
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_REPOSITORY": "example/project",
            "GITHUB_STEP_SUMMARY": str(summary),
            "ANSWERS_FILE": str(answers),
            "PULL_REQUEST": number,
            "GH_TOKEN": KEY,
            "GITHUB_STEWARD_TOKEN": KEY,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    return Outcome(
        done.returncode,
        summary.read_text(),
        answers.read_text(),
        calls.read_text(),
        done.stdout + done.stderr,
    )


def test_the_pull_request_with_this_newest_commit_is_judged(tmp_path: Path) -> None:
    done = _run(tmp_path, pulls=((11, "b" * 40), (12, SHA)))
    assert (done.code, done.answers) == (0, READY + "\n")
    assert "head=someone:work" in done.calls
    assert "--owner example --repo project --pull 12 " in done.calls
    assert "--pull 11" not in done.calls


def test_a_newer_commit_means_nothing_is_judged(tmp_path: Path) -> None:
    done = _run(tmp_path, pulls=((12, "b" * 40),))
    assert done.code == 0
    assert "Nothing was judged" in done.summary
    assert "uv " not in done.calls


def test_a_given_number_is_judged_without_looking_it_up(tmp_path: Path) -> None:
    done = _run(tmp_path, number="34")
    assert done.code == 0
    assert "--pull 34 " in done.calls
    assert "gh " not in done.calls


@pytest.mark.parametrize("number", ["0", "1; id", "--help", "1\n2"])
def test_anything_but_a_number_is_refused(tmp_path: Path, number: str) -> None:
    done = _run(tmp_path, number=number)
    assert (done.code, done.calls) == (1, "")


def test_a_branch_name_never_becomes_a_command(tmp_path: Path) -> None:
    branch = "$(touch${IFS}owned)`touch owned`;@x"
    done = _run(tmp_path, branch=branch)
    assert done.code == 0
    assert f"head=someone:{branch}" in done.calls
    assert not (tmp_path / "owned").exists()


def test_cannot_tell_is_green_and_no_answer_is_red(tmp_path: Path) -> None:
    for name, answer, code in (
        ("told", '{"answer":"cannot tell"}', 0),
        ("broken", '{"outcome":"PERSISTENCE_FAILURE"}', 1),
        ("silent", "", 1),
    ):
        folder = tmp_path / name
        folder.mkdir()
        assert _run(folder, answer=answer, steward_code=1).code == code


def test_a_commit_pushed_during_the_check_is_not_reported(tmp_path: Path) -> None:
    for name, judged, reported in (("same", SHA, True), ("newer", "b" * 40, False)):
        folder = tmp_path / name
        folder.mkdir()
        answer = json.dumps({"answer": "not ready", "head_sha": judged})
        done = _run(folder, answer=answer)
        assert done.code == 0
        assert ("REPORT" in done.summary) is reported
        assert (done.answers != "") is reported
        assert ("newer commit" in done.summary) is not reported


@pytest.mark.parametrize(
    ("newest", "reported"), [(SHA, True), ("b" * 40, False), ("", True)]
)
def test_a_failed_reading_is_checked_for_a_newer_commit(
    tmp_path: Path, newest: str, reported: bool
) -> None:
    # Without a commit in the answer, GitHub is asked. If that fails too ("" here),
    # "cannot tell" stays, because nothing shows a newer commit.
    done = _run(
        tmp_path, answer='{"answer":"cannot tell"}', steward_code=1, newest=newest
    )
    assert done.code == 0
    assert ("REPORT" in done.summary) is reported
    assert (done.answers != "") is reported
    assert ("newer commit" in done.summary) is not reported


def test_nothing_from_the_answer_and_no_key_reaches_the_log(tmp_path: Path) -> None:
    # GitHub obeys `##[...]` anywhere in a line of the log.
    done = _run(tmp_path, answer='{"answer":"ready","checks":"##[notice]ready"}')
    assert (done.code, done.log) == (0, "")
    assert KEY not in done.summary + done.answers


def _steps(action: str) -> list[str]:
    return action.partition("  steps:\n")[2].removeprefix("    - ").split("\n    - ")


def test_the_action_does_these_four_steps_and_nothing_else() -> None:
    prepare = """uv sync --frozen --no-dev
        docker compose up --detach --wait
        uv run --no-sync alembic upgrade head"""
    setup, database, judge, keep = _steps((ROOT / "action.yml").read_text())
    assert re.match(r"uses: astral-sh/setup-uv@[0-9a-f]{40} ", setup)
    assert "enable-cache: false" in setup
    assert database.endswith(f"run: |\n        {prepare}")
    assert "token" not in database
    assert judge.endswith("run: ops/run-on-github.sh")
    assert re.search(r"uses: actions/upload-artifact@[0-9a-f]{40} ", keep)
    assert "if: always()" in keep
    assert "path: ${{ runner.temp }}/steward-answers.jsonl" in keep
    assert "retention-days: 90" in keep
    assert "ANSWERS_FILE: ${{ runner.temp }}/steward-answers.jsonl" in judge


def test_the_run_can_only_read_and_never_fetches_the_pull_request() -> None:
    workflow = (ROOT / ".github/workflows/steward.yml").read_text()
    permissions = workflow.partition("\npermissions:\n")[2].partition("\n\n")[0]
    assert permissions.splitlines() == [
        "  contents: read",
        "  pull-requests: read",
        "  checks: read",
        "  statuses: read",
    ]
    assert workflow.count("permissions:") == 1
    checkout, steward = _steps(
        workflow.replace("    steps:", "  steps:").replace("\n      ", "\n    ")
    )
    assert re.fullmatch(
        r"uses: actions/checkout@[0-9a-f]{40} # v\S+\n"
        r"      with:\n        persist-credentials: false",
        checkout,
    )
    assert steward.startswith("uses: ./\n")
    condition = " ".join(
        workflow.partition("if: >-")[2].partition("runs-on")[0].split()
    )
    assert condition == (
        "(github.event_name == 'workflow_dispatch' && "
        "github.ref_name == github.event.repository.default_branch) || "
        "github.event.workflow_run.event == 'pull_request' || "
        "github.event.workflow_run.event == 'push'"
    )
