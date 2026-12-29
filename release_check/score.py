"""Score the answer of a reviewer against the known faults of one version. No AI in here."""

import json
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from release_check.copies import fresh_copy
from release_check.known import RULES, KnownVersion
from release_check.proof import PASSES, Proof, TestPair, Verdict, prove

MOST_FINDINGS = 10
FEWEST_WORDS = 5


class BadAnswer(ValueError):
    """The answer of an agent does not have the agreed shape."""


@dataclass(frozen=True)
class Finding:
    title: str
    place: str
    rule: str
    pair: TestPair


@dataclass(frozen=True)
class Answer:
    findings: tuple[Finding, ...]
    files_read: tuple[str, ...]
    had_more: bool
    # Only from the two agents: suspicions without a test, and steps that did not finish.
    not_shown: tuple[Mapping[str, str], ...] = ()
    not_finished: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Scored:
    finding: Finding
    proof: Proof
    rule_exists: bool
    # The first repair after which both tests pass. A person still says which fault it is.
    repaired_by: str | None
    # Why the repairs could not be tried. Then nothing is known, which is not a miss.
    not_finished: str | None

    @property
    def counts(self) -> bool:
        """Rules 5 and 6: proven, and a document says what is right."""

        return self.proof.verdict is Verdict.PROVEN and self.rule_exists


def read_answer(folder: Path) -> Answer:
    try:
        data = json.loads((folder / "answer.json").read_text())
        findings = tuple(read_finding(folder, item) for item in data["findings"])
        files_read = tuple(str(name) for name in data["files_read"])
        had_more = data["had_more"]
        not_shown = tuple(data.get("not_shown", ()))
        steps = data.get("not_finished")
        not_finished = None if steps is None else tuple(steps)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise BadAnswer(f"answer.json: {error}") from error
    if not isinstance(had_more, bool):
        raise BadAnswer("answer.json: had_more is true or false")
    if len(findings) > MOST_FINDINGS:
        raise BadAnswer(f"answer.json: more than {MOST_FINDINGS} findings")
    return Answer(findings, files_read, had_more, not_shown, not_finished)


def unfinished_steps(answer: Answer, scored: Sequence[Scored]) -> tuple[str, ...]:
    """Rule 8: why the two agents give no answer. Empty if every step finished."""

    return (answer.not_finished or ()) + tuple(
        f"{item.finding.title}: {item.proof.reason}"
        for item in scored
        if item.proof.verdict is Verdict.UNFINISHED
    )


def read_finding(folder: Path, item: Mapping[str, object]) -> Finding:
    text = {
        name: str(item[name])
        for name in ("title", "place", "rule", "file", "fault_test", "control_test")
    }
    file = folder / text["file"]
    if Path(text["file"]).name != text["file"] or not file.is_file():
        raise ValueError(f"no test file {text['file']}")
    return Finding(
        title=text["title"],
        place=text["place"],
        rule=text["rule"],
        pair=TestPair(
            file=file,
            fault=text["fault_test"],
            control=text["control_test"],
            folder=str(item.get("folder", "tests/unit")),
        ),
    )


def _plain(text: str) -> str:
    return " ".join(text.replace("`", "").split()).strip(' ".').lower()


def rule_exists(rule: str, code: Path) -> bool:
    """Whether these words stand in a spec, a decision, the README or the common list.

    `code` is a fresh copy: an agent could have written into the one it worked in.
    """

    wanted = _plain(rule)
    files = [RULES, code / "README.md"]
    for folder in ("specs", "decisions"):
        files += (code / "docs" / folder).glob("*.md")
    return len(wanted.split()) >= FEWEST_WORDS and any(
        wanted in _plain(file.read_text()) for file in files if file.is_file()
    )


def score(
    repository: Path, version: KnownVersion, handed_out: Path, work: Path
) -> tuple[Scored, ...]:
    answer = read_answer(handed_out / "answer")
    shutil.rmtree(work, ignore_errors=True)
    code = fresh_copy(repository, version.before, work / "documents")
    result = []
    for number, finding in enumerate(answer.findings, 1):
        place = work / str(number)
        proof = prove(repository, version.before, finding.pair, place)
        known = rule_exists(finding.rule, code)
        if proof.verdict is Verdict.PROVEN:
            repaired_by, not_finished = _first_repair(
                repository, version, finding.pair, place
            )
        else:
            repaired_by, not_finished = None, None
        result.append(Scored(finding, proof, known, repaired_by, not_finished))
    return tuple(result)


def _first_repair(
    repository: Path, version: KnownVersion, pair: TestPair, work: Path
) -> tuple[str | None, str | None]:
    """The first repair that makes the fault go away, or why this is not known."""

    for fix in version.fixes:
        proof = prove(repository, fix, pair, work / fix)
        if proof.verdict is Verdict.UNFINISHED:
            return None, f"{fix}: {proof.reason}"
        if proof == PASSES:
            return fix, None
    return None, None
