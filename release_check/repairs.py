"""Collect what a yes to a repair rests on (spec 0005). No AI in here."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from release_check.copies import RunFailed, fresh_copy, full_commit, git, run_tests
from release_check.proof import RUNS
from release_check.recorder import is_test_code, is_test_file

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

# Settings that decide which code and which tests run, or how an `assert` works.
STEERING = re.compile(
    r"(PATH|HOME|TMPDIR)$|PYTHON|PYTEST|RELEASE_CHECK|LD_|DYLD_", re.IGNORECASE
)
SECRET = re.compile(r"KEY|TOKEN|SECRET|PASS|PW|CRED|AUTH", re.IGNORECASE)
PLACE = re.compile(r"HOST|ADDR|SERVER|URL", re.IGNORECASE)
# One user name, no password, one place, no options: an option can name another place.
ADDRESS = re.compile(
    r"([a-z][a-z0-9+]*://([a-z0-9_]{1,16}@)?)?(localhost|127\.0\.0\.1|\[::1\])"
    r"(:[0-9]{1,5})?(/[A-Za-z0-9_-]*)?"
)
WORD = re.compile(r"[A-Za-z0-9_-]{1,16}")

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
    # What a person sees without unfolding. It never changes the state.
    facts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Repair:
    commit: str
    title: str
    lines: Mapping[str, str]
    answers: Mapping[str, Answer]


def read_settings(given: Sequence[str]) -> dict[str, str]:
    """`NAME=VALUE`, or `NAME` to take over (rule 7). No message repeats what was given:

    a person can forget the name, and then the value stands in its place."""

    found = {}
    for number, text in enumerate(given, 1):
        which = f"--setting number {number}"
        name, has_value, value = text.partition("=")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name):
            raise ValueError(f"{which} does not start with a name")
        if STEERING.match(name):
            raise ValueError(f"{which}: it could change what the runs show")
        if SECRET.search(name):
            raise ValueError(f"{which}: the name reads like a secret")
        if not has_value:
            if name not in os.environ:
                raise ValueError(f"{which}: it has no value here")
            value = os.environ[name]
        word = WORD.fullmatch(value) and not PLACE.search(name)
        if not word and not ADDRESS.fullmatch(value):
            raise ValueError(
                f"{which}: only an address on this computer without a "
                "password, or a word of at most 16 letters and digits, is passed on"
            )
        found[name] = value
    return found


class Project:
    """A temporary clone of the studied project, and a Python with its packages."""

    def __init__(
        self,
        folder: Path,
        work: Path,
        tests: Sequence[str],
        python: Path | None = None,
        seconds: float | None = None,
        settings: Mapping[str, str] | None = None,
    ) -> None:
        for name in tests:
            path = Path(name.split("::")[0])
            if path.is_absolute() or ".." in path.parts:
                raise ValueError(
                    f"--tests {name}: name it as a path inside the project, because "
                    "only a copy of the project is tested"
                )
        self.folder, self.work = folder.resolve(), work.resolve()
        self.tests, self.seconds = tests, seconds
        self.settings = settings or {}
        self.clone = self.work / "clone.git"
        # Not one that shares files with the project: Git would touch their dates.
        whole = ("--bare", "--no-hardlinks")
        git(self.work, "clone", "-q", *whole, str(self.folder), "clone.git")
        (self.clone / "info").mkdir(exist_ok=True)
        # Otherwise a project can leave its tests out of a copy.
        (self.clone / "info/attributes").write_text("* -export-ignore -export-subst\n")
        self._code, self._packages = self._make_python(
            # Not resolved: the link itself is what makes it the Python of the project.
            (python or self.folder / ".venv/bin/python").absolute()
        )
        self._known: dict[str, Results | Exception] = {}

    def _make_python(self, theirs: Path) -> tuple[list[Path], list[Path]]:
        """Make an environment like theirs, but without its links to the project's folder.

        Those links would let a test run the code there instead of the copy (rule 8).
        """

        def run(*arguments: str) -> bytes:
            return subprocess.run(
                [str(theirs), *arguments],
                cwd=self.work,
                env={"HOME": str(self.work), "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True,
                timeout=60,
                check=True,
            ).stdout

        try:
            ask = "import json, pytest, sys; print(json.dumps(sys.path[1:]))"
            found = [Path(name).resolve() for name in json.loads(run("-c", ask))]
            run("-m", "venv", "--without-pip", str(self.work / "python"))
        except (OSError, subprocess.SubprocessError) as error:
            raise RunFailed(f"no Python with pytest at {theirs}") from error
        packages = [p for p in found if p.name in ("site-packages", "dist-packages")]
        inside = [p for p in found if p.is_relative_to(self.folder)]
        code = [p.relative_to(self.folder) for p in inside if p not in packages]
        return code, [self._moved(p, number) for number, p in enumerate(packages)]

    def _moved(self, packages: Path, number: int) -> Path:
        """Installed code in a place of its own.

        Some of it looks for a file with keys in all folders above its own.
        """

        def move(source: str, target: str) -> None:
            # Only code knows its folder. The rest can be large.
            if source.endswith(".py"):
                shutil.copy2(source, target)
            else:
                Path(target).symlink_to(source)

        target = self.work / f"packages-{number}" / packages.name
        try:
            shutil.copytree(
                packages, target, copy_function=move, ignore_dangling_symlinks=True
            )
        except OSError as error:
            raise RunFailed(f"the packages in {packages} cannot be copied") from error
        return target

    def _run(self, tree: str, over: str, laid: Set[str], gone: Set[str]) -> Results:
        # The same path each time, because the name of a test can contain it.
        copy, scratch = self.work / "copy", self.work / "scratch"
        shutil.rmtree(copy, ignore_errors=True)
        fresh_copy(self.clone, tree, copy)
        if laid:
            fresh_copy(self.clone, over, copy, sorted(laid))
        for name in gone:
            (copy / name).unlink(missing_ok=True)
        existing = [
            name for name in self.tests if (copy / name.split("::")[0]).exists()
        ]
        # Without a name, pytest would run every test of the project.
        if not existing:
            return {}
        code = [copy / path for path in self._code]
        if not (copy / "src/__init__.py").exists():
            code.append(copy / "src")
        (own,) = (self.work / "python/lib").glob("python*/site-packages")
        places = "\n".join(map(str, [*code, *self._packages]))
        never = "import sys; sys.dont_write_bytecode = True"
        (own / "studied.pth").write_text(f"{never}\n{places}\n")
        python = self.work / "python/bin/python"
        return run_tests(
            copy,
            scratch,
            existing,
            python=str(python),
            options=(
                *(
                    f"--rootdir={copy}",
                    "--maxfail=0",
                    "-o",
                    f"cache_dir={scratch}/cache",
                ),
                "--continue-on-collection-errors",
            ),
            settings={
                **self.settings,
                "PATH": os.pathsep.join([str(python.parent), os.defpath]),
                "PYTHONPATH": str(scratch),
                "PYTHONNOUSERSITE": "1",
                "RELEASE_CHECK_PROJECT": str(self.folder),
            },
            seconds=self.seconds,
        )

    def results(
        self,
        tree: str,
        over: str = "",
        laid: Set[str] = frozenset(),
        gone: Set[str] = frozenset(),
    ) -> Results:
        """Run the tests on a commit or tree, each time in a new copy.

        The files `laid` of the commit `over` replace those of the copy, `gone` are removed.
        """

        runs = [self._run(tree, over, laid, gone) for _ in range(RUNS)]
        together = {}
        for test in {test for run in runs for test in run}:
            ends = {run.get(test, "missing") for run in runs}
            together[test] = ends.pop() if len(ends) == 1 else UNSTEADY
        return together

    def all_results(self, commit: str) -> Results:
        """All tests on a commit or tree. A run that failed is not tried again."""

        # Two commits with the same files are the same question.
        tree = git(self.clone, "rev-parse", f"{commit}^{{tree}}").decode().strip()
        if tree not in self._known:
            try:
                self._known[tree] = self.results(tree)
            except Exception as error:
                self._known[tree] = error
        known = self._known[tree]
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


def _count(tests: set[str], word: str = "test") -> str:
    return f"{len(tests)} {word}{'' if len(tests) == 1 else 's'}"


def _files(*runs: Results) -> set[str]:
    """Where pytest found tests. A file that cannot be loaded has only a result."""

    return {test.split("::")[0] for run in runs for test in run if "::" in test}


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
    brought: Set[str], parent: Results, before: Results, after: Results
) -> Answer:
    """Rules 1 and 2. `brought` are the test files that the commit changes."""

    own = {test for test in after if test.split("::")[0] in brought}
    if not own:
        return Answer(State.UNKNOWN, "no test ran in:", tuple(sorted(brought)))
    good = own & _passed(after)
    # A test that failed all along is not the doing of this commit.
    bad = {t for t in own - good if after[t] not in ("skipped", parent.get(t))}
    if bad or not good:
        text = "its own test does not pass with it:"
        return _not_passed(text, bad or own, after)
    if proof := {test for test in good if before.get(test) in ("compared", "error")}:
        text = f"fails before it, passes with it: {_count(proof)}"
        if all(before[test] == "error" for test in proof):
            text = (
                f"crashes before it, passes with it: {_count(proof)}. "
                "This can also just mean that the code is new."
            )
        return replace(_not_passed(text, proof, before, " before it"), state=State.YES)
    if good <= _passed(before):
        text = "its test passed before as well, so it shows no fault:"
        return Answer(State.NO, text, tuple(sorted(good)))
    unclear = _not_passed(
        "on the code before, its test gives no clear result:",
        good - _passed(before),
        before,
    )
    return replace(unclear, state=State.UNKNOWN)


def hold(earlier: Results, later: Results, own: Set[str] = frozenset()) -> Answer:
    """Rules 3 and 4: does everything that passed still pass, except `own`?"""

    held = _passed(earlier) - own
    # Only a part of it can have been skipped, and the rest was fine.
    skipped = {test for test, end in earlier.items() if end == "skipped"} - own
    worse = {t for t in skipped if later.get(t) in ("compared", "error", "setup")}
    if lost := held - _passed(later) | worse:
        text = f"{len(lost)} of {_count(held | worse)} no longer pass:"
        return _not_passed(text, lost, later)
    unsteady = {test for test, end in earlier.items() if end == UNSTEADY}
    if doubt := unsteady - own - _passed(later):
        text = "a test that ended differently each time does not pass now:"
        return Answer(State.UNKNOWN, text, tuple(sorted(doubt)))
    if not held:
        return Answer(State.NO_TEST, "there is no other passing test to compare")
    return Answer(State.YES, f"the other tests still pass: {_count(held)}")


def new_names(earlier: Results, later: Results) -> tuple[str, ...]:
    """Say where a file lost names of tests and got others, and what else was lost."""

    def by_file(tests: Set[str]) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for test in tests:
            file, is_test, _ = test.partition("::")
            # A file that cannot be loaded has a result of its own. It is not a test.
            if is_test:
                found.setdefault(file, set()).add(test)
        return found

    gone, new = by_file(set(earlier) - set(later)), by_file(set(later) - set(earlier))
    facts, rest = [], _passed(earlier) - _passed(later)
    for file in sorted(set(gone) & set(new)):
        rest -= gone[file]
        facts.append(
            f"{file}: {_count(gone[file], 'name')} gone, {len(new[file])} new in the "
            f"same file, of these passing: {len(new[file] & _passed(later))}. "
            "A new name can test something else."
        )
    if facts and rest:
        facts.append(f"Besides these, tests that no longer pass: {len(rest)}.")
    return tuple(facts)


def _guarded(question: Callable[[], Answer], settings: Mapping[str, str]) -> Answer:
    # Rule 5: whatever goes wrong in here must never end in a yes.
    try:
        answer = question()
    except Exception as error:
        answer = Answer(State.UNKNOWN, str(error) or type(error).__name__)

    def hidden(text: str) -> str:
        # The name of a test or a message can contain a value, and that one another.
        for name, value in sorted(settings.items(), key=lambda s: -len(s[1])):
            # A shorter one, such as `test` or `1`, is part of too many other words.
            text = text.replace(value, f"<{name}>") if len(value) > 4 else text
        return text

    return replace(
        answer,
        text=hidden(answer.text),
        details=tuple(map(hidden, answer.details)),
        facts=tuple(map(hidden, answer.facts)),
    )


def _questions(
    project: Project, commit: str, end: str
) -> Mapping[str, Callable[[], Answer]]:
    parent = full_commit(project.clone, f"{commit}^")

    def changed(kind: str) -> set[str]:
        options = ("--no-renames", "--name-only", "-z", f"--diff-filter={kind}")
        names = git(project.clone, "diff", *options, parent, commit).decode()
        return {name for name in names.split("\0") if name}

    def is_shown() -> Answer:
        # The older code runs first. Otherwise what the newer code leaves in a database
        # could make the older code fail, which looks like the fault.
        earlier, files = project.all_results(parent), changed("d")
        support = {n for n in files if n in _files(earlier) or is_test_code(Path(n))}
        gone = {name for name in changed("D") if is_test_code(Path(name))}
        before: Results = {}
        if support:
            before = project.results(parent, commit, support, gone)
        after = project.all_results(commit)
        brought = {name for name in files if is_test_file(Path(name))}
        brought |= files & _files(earlier, after)
        if not brought:
            return Answer(State.NO_TEST, "the commit brings no test")
        # Only a run tells that a new file with an unusual name has tests.
        if brought - support:
            before = project.results(parent, commit, support | brought, gone)
        return shown(brought, earlier, before, after)

    def others_hold() -> Answer:
        earlier, later = project.all_results(parent), project.all_results(commit)
        answer = replace(hold(earlier, later), facts=new_names(earlier, later))
        # Pytest knows which files have tests. A project can give them any name.
        ran = _files(earlier, later)
        older = {n for n in changed("a") if n in ran or is_test_code(Path(n))}
        # What a new one of these does, it does to all tests beside and below it.
        older |= {n for n in changed("d") if Path(n).name == "conftest.py"}
        if answer.state is not State.YES or not older:
            return answer
        text = f"{answer.text}. But it also changes older tests or their set-up, in:"
        return replace(answer, text=text, details=tuple(sorted(older)))

    def is_alone() -> Answer:
        tree = project.without(commit, end)
        if isinstance(tree, tuple):
            text = "a later repair changes the same lines, so it needs a hand:"
            return Answer(State.NO, text, tree)
        own = _passed(project.all_results(commit)) - _passed(
            project.all_results(parent)
        )
        answer = hold(project.all_results(end), project.all_results(tree), own)
        return replace(answer, text=f"no conflict; {answer.text}")

    return {
        "Is the fault shown?": is_shown,
        "Do the other tests hold?": others_hold,
        "Can it be refused alone?": is_alone,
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


def _one_line(title: str) -> str:
    # A carriage return in it could add a yes for another repair to the copied answer.
    return "".join(c if c.isprintable() else " " for c in title).strip()


def check_repairs(
    project: Project, commits: Sequence[str], lines: Mapping[str, Mapping[str, str]]
) -> list[Repair]:
    """Answer the three questions for each commit, the oldest first."""

    asked = [_questions(project, commit, commits[-1]) for commit in commits]
    answers: list[dict[str, Answer]] = [{} for _ in commits]
    # One question for all commits, then the next: the last one runs the newest code.
    for question in asked[0]:
        for ask, found in zip(asked, answers, strict=True):
            found[question] = _guarded(ask[question], project.settings)
    return [
        Repair(
            commit,
            _one_line(git(project.clone, "log", "-1", "--format=%s", commit).decode()),
            lines.get(commit, {}),
            found,
        )
        for commit, found in zip(commits, answers, strict=True)
    ]


def page(
    repairs: Sequence[Repair], name: str, start: str, settings: Sequence[str] = ()
) -> str:
    # Everything from the project is text: rule 9.
    templates = Environment(
        loader=FileSystemLoader(Path(__file__).parent), autoescape=True
    )
    return templates.get_template("page.html").render(
        repairs=repairs, name=name, start=start, settings=settings
    )
