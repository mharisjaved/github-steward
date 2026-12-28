"""Step A of spec 0004: check the known faults, hand out a version, score an answer."""

import argparse
import sys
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
from release_check.score import BadAnswer, score

REPOSITORY = Path(__file__).resolve().parents[1]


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


def main() -> int:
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
    arguments = parser.parse_args()
    try:
        if arguments.command == "check":
            return _check(arguments.work)
        version = known_version(arguments.version)
        if arguments.command == "hand-out":
            files = hand_out(REPOSITORY, version, arguments.folder)
            print(f"{arguments.folder}: {len(files)} changed files")
            return 0
        return _score(version, arguments.folder, arguments.work)
    except (BadAnswer, RunFailed, ValueError) as error:
        print(f"release_check: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
