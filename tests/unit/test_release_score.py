"""How an answer is read and scored. The real known faults are checked by
`python -m release_check check`, which needs the full history and a database."""

import json
from pathlib import Path

import pytest
from tests.sample_project import git, project

from release_check.known import KnownFault, KnownVersion, known_version, known_versions
from release_check.proof import Verdict
from release_check.score import BadAnswer, read_answer, rule_exists, score

__all__ = ["project"]

FINDING: dict[str, object] = {
    "title": "Three is doubled wrongly",
    "place": "src/sample/__init__.py:5",
    "rule": "Every number is always doubled exactly.",
    "file": "test_three.py",
    "fault_test": "test_three",
    "control_test": "test_two",
}


def _answer(folder: Path, findings: list[dict[str, object]], **more: object) -> Path:
    answer = folder / "answer"
    answer.mkdir(parents=True, exist_ok=True)
    (answer / "test_three.py").write_text(
        "from sample import double\n\n"
        "def test_three():\n    assert double(3) == 6\n\n"
        "def test_seven():\n    assert double(7) == 15\n\n"
        "def test_two():\n    assert double(2) == 4\n"
    )
    data = {"findings": findings, "files_read": [], "had_more": False} | more
    (answer / "answer.json").write_text(json.dumps(data))
    return answer


def test_a_known_fault_is_found_and_a_wrong_claim_is_not(
    project: Path, tmp_path: Path
) -> None:
    (project / "README.md").write_text(
        "1. Every number is\n   always doubled `exactly`."
    )
    git(project, "add", ".")
    git(project, "commit", "-qm", "document")
    git(project, "tag", "before")
    source = project / "src/sample/__init__.py"
    source.write_text("def double(n):\n    return 2 * n\n")
    git(project, "commit", "-qam", "repair")
    git(project, "tag", "repair")
    version = KnownVersion(
        "sample", "before", "before", (KnownFault("three", "3", "repair", "-"),)
    )
    folder = tmp_path / "study"
    wrong_claim = FINDING | {
        "fault_test": "test_seven",
        "rule": "Seven always gives fifteen here.",
    }
    nothing_wrong = FINDING | {"fault_test": "test_two"}
    _answer(folder, [FINDING, wrong_claim, nothing_wrong])
    # What the agent writes into its own copy is no document.
    (folder / "code/docs/specs").mkdir(parents=True)
    (folder / "code/docs/specs/new.md").write_text("Seven always gives fifteen here.")

    known, wrong, harmless = score(project, version, folder, tmp_path / "work")

    assert (known.proof.verdict, known.repaired_by) == (Verdict.PROVEN, "repair")
    assert known.counts and known.not_finished is None
    # A test can prove the agent's own guess. It stays wrong after the repair.
    assert (wrong.proof.verdict, wrong.repaired_by) == (Verdict.PROVEN, None)
    assert not wrong.counts
    assert (harmless.proof.verdict, harmless.repaired_by) == (Verdict.NOT_SHOWN, None)


@pytest.mark.parametrize(
    "broken",
    [
        {"findings": [FINDING | {"file": "missing.py"}]},
        {"findings": [FINDING | {"file": "../answer/test_three.py"}]},
        {"findings": [FINDING | {"folder": "src"}]},
        {"findings": [{"title": "only a title"}]},
        {"findings": [FINDING] * 11},
        {"had_more": "no"},
        {"files_read": None},
    ],
)
def test_an_answer_of_the_wrong_shape_is_refused(
    tmp_path: Path, broken: dict[str, object]
) -> None:
    answer = _answer(tmp_path, [])
    data = json.loads((answer / "answer.json").read_text()) | broken
    (answer / "answer.json").write_text(json.dumps(data))
    with pytest.raises(BadAnswer):
        read_answer(answer)


def test_no_answer_is_not_an_empty_answer(tmp_path: Path) -> None:
    with pytest.raises(BadAnswer):
        read_answer(tmp_path)
    assert read_answer(_answer(tmp_path, [])).findings == ()


def test_a_rule_must_stand_in_a_document(tmp_path: Path) -> None:
    (tmp_path / "docs/specs").mkdir(parents=True)
    (tmp_path / "docs/specs/0001.md").write_text("4. Doubt wins over\n   a `blocker`.")
    (tmp_path / "docs/notes.md").write_text("Seven always gives fifteen here.")
    assert rule_exists("Doubt wins over a blocker", tmp_path)
    assert rule_exists("Saved facts and the audit history are never changed", tmp_path)
    assert not rule_exists("A blocker wins over doubt", tmp_path)
    assert not rule_exists("Seven always gives fifteen here", tmp_path)
    assert not rule_exists("Doubt wins over", tmp_path)
    assert not rule_exists("", tmp_path)


def test_a_repair_that_cannot_be_tried_is_not_a_miss(
    project: Path, tmp_path: Path
) -> None:
    git(project, "tag", "before")
    (project / "src/sample/__init__.py").write_text("raise RuntimeError('broken')\n")
    git(project, "commit", "-qam", "repair")
    git(project, "tag", "repair")
    fault = KnownFault("three", "3", "repair", "-")
    version = KnownVersion("sample", "before", "before", (fault,))
    _answer(tmp_path / "study", [FINDING])
    (one,) = score(project, version, tmp_path / "study", tmp_path / "work")
    assert one.proof.verdict is Verdict.PROVEN and one.repaired_by is None
    assert one.not_finished is not None and one.not_finished.startswith("repair: ")


def test_the_known_faults_are_complete_and_named_once() -> None:
    versions = known_versions()
    names = [fault.name for version in versions for fault in version.faults]
    assert len(names) == len(set(names)) >= 20
    assert known_version("web-pages").fixes[0] == "a3ccf3d"
    with pytest.raises(ValueError, match="no version"):
        known_version("nothing")
