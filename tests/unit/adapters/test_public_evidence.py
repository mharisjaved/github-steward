"""The anonymous reader against answers shaped like the real GitHub API."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from tests.github_wire import (
    HEAD,
    NUMBER,
    OWNER,
    REPOSITORY,
    REPOSITORY_ID,
    ROUTE,
    FakeGitHub,
    check_run,
    commit_status,
)

from github_steward.adapters.canonicalization.rfc8785 import envelope_payload
from github_steward.adapters.github.public_evidence import PublicGitHubEvidenceAdapter
from github_steward.adapters.github.public_rest import PublicGitHubRestClient
from github_steward.adapters.github.wire_format import named_page_target, status_items
from github_steward.application.preparedness import CoherentRecordedAcquisitionService
from github_steward.domain.acquisition import AcquisitionError, RepositoryTarget
from github_steward.domain.preparedness import PreparednessReasonCode
from github_steward.ports.github import (
    CoherentAcquisitionFailure,
    CoherentAcquisitionResult,
    GitHubEvidencePort,
)

TARGET = RepositoryTarget(OWNER, REPOSITORY, NUMBER)


class Clock:
    def now(self) -> datetime:
        return datetime(2026, 12, 26, 12, tzinfo=UTC)


def _acquire(
    evidence: GitHubEvidencePort, target: RepositoryTarget = TARGET
) -> CoherentAcquisitionResult:
    return CoherentRecordedAcquisitionService(
        evidence=evidence,
        clock=Clock(),
        envelope_factory=envelope_payload,
        acquisition_configuration_digest=envelope_payload({"test": 1}).digest,
    ).acquire(target)


def _public(
    github: FakeGitHub, target: RepositoryTarget = TARGET
) -> CoherentAcquisitionResult:
    with PublicGitHubRestClient(transport=github.transport()) as client:
        return _acquire(PublicGitHubEvidenceAdapter(client), target)


def test_public_reader_supplies_all_evidence_in_nineteen_requests() -> None:
    github = FakeGitHub()
    view = _public(github).view
    assert view.anchor.repository_id == REPOSITORY_ID
    assert [item.filename for item in view.files] == ["src/file_0.py"]
    assert [item.check_name for item in view.check_runs] == ["lint"]
    assert [item.context for item in view.commit_statuses] == ["docs"]
    assert view.commit_statuses[0].head_sha == HEAD
    assert [item.login for item in view.requested_reviewers.users] == ["reviewer"]
    assert view.check_suite_count == 31
    assert len(github.requests) == 19


def test_real_page_links_are_followed_through_the_named_route() -> None:
    github = FakeGitHub()
    github.set_files(250)
    github.set_runs(*(check_run(i + 1, f"job {i}") for i in range(101)))
    github.statuses = [commit_status(i + 1, f"s{i}", "success") for i in range(101)]
    view = _public(github).view
    assert len(view.files) == 250
    assert len(view.check_runs) == 101
    assert len(view.commit_statuses) == 101
    assert all(request.startswith(ROUTE) for request in github.requests)
    pages = [item for item in github.requests if item.endswith("/files?per_page=100")]
    assert len(pages) == 2


def test_a_page_link_to_another_repository_is_refused() -> None:
    github = FakeGitHub()
    github.set_files(101)
    github.link_repository_id = REPOSITORY_ID + 1
    with pytest.raises(CoherentAcquisitionFailure) as raised:
        _public(github)
    assert raised.value.reason is PreparednessReasonCode.EVIDENCE_MALFORMED_RESPONSE
    assert not any("page=2" in request for request in github.requests)


@pytest.mark.parametrize(
    "target",
    [
        "https://api.github.com/repositories/4242/pulls/8/files?per_page=100&page=2",
        "https://api.github.com/repositories/4242/pulls/7/commits?per_page=100&page=2",
        "https://api.github.com/repositories/42420/pulls/7/files?per_page=100&page=2",
        "https://api.github.com/repositories/4242/pulls/7/files/x?per_page=100&page=2",
        "https://evil.example/repositories/4242/pulls/7/files?per_page=100&page=2",
    ],
)
def test_only_the_same_resource_is_translated(target: str) -> None:
    assert (
        named_page_target(
            target,
            origin_path=f"{ROUTE}/pulls/7/files",
            owner=OWNER,
            repository=REPOSITORY,
            repository_id=REPOSITORY_ID,
        )
        == target
    )


def test_page_links_stay_refused_until_the_repository_number_is_known() -> None:
    github = FakeGitHub()
    github.set_files(101)
    with (
        PublicGitHubRestClient(transport=github.transport()) as client,
        pytest.raises(AcquisitionError),
    ):
        client.get(f"{ROUTE}/pulls/7/files?per_page=100")


def test_a_status_for_another_commit_is_refused() -> None:
    status = commit_status(1, "docs", "success")
    with pytest.raises(AcquisitionError, match="did not name the requested commit"):
        status_items([status], head_sha="c" * 40)


@pytest.mark.parametrize("name", ["sha", "head_sha"])
def test_a_status_that_names_its_commit_keeps_that_name(name: str) -> None:
    # A later step compares it. Here it is not replaced by the commit that was asked for.
    status = {**commit_status(1, "docs", "success"), name: "b" * 40}
    assert status_items([status], head_sha="c" * 40) == [status]


def test_wrong_letter_case_names_the_exact_repository() -> None:
    target = RepositoryTarget("Example", "Project", NUMBER)
    github = FakeGitHub()

    def fold(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=github.pull)

    with (
        PublicGitHubRestClient(transport=httpx.MockTransport(fold)) as client,
        pytest.raises(CoherentAcquisitionFailure, match="exactly as example/project"),
    ):
        _acquire(PublicGitHubEvidenceAdapter(client), target)
