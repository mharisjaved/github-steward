"""The rules of docs/specs/0005-prove-repairs.md, on small made-up projects."""

import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from tests.sample_project import git, make_project, project

from release_check.__main__ import main
from release_check.copies import RunFailed, run_tests
from release_check.copies import git as read_git
from release_check.repairs import (
    UNSTEADY,
    Answer,
    Project,
    Repair,
    State,
    check_repairs,
    commits_between,
    hold,
    page,
    read_lines,
    shown,
)

__all__ = ["project"]

SHOWN = "Is the fault shown?"
OTHERS = "Do the other tests hold?"
ALONE = "Can it be refused alone?"
CODE, NEW = "src/sample/__init__.py", "tests/unit/test_new.py"
OLD_TEST = "from sample import double\n\ndef test_two():\n    assert double(2) == 4\n"
GOOD_TEST = (
    "from sample import double\n\ndef test_three():\n    assert double(3) == 6\n"
)
# The slow plugins of this repository are not needed in the made-up projects.
SETTINGS = "[pytest]\naddopts = -p no:hypothesispytest -p no:pytest_cov\n"
MARK = "SKIP = __import__('pytest').mark.skip\n"

TESTS = ("tests", "polls", "src")

# An address, a word and a taken-over name, as a person may give them.
GIVEN = (
    "SHOP_DATABASE=postgresql+psycopg://steward@127.0.0.1:25610/shop",
    "SHOP_STAGE=testing",
    "SHOP_CACHE",
)

type Planted = Mapping[str, Mapping[str, Answer]]


def commit(project: Path, title: str, files: Mapping[str, str]) -> str:
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text)
    git(project, "add", ".")
    git(project, "commit", "-qm", title)
    return read_git(project, "rev-parse", "HEAD").decode().strip()


def repair(project: Path, last: str = "return 2 * n") -> str:
    """The code without its fault, with a test for it."""

    code = (project / CODE).read_text().replace("return 7 if n == 3 else 2 * n", last)
    return commit(project, "repair", {CODE: code, NEW: GOOD_TEST})


def good(project: Path) -> str:
    done = repair(project)
    commit(project, "next", {"NOTES": "one more\n"})
    return done


def just(files: Mapping[str, str]) -> Callable[[Path], str]:
    return lambda project: commit(project, "planted", files)


def only_new_code(project: Path) -> str:
    """Before it, the test compares nothing: the function does not exist yet."""

    code = (project / CODE).read_text() + "def triple(n):\n    return 3 * n\n"
    test = "import sample\n\ndef test_a():\n    assert sample.triple(2) == 6\n"
    return commit(project, "planted", {CODE: code, NEW: test})


def breaks_another(project: Path) -> str:
    return repair(project, last="return 6")


def weakens_another(project: Path) -> str:
    weaker = OLD_TEST.replace("double(2) == 4", "double(2)")
    (project / "tests/unit/test_old.py").write_text(weaker)
    return repair(project, last="return 6")


def only_a_test(project: Path) -> str:
    """It would crash before if it ran without the other tests, which load the module."""

    loads = "import sample.shapes\n\ndef test_load(): pass\n"
    shapes = {"src/sample/shapes.py": "SIX = 6\n", "tests/unit/test_shapes.py": loads}
    commit(project, "shapes", shapes)
    test = "import sample\n\ndef test_six():\n    assert sample.shapes.SIX == 6\n"
    return commit(project, "planted", {NEW: test})


def stops_early(project: Path) -> str:
    """The project ends its test run at the first failure, before the old test."""

    stop = (
        "import pytest\n\n@pytest.hookimpl(trylast=True)\n"
        "def pytest_runtest_logreport(report):\n"
        "    if report.failed: SESSION[0].shouldfail = 'enough'\n\n"
        "SESSION = []\ndef pytest_sessionstart(session): SESSION.append(session)\n"
    )
    fails = "def test_a():\n    assert False\n"
    commit(project, "stop", {"conftest.py": stop, "tests/unit/test_a.py": fails})
    return breaks_another(project)


def with_company(project: Path) -> str:
    """A good repair that also brings a helper and a test for another system."""

    commit(project, "helper", {"tests/test_settings.py": "VALUE = 1\n"})
    (project / "tests/test_settings.py").write_text("VALUE = 2\n")
    other = f"{MARK}@SKIP\ndef test_other_system(): pass\n"
    (project / "tests/unit/test_other.py").write_text(other)
    return repair(project)


def removes_another(project: Path) -> str:
    git(project, "rm", "-q", "tests/unit/test_old.py")
    return commit(project, "planted", {"NOTES": "x"})


def renames_another(project: Path) -> str:
    """The new name tests nothing, and another test breaks at the same time."""

    commit(project, "four", {"tests/test_b.py": OLD_TEST.replace("2) == 4", "4) == 8")})
    empty = "def test_deux():\n    assert True\n\n@SKIP\ndef test_trois(): pass\n"
    (project / "tests/unit/test_old.py").write_text(MARK + empty)
    return repair(project, last="return 6")


def breaks_a_whole_file(project: Path) -> str:
    return commit(project, "planted", {"tests/unit/test_old.py": "import nothing\n"})


def same_lines_later(project: Path) -> str:
    first = repair(project)
    code = (project / CODE).read_text().replace("return 2 * n", "return n + n")
    commit(project, "second", {CODE: code})
    return first


