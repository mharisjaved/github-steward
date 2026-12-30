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


def is_test_code(path: Path) -> bool:
    """Whether a path inside a project belongs to its tests."""

    return (
        bool({"tests", "test"} & set(path.parts[:-1]))
        or path.name == "conftest.py"
        or path.match("test_*.py")
        or path.match("*_test.py")
    )


def _failed_at_its_comparison(
    excinfo: pytest.ExceptionInfo[BaseException], root: Path
) -> bool:
    if not excinfo.errisinstance((AssertionError, pytest.fail.Exception)):
        return False
    inside = [
        path
        for entry in excinfo.traceback
        if (path := Path(str(entry.path))).is_relative_to(root)
    ]
    # Once the program is involved, it is a crash: its own assertion, or a stand-in in the
    # test that got a call it does not know.
    return bool(inside) and all(is_test_code(path.relative_to(root)) for path in inside)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.skipped:
        outcome = "skipped"
    elif report.passed:
        outcome = "passed"
    elif call.when != "call":
        outcome = "setup"
    elif call.excinfo is not None and _failed_at_its_comparison(
        call.excinfo, item.config.rootpath
    ):
        outcome = "compared"
    else:
        outcome = "error"
    before = _results.get(item.nodeid, "passed")
    # A failure while cleaning up spoils the result, whatever the test itself said.
    if before == "passed" or outcome == "setup":
        _results[item.nodeid] = outcome
    return report


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # Parts of a test, such as subtests, do not pass through the hook above.
    if report.failed and _results.get(report.nodeid, "passed") == "passed":
        _results[report.nodeid] = "error"


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.failed:
        _results[report.nodeid] = "setup"


def pytest_configure() -> None:
    # Not SIGINT: a program started in the background ignores it.
    signal.signal(signal.SIGTERM, signal.default_int_handler)


def _code_from(project: Path) -> str | None:
    """A loaded file of the project that is not one of its installed packages."""

    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if isinstance(file, str):
            path = Path(file).resolve()
            if path.is_relative_to(project) and not path.is_relative_to(
                Path(sys.prefix).resolve()
            ):
                return str(path)
    return None


def pytest_sessionfinish(exitstatus: int) -> None:
    if exitstatus in (pytest.ExitCode.INTERRUPTED, pytest.ExitCode.INTERNAL_ERROR):
        return
    project = os.environ.get("RELEASE_CHECK_PROJECT")
    if project and (file := _code_from(Path(project))):
        _results[ELSEWHERE] = file
    Path(os.environ["RELEASE_CHECK_RESULTS"]).write_text(json.dumps(_results))
