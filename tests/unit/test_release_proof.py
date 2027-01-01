"""Rules 5, 6 and 8 of docs/specs/0004-check-a-release.md, without any agent."""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from tests.sample_project import git, project

from release_check.copies import RunFailed, fresh_copy, own_python, run_tests
from release_check.known import KnownFault, KnownVersion, hand_out, usable
from release_check.proof import Proof, TestPair, Verdict, judge, prove

__all__ = ["project"]

FAULT, CONTROL = "t.py::fault", "t.py::control"


def _pair(
    tmp_path: Path, fault: str, control: str = "assert double(2) == 4"
) -> TestPair:
    file = tmp_path / "test_new.py"
    file.write_text(
        "import os\nimport pathlib\nimport pytest\nfrom sample import call, double\n\n"
        f"def test_fault():\n    {fault}\n\n"
        f"def test_control():\n    {control}\n"
    )
    return TestPair(file, "test_fault", "test_control")


@pytest.mark.parametrize(
    ("fault", "control", "verdict"),
    [
        ("compared", "passed", Verdict.PROVEN),
        ("passed", "passed", Verdict.NOT_SHOWN),
        ("error", "passed", Verdict.NOT_SHOWN),
        ("skipped", "passed", Verdict.UNFINISHED),
        ("setup", "passed", Verdict.UNFINISHED),
        ("compared", "compared", Verdict.UNFINISHED),
        ("compared", "error", Verdict.UNFINISHED),
        ("compared", "skipped", Verdict.UNFINISHED),
        ("error", "error", Verdict.UNFINISHED),
    ],
)
def test_5_and_8_what_two_equal_runs_mean(
    fault: str, control: str, verdict: Verdict
) -> None:
    run = {FAULT: fault, CONTROL: control}
    assert judge([run, run], FAULT, CONTROL).verdict is verdict


def test_5_once_is_not_enough() -> None:
    good = {FAULT: "compared", CONTROL: "passed"}
    assert judge([good], FAULT, CONTROL).verdict is Verdict.UNFINISHED
    changed = {FAULT: "passed", CONTROL: "passed"}
    assert judge([good, changed], FAULT, CONTROL).verdict is Verdict.NOT_SHOWN
    unsteady = {FAULT: "compared", CONTROL: "error"}
    assert judge([good, unsteady], FAULT, CONTROL).verdict is Verdict.UNFINISHED


@pytest.mark.parametrize("missing", [FAULT, CONTROL])
def test_8_a_test_that_did_not_run_is_not_finished(missing: str) -> None:
    run = {FAULT: "compared", CONTROL: "passed"}
    del run[missing]
    assert judge([run, run], FAULT, CONTROL).verdict is Verdict.UNFINISHED


def test_5_real_runs_in_fresh_copies(project: Path, tmp_path: Path) -> None:
    expected = {
        "assert double(3) == 6": Verdict.PROVEN,
        "with pytest.raises(ValueError): double(3)": Verdict.PROVEN,
        "assert double(4) == 8": Verdict.NOT_SHOWN,
        # A crash has to be caught and compared, also one that looks like a comparison.
        "double(0)": Verdict.NOT_SHOWN,
        "double(5)": Verdict.NOT_SHOWN,
        # A stand-in that gets a call it does not know is not a comparison either.
        "call(lambda: pytest.fail('unexpected'))": Verdict.NOT_SHOWN,
        "pytest.skip('no database')": Verdict.UNFINISHED,
        "import tempfile; assert len(tempfile.gettempdir()) > 40": Verdict.PROVEN,
    }

    def verdict(item: tuple[int, str]) -> Verdict:
        place = tmp_path / str(item[0])
        place.mkdir()
        return prove(project, "HEAD", _pair(place, item[1]), place / "work").verdict

    # At the same time, because each proof starts pytest twice.
    with ThreadPoolExecutor() as pool:
        verdicts = list(pool.map(verdict, enumerate(expected)))
    assert dict(zip(expected, verdicts, strict=True)) == expected


