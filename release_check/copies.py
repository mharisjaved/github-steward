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

from release_check.recorder import ELSEWHERE

DATABASE_SETTING = "GS_TEST_DATABASE_ADMIN_URL"
SECONDS_PER_RUN = 120
SECONDS_TO_CLEAN_UP = 10

_one_at_a_time = Lock()


class RunFailed(Exception):
    """The tests could not be run, which says nothing about the code."""


def full_commit(repository: Path, name: str) -> str:
    return (
        git(repository, "rev-parse", "--verify", f"{name}^{{commit}}").decode().strip()
    )


def git(repository: Path, *arguments: str) -> bytes:
    done = subprocess.run(
        ["git", "-C", str(repository), *arguments], capture_output=True, check=False
    )
    if done.returncode:
        raise RunFailed(f"git {arguments[0]}: {done.stderr.decode().strip()}")
    return done.stdout


def changed_files(repository: Path, start: str, end: str) -> tuple[str, ...]:
    names = git(repository, "diff", "--name-only", "-z", start, end).decode()
    return tuple(name for name in names.split("\0") if name)


def change_between(repository: Path, start: str, end: str) -> bytes:
    return git(repository, "diff", start, end, "--", ".", ":!.afef")


def fresh_copy(
    repository: Path, commit: str, destination: Path, files: Sequence[str] = ()
) -> Path:
    """Unpack one commit without its history, so that nothing in it tells the future.

    With `files`, only these are unpacked, over a copy that exists already.
    """

    only = ("--", *files) if files else ()
    archive = git(
        repository, "--literal-pathspecs", "archive", "--format=tar", commit, *only
    )
    destination.mkdir(parents=True, exist_ok=bool(files))
    with tarfile.open(fileobj=io.BytesIO(archive)) as unpacked:
        unpacked.extractall(destination, filter="data")
    return destination


def own_python(copy: Path, folder: Path) -> str:
    """Make a Python in `folder` with the packages that this version names.

    An old version can need packages that the newest one no longer has. A project
    without a lock file gets the Python of this program.
    """

    if not (copy / "uv.lock").is_file():
        return sys.executable
    uv = shutil.which("uv")
    if uv is None:
        raise RunFailed("the program uv was not found")
    try:
        # Nothing in it leads back to this repository.
        done = subprocess.run(
            [uv, "sync", "--frozen", "--no-install-project", "--quiet"],
            cwd=copy,
            env={
                **{k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"},
                "UV_PROJECT_ENVIRONMENT": str(folder.resolve()),
                "UV_PYTHON": f"{sys.version_info.major}.{sys.version_info.minor}",
            },
            capture_output=True,
            check=False,
        )
    except OSError as error:
        raise RunFailed(f"the program uv could not be started: {error}") from error
    if done.returncode:
        raise RunFailed(f"uv sync: {done.stderr.decode(errors='replace').strip()}")
    return str(folder.resolve() / "bin" / "python")


def kept(*names: str) -> dict[str, str]:
    return {name: os.environ[name] for name in names if name in os.environ}


def _environment(copy: Path, scratch: Path) -> dict[str, str]:
    # Only what the tests need. A key or token of the person who starts this stays out.
    return kept("LANG", "LC_ALL") | {
        "HOME": str(scratch),
        "PYTHONPATH": os.pathsep.join([str(copy / "src"), str(scratch)]),
        "PYTHONDONTWRITEBYTECODE": "1",
        "RELEASE_CHECK_RESULTS": str(scratch / "results.json"),
    }


def _run(
    command: Sequence[str],
    folder: Path,
    scratch: Path,
    settings: Mapping[str, str],
    seconds: float,
) -> str:
    # A short path of its own: sockets cannot have a name of more than about 100 signs.
    with (
        tempfile.TemporaryDirectory(prefix="rc-", ignore_cleanup_errors=True) as short,
        (scratch / "output.txt").open("w") as output,
    ):
        process = subprocess.Popen(
            command,
            cwd=folder,
            env={**_environment(folder, scratch), **settings, "TMPDIR": short},
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            process.wait(seconds)
        except subprocess.TimeoutExpired as error:
            # The recorder turns this into a normal stop. A run that is only killed
            # leaves its throwaway database behind.
            process.terminate()
            with suppress(subprocess.TimeoutExpired):
                process.wait(SECONDS_TO_CLEAN_UP)
            raise RunFailed(f"no result after {seconds:g} seconds") from error
        finally:
            # Also what a test started and did not stop.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    return (scratch / "output.txt").read_text(errors="replace")


def run_tests(
    copy: Path,
    scratch: Path,
    tests: Sequence[str],
    *,
    python: str = sys.executable,
    options: Sequence[str] = ("--import-mode=importlib", "-p", "no:cacheprovider"),
    settings: Mapping[str, str] | None = None,
    seconds: float | None = None,
) -> Mapping[str, str]:
    """Run tests in a copy. Answer how each ended.

    `settings` are the environment variables for a project other than this one.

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
        *(python, "-m", "pytest", "-p", "steward_recorder"),
        *("-q", "--tb=short", *options),
        *tests,
    ]
    given = kept("PATH", DATABASE_SETTING) if settings is None else settings
    # The database tests refuse to start next to another run on the same server.
    needs_database = any("integration/postgres" in test for test in tests)
    with _one_at_a_time if needs_database else nullcontext():
        output = _run(
            command,
            copy,
            scratch,
            {**given, "RELEASE_CHECK_TESTS": json.dumps(list(tests))},
            SECONDS_PER_RUN if seconds is None else seconds,
        )
    try:
        results: dict[str, str] = json.loads((scratch / "results.json").read_text())
    except (OSError, ValueError) as error:
        last = output.strip().splitlines()[-1:]
        raise RunFailed(f"pytest gave no result: {''.join(last)}") from error
    if elsewhere := results.get(ELSEWHERE):
        raise RunFailed(f"the tests used code that is not in the copy: {elsewhere}")
    return results
