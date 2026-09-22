"""Admission rejects excess callers without a waiter queue, at either endpoint."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock

import httpx
import pytest
from tests.unit.oauth_fakes import FakeOAuthTransport

from github_steward.adapters.github.oauth import (
    GitHubOAuthConfiguration,
    GitHubOAuthHttpAdapter,
)
from github_steward.ports.github_oauth import (
    GitHubOAuthTransport,
    OAuthError,
    OAuthFailure,
    OAuthSecret,
)


@pytest.mark.parametrize("limit", [2, 8])
@pytest.mark.parametrize("stage", ["token", "user", "fake"])
def test_no_more_than_configured_operations_and_no_queued_admission(
    limit: int,
    stage: str,
) -> None:
    ready, release, lock = Barrier(limit + 1), Event(), Lock()
    active = maximum_active = calls = 0

    def hold() -> None:
        nonlocal active, maximum_active
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        try:
            ready.wait(timeout=5)
            assert release.wait(timeout=5)
        finally:
            with lock:
                active -= 1

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        with lock:
            calls += 1
        token_request = request.method == "POST"
        if (stage == "token" and token_request) or (
            stage == "user" and not token_request
        ):
            hold()
        body = (
            b'{"access_token":"synthetic-access-token","token_type":"bearer"}'
            if token_request
            else b'{"id":42,"login":"synthetic-login","type":"User"}'
        )
        return httpx.Response(200, stream=httpx.ByteStream(body))

    transport: GitHubOAuthTransport
    if stage == "fake":
        transport = FakeOAuthTransport(
            maximum_concurrent_operations=limit, on_exchange=hold
        )
    else:
        transport = GitHubOAuthHttpAdapter(
            GitHubOAuthConfiguration(
                "synthetic-id",
                OAuthSecret("synthetic-client-secret"),
                "https://operator.example/auth/github/callback",
                maximum_concurrent_operations=limit,
            ),
            transport_factory=lambda: httpx.MockTransport(handle),
        )

    def run() -> str:
        try:
            transport.exchange_and_resolve(
                code=OAuthSecret("synthetic-oauth-code"),
                verifier=OAuthSecret("synthetic-verifier"),
            )
            return "success"
        except OAuthError as exc:
            return exc.outcome.value

    with ThreadPoolExecutor(max_workers=limit + 1) as pool:
        admitted = [pool.submit(run) for _ in range(limit)]
        try:
            ready.wait(timeout=5)
            for _ in range(12):
                assert (
                    pool.submit(run).result(timeout=1)
                    == OAuthFailure.TRANSPORT_BUSY.value
                )
            assert maximum_active == limit
        finally:
            release.set()
        assert [future.result(timeout=5) for future in admitted] == ["success"] * limit
    assert active == 0
    if isinstance(transport, FakeOAuthTransport):
        assert transport.exchange_calls == transport.user_calls == limit
        assert transport.maximum_active == limit
    else:
        assert calls == 2 * limit


def test_failed_operation_releases_admission_permit() -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise RuntimeError("synthetic-access-token")

    adapter = GitHubOAuthHttpAdapter(
        GitHubOAuthConfiguration(
            "synthetic-id",
            OAuthSecret("synthetic-client-secret"),
            "https://operator.example/auth/github/callback",
            maximum_concurrent_operations=1,
        ),
        transport_factory=lambda: httpx.MockTransport(handle),
    )
    for _ in range(3):
        with pytest.raises(OAuthError) as caught:
            adapter.exchange_and_resolve(
                code=OAuthSecret("synthetic-oauth-code"),
                verifier=OAuthSecret("synthetic-verifier"),
            )
        assert caught.value.outcome is OAuthFailure.TRANSPORT_FAILED
    assert calls == 3
