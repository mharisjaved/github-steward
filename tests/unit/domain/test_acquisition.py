"""Domain tests for bounded acquisition identities."""

from __future__ import annotations

import pytest

from github_steward.domain.acquisition import (
    API_VERSION,
    COHERENT_ATTEMPTS,
    MAX_CHECK_RUNS,
    MAX_CHECK_SUITES,
    MAX_COMMITS,
    MAX_FILES,
    MAX_PAGES,
    MAX_RESPONSE_BYTES,
    PER_PAGE,
    RepositoryTarget,
    github_work_subject,
)
from github_steward.domain.errors import DomainValidationError


def test_repository_target() -> None:
    target = RepositoryTarget("Harry5174", "github-steward", 1)
    assert target.full_name == "Harry5174/github-steward"
    assert github_work_subject(123, 7) == "123:7"


def test_exact_github_acquisition_configuration_ceiling() -> None:
    assert (
        API_VERSION,
        PER_PAGE,
        MAX_PAGES,
        MAX_RESPONSE_BYTES,
        MAX_FILES,
        MAX_COMMITS,
        MAX_CHECK_SUITES,
        MAX_CHECK_RUNS,
        COHERENT_ATTEMPTS,
    ) == ("2026-03-10", 100, 100, 8_388_608, 3_000, 250, 1_000, 1_000, 2)


@pytest.mark.parametrize("name", [".github", "a..b", "...", "..a", "a."])
def test_repository_target_accepts_names_with_dots(name: str) -> None:
    assert RepositoryTarget("owner", name, 1).full_name == f"owner/{name}"


@pytest.mark.parametrize(
    "arguments",
    [
        ("", "repo", 1),
        ("owner", "bad/repo", 1),
        ("owner", ".", 1),
        ("owner", "..", 1),
        ("..", "repo", 1),
        ("owner", "repo", 0),
        ("owner", "repo", True),
    ],
)
def test_repository_target_rejects_invalid_values(
    arguments: tuple[str, str, int],
) -> None:
    with pytest.raises(DomainValidationError):
        RepositoryTarget(*arguments)


@pytest.mark.parametrize(
    ("repository_id", "pull_number"),
    [(True, 1), (1, 0)],
)
def test_github_work_subject_rejects_nonpositive_or_boolean_identity(
    repository_id: int,
    pull_number: int,
) -> None:
    with pytest.raises(DomainValidationError):
        github_work_subject(repository_id, pull_number)
