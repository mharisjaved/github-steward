"""A pytest plugin that writes down how each test ended.

It runs inside the copy that is studied, so it may import nothing but pytest. Pytest's own
result does not tell a failed comparison from a crash, and rule 5 needs the difference.
"""

import json
import os
import signal
from collections.abc import Generator
from pathlib import Path

import pytest

_results: dict[str, str] = {}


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
    return bool(inside) and all(path.is_relative_to(root / "tests") for path in inside)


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


def pytest_configure() -> None:
    # Not SIGINT: a program started in the background ignores it.
    signal.signal(signal.SIGTERM, signal.default_int_handler)


def pytest_sessionfinish() -> None:
    Path(os.environ["RELEASE_CHECK_RESULTS"]).write_text(json.dumps(_results))