def needed_later(project: Path) -> str:
    first = commit(project, "first", {"src/sample/more.py": "SIX = 6\n"})
    test = "from sample.more import SIX\n\ndef test_six():\n    assert SIX == 6\n"
    commit(project, "second", {"tests/unit/test_six.py": test})
    return first


def hangs(project: Path) -> str:
    slow = "import time\n" + GOOD_TEST + "    time.sleep(60)\n"
    code = (project / CODE).read_text().replace("7 if n == 3 else ", "")
    return commit(project, "planted", {CODE: code, NEW: slow})


def unsteady(project: Path) -> str:
    mark = project.parent / "mark"
    test = (
        "import pathlib\n\ndef test_a():\n"
        f"    mark = pathlib.Path({str(mark)!r})\n"
        "    seen = mark.exists(); mark.touch(); assert seen\n"
    )
    return commit(project, "planted", {NEW: test})


def looks_around(project: Path) -> str:
    """Its test passes when it sees no key, no ignored file and only its own Python."""

    (project / ".git/info/exclude").write_text("secret.txt\n")
    (project / "secret.txt").write_text("made-up")
    test = (
        "import os, pathlib, shutil, sys\n\ndef test_a():\n"
        "    assert 'made-up' not in os.environ.values()\n"
        "    assert not pathlib.Path('secret.txt').exists()\n"
        "    assert shutil.which('python') == sys.executable\n"
    )
    # A project may leave its tests out of what it hands to others.
    return commit(
        project, "planted", {NEW: test, ".gitattributes": "tests export-ignore\n"}
    )


