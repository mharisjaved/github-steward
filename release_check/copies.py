"""Fresh copies of one commit, and test runs inside them."""

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Mapping, Sequence
from pathlib import Path

DATABASE_SETTING = "GS_TEST_DATABASE_ADMIN_URL"
SECONDS_PER_RUN = 120


class RunFailed(Exception):
    """The tests could not be run, which says nothing about the code."""


def full_commit(repository: Path, name: str) -> str:
    return (
        _git(repository, "rev-parse", "--verify", f"{name}^{{commit}}").decode().strip()
    )


def _git(repository: Path, *arguments: str) -> bytes:
    done = subprocess.run(
        ["git", "-C", str(repository), *arguments], capture_output=True, check=False
    )
    if done.returncode:
        raise RunFailed(f"git {arguments[0]}: {done.stderr.decode().strip()}")
    return done.stdout


def changed_files(repository: Path, start: str, end: str) -> tuple[str, ...]:
    names = _git(repository, "diff", "--name-only", "-z", start, end).decode()
    return tuple(name for name in names.split("\0") if name)


def change_between(repository: Path, start: str, end: str) -> bytes:
    return _git(repository, "diff", start, end)


def fresh_copy(repository: Path, commit: str, destination: Path) -> Path:
    """Unpack one commit without its history, so that nothing in it tells the future."""

    archive = _git(repository, "archive", "--format=tar", commit)
    destination.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(destination, filter="data")
    return destination


def _environment(copy: Path, scratch: Path) -> dict[str, str]:
    # Only what the tests need. A key or token of the person who starts this stays out.
    kept = ("PATH", "LANG", "LC_ALL", DATABASE_SETTING)
    return {name: os.environ[name] for name in kept if name in os.environ} | {
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "PYTHONPATH": os.pathsep.join([str(copy / "src"), str(scratch)]),
        "PYTHONDONTWRITEBYTECODE": "1",
        "RELEASE_CHECK_RESULTS": str(scratch / "results.json"),
    }


def run_tests(copy: Path, scratch: Path, tests: Sequence[str]) -> Mapping[str, str]:
    """Run tests in a copy. Answer how each ended: passed, compared, error or skipped."""

    copy = copy.resolve()
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    scratch = scratch.resolve()
    shutil.copy(
        Path(__file__).with_name("recorder.py"), scratch / "steward_recorder.py"
    )
    command = [
        *(sys.executable, "-m", "pytest", "-p", "steward_recorder"),
        *("-p", "no:cacheprovider", "--import-mode=importlib", "-q", "--tb=short"),
        *tests,
    ]
    try:
        done = subprocess.run(
            command,
            cwd=copy,
            env=_environment(copy, scratch),
            capture_output=True,
            text=True,
            timeout=SECONDS_PER_RUN,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RunFailed(f"no result after {SECONDS_PER_RUN} seconds") from error
    (scratch / "output.txt").write_text(done.stdout + done.stderr)
    try:
        results: dict[str, str] = json.loads((scratch / "results.json").read_text())
    except (OSError, ValueError) as error:
        last = (done.stdout + done.stderr).strip().splitlines()[-1:]
        raise RunFailed(f"pytest gave no result: {''.join(last)}") from error
    return results
