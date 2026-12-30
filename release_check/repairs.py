"""Collect what a yes to a repair rests on (spec 0005). No AI in here."""

import json
import os
import shutil
import subprocess
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from release_check.copies import RunFailed, fresh_copy, full_commit, git, run_tests
from release_check.proof import RUNS
from release_check.recorder import is_test_code

LINES = ("before", "after", "risk")
UNSTEADY = "unsteady"
# What a person reads for each ending of a test.
WORDS = {
    "compared": "fails",
    "error": "crashes",
    "setup": "cannot start",
    "skipped": "is skipped",
    "missing": "does not run",
    UNSTEADY: "ends differently each time",
}

type Results = Mapping[str, str]


class State(StrEnum):
    YES = "yes"
    NO = "no"
    NO_TEST = "no test"
    UNKNOWN = "could not be shown"


@dataclass(frozen=True)
class Answer:
    state: State
    text: str
    details: tuple[str, ...] = ()


@dataclass(frozen=True)
class Repair:
    commit: str
    title: str
    lines: Mapping[str, str]
    answers: Mapping[str, Answer]


class Project:
    """A temporary clone of the studied project, and its own Python to run the tests."""

    def __init__(
        self,
        folder: Path,
        work: Path,
        python: Path | None = None,
        tests: Sequence[str] = (),
        seconds: float | None = None,
    ) -> None:
        self.folder, self.work = folder.resolve(), work.resolve()
        self.tests, self.seconds = tests, seconds
        # Not resolved: the link itself is what makes it the Python of the project.
        self.python = (python or self.folder / ".venv/bin/python").absolute()
        self.clone = self.work / "clone.git"
        # Not one that shares files with the project: Git would touch their dates.
        whole = ("--bare", "--no-hardlinks")
        git(self.work, "clone", "-q", *whole, str(self.folder), "clone.git")
        (self.clone / "info").mkdir(exist_ok=True)
        # Otherwise a project can leave its tests out of a copy.
        (self.clone / "info/attributes").write_text("* -export-ignore -export-subst\n")
        self._code = self._folders_with_code()
        self._known: dict[str, Results | Exception] = {}

    def _folders_with_code(self) -> list[Path]:
        """Where its Python looks for code inside the project, such as `src`."""

        ask = "import json, pytest, sys; print(json.dumps([sys.prefix, *sys.path[1:]]))"
        try:
            done = subprocess.run(
                [self.python, "-c", ask],
                cwd=self.work,
                env={"HOME": str(self.work), "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True,
                timeout=60,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RunFailed(f"no Python with pytest at {self.python}") from error
        installed, *found = (Path(name).resolve() for name in json.loads(done.stdout))
        return [
            path.relative_to(self.folder)
            for path in found
            if path.is_relative_to(self.folder) and not path.is_relative_to(installed)
        ]

    def _run(self, tree: str, tests: Sequence[str], over: Sequence[str]) -> Results:
        # The same path each time, because the name of a test can contain it.
        copy, scratch = self.work / "copy", self.work / "scratch"
        shutil.rmtree(copy, ignore_errors=True)
        fresh_copy(self.clone, tree, copy)
        if over:
            fresh_copy(self.clone, over[0], copy, over[1:])
        existing = [test for test in tests if (copy / test.split("::")[0]).exists()]
        if tests and not existing:
            return {}
        code = [str(copy / path) for path in (*self._code, Path("src"))]
        return run_tests(
            copy,
            scratch,
            existing,
            python=str(self.python),
            options=(
                *(f"--rootdir={copy}", "--maxfail=0"),
                "--continue-on-collection-errors",
            ),
            settings={
                "PATH": os.pathsep.join([str(self.python.parent), os.defpath]),
                "PYTHONPATH": os.pathsep.join([*code, str(scratch)]),
                "PYTHONNOUSERSITE": "1",
                "RELEASE_CHECK_PROJECT": str(self.folder),
            },
            seconds=self.seconds,
        )

    def results(
        self, tree: str, tests: Sequence[str] = (), over: Sequence[str] = ()
    ) -> Results:
        """Run tests on a commit or tree, each time in a new copy.

        `over` is a commit and those of its files that are laid over the copy.
        """

        runs = [self._run(tree, tests or self.tests, over) for _ in range(RUNS)]
        together = {}
        for test in {test for run in runs for test in run}:
            ends = {run.get(test, "missing") for run in runs}
            together[test] = ends.pop() if len(ends) == 1 else UNSTEADY
        return together

    def all_results(self, commit: str) -> Results:
        """All tests on a commit. A run that failed is not tried again."""

        if commit not in self._known:
            try:
                self._known[commit] = self.results(commit)
            except Exception as error:
                self._known[commit] = error
        known = self._known[commit]
        if isinstance(known, Exception):
            raise known
        return known

    def without(self, commit: str, end: str) -> str | tuple[str, ...]:
        """The tree of `end` with one commit taken out, or the files in conflict."""

        done = subprocess.run(
            [
                *("git", "-C", str(self.clone), "merge-tree", "--write-tree", "-z"),
                *("--name-only", "--no-messages", f"--merge-base={commit}"),
                *(end, f"{commit}^"),
            ],
            capture_output=True,
            check=False,
        )
        if done.returncode not in (0, 1):
            raise RunFailed(f"git merge-tree: {done.stderr.decode().strip()}")
        tree, *files = filter(None, done.stdout.decode(errors="replace").split("\0"))
        return tuple(files) if done.returncode else tree


def _count(tests: set[str]) -> str:
    return f"{len(tests)} test{'' if len(tests) == 1 else 's'}"


def _passed(results: Results) -> set[str]:
    return {test for test, end in results.items() if end == "passed"}


def _not_passed(text: str, tests: set[str], results: Results, when: str = "") -> Answer:
    ends = {test: results.get(test, "missing") for test in sorted(tests)}
    unclear = set(ends.values()) <= {UNSTEADY, "skipped"}
    return Answer(
        State.UNKNOWN if unclear else State.NO,
        text,
        tuple(f"{test} {WORDS[end]}{when}" for test, end in ends.items()),
    )


def shown(
    brought: set[str], parent: Results, before: Results, after: Results
) -> Answer:
    """Rules 1 and 2. `brought` are the test files that the commit changes."""

    own = {test for test in after if test.split("::")[0] in brought and "::" in test}
    if idle := brought - {test.split("::")[0] for test in own}:
        return Answer(State.UNKNOWN, "no test ran in:", tuple(sorted(idle)))
    # A test that failed or was skipped all along is not the doing of this commit.
    if bad := {t for t in own if after[t] not in ("passed", parent.get(t))}:
        return _not_passed("its own test does not pass with it:", bad, after)
    good = own & _passed(after)
    if proof := {test for test in good if before.get(test) in ("compared", "error")}:
        text = f"fails before it, passes with it: {_count(proof)}"
        found = _not_passed(text, proof, before, " before it")
        return Answer(State.YES, found.text, found.details)
    if good <= _passed(before):
        text = "its test passed before as well, so it shows no fault:"
        return Answer(State.NO, text, tuple(sorted(good)))
    unclear = _not_passed("", good - _passed(before), before, " on the code before")
    return Answer(State.UNKNOWN, "its test says nothing there:", unclear.details)


def others_hold(parent: Results, after: Results) -> Answer:
    """Rule 3."""

    held = _passed(parent)
    if not held:
        return Answer(State.NO_TEST, "no test passed on the commit before")
    if lost := held - _passed(after):
        text = f"{len(lost)} of {_count(held)} passed before and not any more:"
        return _not_passed(text, lost, after)
    return Answer(State.YES, f"all that passed before still pass: {_count(held)}")


def alone(end: Results, own: set[str], without: Results) -> Answer:
    """Rule 4. `own` are the tests that began to pass with this repair."""

    rest = _passed(end) - own
    if lost := rest - _passed(without):
        text = (
            f"no conflict, but without it {len(lost)} of {_count(rest)} would not pass:"
        )
        return _not_passed(text, lost, without)
    return Answer(State.YES, f"no conflict, and the rest still passes: {_count(rest)}")


def _guarded(question: Callable[[], Answer]) -> Answer:
    # Rule 5: whatever goes wrong in here must never end in a yes.
    try:
        return question()
    except Exception as error:
        return Answer(State.UNKNOWN, str(error) or type(error).__name__)


def check_repair(project: Project, commit: str, end: str) -> Mapping[str, Answer]:
    parent = full_commit(project.clone, f"{commit}^")

    def is_shown() -> Answer:
        changed = git(
            project.clone,
            "diff",
            "--name-only",
            "--diff-filter=d",
            "-z",
            parent,
            commit,
        )
        files = {name for name in changed.decode().split("\0") if name}
        after = project.all_results(commit)
        ran = {test.split("::")[0] for test in after}
        named = {
            name
            for name in files
            if Path(name).match("test_*.py") or Path(name).match("*_test.py")
        }
        if not (brought := named | (files & ran)):
            return Answer(State.NO_TEST, "the commit brings no test")
        support = {name for name in files if is_test_code(Path(name))}
        before = project.results(
            parent, sorted(brought), [commit, *sorted(support | brought)]
        )
        return shown(brought, project.all_results(parent), before, after)

    def is_alone() -> Answer:
        tree = project.without(commit, end)
        if isinstance(tree, tuple):
            return Answer(
                State.NO,
                "a later repair changes the same lines, so it needs a hand:",
                tree,
            )
        own = _passed(project.all_results(commit)) - _passed(
            project.all_results(parent)
        )
        return alone(project.all_results(end), own, project.results(tree))

    return {
        "Is the fault shown?": _guarded(is_shown),
        "Do the other tests hold?": _guarded(
            lambda: others_hold(
                project.all_results(parent), project.all_results(commit)
            )
        ),
        "Can it be refused alone?": _guarded(is_alone),
    }


def commits_between(repository: Path, start: str, end: str) -> list[str]:
    before, last = full_commit(repository, start), full_commit(repository, end)
    rows = git(repository, "rev-list", "--reverse", "--parents", f"{before}..{last}")
    commits = []
    for row in rows.decode().splitlines():
        commit, *parents = row.split()
        if parents != [before]:
            raise ValueError(f"not one straight line of commits from {start} to {end}")
        commits.append(before := commit)
    if not commits:
        raise ValueError(f"no commit between {start} and {end}")
    return commits


def read_lines(file: Path, commits: Sequence[str]) -> dict[str, Mapping[str, str]]:
    """The three plain sentences for each commit."""

    found: dict[str, Mapping[str, str]] = {}
    for name, lines in tomllib.loads(file.read_text()).items():
        matches = [commit for commit in commits if commit.startswith(name)]
        if len(matches) != 1 or matches[0] in found:
            raise ValueError(f"{file.name}: {name!r} is not one commit of the branch")
        if not isinstance(lines, dict) or not set(lines) <= set(LINES):
            raise ValueError(f"{file.name}: {name!r} may have only {', '.join(LINES)}")
        found[matches[0]] = {key: str(line) for key, line in lines.items()}
    return found


def check_repairs(
    project: Project, commits: Sequence[str], lines: Mapping[str, Mapping[str, str]]
) -> list[Repair]:
    """Answer the three questions for each commit, the oldest first."""

    return [
        Repair(
            commit,
            git(project.clone, "log", "-1", "--format=%s", commit).decode().strip(),
            lines.get(commit, {}),
            check_repair(project, commit, commits[-1]),
        )
        for commit in commits
    ]


def page(repairs: Sequence[Repair], name: str, start: str) -> str:
    # Everything from the project is text: rule 9.
    templates = Environment(
        loader=FileSystemLoader(Path(__file__).parent), autoescape=True
    )
    return templates.get_template("page.html").render(
        repairs=repairs, name=name, start=start
    )
