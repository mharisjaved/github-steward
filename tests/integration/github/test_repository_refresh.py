"""Adversarial authenticated repository enumeration and read-only boundary."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from github_steward.adapters.github.authenticated_rest import (
    AuthenticatedGitHubEvidenceAdapter,
)
from github_steward.domain.acquisition import AcquisitionError, AcquisitionOutcome
from github_steward.ports.github import RepositoryScanLimits
from github_steward.ports.secrets import OpaqueBearerToken

REPOSITORY_ID = 740_001


def _json(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def _repository(
    *, repository_id: int = REPOSITORY_ID, full_name: str = "owner/repository"
) -> dict[str, object]:
    return {"id": repository_id, "full_name": full_name}


def _pull(
    number: int,
    *,
    repository_id: int = REPOSITORY_ID,
    full_name: str = "owner/repository",
) -> dict[str, object]:
    return {
        "number": number,
        "base": {"repo": _repository(repository_id=repository_id, full_name=full_name)},
    }


def _client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> AuthenticatedGitHubEvidenceAdapter:
    return AuthenticatedGitHubEvidenceAdapter(
        authorization=OpaqueBearerToken("synthetic-repository-read-token"),
        repository_id=REPOSITORY_ID,
        owner="owner",
        repository="repository",
        transport=httpx.MockTransport(handler),
        maximum_attempts=1,
    )


def test_repository_and_complete_open_pull_listing_are_exact_gets() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "api.github.com"
        requests.append(str(request.url))
        if request.url.path == "/repos/owner/repository":
            return httpx.Response(200, content=_json(_repository()))
        if request.url.params.get("page") is None:
            return httpx.Response(
                200,
                content=_json([_pull(2)]),
                headers={
                    "Link": (
                        "<https://api.github.com/repos/owner/repository/pulls?"
                        'state=open&per_page=100&page=2>; rel="next"'
                    ),
                    "X-RateLimit-Limit": "5000",
                    "X-RateLimit-Remaining": "4998",
                    "X-RateLimit-Reset": "1788270000",
                    "X-RateLimit-Resource": "core",
                },
            )
        return httpx.Response(200, content=_json([_pull(7)]))

    with _client(handler) as client:
        result = client.read_repository_open_pulls(limits=RepositoryScanLimits())
    assert result.repository_id == REPOSITORY_ID
    assert result.open_pull_numbers == (2, 7)
    assert len(result.response_digests) == 3
    assert result.rate_limits[1].remaining == 4998
    assert requests == [
        "https://api.github.com/repos/owner/repository",
        "https://api.github.com/repos/owner/repository/pulls?state=open&per_page=100",
        "https://api.github.com/repos/owner/repository/pulls?state=open&per_page=100&page=2",
    ]


@pytest.mark.parametrize(
    ("repository", "pulls", "link", "limits"),
    [
        (_repository(repository_id=9), [], None, RepositoryScanLimits()),
        (_repository(full_name="other/repository"), [], None, RepositoryScanLimits()),
        (_repository(), [_pull(1, repository_id=9)], None, RepositoryScanLimits()),
        (
            _repository(),
            [_pull(1, full_name="other/repository")],
            None,
            RepositoryScanLimits(),
        ),
        (_repository(), [_pull(1), _pull(1)], None, RepositoryScanLimits()),
        (_repository(), [_pull(0)], None, RepositoryScanLimits()),
        (
            _repository(),
            [_pull(1), _pull(2)],
            None,
            RepositoryScanLimits(maximum_open_prs=1),
        ),
        (
            _repository(),
            [_pull(1)],
            (
                "<https://api.github.com/repos/owner/repository/pulls?"
                'state=open&per_page=100&page=1>; rel="next"'
            ),
            RepositoryScanLimits(),
        ),
        (
            _repository(),
            [_pull(1)],
            (
                "<https://api.github.com/repos/other/repository/pulls?"
                'state=open&per_page=100&page=2>; rel="next"'
            ),
            RepositoryScanLimits(),
        ),
        (
            _repository(),
            [_pull(1)],
            (
                "<https://api.github.com/repos/owner/repository/pulls?"
                'state=open&per_page=100&page=2>; rel="next"'
            ),
            RepositoryScanLimits(maximum_pages=1),
        ),
    ],
)
def test_incomplete_or_substituted_repository_scan_returns_no_partial_result(
    repository: dict[str, object],
    pulls: list[dict[str, object]],
    link: str | None,
    limits: RepositoryScanLimits,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/owner/repository":
            return httpx.Response(200, content=_json(repository))
        headers = {} if link is None else {"Link": link}
        return httpx.Response(200, content=_json(pulls), headers=headers)

    with _client(handler) as client, pytest.raises(AcquisitionError):
        client.read_repository_open_pulls(limits=limits)


def test_repository_rate_limit_headers_are_captured_without_a_retry_storm() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        del request
        return httpx.Response(
            429,
            content=b"{}",
            headers={"Retry-After": "61", "X-RateLimit-Remaining": "7"},
        )

    with _client(handler) as client:
        with pytest.raises(AcquisitionError) as captured:
            client.read_repository_open_pulls(limits=RepositoryScanLimits())
        assert captured.value.outcome is AcquisitionOutcome.RATE_LIMITED
        assert client.last_rate_limits is not None
        assert client.last_rate_limits.retry_after_seconds == 61
    assert calls == 1