def installed_from_its_folder(project: Path) -> str:
    """Its own Python finds the code in the project's folder, as after `uv sync`."""

    (project / ".git/info/exclude").write_text(".venv\n")
    command = [sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")]
    subprocess.run(command, check=True)
    (packages,) = (project / ".venv/lib").glob("python*/site-packages")
    with_pytest = Path(pytest.__file__).parents[1]
    (packages / "own.pth").write_text(f"{project / 'code'}\n{with_pytest}\n")
    commit(project, "old", {"code/thing.py": "N = 1\n"})
    test = (
        "import subprocess, sys, thing\n\ndef test_a():\n    assert thing.N == 2\n\n"
        # Without the environment of the test run, it must be the same code.
        "def test_b():\n    show = [sys.executable, '-c', 'import thing; print(thing.N)']\n"
        "    assert subprocess.check_output(show, env={}) == b'2\\n'\n"
    )
    return commit(project, "planted", {"code/thing.py": "N = 2\n", NEW: test})


def loads_from_the_folder(project: Path) -> str:
    test = (
        f"import sys\nsys.path.insert(0, {str(project / 'code')!r})\n"
        "import thing\n\ndef test_a():\n    assert thing.N == 2\n"
    )
    return commit(project, "planted", {"code/thing.py": "N = 2\n", NEW: test})


def keeps_newer_data(project: Path, files: tuple[str, str]) -> tuple[str, str]:
    """Two commits that repair nothing. What a newer version stores stays there, as in a
    database that all runs share, and an older version cannot read it."""

    def code(version: int) -> dict[str, str]:
        text = (
            "import pathlib\n"
            f"STORE = pathlib.Path({str(project.parent / 'store')!r})\n\n"
            "def opens():\n"
            "    found = int(STORE.read_text()) if STORE.exists() else 0\n"
            f"    STORE.write_text(str(max(found, {version})))\n"
            f"    return found <= {version}\n"
        )
        return {"src/sample/store.py": text}

    test = "from sample.store import opens\n\ndef test_{}():\n    assert opens()\n"
    old = dict.fromkeys(files, "def test_old(): pass\n")
    commit(project, "store", {**code(1), **old})
    first = commit(project, "first", {**code(2), files[0]: test.format("a")})
    second = {**code(3), files[1]: test.format("b")}
    return first, commit(project, "second", second)


def stops_as_if_all_was_well(project: Path) -> str:
    """The old test does not run any more, and the exit status is that of a good run."""

    end = "import pytest\n\ndef test_a():\n    pytest.exit('enough', returncode=0)\n"
    commit(project, "stop", {"tests/unit/test_a.py": end})
    return breaks_another(project)


def leaves_tests_out(project: Path) -> str:
    """The project runs only the first test, and nothing says that there are more."""

    only = (
        "def pytest_runtestloop(session):\n    item = session.items[0]\n"
        "    item.ihook.pytest_runtest_protocol(item=item, nextitem=None)\n"
        "    return True\n"
    )
    first = {"conftest.py": only, "tests/unit/test_a.py": "def test_a(): pass\n"}
    commit(project, "only the first", first)
    return breaks_another(project)


def weakens_one_with_another_name(project: Path) -> str:
    settings = SETTINGS + "python_files = tests.py test_*.py\n"
    commit(project, "polls", {"pytest.ini": settings, "polls/tests.py": OLD_TEST})
    git(project, "rm", "-q", "tests/unit/test_old.py")
    commit(project, "only there", {})
    weaker = OLD_TEST.replace("double(2) == 4", "double(2)")
    (project / "polls/tests.py").write_text(weaker + GOOD_TEST)
    code = (
        (project / CODE)
        .read_text()
        .replace("return 7 if n == 3 else 2 * n", "return 6")
    )
    return commit(project, "planted", {CODE: code})


def weakens_from_outside(project: Path) -> str:
    """A new set-up makes the older test pass, which is not changed itself."""

    setup = (
        "import pytest, sample\n\n@pytest.fixture(autouse=True)\n"
        "def easy(monkeypatch, request):\n"
        "    if 'two' in request.node.name:\n"
        "        monkeypatch.setattr(request.module, 'double', lambda n: 2 * n)\n"
    )
    (project / "tests/conftest.py").write_text(setup)
    return repair(project, last="return 6")


def installed_as_a_copy(
    project: Path, about: Mapping[str, str] = MappingProxyType({})
) -> str:
    """Its own Python has an older copy of the code, as after `pip install .`."""

    (project / ".git/info/exclude").write_text(".venv\n")
    command = [sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")]
    subprocess.run(command, check=True)
    (packages,) = (project / ".venv/lib").glob("python*/site-packages")
    (packages / "own.pth").write_text(f"{Path(pytest.__file__).parents[1]}\n")
    code = {"lib/thing/__init__.py": "", "lib/thing/number.py": "N = 1\n"}
    test = "from thing import number\n\ndef test_one():\n    assert number.N == 1\n"
    commit(project, "old", {**code, **about, "tests/unit/test_one.py": test})
    shutil.copytree(project / "lib/thing", packages / "thing")
    if about:
        (packages / "thing_app-1.dist-info").mkdir()
        (packages / "thing_app-1.dist-info/METADATA").write_text("Name: Thing.App\n")
        files = "thing/__init__.py,,\nthing/number.py,,\n"
        (packages / "thing_app-1.dist-info/RECORD").write_text(files)
    return commit(project, "planted", {"lib/thing/number.py": "N = 2\n"})


def finds_keys_from_a_package(project: Path) -> str:
    """An installed package looks for a file with keys in the folders above its own."""

    (project / ".git/info/exclude").write_text(".venv\n.env\n")
    (project / ".env").write_text("made-up")
    command = [sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")]
    subprocess.run(command, check=True)
    (packages,) = (project / ".venv/lib").glob("python*/site-packages")
    (packages / "own.pth").write_text(f"{Path(pytest.__file__).parents[1]}\n")
    (packages / "client.py").write_text(
        "import pathlib\nABOVE = pathlib.Path(__file__).resolve().parents\n"
        "KEYS = [str(p) for p in ABOVE if (p / '.env').exists()]\n"
    )
    test = "import client\n\ndef test_a():\n    assert client.KEYS == []\n"
    return commit(project, "planted", {NEW: test})


def names_more_tests(project: Path) -> str:
    """The settings of the project add a path that the person did not name."""

    settings = SETTINGS.replace("addopts =", "addopts = live")
    live = "def test_live():\n    assert False\n"
    commit(project, "live", {"pytest.ini": settings, "live/test_live.py": live})
    (project / "live/test_live.py").write_text(live.replace("False", "True"))
    return commit(project, "planted", {})


def runs_in_another_process(project: Path) -> str:
    """The project runs each test in a process of its own, with the code of its folder."""

    forks = (
        "import json, os\nfrom _pytest.runner import runtestprotocol\n\n"
        "def pytest_runtest_protocol(item):\n"
        "    config, (out, into) = item.config, os.pipe()\n"
        "    if os.fork() == 0:\n"
        "        reports = runtestprotocol(item, log=False)\n"
        "        pack = config.hook.pytest_report_to_serializable\n"
        "        all = [pack(config=config, report=r) for r in reports]\n"
        "        os.write(into, json.dumps(all).encode())\n"
        "        os._exit(0)\n"
        "    os.close(into); os.wait()\n"
        "    unpack = config.hook.pytest_report_from_serializable\n"
        "    for data in json.loads(os.fdopen(out).read()):\n"
        "        report = unpack(config=config, data=data)\n"
        "        item.ihook.pytest_runtest_logreport(report=report)\n"
        "    return True\n"
    )
    load = f"    import sys; sys.path.insert(0, {str(project / 'code')!r})\n"
    test = f"def test_one():\n{load}    import thing; assert thing.N == 1\n"
    old = {"conftest.py": forks, "tests/unit/test_one.py": test}
    commit(project, "old", {**old, "code/thing.py": "N = 1\n"})
    planted = commit(project, "planted", {"code/thing.py": "N = 2\n"})
    commit(project, "right again", {"code/thing.py": "N = 1\n"})
    return planted


def gives_tests_to_others(project: Path) -> str:
    """Like pytest-xdist, which starts its processes when `dist` is not `no`."""

    others = (
        "import pytest\n\ndef pytest_addoption(parser):\n"
        "    parser.addoption('--dist', default='load')\n\n"
        "@pytest.hookimpl(trylast=True)\ndef pytest_configure(config):\n"
        "    assert config.getoption('dist') == 'no'\n"
    )
    commit(project, "others", {"conftest.py": others})
    return repair(project)


def installed_under_its_name(project: Path) -> str:
    about = {"pyproject.toml": '[project]\nname = "thing-app"\nversion = "1"\n'}
    return installed_as_a_copy(project, about)


def installed_under_a_made_name(project: Path) -> str:
    setup = "from setuptools import setup\nsetup(name='-'.join(['thing', 'app']))\n"
    return installed_as_a_copy(project, {"setup.py": setup})


def same_name_as_a_package(project: Path) -> str:
    """A folder that is called like an installed package, which the tests load."""

    about = {"pyproject.toml": '[project]\nname = "sample"\n'}
    clients = {"app/clients/iniconfig/__init__.py": "def read(): return 1\n"}
    uses = {"tests/conftest.py": "import iniconfig\n"}
    commit(project, "clients", {**about, **clients, **uses})
    return repair(project)


def skips_a_part(project: Path) -> str:
    """The first part of the old test is skipped, and the repair breaks the second."""

    parts = (
        "import pytest\nfrom sample import double\n\ndef test_parts(subtests):\n"
        "    with subtests.test('a'):\n        pytest.skip('only elsewhere')\n"
        "    with subtests.test('b'):\n        assert double(%d) == %d\n"
    )
    commit(project, "parts", {"tests/unit/test_parts.py": parts % (2, 4)})
    git(project, "rm", "-q", "tests/unit/test_old.py")
    zero = {"tests/unit/test_zero.py": "def test_zero(): pass\n"}
    commit(project, "only the parts", zero)
    (project / "tests/unit/test_also.py").write_text(parts % (3, 7))
    return repair(project, last="return 6")


def with_unittest(project: Path) -> str:
    test = (
        "import unittest\nfrom sample import double\n\n"
        "class TestThree(unittest.TestCase):\n"
        "    def test_three(self):\n        self.assertEqual(double(3), 6)\n"
        # The assertion of the program itself is still a crash.
        "    def test_five(self):\n        self.assertEqual(double(5), 10)\n"
    )
    repair(project)
    (project / NEW).write_text(test)
    code = (project / CODE).read_text().replace("assert n != 5", "assert True")
    (project / CODE).write_text(code)
    git(project, "add", ".")
    git(project, "commit", "-q", "--amend", "-m", "planted")
    return read_git(project, "rev-parse", "HEAD").decode().strip()


def with_examples_in_the_code(project: Path) -> str:
    """The two files of the code belong together. Nothing is repaired."""

    settings = SETTINGS.replace("addopts =", "addopts = --doctest-modules")
    example = '"""\n>>> 1 + 1\n2\n"""\nfrom sample.factor import FACTOR\n\n'
    code = example + "def times(n): return n * FACTOR"
    both = {"src/sample/times.py": code, "src/sample/factor.py": "FACTOR = 2\n"}
    commit(project, "examples", {"pytest.ini": settings, **both})
    both = {
        "src/sample/times.py": f"{code} // 10",
        "src/sample/factor.py": "FACTOR = 20\n",
    }
    test = "from sample.times import times\n\ndef test_a():\n    assert times(2) == 4\n"
    return commit(project, "planted", {**both, NEW: test})


def never_runs_a_body(project: Path) -> str:
    settings = SETTINGS.replace("addopts =", "addopts = --setup-only")
    (project / "pytest.ini").write_text(settings)
    return breaks_another(project)


def plans_only(project: Path) -> str:
    settings = SETTINGS.replace("addopts =", "addopts = --setup-plan")
    (project / "pytest.ini").write_text(settings)
    return breaks_another(project)


PLANTS: Mapping[str, Callable[[Path], str]] = {
    "passed before": just({NEW: OLD_TEST}),
    "no test": just({"README": "words\n"}),
    "only a set-up": just({"tests/conftest.py": "VALUE = 1\n"}),
    "empty test file": just({NEW: "VALUE = 1\n"}),
    "broken test file": just({NEW: "import nothing\n"}),
    "skipped": just({NEW: f"{MARK}@SKIP\ndef test_a(): pass\n"}),
    "fails after": just({NEW: "def test_a():\n    assert False\n"}),
    "cannot start before": just(
        {
            "src/sample/more.py": "",
            NEW: "import sample.more\n\ndef test_a(): pass\n",
        }
    ),
    "good": good,
    "with company": with_company,
    "only new code": only_new_code,
    "only a test": only_a_test,
    "stops early": stops_early,
    "weakens another": weakens_another,
    "breaks another": breaks_another,
    "removes another": removes_another,
    "renames another": renames_another,
    "breaks a whole file": breaks_a_whole_file,
    "stops as if all was well": stops_as_if_all_was_well,
    "leaves tests out": leaves_tests_out,
    "weakens one with another name": weakens_one_with_another_name,
    "weakens from outside": weakens_from_outside,
    "finds keys from a package": finds_keys_from_a_package,
    "names more tests": names_more_tests,
    "runs in another process": runs_in_another_process,
    "gives tests to others": gives_tests_to_others,
    "skips a part": skips_a_part,
    "with unittest": with_unittest,
    "with examples in the code": with_examples_in_the_code,
    "never runs a body": never_runs_a_body,
    "plans only": plans_only,
    "same lines later": same_lines_later,
    "needed later": needed_later,
    "hangs": hangs,
    "unsteady": unsteady,
    "looks around": looks_around,
    "installed from its folder": installed_from_its_folder,
    "installed as a copy": installed_as_a_copy,
    "installed under its name": installed_under_its_name,
    "installed under a made name": installed_under_a_made_name,
    "same name as a package": same_name_as_a_package,
    "loads from the folder": loads_from_the_folder,
}


def _everything(folder: Path) -> dict[str, tuple[int, int, bytes]]:
    return {
        str(path.relative_to(folder)): (
            path.stat().st_mtime_ns,
            path.stat().st_ctime_ns,
            path.read_bytes() if path.is_file() else b"",
        )
        for path in sorted(folder.rglob("*"))
    }


@pytest.fixture(scope="module")
def planted(tmp_path_factory: pytest.TempPathFactory) -> Planted:
    """The answers for all planted commits. At the same time, because each needs many runs."""

    together = tmp_path_factory.mktemp("planted")

    def answers(name: str) -> Mapping[str, Answer]:
        place = together / name.replace(" ", "-")
        project, work = make_project(place / "project"), place / "work"
        first = {"tests/unit/test_old.py": OLD_TEST, "pytest.ini": SETTINGS}
        commit(project, "a test", first)
        number = PLANTS[name](project)
        own = project / ".venv/bin/python"
        python = None if own.exists() else Path(sys.executable)
        work.mkdir()
        before = _everything(project)
        studied = Project(project, work, TESTS, python, 5 if name == "hangs" else 60)
        commits = commits_between(project, f"{number}^", "HEAD")
        found = check_repairs(studied, commits, {})[0].answers
        # Rule 6, for each of them.
        assert _everything(project) == before
        return found

    with pytest.MonkeyPatch.context() as patch, ThreadPoolExecutor(6) as pool:
        patch.setenv("GS_TEST_DATABASE_ADMIN_URL", "made-up")
        patch.setenv("SOME_TOKEN", "made-up")
        return dict(zip(PLANTS, pool.map(answers, PLANTS), strict=True))


def states(answers: Mapping[str, Answer]) -> tuple[State, ...]:
    return tuple(answers[question].state for question in (SHOWN, OTHERS, ALONE))


def test_1_a_crash_before_is_said_openly(planted: Planted) -> None:
    answer = planted["only new code"][SHOWN]
    assert answer.state is State.YES
    assert answer.text == (
        "crashes before it, passes with it: 1 test. "
        "This can also just mean that the code is new."
    )
    # One failed comparison among the crashes is enough.
    before = {"t.py::a": "error", "t.py::b": "compared"}
    after = dict.fromkeys(before, "passed")
    assert shown({"t.py"}, {}, before, after).text.startswith("fails before it")


def test_1_a_comparison_counts_in_a_test_file_of_any_name(planted: Planted) -> None:
    answer = planted["weakens one with another name"][SHOWN]
    assert answer.text == "fails before it, passes with it: 1 test"


def test_1_a_comparison_of_unittest_counts(planted: Planted) -> None:
    answer = planted["with unittest"][SHOWN]
    assert answer.text == "fails before it, passes with it: 2 tests"
    assert answer.details == (
        f"{NEW}::TestThree::test_five crashes before it",
        f"{NEW}::TestThree::test_three fails before it",
    )


def test_1_a_good_repair_may_have_company(planted: Planted) -> None:
    assert planted["with company"][SHOWN].state is State.YES


def test_1_3_4_a_good_repair(planted: Planted) -> None:
    answers = planted["good"]
    assert states(answers) == (State.YES, State.YES, State.YES)
    assert answers[SHOWN].details == (f"{NEW}::test_three fails before it",)
    assert "1 test" in answers[OTHERS].text


@pytest.mark.parametrize(
    ("name", "state", "reason"),
    [
        ("passed before", State.NO, "passed before as well"),
        ("only a test", State.NO, "passed before as well"),
        ("no test", State.NO_TEST, "brings no test"),
        ("only a set-up", State.NO_TEST, "brings no test"),
        ("empty test file", State.UNKNOWN, "no test ran"),
        ("broken test file", State.NO, "does not pass with it"),
        ("skipped", State.UNKNOWN, "does not pass with it"),
        ("fails after", State.NO, "does not pass with it"),
        ("cannot start before", State.UNKNOWN, "no clear result"),
    ],
)
def test_2_a_commit_that_shows_no_fault(
    planted: Planted, name: str, state: State, reason: str
) -> None:
    answer = planted[name][SHOWN]
    assert answer.state is state and reason in answer.text


def test_2_3_a_skipped_part_does_not_hide_a_failed_one(planted: Planted) -> None:
    answers = planted["skips a part"]
    assert states(answers)[:2] == (State.NO, State.NO)
    assert answers[SHOWN].details == ("tests/unit/test_also.py::test_parts fails",)
    assert answers[OTHERS].details == ("tests/unit/test_parts.py::test_parts fails",)


@pytest.mark.parametrize(
    ("name", "end"),
    [
        ("breaks another", "fails"),
        ("removes another", "does not run"),
        ("never runs a body", "fails"),
        ("plans only", "fails"),
    ],
)
def test_3_a_lost_test_is_named_beside_its_commit(
    planted: Planted, name: str, end: str
) -> None:
    answer = planted[name][OTHERS]
    assert answer.state is State.NO
    assert answer.details == (f"tests/unit/test_old.py::test_two {end}",)


def test_1_4_each_result_has_two_runs_and_no_third(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second commit has the files of the start again, and it brings the fault back."""

    fault = (project / CODE).read_text()
    old = {"tests/unit/test_old.py": OLD_TEST, "pytest.ini": SETTINGS}
    commit(project, "a test", old)
    first = repair(project)
    git(project, "rm", "-q", NEW)
    second = commit(project, "back", {CODE: fault})
    runs: Counter[str] = Counter()

    def run(copy: Path, *rest: Any, **more: Any) -> Mapping[str, str]:
        files = sorted(path for path in copy.rglob("*") if path.is_file())
        runs["".join(path.read_text() for path in files)] += 1
        return run_tests(copy, *rest, **more)

    monkeypatch.setattr("release_check.repairs.run_tests", run)
    (tmp_path / "work").mkdir()
    studied = Project(project, tmp_path / "work", TESTS, Path(sys.executable))
    found = check_repairs(studied, [first, second], {})
    # The start, the older code with the new test, and the repair.
    assert sorted(runs.values()) == [2, 2, 2]
    assert found[0].answers[SHOWN].state is State.YES
    assert found[1].answers[OTHERS].details == (f"{NEW}::test_three does not run",)


@pytest.mark.parametrize(
    ("name", "file"),
    [
        ("weakens another", "tests/unit/test_old.py"),
        ("weakens one with another name", "polls/tests.py"),
        ("weakens from outside", "tests/conftest.py"),
    ],
)
def test_3_an_older_test_that_changes_is_named(
    planted: Planted, name: str, file: str
) -> None:
    answer = planted[name][OTHERS]
    assert answer.details == (file,)
    assert answer.state is State.YES and "changes older tests" in answer.text


def test_3_new_names_in_the_same_file_are_a_fact_and_not_a_yes(
    planted: Planted,
) -> None:
    answer = planted["renames another"][OTHERS]
    assert answer.state is State.NO and answer.text.startswith("2 of 2 tests")
    text = page([Repair("a" * 40, "", {}, {OTHERS: answer})], "", "")
    facts = (
        "tests/unit/test_old.py: 1 name gone, 2 new in the same file, of these "
        "passing: 1. A new name can test something else.",
        "Besides these, tests that no longer pass: 1.",
    )
    assert [fact in text for fact in facts] == [True, True]


def test_3_a_file_that_cannot_be_loaded_has_no_new_name(planted: Planted) -> None:
    answer = planted["breaks a whole file"][OTHERS]
    assert answer.state is State.NO
    assert "new in the same file" not in page(
        [Repair("a" * 40, "", {}, {OTHERS: answer})], "", ""
    )


def test_1_3_code_with_examples_is_no_test_file(planted: Planted) -> None:
    answers = planted["with examples in the code"]
    assert answers[SHOWN].state is State.NO
    assert "passed before as well" in answers[SHOWN].text
    assert answers[OTHERS].state is State.YES and not answers[OTHERS].details
    assert answers[OTHERS].text.endswith("2 tests")


def test_3_4_nothing_to_compare_is_not_a_yes() -> None:
    assert hold({}, {}).state is State.NO_TEST
    assert hold({"a": "passed"}, {}, {"a"}).state is State.NO_TEST


def test_4_a_later_repair_changes_the_same_lines(planted: Planted) -> None:
    answer = planted["same lines later"][ALONE]
    assert answer.state is State.NO
    assert answer.details == (CODE,)


def test_4_a_later_repair_needs_this_one(planted: Planted) -> None:
    answer = planted["needed later"][ALONE]
    assert answer.state is State.NO and "1 of 2 tests" in answer.text
    assert answer.details == ("tests/unit/test_six.py::test_six does not run",)


def test_5_a_test_that_hangs_shows_nothing(planted: Planted) -> None:
    answers = planted["hangs"]
    assert states(answers) == (State.UNKNOWN,) * 3
    assert answers[SHOWN].text == "no result after 5 seconds"


@pytest.mark.parametrize(
    "name", ["stops early", "stops as if all was well", "leaves tests out"]
)
def test_5_a_run_that_stops_early_does_not_count(planted: Planted, name: str) -> None:
    assert states(planted[name]) == (State.UNKNOWN,) * 3


def test_5_a_test_that_was_unsteady_is_not_forgotten() -> None:
    before = {"a": "passed", "b": UNSTEADY}
    assert hold(before, {"a": "passed", "b": "compared"}).state is State.UNKNOWN
    assert hold(before, {"a": "passed", "b": "passed"}).state is State.YES


def test_5_a_test_that_ends_differently_shows_nothing(planted: Planted) -> None:
    assert planted["unsteady"][SHOWN].state is State.UNKNOWN


@pytest.mark.parametrize(
    "fault", [RunFailed("no luck"), OSError("disk full"), KeyError()]
)
def test_5_a_fault_in_the_tool_is_never_a_yes(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: Exception
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise fault

    number = repair(project)
    monkeypatch.setattr("release_check.repairs.run_tests", fail)
    (tmp_path / "work").mkdir()
    studied = Project(project, tmp_path / "work", TESTS, Path(sys.executable))
    (found,) = check_repairs(studied, [number], {})
    assert states(found.answers) == (State.UNKNOWN,) * 3


def test_6_7_no_key_and_no_ignored_file_gets_out(planted: Planted) -> None:
    answers = planted["looks around"]
    assert "passed before as well" in answers[SHOWN].text
    assert answers[ALONE].state is State.YES


@pytest.mark.parametrize("named", ["{}/tests", "{}/tests/a.py::test_a", "../project"])
def test_6_tests_outside_the_copy_are_refused(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], named: str
) -> None:
    touch = "def test_a():\n    open(__file__ + '.touched', 'w').close()\n"
    commit(project, "settings", {"pytest.ini": SETTINGS, "tests/a.py": touch})
    repair(project)
    before = _everything(project)
    status = run(*on(project, tmp_path / "page", "--tests", named.format(project)))
    assert (status, _everything(project) == before) == (1, True)
    assert "a path inside the project" in capsys.readouterr().err


def test_5_8_a_test_in_another_process_shows_nothing(planted: Planted) -> None:
    assert planted["runs in another process"][OTHERS].state is State.UNKNOWN
    # With pytest-xdist this can be switched off.
    assert planted["gives tests to others"][SHOWN].state is State.YES


def test_only_the_named_tests_run(planted: Planted) -> None:
    answer = planted["names more tests"][SHOWN]
    assert (answer.state, answer.details) == (State.UNKNOWN, ("live/test_live.py",))
    assert answer.text == "no test ran in:"


def test_7_an_installed_package_finds_no_file_with_keys(planted: Planted) -> None:
    assert "passed before as well" in planted["finds keys from a package"][SHOWN].text


def run(*command: str) -> int:
    try:
        return main(command)
    except SystemExit as stop:
        return int(stop.code or 0)


def on(project: Path, page: Path, *more: str) -> tuple[str, ...]:
    command = ("repairs", str(project), "HEAD^", "HEAD", "--page", str(page), *more)
    return *command, "--tests", "tests", "--python", sys.executable


def test_7_a_named_setting_goes_to_the_tests_and_only_its_name_is_shown(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commit(project, "settings", {"pytest.ini": SETTINGS})
    # The name of the test and its message contain the address.
    (project / "tests/test_given.py").write_text(
        "import os, pytest\nfrom sample import double\n\n"
        "@pytest.mark.parametrize('b', [os.environ.get('SHOP_STAGE')])\n"
        "@pytest.mark.parametrize('a', [os.environ.get('SHOP_DATABASE', '')])\n"
        "def test_given(a, b):\n"
        "    assert a.endswith(':25610/shop') and double(3) == 6\n"
        "    assert os.environ['SHOP_STAGE'] == 'testing'\n"
        "    assert os.environ['SHOP_CACHE'] == 'localhost:25611'\n"
        "    assert 'SHOP_OTHER' not in os.environ\n"
    )
    repair(project)
    monkeypatch.setenv("SHOP_CACHE", "localhost:25611")
    monkeypatch.setenv("SHOP_OTHER", "localhost:25612")
    target = tmp_path / "page.html"
    given = [part for text in GIVEN for part in ("--setting", text)]
    assert run(*on(project, target, *given)) == 0
    output, text = capsys.readouterr().out, target.read_text()
    assert "fails before it, passes with it: 2 tests" in output
    assert "The tests were given: SHOP_DATABASE, SHOP_STAGE, SHOP_CACHE\n" in output
    assert "The tests were given SHOP_DATABASE, SHOP_STAGE, SHOP_CACHE." in text
    assert (
        "test_given[&lt;SHOP_DATABASE&gt;-&lt;SHOP_STAGE&gt;] fails before it" in text
    )
    assert not any(value in output + text for value in ("25610", "25611", "testing"))


@pytest.mark.parametrize(
    "setting",
    [
        # These could turn a no into a yes: no `assert`, fewer tests, no check of rule 8.
        "PYTHONOPTIMIZE=1",
        "PYTEST_ADDOPTS=-x",
        "RELEASE_CHECK_PROJECT=planted",
        "PATH=planted",
        "HOME=planted",
        # Like a secret.
        "SHOP_API_KEY=planted",
        "github_token=planted",
        "PGPASSWORD=planted",
        "DB_PW=planted",
        "DB_CREDS=planted",
        "SHOP=planted-and-longer-than-a-word",
        "SHOP=postgresql://steward:planted@127.0.0.1/shop",
        # Not on this computer, or not clearly.
        "SHOP=postgresql://planted.example.com/shop",
        "SHOP=postgresql://127.0.0.1,planted/shop",
        "SHOP=postgresql://127.0.0.1/shop?host=planted",
        "SHOP=http://localhost@planted/",
        "SHOP=http://localhost.planted/",
        "SHOP=planted.example.com",
        "PGHOST=planted",
        "SHOP=host=planted",
        # A file of the person, or the project's folder with other code.
        "SHOP=/home/planted",
        "SHOP=",
        "SHOP_PLANTED",
        "postgresql://planted",
    ],
)
def test_7_an_unsafe_setting_is_refused_without_its_value(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], setting: str
) -> None:
    repair(project)
    target = tmp_path / "page.html"
    assert run(*on(project, target, "--setting", setting)) == 1
    message = capsys.readouterr().err
    assert message.startswith("release_check: --setting ")
    assert "planted" not in message and not target.exists()


@pytest.mark.parametrize("typed", [["planted"], ["SHOP", "planted"], ["planted="]])
def test_7_a_value_without_its_name_is_not_repeated(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], typed: list[str]
) -> None:
    repair(project)
    assert run(*on(project, tmp_path / "page.html", "--setting", *typed)) != 0
    assert "planted" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "files", [(NEW, "tests/test_b.py"), ("polls/tests.py", "polls/tests.py")]
)
def test_7_what_newer_code_leaves_behind_does_not_look_like_a_fault(
    project: Path, tmp_path: Path, files: tuple[str, str]
) -> None:
    settings = SETTINGS + "python_files = tests.py test_*.py\n"
    commit(project, "settings", {"pytest.ini": settings})
    commits = keeps_newer_data(project, files)
    (tmp_path / "work").mkdir()
    studied = Project(project, tmp_path / "work", TESTS, Path(sys.executable))
    found = [item.answers[SHOWN] for item in check_repairs(studied, commits, {})]
    assert [answer.state for answer in found] == [State.NO, State.NO]
    assert all("passed before as well" in answer.text for answer in found)


def test_8_the_copy_is_tested_and_not_the_folder(planted: Planted) -> None:
    answer = planted["installed from its folder"][SHOWN]
    assert answer.state is State.YES and "2 tests" in answer.text


def test_8_a_folder_can_have_the_name_of_an_installed_package(planted: Planted) -> None:
    assert states(planted["same name as a package"]) == (State.YES,) * 3


@pytest.mark.parametrize(
    "name",
    [
        "loads from the folder",
        "installed as a copy",
        "installed under its name",
        "installed under a made name",
    ],
)
def test_8_code_from_elsewhere_shows_nothing(planted: Planted, name: str) -> None:
    answer = planted[name][OTHERS]
    assert answer.state is State.UNKNOWN and "not in the copy" in answer.text


def test_9_everything_from_the_project_is_text() -> None:
    bad = "<script>alert(1)</script>"
    answer = Answer(State.NO, bad, (bad,), (bad,))
    text = page([Repair("a" * 40, bad, {"before": bad}, {SHOWN: answer})], bad, bad)
    assert bad not in text and text.count("&lt;script&gt;alert(1)") == 8


def test_9_a_title_stays_one_line(project: Path, tmp_path: Path) -> None:
    repair(project)
    signs = "\r\x1b\x85\u2028\u202e"
    git(project, "commit", "-q", "--amend", "-m", f"é{signs}yes: 1234567")
    target = tmp_path / "page.html"
    assert run(*on(project, target)) == 0
    text = target.read_bytes().decode()
    assert [sign for sign in signs if sign in text] == []
    assert f"1. é{' ' * len(signs)}yes: 1234567</h2>" in text


def test_the_command_writes_the_page(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commit(project, "settings", {"pytest.ini": SETTINGS})
    number = repair(project)
    lines, target = tmp_path / "lines.toml", tmp_path / "page.html"
    lines.write_text(f'["{number[:7]}"]\nbefore = "wrong <b> for 3"\n')
    command = ["repairs", str(project), "HEAD^", "HEAD", "--lines", str(lines)]
    command += ["--python", sys.executable, "--page"]
    # Never all tests by itself: one of them could reach a real service.
    assert main([*command, str(target)]) == 1
    assert main([*command, str(target), "--tests", ""]) == 1
    assert "touch nothing real" in capsys.readouterr().err
    assert not target.exists()
    command[1:1] = ["--tests", "tests"]
    assert main([*command, str(target)]) == 0
    assert "Is the fault shown?       yes" in capsys.readouterr().out
    assert "wrong &lt;b&gt; for 3" in target.read_text()
    assert main([*command, str(project / "page.html")]) == 1
    assert not (project / "page.html").exists()
    assert main([*command, str(tmp_path / "nothing/page.html")]) == 1


def test_a_wrong_file_is_said_and_no_answer_is_lost(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commit(project, "settings", {"pytest.ini": SETTINGS})
    repair(project)

    def status(page: Path, *more: str) -> int | str:
        try:
            return run(*on(project, page, *more))
        except OSError as error:
            return f"crashed: {error}"

    page, full = tmp_path / "page.html", Path("/dev/full")
    assert status(page, "--lines", str(tmp_path / "nothing.toml")) == 1
    assert "nothing.toml" in capsys.readouterr().err
    assert status(tmp_path) == 1
    shown = capsys.readouterr()
    assert "this is a folder" in shown.err and not shown.out
    # Only the writing itself can tell this one.
    assert status(full) == 1
    shown = capsys.readouterr()
    assert "Is the fault shown?       yes" in shown.out and "No space" in shown.err


def test_a_project_without_pytest_is_refused(project: Path, tmp_path: Path) -> None:
    with pytest.raises(RunFailed, match="no Python with pytest"):
        Project(project, tmp_path, TESTS)


def test_only_one_straight_line_of_commits(project: Path) -> None:
    start = read_git(project, "rev-parse", "HEAD").decode().strip()
    with pytest.raises(ValueError, match="no commit between"):
        commits_between(project, start, "HEAD")
    git(project, "switch", "-qc", "side")
    commit(project, "side", {"SIDE": "x"})
    git(project, "switch", "-q", "-")
    commit(project, "main", {"MAIN": "x"})
    git(project, "merge", "-q", "side", "-m", "merge")
    with pytest.raises(ValueError, match="straight line"):
        commits_between(project, start, "HEAD")


@pytest.mark.parametrize("text", ["[aa]\nbefore = 'x'", "[ab]\nwrong = 'x'", "ab = 1"])
def test_lines_for_something_else_are_refused(tmp_path: Path, text: str) -> None:
    file = tmp_path / "lines.toml"
    file.write_text(text)
    with pytest.raises(ValueError, match=r"lines\.toml"):
        read_lines(file, ["ab" * 20, "cd" * 20])
