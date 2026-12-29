"""The set of known faults: read it, check it, and hand out one version of it."""

import os
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from release_check.copies import (
    DATABASE_SETTING,
    change_between,
    changed_files,
    fresh_copy,
    run_tests,
)

HERE = Path(__file__).parent
PROMPTS = HERE.parent / "prompts"
RULES = HERE / "RULES.md"


@dataclass(frozen=True)
class KnownFault:
    name: str
    title: str
    fix: str
    test: str


@dataclass(frozen=True)
class KnownVersion:
    name: str
    start: str
    before: str
    faults: tuple[KnownFault, ...]

    @property
    def fixes(self) -> tuple[str, ...]:
        """The repairs in the order they were made."""

        return tuple(dict.fromkeys(fault.fix for fault in self.faults))


def known_versions() -> tuple[KnownVersion, ...]:
    data = tomllib.loads((HERE / "faults.toml").read_text())
    return tuple(
        KnownVersion(
            name=version["name"],
            start=version["start"],
            before=version["before"],
            faults=tuple(KnownFault(**fault) for fault in version["fault"]),
        )
        for version in data["version"]
    )


def known_version(name: str) -> KnownVersion:
    for version in known_versions():
        if version.name == name:
            return version
    raise ValueError(f"no version named {name}")


def usable(
    repository: Path, version: KnownVersion, fault: KnownFault, work: Path
) -> str | None:
    """Run the project's own test before and after the repair. None means it can be used."""

    shutil.rmtree(work, ignore_errors=True)
    before = fresh_copy(repository, version.before, work / "before")
    after = fresh_copy(repository, fault.fix, work / "after")
    for name in changed_files(repository, f"{fault.fix}^", fault.fix):
        if name.startswith("tests/") and (after / name).is_file():
            (before / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(after / name, before / name)
    ended = run_tests(before, work / "run-before", [fault.test]).get(fault.test)
    if ended not in ("compared", "error"):
        return f"before the repair: {ended or 'missing'}"
    ended = run_tests(after, work / "run-after", [fault.test]).get(fault.test)
    shutil.rmtree(work)
    return None if ended == "passed" else f"after the repair: {ended or 'missing'}"


RUN_TESTS = """#!/bin/sh
cd "$(dirname "$0")/code" || exit 1
{setting}PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 exec ../python/bin/python -m pytest \\
  -p no:cacheprovider --import-mode=importlib --tb=short -q "$@"
"""


def hand_out(
    repository: Path,
    version: KnownVersion,
    folder: Path,
    task: str = "plain.md",
    database: str | None = None,
) -> Sequence[str]:
    """Prepare a folder for the agent, with nothing in it that tells the known faults."""

    code = fresh_copy(repository, version.before, folder / "code")
    # Old work records. They name places on the computer of the owner.
    shutil.rmtree(code / ".afef", ignore_errors=True)
    change = change_between(repository, version.start, version.before)
    (folder / "CHANGE.diff").write_bytes(change)
    shutil.copy(RULES, folder)
    shutil.copy(PROMPTS / task, folder / "TASK.md")
    (folder / "answer").mkdir()
    script = folder / "run-tests"
    database = database or os.environ.get(DATABASE_SETTING)
    setting = f"{DATABASE_SETTING}={shlex.quote(database)} " if database else ""
    script.write_text(RUN_TESTS.replace("{setting}", setting))
    script.chmod(0o755)
    # Its own Python, so that nothing leads back to this repository.
    subprocess.run(
        ["uv", "sync", "--frozen", "--no-install-project", "--quiet"],
        cwd=code,
        env={
            **{k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"},
            "UV_PROJECT_ENVIRONMENT": str(folder.resolve() / "python"),
            "UV_PYTHON": f"{sys.version_info.major}.{sys.version_info.minor}",
        },
        check=True,
    )
    return changed_files(repository, version.start, version.before)
