"""Check a release (step A of spec 0004) and prove repairs (spec 0005)."""

import argparse
import sys
import tempfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from release_check.copies import RunFailed
from release_check.known import (
    KnownFault,
    KnownVersion,
    hand_out,
    known_version,
    known_versions,
    usable,
)
from release_check.proof import Verdict
from release_check.repairs import (
    Project,
    check_repairs,
    commits_between,
    page,
    read_lines,
    read_settings,
)
from release_check.score import BadAnswer, score

REPOSITORY = Path(__file__).resolve().parents[1]
WHY_TESTS = (
    "name the tests that touch nothing real, because others could reach a real service"
)


def _check(work: Path) -> int:
    def one(item: tuple[KnownVersion, KnownFault]) -> str | None:
        version, fault = item
        try:
            return usable(
                REPOSITORY, version, fault, work / f"{version.name}-{fault.name}"
            )
        except RunFailed as error:
            return str(error)

    items = [
        (version, fault) for version in known_versions() for fault in version.faults
    ]
    with ThreadPoolExecutor(4) as pool:
        problems = list(pool.map(one, items))
    for (version, fault), problem in zip(items, problems, strict=True):
        print(f"{version.name:18}{fault.name:28}{problem or 'usable'}")
    good = problems.count(None)
    print(f"{good} of {len(items)} known faults can be used")
    return 0 if good == len(items) else 1


def _score(version: KnownVersion, folder: Path, work: Path) -> int:
    scored = score(REPOSITORY, version, folder, work)
    for number, item in enumerate(scored, 1):
        print(f"{number}. {item.finding.title}")
        print(f"   {item.finding.place}")
        print(f"   {item.proof.verdict}: {item.proof.reason}")
        if not item.rule_exists:
            print("   no written rule")
        if item.proof.verdict is Verdict.PROVEN:
            print(
                f"   gone after repair: {item.repaired_by or 'none of the known ones'}"
            )
        if item.not_finished:
            print(f"   the repairs could not be tried: {item.not_finished}")
    proven = [item for item in scored if item.counts]
    known = [item for item in proven if item.repaired_by]
    if any(item.not_finished for item in scored):
        print("This score is not complete. Run it again.")
    print(
        f"{len(scored)} reported, {len(proven)} proven, {len(known)} gone after a known "
        f"repair. The version has {len(version.faults)} known faults:"
    )
    for fault in version.faults:
        print(f"   {fault.fix}  {fault.title}")
    print("A person now says which findings are the same as a known fault.")
    return 0


def _repairs(arguments: argparse.Namespace) -> int:
    folder, target = arguments.project.resolve(), arguments.page.resolve()
    if target.is_relative_to(folder):
        raise ValueError("the page may not be written into the project")
    if not target.parent.is_dir():
        raise ValueError(f"no folder for the page: {target.parent}")
    if target.is_dir():
        raise ValueError(f"the page is a file, and this is a folder: {target}")
    if not arguments.tests or "" in arguments.tests:
        raise ValueError(f"--tests PATH is missing: {WHY_TESTS}")
    settings = read_settings(arguments.setting)
    commits = commits_between(folder, arguments.start, arguments.branch)
    lines = read_lines(arguments.lines, commits) if arguments.lines else {}
    # Not in a folder of a project: pytest also looks for settings in the folders above.
    with tempfile.TemporaryDirectory(
        prefix="repairs-", ignore_cleanup_errors=True
    ) as work:
        project = Project(
            folder,
            Path(work),
            arguments.tests,
            arguments.python,
            arguments.seconds,
            settings,
        )
        repairs = check_repairs(project, commits, lines)
    for repair in repairs:
        print(f"{repair.commit[:7]} {ascii(repair.title)[1:-1]}")
        for question, answer in repair.answers.items():
            print(f"   {question:26}{answer.state}: {ascii(answer.text)[1:-1]}")
            for fact in answer.facts:
                print(f"{'':29}{ascii(fact)[1:-1]}")
    if settings:
        print(f"The tests were given: {', '.join(settings)}")
    # After the answers: they took long, and the page can still fail.
    text = page(repairs, folder.name, arguments.start, tuple(settings))
    target.write_text(text, encoding="utf-8")
    print(f"The page: {target}")
    return 0


def main(command: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="release_check", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="can every known fault be used?")
    check.add_argument("--work", type=Path, required=True)
    prepare = commands.add_parser("hand-out", help="prepare a folder for an agent")
    prepare.add_argument("version")
    prepare.add_argument("folder", type=Path)
    judge = commands.add_parser("score", help="score the answer in such a folder")
    judge.add_argument("version")
    judge.add_argument("folder", type=Path)
    judge.add_argument("--work", type=Path, required=True)
    repairs = commands.add_parser("repairs", help="prove each repair on a branch")
    repairs.add_argument("project", type=Path)
    repairs.add_argument("start", help="the commit before the first repair")
    repairs.add_argument("branch", help="one commit for each repair")
    repairs.add_argument("--page", type=Path, required=True, help="where it is written")
    repairs.add_argument("--python", type=Path, help="default: its .venv/bin/python")
    repairs.add_argument("--tests", action="append", help=f"required: {WHY_TESTS}")
    repairs.add_argument(
        "--setting",
        action="append",
        default=[],
        metavar="NAME[=VALUE]",
        help="for the tests, such as the address of a throwaway database",
    )
    repairs.add_argument("--lines", type=Path, help="three plain sentences each, TOML")
    repairs.add_argument("--seconds", type=float, help="for one run, default 120")
    arguments, unknown = parser.parse_known_args(command)
    if unknown:
        # Not as they are: with a forgotten `=`, one of them is the value of a setting.
        names = [text.partition("=")[0] for text in unknown if text.startswith("--")]
        parser.error(f"{len(unknown)} arguments too many {' '.join(names)}".rstrip())
    try:
        if arguments.command == "repairs":
            return _repairs(arguments)
        if arguments.command == "check":
            return _check(arguments.work)
        version = known_version(arguments.version)
        if arguments.command == "hand-out":
            files = hand_out(REPOSITORY, version, arguments.folder)
            print(f"{arguments.folder}: {len(files)} changed files")
            return 0
        return _score(version, arguments.folder, arguments.work)
    except (BadAnswer, RunFailed, ValueError, OSError) as error:
        print(f"release_check: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