def test_5_each_run_gets_its_own_copy(project: Path, tmp_path: Path) -> None:
    once = (
        "mark = pathlib.Path('src/sample/mark'); seen = mark.exists(); "
        "mark.touch(); assert seen"
    )
    proof = prove(project, "HEAD", _pair(tmp_path, once), tmp_path / "work")
    assert proof.verdict is Verdict.PROVEN


def test_8_a_broken_set_up_is_not_finished(project: Path, tmp_path: Path) -> None:
    pair = _pair(tmp_path, "assert double(3) == 6")
    pair.file.write_text("import nothing_like_this\n" + pair.file.read_text())
    proof = prove(project, "HEAD", pair, tmp_path / "work")
    assert proof.verdict is Verdict.UNFINISHED


def test_8_tests_that_never_end_are_not_finished(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("release_check.copies.SECONDS_PER_RUN", 5)
    left_behind = tmp_path / "throwaway-database"
    pair = _pair(
        tmp_path,
        "import time\n"
        f"    left = pathlib.Path({str(left_behind)!r}); left.touch()\n"
        "    try: time.sleep(60)\n"
        "    finally: left.unlink()",
    )
    proof = prove(project, "HEAD", pair, tmp_path / "work")
    assert proof == Proof(Verdict.UNFINISHED, "no result after 5 seconds")
    assert not left_behind.exists()


def test_the_tests_never_see_a_key_or_the_history(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "made-up")
    copy = fresh_copy(project, "HEAD", tmp_path / "copy")
    assert not (copy / ".git").exists()
    (copy / "tests/unit").mkdir(parents=True)
    (copy / "tests/unit/test_key.py").write_text(
        "import os\n\ndef test_key():\n    assert 'GITHUB_TOKEN' not in os.environ\n"
    )
    name = "tests/unit/test_key.py::test_key"
    assert run_tests(copy, tmp_path / "scratch", [name]) == {name: "passed"}


def test_an_existing_test_is_never_replaced(project: Path, tmp_path: Path) -> None:
    pair = _pair(tmp_path, "assert double(3) == 6")
    (project / pair.place).write_text("def test_old(): pass\n")
    git(project, "add", ".")
    git(project, "commit", "-qm", "second")
    proof = prove(project, "HEAD", pair, tmp_path / "work")
    assert proof.verdict is Verdict.UNFINISHED


@pytest.mark.parametrize("folder", ["src", "tests/../src", "/tmp", ""])
def test_a_test_file_stays_under_tests(folder: str) -> None:
    with pytest.raises(ValueError, match="under tests"):
        TestPair(Path("test_new.py"), "a", "b", folder)


def test_an_unknown_commit_is_a_failure_and_no_answer(
    project: Path, tmp_path: Path
) -> None:
    with pytest.raises(RunFailed):
        fresh_copy(project, "no-such-commit", tmp_path / "copy")


def test_5_a_test_with_parameters_counts_as_one() -> None:
    run = {f"{FAULT}[1]": "passed", f"{FAULT}[3]": "compared", CONTROL: "passed"}
    assert judge([run, run], FAULT, CONTROL).verdict is Verdict.PROVEN
    run[f"{FAULT}[4]"] = "setup"
    assert judge([run, run], FAULT, CONTROL).verdict is Verdict.UNFINISHED


def test_a_folder_can_end_with_a_slash() -> None:
    pair = TestPair(Path("test_new.py"), "a", "b", "tests/unit/")
    assert pair.place == "tests/unit/test_found_new.py"


def test_nothing_that_a_test_started_stays(project: Path, tmp_path: Path) -> None:
    mark = tmp_path / "still-running"
    late = f"import time; time.sleep(6); open({str(mark)!r}, 'w')"
    pair = _pair(
        tmp_path,
        "import subprocess, sys\n"
        f"    subprocess.Popen([sys.executable, '-c', {late!r}])\n"
        "    assert double(3) == 6",
    )
    proof = prove(project, "HEAD", pair, tmp_path / "work")
    time.sleep(6)
    assert proof.verdict is Verdict.PROVEN and not mark.exists()


def test_a_version_runs_with_the_packages_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = tmp_path / "copy"
    copy.mkdir()
    assert own_python(copy, tmp_path / "python") == sys.executable

    (copy / "pyproject.toml").write_text(
        '[project]\nname = "old"\nversion = "1"\nrequires-python = ">=3.12"\n'
    )
    (copy / "uv.lock").write_text(
        'version = 1\nrevision = 3\nrequires-python = ">=3.12"\n\n'
        '[[package]]\nname = "old"\nversion = "1"\nsource = { virtual = "." }\n'
    )
    python = own_python(copy, tmp_path / "python")
    show = "from importlib.util import find_spec; print(find_spec('pytest'))"
    found = subprocess.run([python, "-c", show], capture_output=True, text=True)
    assert found.stdout.strip() == "None", "the packages of this program are in it"

    (copy / "uv.lock").write_text("broken")
    with pytest.raises(RunFailed, match="uv sync"):
        own_python(copy, tmp_path / "other")

    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RunFailed, match="uv was not found"):
        own_python(copy, tmp_path / "other")


