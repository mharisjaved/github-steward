"""The steps between the reviewer and the provers, with made-up findings and no agent."""

import json
from pathlib import Path

import pytest
from tests.sample_project import git, project

from release_check import agents
from release_check.agents import collect, hand_out_suspicions, read_review
from release_check.known import KnownFault, KnownVersion
from release_check.proof import Verdict
from release_check.score import BadAnswer, read_answer, score, unfinished_steps

__all__ = ["project"]

CHANGED = "src/sample/__init__.py"
SUSPICION = {
    "title": "Three is doubled wrongly",
    "place": f"{CHANGED}:5",
    "goes_wrong": "Three gives seven.",
    "rule": "Every number is always doubled exactly.",
}
OTHER = SUSPICION | {"title": "Two is wrong", "goes_wrong": "SECRET-OF-THE-SECOND"}
TEST = (
    "from sample import double\n\n"
    "def test_three():\n    assert double(3) == 6\n\n"
    "def test_two():\n    assert double(2) == 4\n\n"
    "def test_four():\n    assert double(4) == 9\n"
)
SHOWN = {
    "shown": True,
    "file": "test_it.py",
    "fault_test": "test_three",
    "control_test": "test_two",
    "folder": "tests/unit",
}
VERSION = KnownVersion(
    "sample", "start", "before", (KnownFault("three", "3", "repair", "-"),)
)


@pytest.fixture
def study(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    """The project with a change, a reviewer's folder and a place for the provers."""

    git(project, "tag", "start")
    source = project / CHANGED
    source.write_text(source.read_text() + "# changed\n")
    (project / "README.md").write_text(SUSPICION["rule"])
    (project / ".afef").mkdir()
    (project / ".afef/notes.md").write_text("old notes")
    git(project, "add", ".")
    git(project, "commit", "-qm", "change")
    git(project, "tag", "before")
    source.write_text("def double(n):\n    return 2 * n\n")
    git(project, "commit", "-qam", "repair")
    git(project, "tag", "repair")

    def folder_only(
        _repository: Path, _version: KnownVersion, folder: Path, *_: object
    ) -> tuple[str, ...]:
        (folder / "answer").mkdir(parents=True)
        return ()

    # The real one installs the project's packages, which the sample does not have.
    monkeypatch.setattr(agents, "hand_out", folder_only)
    return project, tmp_path / "review", tmp_path / "provers"


def _review(folder: Path, *suspicions: object, **more: object) -> None:
    (folder / "answer").mkdir(parents=True, exist_ok=True)
    data = {
        "files_read": [f"code/{CHANGED}", "README.md"],
        "had_more": False,
        "suspicions": list(suspicions),
    } | more
    (folder / "answer/suspicions.json").write_text(json.dumps(data))


def _prove(folder: Path, answer: object) -> None:
    (folder / "answer/test_it.py").write_text(TEST)
    (folder / "answer/proof.json").write_text(json.dumps(answer))


def test_from_suspicion_to_score(
    study: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    project, review, provers = study
    no_rule = SUSPICION | {"rule": ""}
    _review(review, SUSPICION, OTHER, no_rule)
    assert hand_out_suspicions(project, VERSION, review, provers, []) == 3
    first = (provers / "1/SUSPICION.md").read_text()
    assert "Three gives seven." in first and "SECRET" not in first
    _prove(provers / "1", SHOWN)
    _prove(provers / "2", {"shown": False, "why": "Two gives four."})
    _prove(provers / "3", SHOWN)

    collect(project, VERSION, review, provers)
    known, without_rule = scored = score(project, VERSION, review, tmp_path / "work")
    answer = read_answer(review / "answer")

    assert known.counts and known.repaired_by == "repair"
    # Rule 6: both are listed, and neither counts.
    assert without_rule.proof.verdict is Verdict.PROVEN and not without_rule.counts
    assert [item["why"] for item in answer.not_shown] == ["Two gives four."]
    assert unfinished_steps(answer, scored) == ()


def test_every_prover_gets_its_own_database(
    study: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, review, provers = study
    _review(review, SUSPICION, OTHER)
    used = []

    def remember(_r: Path, _v: object, folder: Path, task: str, database: str) -> None:
        folder.mkdir(parents=True)
        used.append((task, database))

    monkeypatch.setattr(agents, "hand_out", remember)
    with pytest.raises(ValueError, match="a database each"):
        hand_out_suspicions(project, VERSION, review, provers, ["a"])
    hand_out_suspicions(project, VERSION, review, provers, ["a", "b", "c"])
    assert used == [("prover.md", "a"), ("prover.md", "b")]


def test_a_changed_file_nobody_read_and_more_suspicions_give_no_answer(
    study: tuple[Path, Path, Path],
) -> None:
    project, review, provers = study
    _review(review, files_read=["README.md"], had_more=True)
    collect(project, VERSION, review, provers)
    steps = unfinished_steps(read_answer(review / "answer"), ())
    # The old notes are not handed out, so nobody has to read them.
    assert steps == (
        f"nobody read {CHANGED}",
        "the reviewer had more than 10 suspicions",
    )


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {"shown": "yes"},
        {"shown": False},
        {"shown": True},
        SHOWN | {"file": "missing.py"},
        SHOWN | {"folder": "src"},
        ["shown"],
    ],
)
def test_a_prover_that_did_not_finish_gives_no_answer(
    study: tuple[Path, Path, Path], answer: object
) -> None:
    project, review, provers = study
    _review(review, SUSPICION)
    hand_out_suspicions(project, VERSION, review, provers, [])
    if answer is not None:
        _prove(provers / "1", answer)
    collect(project, VERSION, review, provers)
    read = read_answer(review / "answer")
    assert read.findings == () and read.not_shown == ()
    (step,) = unfinished_steps(read, ())
    assert step.startswith("suspicion 1 (Three is doubled wrongly): ")


def test_an_answer_about_another_suspicion_gives_no_answer(
    study: tuple[Path, Path, Path],
) -> None:
    project, review, provers = study
    _review(review, SUSPICION)
    hand_out_suspicions(project, VERSION, review, provers, [])
    _prove(provers / "1", SHOWN)
    _review(review, OTHER)
    collect(project, VERSION, review, provers)
    (step,) = unfinished_steps(read_answer(review / "answer"), ())
    assert "another suspicion" in step


def test_a_control_that_fails_gives_no_answer(
    study: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    project, review, provers = study
    _review(review, SUSPICION)
    hand_out_suspicions(project, VERSION, review, provers, [])
    _prove(provers / "1", SHOWN | {"control_test": "test_four"})
    collect(project, VERSION, review, provers)
    scored = score(project, VERSION, review, tmp_path / "work")
    (step,) = unfinished_steps(read_answer(review / "answer"), scored)
    assert "the control test: compared" in step


@pytest.mark.parametrize(
    "broken",
    [
        {"suspicions": [SUSPICION] * 11},
        {"suspicions": [{"title": "only a title"}]},
        {"suspicions": [SUSPICION | {"goes_wrong": " "}]},
        {"suspicions": [SUSPICION | {"place": None}]},
        {"suspicions": None},
        {"files_read": None},
        {"had_more": "no"},
    ],
)
def test_a_review_of_the_wrong_shape_is_refused(
    tmp_path: Path, broken: dict[str, object]
) -> None:
    _review(tmp_path, **broken)
    with pytest.raises(BadAnswer):
        read_review(tmp_path)


def test_no_review_is_not_an_empty_review(tmp_path: Path) -> None:
    with pytest.raises(BadAnswer):
        read_review(tmp_path)
    _review(tmp_path)
    assert read_review(tmp_path).suspicions == ()
