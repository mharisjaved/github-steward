"""Fresh copies of one commit, and test runs inside them."""

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import nullcontext, suppress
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
    return _git(repository, "diff", start, end, "--", ".", ":!.afef")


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
        "PYTHONPATH": os.pathsep.join([str(copy / "src"), str(scratch)]),
        "PYTHONDONTWRITEBYTECODE": "1",
        "RELEASE_CHECK_RESULTS": str(scratch / "results.json"),
    }


def _run(command: Sequence[str], folder: Path, scratch: Path) -> str:
    # A short path of its own: sockets cannot have a name of more than about 100 signs.
    with (
        tempfile.TemporaryDirectory(prefix="rc-", ignore_cleanup_errors=True) as short,
        (scratch / "output.txt").open("w") as output,
    ):
        process = subprocess.Popen(
            command,
            cwd=folder,
            env=_environment(folder, scratch) | {"TMPDIR": short},
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            process.wait(SECONDS_PER_RUN)
        except subprocess.TimeoutExpired as error:
            # The recorder turns this into a normal stop. A run that is only killed
            # leaves its throwaway database behind.
            process.terminate()
            with suppress(subprocess.TimeoutExpired):
                process.wait(SECONDS_TO_CLEAN_UP)
            raise RunFailed(f"no result after {SECONDS_PER_RUN} seconds") from error
        finally:
            # Also what a test started and did not stop.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    return (scratch / "output.txt").read_text(errors="replace")


def run_tests(copy: Path, scratch: Path, tests: Sequence[str]) -> Mapping[str, str]:
    """Run tests in a copy. Answer how each ended.

    `passed`, `compared` (failed at its own comparison), `error` (crashed), `skipped`, or
    `setup` (failed before or after the test itself).
    """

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
        output = _run(command, copy, scratch)
    try:
        results: dict[str, str] = json.loads((scratch / "results.json").read_text())
    except (OSError, ValueError) as error:
        last = output.strip().splitlines()[-1:]
        raise RunFailed(f"pytest gave no result: {''.join(last)}") from error
    return results