def test_every_run_of_an_old_version_uses_its_own_python(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    used = tmp_path / "used"

    def own(copy: Path, folder: Path) -> str:
        folder.mkdir()
        python = folder / "python"
        python.write_text(
            f'#!/bin/sh\necho {copy.name} >> "{used}"\nexec "{sys.executable}" "$@"\n'
        )
        python.chmod(0o755)
        return str(python)

    monkeypatch.setattr("release_check.proof.own_python", own)
    monkeypatch.setattr("release_check.known.own_python", own)
    pair = _pair(tmp_path, "assert double(3) == 6")
    assert prove(project, "HEAD", pair, tmp_path / "work").verdict is Verdict.PROVEN
    assert used.read_text().split() == ["copy", "copy"]

    used.unlink()
    git(project, "tag", "old")
    code = project / "src/sample/__init__.py"
    code.write_text(code.read_text().replace("7 if n == 3 else ", ""))
    (project / "tests/unit/test_three.py").write_text(
        "from sample import double\n\ndef test_three():\n    assert double(3) == 6\n"
    )
    git(project, "add", ".")
    git(project, "commit", "-qm", "repair")
    fault = KnownFault("three", "3", "HEAD", "tests/unit/test_three.py::test_three")
    version = KnownVersion("sample", "old", "old", (fault,))
    assert usable(project, version, fault, tmp_path / "usable") is None
    assert used.read_text().split() == ["before", "after"]

    folder = tmp_path / "handed-out"
    hand_out(project, version, folder)
    assert (folder / "python/python").is_file()


def test_uv_gets_what_keeps_the_version_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy, programs, seen = tmp_path / "copy", tmp_path / "bin", tmp_path / "seen"
    copy.mkdir()
    programs.mkdir()
    (copy / "uv.lock").touch()
    uv = programs / "uv"
    uv.write_text(
        f'#!/bin/sh\necho "$@" > "{seen}"\n'
        f'echo "$UV_PROJECT_ENVIRONMENT $UV_PYTHON [$VIRTUAL_ENV]" >> "{seen}"\n'
    )
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(programs))
    monkeypatch.setenv("VIRTUAL_ENV", "/the/one/of/this/program")
    own_python(copy, tmp_path / "python")
    arguments, settings = seen.read_text().splitlines()
    assert arguments == "sync --frozen --no-install-project --quiet"
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    assert settings == f"{tmp_path / 'python'} {version} []"


def test_a_hand_out_that_failed_can_be_started_again(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "uv.lock").write_text("broken")
    git(project, "add", ".")
    git(project, "commit", "-qm", "with a lock file")
    version = KnownVersion("sample", "HEAD", "HEAD", ())
    uv = tmp_path / "bin/uv"
    uv.parent.mkdir()
    uv.write_text("#!/no/such/program\n")
    uv.chmod(0o755)
    with monkeypatch.context() as broken:
        broken.setenv("PATH", f"{uv.parent}:{os.environ['PATH']}")
        with pytest.raises(RunFailed, match="could not be started"):
            hand_out(project, version, tmp_path / "out")
    monkeypatch.setattr(
        "release_check.known.own_python", lambda copy, folder: sys.executable
    )
    hand_out(project, version, tmp_path / "out")
    assert (tmp_path / "out/TASK.md").is_file()
