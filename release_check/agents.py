"""The steps between the reviewer and the provers (rules 3, 4, 6 and 8 of spec 0004).

No AI in here. A person starts the agents, each in a folder of its own.
"""

import json
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from release_check.copies import changed_files
from release_check.known import KnownVersion, hand_out
from release_check.score import MOST_FINDINGS, BadAnswer, read_finding


@dataclass(frozen=True)
class Suspicion:
    title: str
    place: str
    goes_wrong: str
    # Empty if no document says what is right.
    rule: str

    @property
    def text(self) -> str:
        """All that a prover learns about the review."""

        return (
            f"# {self.title}\n\nPlace: {self.place}\n\n{self.goes_wrong}\n\n"
            f"The rule it breaks: {self.rule or 'no written rule was found'}\n"
        )


@dataclass(frozen=True)
class Review:
    suspicions: tuple[Suspicion, ...]
    files_read: frozenset[str]
    had_more: bool


def files_to_read(repository: Path, version: KnownVersion) -> tuple[str, ...]:
    names = changed_files(repository, version.start, version.before)
    # Old work records, which are not handed out.
    return tuple(name for name in names if not name.startswith(".afef/"))


def hand_out_review(repository: Path, version: KnownVersion, folder: Path) -> None:
    hand_out(repository, version, folder, "reviewer.md")
    names = files_to_read(repository, version)
    (folder / "CHANGED.txt").write_text("".join(f"{name}\n" for name in names))


def read_review(folder: Path) -> Review:
    try:
        data = json.loads((folder / "answer/suspicions.json").read_text())
        suspicions = tuple(_suspicion(item) for item in data["suspicions"])
        files_read = frozenset(
            str(name).removeprefix("code/") for name in data["files_read"]
        )
        had_more = data["had_more"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise BadAnswer(f"suspicions.json: {error}") from error
    if not isinstance(had_more, bool):
        raise BadAnswer("suspicions.json: had_more is true or false")
    if len(suspicions) > MOST_FINDINGS:
        raise BadAnswer(f"suspicions.json: more than {MOST_FINDINGS} suspicions")
    return Review(suspicions, files_read, had_more)


def _suspicion(item: Mapping[str, object]) -> Suspicion:
    text = {name: item[name] for name in ("title", "place", "goes_wrong", "rule")}
    for name, value in text.items():
        if not isinstance(value, str) or not (value.strip() or name == "rule"):
            raise ValueError(f"a suspicion without {name}")
    return Suspicion(**{name: str(value).strip() for name, value in text.items()})


def hand_out_suspicions(
    repository: Path,
    version: KnownVersion,
    review: Path,
    provers: Path,
    databases: Sequence[str],
) -> int:
    """One folder for each suspicion. A prover sees no other suspicion."""

    suspicions = read_review(review).suspicions
    if databases and len(databases) < len(suspicions):
        raise ValueError(f"{len(suspicions)} suspicions need a database each")
    for number, suspicion in enumerate(suspicions, 1):
        folder = provers / str(number)
        database = databases[number - 1] if databases else None
        hand_out(repository, version, folder, "prover.md", database)
        (folder / "SUSPICION.md").write_text(suspicion.text)
    return len(suspicions)


def collect(
    repository: Path, version: KnownVersion, review: Path, provers: Path
) -> None:
    """Bring the answers of the provers into the format that `score` reads."""

    reviewed = read_review(review)
    answer = review / "answer"
    findings: list[Mapping[str, str]] = []
    not_shown: list[Mapping[str, str]] = []
    not_finished = [
        f"nobody read {name}"
        for name in files_to_read(repository, version)
        if name not in reviewed.files_read
    ]
    if reviewed.had_more:
        not_finished.append(f"the reviewer had more than {MOST_FINDINGS} suspicions")
    for number, suspicion in enumerate(reviewed.suspicions, 1):
        about = {"title": suspicion.title, "place": suspicion.place}
        try:
            proof = _read_proof(provers / str(number), suspicion)
        except (OSError, ValueError, KeyError, TypeError) as error:
            not_finished.append(f"suspicion {number} ({suspicion.title}): {error}")
            continue
        if "why" in proof:
            not_shown.append(about | {"why": proof["why"]})
            continue
        # Two provers can choose the same name.
        file = f"test_suspicion_{number}.py"
        shutil.copy(provers / str(number) / "answer" / proof["file"], answer / file)
        findings.append(about | {"rule": suspicion.rule} | proof | {"file": file})
    result = {
        "files_read": sorted(reviewed.files_read),
        "had_more": reviewed.had_more,
        "findings": findings,
        "not_shown": not_shown,
        "not_finished": not_finished,
    }
    (answer / "answer.json").write_text(json.dumps(result, indent=1))


def _read_proof(folder: Path, suspicion: Suspicion) -> dict[str, str]:
    if (folder / "SUSPICION.md").read_text() != suspicion.text:
        raise ValueError("the prover studied another suspicion")
    data = json.loads((folder / "answer/proof.json").read_text())
    if data["shown"] is False:
        return {"why": str(data["why"])}
    if data["shown"] is not True:
        raise ValueError("shown is true or false")
    proof = {
        name: str(data[name])
        for name in ("file", "fault_test", "control_test", "folder")
    }
    read_finding(folder / "answer", {"title": "", "place": "", "rule": ""} | proof)
    return proof
