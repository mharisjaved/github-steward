"""Decide whether a fault is proven (rules 5, 6 and 8 of spec 0004). No AI in here."""

import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from release_check.copies import RunFailed, fresh_copy, own_python, run_tests

RUNS = 2


class Verdict(StrEnum):
    PROVEN = "proven"
    NOT_SHOWN = "could not be shown"
    UNFINISHED = "not finished"


@dataclass(frozen=True)
class Proof:
    verdict: Verdict
    reason: str


PASSES = Proof(Verdict.NOT_SHOWN, "the test passes, so it shows no fault")


@dataclass(frozen=True)
class TestPair:
    """One new test file with a test for the fault and a control test."""

    __test__ = False

    file: Path
    fault: str
    control: str
    # Where the file goes in the copy. The folder decides which shared set-up it can use.
    folder: str = "tests/unit"

    def __post_init__(self) -> None:
        parts = Path(self.folder).parts
        if parts[:1] != ("tests",) or ".." in parts:
            raise ValueError("a test belongs under tests/")

    @property
    def place(self) -> str:
        folder = Path(self.folder).as_posix()
        return f"{folder}/test_found_{self.file.stem.removeprefix('test_')}.py"

    @property
    def names(self) -> tuple[str, str]:
        return f"{self.place}::{self.fault}", f"{self.place}::{self.control}"


# The worst first. One test can stand for several, one for each of its parameters.
_ENDINGS = ("setup", "skipped", "error", "compared", "passed")


def ending(run: Mapping[str, str], name: str) -> str:
    ends = {
        end for test, end in run.items() if test == name or test.startswith(f"{name}[")
    }
    return next((end for end in _ENDINGS if end in ends), "missing")


def judge(runs: Sequence[Mapping[str, str]], fault: str, control: str) -> Proof:
    """Judge what the runs of the two tests say."""

    if len(runs) < RUNS:
        return Proof(Verdict.UNFINISHED, f"only {len(runs)} of {RUNS} runs")
    for run in runs:
        ended = ending(run, control)
        if ended != "passed":
            return Proof(Verdict.UNFINISHED, f"the control test: {ended}")
    ends = [ending(run, fault) for run in runs]
    for ended in ends:
        if ended in ("missing", "setup", "skipped"):
            return Proof(Verdict.UNFINISHED, f"the test for the fault: {ended}")
    if all(end == "compared" for end in ends):
        return Proof(
            Verdict.PROVEN, f"failed at its comparison in {RUNS} of {RUNS} runs"
        )
    if all(end == "passed" for end in ends):
        return PASSES
    if len(set(ends)) > 1:
        return Proof(Verdict.NOT_SHOWN, f"it ended differently: {', '.join(ends)}")
    return Proof(Verdict.NOT_SHOWN, f"no failed comparison: {ends[0]}")


def run_pair(
    repository: Path, commit: str, pair: TestPair, work: Path
) -> list[Mapping[str, str]]:
    """Run both tests, each time in a new copy of the commit."""

    runs = []
    for number in range(RUNS):
        place = work / f"run-{number + 1}"
        shutil.rmtree(place, ignore_errors=True)
        copy = fresh_copy(repository, commit, place / "copy")
        target = copy / pair.place
        if target.exists():
            raise RunFailed(f"{pair.place} exists already")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(pair.file, target)
        python = own_python(copy, place / "python")
        runs.append(run_tests(copy, place / "scratch", pair.names, python=python))
        shutil.rmtree(place / "python", ignore_errors=True)
        shutil.rmtree(copy)
    return runs


def prove(repository: Path, commit: str, pair: TestPair, work: Path) -> Proof:
    try:
        runs = run_pair(repository, commit, pair, work)
    except RunFailed as error:
        return Proof(Verdict.UNFINISHED, str(error))
    return judge(runs, *pair.names)
