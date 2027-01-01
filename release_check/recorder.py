"""A pytest plugin that writes down how each test ended.

It runs inside the copy that is studied, so it may import nothing but pytest. Pytest's own
result does not tell a failed comparison from a crash, and rule 5 needs the difference.
"""

import json
import os
import signal
import sys
from collections.abc import Generator
from pathlib import Path

import pytest

ELSEWHERE = "code from elsewhere"

_results: dict[str, str] = {}
_compared: set[str] = set()
_finished: set[str] = set()
_stopped: list[str] = []


def is_test_file(path: Path) -> bool:
    return path.match("test_*.py") or path.match("*_test.py")


def is_test_code(path: Path) -> bool:
    """Whether a path inside a project belongs to its tests."""

    return (
        bool({"tests", "test"} & set(path.parts[:-1]))
        or path.name == "conftest.py"
        or is_test_file(path)
    )


def _failed_at_its_comparison(
    excinfo: pytest.ExceptionInfo[BaseException], item: pytest.Item
) -> bool:
    if not excinfo.errisinstance((AssertionError, pytest.fail.Exception)):
        return False
    root = item.config.rootpath
    inside = [
        path
        for entry in excinfo.traceback
        if (path := Path(str(entry.path))).is_relative_to(root)
    ]
    # Once the program is involved, it is a crash: its own assertion, or a stand-in in the
    # test that got a call it does not know.
    return bool(inside) and all(
        path == item.path or is_test_code(path.relative_to(root)) for path in inside
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    if call.excinfo and _failed_at_its_comparison(call.excinfo, item):
        _compared.add(item.nodeid)
    return (yield)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.when == "teardown":
        _finished.add(report.nodeid)
    if report.skipped:
        outcome = "skipped"
    elif report.passed:
        outcome = "passed"
    elif report.when != "call":
        outcome = "setup"
    else:
        outcome = "compared" if report.nodeid in _compared else "error"
    before = _results.get(report.nodeid, "passed")
    # A failure while cleaning up spoils the result, whatever the test itself said.
    if before == "passed" or outcome == "setup":
        _results[report.nodeid] = outcome


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.failed:
        _results[report.nodeid] = "setup"


def pytest_keyboard_interrupt(excinfo: pytest.ExceptionInfo[BaseException]) -> None:
    # Also `pytest.exit`, which can choose the exit status of a good run.
    _stopped.append(excinfo.typename)


def pytest_configure() -> None:
    # Not SIGINT: a program started in the background ignores it.
    signal.signal(signal.SIGTERM, signal.default_int_handler)


def _code_from(project: Path) -> str | None:
    """A loaded file of the project that is not one of its installed packages."""

    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if isinstance(file, str):
            path = Path(file).resolve()
            if path.is_relative_to(project) and "site-packages" not in path.parts:
                return str(path)
    return None


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # Only a run that went through all its tests counts. In a run with several
    # processes, the first one has all the reports.
    stopped = exitstatus not in (0, 1, 5) or session.shouldstop or session.shouldfail
    unfinished = _stopped or {item.nodeid for item in session.items} - _finished
    if stopped or unfinished or hasattr(session.config, "workerinput"):
        return
    project = os.environ.get("RELEASE_CHECK_PROJECT")
    if project and (file := _code_from(Path(project))):
        _results[ELSEWHERE] = file
    Path(os.environ["RELEASE_CHECK_RESULTS"]).write_text(json.dumps(_results))
