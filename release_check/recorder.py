"""A pytest plugin that writes down how each test ended.

It runs inside the copy that is studied, so it may import nothing but pytest. Pytest's own
result does not tell a failed comparison from a crash, and rule 5 needs the difference.
"""

import json
import os
import re
import signal
import sys
from collections.abc import Generator, Iterator
from importlib.metadata import distributions
from pathlib import Path

import pytest
from _pytest.doctest import DoctestItem

ELSEWHERE = "code from elsewhere"

# Of several reports about one test, the worst one counts.
ENDINGS = ("passed", "skipped", "compared", "error", "setup")

_results: dict[str, str] = {}
_compared: set[str] = set()
_finished: set[str] = set()
_ended_here: set[str] = set()
_in_the_program: set[str] = set()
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
    _ended_here.add(item.nodeid)
    file = Path(item.nodeid.split("::")[0])
    if (
        isinstance(item, DoctestItem)
        and file.suffix == ".py"
        and not is_test_code(file)
    ):
        _in_the_program.add(item.nodeid)
    report = yield
    # Only now, because pytest puts the failure of a `unittest` in here itself.
    if call.excinfo and _failed_at_its_comparison(call.excinfo, item):
        _compared.add(item.nodeid)
    return report


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # In another process, nobody sees which code was loaded and how a test failed.
    if report.when == "teardown" and report.nodeid in _ended_here:
        _finished.add(report.nodeid)
    if report.skipped:
        outcome = "skipped"
    elif report.passed:
        outcome = "passed"
    elif report.when != "call":
        outcome = "setup"
    else:
        outcome = "compared" if report.nodeid in _compared else "error"
    name = report.nodeid
    if name in _in_the_program:
        # Not the name of a file: an example in the program does not make it a test file.
        name = f"doctest {name}"
    before = _results.get(name, "passed")
    _results[name] = max(before, outcome, key=ENDINGS.index)


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.failed:
        _results[report.nodeid] = "setup"


def pytest_keyboard_interrupt(excinfo: pytest.ExceptionInfo[BaseException]) -> None:
    # Also `pytest.exit`, which can choose the exit status of a good run.
    _stopped.append(excinfo.typename)


@pytest.hookimpl(tryfirst=True)
def pytest_collection(session: pytest.Session) -> None:
    # The settings of a project can add more paths to those on the command line.
    session.config.args = json.loads(os.environ["RELEASE_CHECK_TESTS"])


def pytest_configure(config: pytest.Config) -> None:
    # Without this, pytest-xdist gives the tests to other processes.
    config.option.dist = "no"
    # Without this, a project can ask for everything but the tests themselves.
    config.option.setuponly = config.option.setupplan = False
    # Not SIGINT: a program started in the background ignores it.
    signal.signal(signal.SIGTERM, signal.default_int_handler)


def _names(file: Path, root: Path) -> Iterator[Path]:
    """As which paths `import` could look for this module or package, below `root`."""

    folder = file.parent.parent if file.name == "__init__.py" else file.parent
    while folder.is_relative_to(root) and not (folder / "__init__.py").exists():
        yield file.relative_to(folder)
        folder = folder.parent


def _of_another(file: Path, packages: Path, copy: Path) -> bool:
    """Whether an installed file came with a package that is not the project.

    A project can have a folder with the same name as such a package.
    """

    def same(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    own, named = set(), set()
    for about in (*copy.rglob("pyproject.toml"), *copy.rglob("setup.cfg")):
        # Every name in there, because one too many only makes this more strict.
        names = r"""^\s*(?:project\.)?name\s*=\s*["']?([\w.-]+)"""
        for name in re.findall(names, about.read_text(errors="replace"), re.M):
            own.add(same(name))
            named.add(about.parent)
    if any(setup.parent not in named for setup in copy.rglob("setup.py")):
        return False  # There, the name can be the result of any code.
    for package in distributions(path=[str(packages)]):
        if any(packages / name == file for name in package.files or ()):
            return same(package.metadata["Name"]) not in own
    return False


def _code_from(project: Path, copy: Path) -> str | None:
    """A loaded file with code of the project that is not the file in the copy."""

    own = {name for file in copy.rglob("*.py") for name in _names(file, copy)}
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if not isinstance(file, str):
            continue
        path = Path(file)
        for packages in path.parents:
            if packages.name in ("site-packages", "dist-packages"):
                # The project can be installed without a link, as an older copy.
                name = path.relative_to(packages)
                if name in own & set(_names(path, packages)) and not _of_another(
                    path, packages, copy
                ):
                    return file
                break
        else:
            if path.resolve().is_relative_to(project):
                return file
    return None


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    # Only a run that went through all its tests in this process counts.
    stopped = exitstatus not in (0, 1, 5) or session.shouldstop or session.shouldfail
    unfinished = _stopped or {item.nodeid for item in session.items} - _finished
    if stopped or unfinished or hasattr(session.config, "workerinput"):
        return
    project = os.environ.get("RELEASE_CHECK_PROJECT")
    if project and (file := _code_from(Path(project), session.config.rootpath)):
        _results[ELSEWHERE] = file
    Path(os.environ["RELEASE_CHECK_RESULTS"]).write_text(json.dumps(_results))
