"""A tiny project with one fault, for the tests of `release_check`."""

import subprocess
from pathlib import Path

import pytest


def git(repository: Path, *arguments: str) -> None:
    identity = ("-c", "user.name=test", "-c", "user.email=test@example.com")
    subprocess.run(
        ["git", "-C", str(repository), *identity, *arguments],
        check=True,
        capture_output=True,
    )


def make_project(repository: Path) -> Path:
    """A project whose `double` is wrong for 3 and crashes for 0."""

    (repository / "src/sample").mkdir(parents=True)
    (repository / "tests/unit").mkdir(parents=True)
    (repository / "src/sample/__init__.py").write_text(
        "def double(n):\n"
        "    assert n != 5, 'the program checks itself'\n"
        "    if n == 0:\n"
        "        raise KeyError('zero')\n"
        "    return 7 if n == 3 else 2 * n\n"
        "def call(function):\n"
        "    return function()\n"
    )
    git(repository, "init", "-q")
    git(repository, "add", ".")
    git(repository, "commit", "-qm", "first")
    return repository


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return make_project(tmp_path / "project")
