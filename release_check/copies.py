"""Fresh copies of one commit, and test runs inside them."""

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path
from threading import Lock

DATABASE_SETTING = "GS_TEST_DATABASE_ADMIN_URL"
SECONDS_PER_RUN = 120
SECONDS_TO_CLEAN_UP = 10

_one_at_a_time = Lock()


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


def _run(command: Sequence[str], folder: Path, environment: Mapping[str, str]) -> str:
    with subprocess.Popen(
        command,
        cwd=folder,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as process:
        try:
            return process.communicate(timeout=SECONDS_PER_RUN)[0]
        except subprocess.TimeoutExpired as error:
            # The recorder turns this into a normal stop. A run that is only killed
            # leaves its throwaway database behind.
            process.terminate()
            try:
                process.communicate(timeout=SECONDS_TO_CLEAN_UP)
            except subprocess.TimeoutExpired:
                process.kill()
            raise RunFailed(f"no result after {SECONDS_PER_RUN} seconds") from error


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
    # The database tests refuse to start next to another run on the same server.
    needs_database = any("integration/postgres" in test for test in tests)
    with _one_at_a_time if needs_database else nullcontext():
        output = _run(command, copy, _environment(copy, scratch))
    (scratch / "output.txt").write_text(output)
    try:
        results: dict[str, str] = json.loads((scratch / "results.json").read_text())
    except (OSError, ValueError) as error:
        last = output.strip().splitlines()[-1:]
        raise RunFailed(f"pytest gave no result: {''.join(last)}") from error
    return results
