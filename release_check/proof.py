"""Decide whether a fault is proven (rules 5, 6 and 8 of spec 0004). No AI in here."""

import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from release_check.copies import RunFailed, fresh_copy, run_tests

RUNS = 2


class Verdict(StrEnum):
    PROVEN = "proven"
    NOT_SHOWN = "could not be shown"
    UNFINISHED = "not finished"


@dataclass(frozen=True)
class Proof:
    verdict: Verdict
    reason: str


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
        return f"{self.folder}/test_found_{self.file.stem.removeprefix('test_')}.py"

    @property
    def names(self) -> tuple[str, str]:
        return f"{self.place}::{self.fault}", f"{self.place}::{self.control}"


def judge(runs: Sequence[Mapping[str, str]], fault: str, control: str) -> Proof:
    """Judge what the runs of the two tests say."""

    if len(runs) < RUNS:
        return Proof(Verdict.UNFINISHED, f"only {len(runs)} of {RUNS} runs")
    for run in runs:
        ended = run.get(control, "missing")
        if ended != "passed":
            return Proof(Verdict.UNFINISHED, f"the control test: {ended}")
    ends = [run.get(fault, "missing") for run in runs]
    if "missing" in ends:
        return Proof(Verdict.UNFINISHED, "the test for the fault did not run")
    if all(end == "compared" for end in ends):
        return Proof(
            Verdict.PROVEN, f"failed at its comparison in {RUNS} of {RUNS} runs"
        )
    if all(end == "passed" for end in ends):
        return Proof(Verdict.NOT_SHOWN, "the test passes, so it shows no fault")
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
        runs.append(run_tests(copy, place / "scratch", pair.names))
        shutil.rmtree(copy)
    return runs


def prove(repository: Path, commit: str, pair: TestPair, work: Path) -> Proof:
    try:
        runs = run_pair(repository, commit, pair, work)
    except RunFailed as error:
        return Proof(Verdict.UNFINISHED, str(error))
    return judge(runs, *pair.names)
