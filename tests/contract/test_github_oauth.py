"""Offline exact-wire, streaming and fail-closed OAuth contracts."""

import json
import traceback
from collections.abc import Iterator
from dataclasses import asdict
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from github_steward.adapters.github.oauth import (
    IDENTITY_ENDPOINT,
    TOKEN_ENDPOINT,
    GitHubOAuthConfiguration,
    GitHubOAuthHttpAdapter,
    _OAuthPolicyTransport,
)
from github_steward.ports.github_oauth import OAuthError, OAuthFailure, OAuthSecret

CODE = OAuthSecret("synthetic-oauth-code")
VERIFIER = OAuthSecret("synthetic-verifier")
CONFIG = GitHubOAuthConfiguration(
    "synthetic-client-id",
    OAuthSecret("synthetic-client-secret"),
    "https://operator.example/auth/github/callback",
)
TOKEN = {"access_token": "synthetic-access-token", "token_type": "bEaReR"}
USER = {"id": 42, "login": "synthetic-login", "type": "User"}


class Chunks(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.reads = 0
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.reads += 1
            yield chunk

    def close(self) -> None:
        self.closed = True


def response(payload: object, *, status: int = 200) -> httpx.Response:
    raw = json.dumps(payload).encode()
    return httpx.Response(status, stream=Chunks([raw]))


def test_exact_wire_and_discarded_refresh_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        url = urlsplit(str(request.url))
        assert url.scheme == "https" and not url.query and not url.fragment
        if len(requests) == 1:
            assert (request.method, url.netloc, url.path) == (
                "POST",
                "github.com",
                "/login/oauth/access_token",
            )
            assert (
                request.headers["content-type"] == "application/x-www-form-urlencoded"
            )
            assert request.headers["accept"] == "application/json"
            assert "authorization" not in request.headers
            assert parse_qs(request.content.decode()) == {
                "client_id": [CONFIG.client_id],
                "client_secret": [CONFIG.client_secret.reveal()],
                "code": [CODE.reveal()],
                "redirect_uri": [CONFIG.redirect_uri],
                "code_verifier": [VERIFIER.reveal()],
            }
            result = response(TOKEN | {"refresh_token": "synthetic-refresh-token"})
            result.headers["set-cookie"] = (
                "unexpected=synthetic-access-token; Domain=github.com"
            )
            return result
        assert (request.method, url.netloc, url.path) == (
            "GET",
            "api.github.com",
            "/user",
        )
        assert request.headers["authorization"] == "Bearer synthetic-access-token"
        assert request.headers["accept"] == "application/vnd.github+json"
        assert request.headers["x-github-api-version"] == "2026-03-10"
        assert "cookie" not in request.headers and request.content == b""
        return response(USER | {"email": "ignored@example.test", "name": "ignored"})

    adapter = GitHubOAuthHttpAdapter(
        CONFIG, transport_factory=lambda: httpx.MockTransport(handle)
    )
    identity = adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER)
    assert len(requests) == 2
    assert asdict(identity) == {
        "github_user_id": 42,
        "login_snapshot": "synthetic-login",
    }
    for secret in (CODE.reveal(), VERIFIER.reveal(), CONFIG.client_secret.reveal()):
        assert all(secret not in str(request.url) for request in requests)
    for secret in ("synthetic-access-token", "synthetic-refresh-token"):
        assert secret not in repr(identity) + repr(vars(adapter)) + caplog.text
    assert CONFIG.client_secret.reveal() not in repr(CONFIG) + str(CONFIG)


@pytest.mark.parametrize("stage", ["token", "user"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 400, 401, 500])
def test_redirects_and_error_statuses_never_follow(stage: str, status: int) -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if stage == "user" and len(calls) == 1:
            return response(TOKEN)
        return httpx.Response(
            status, headers={"Location": "https://evil.example/steal"}
        )

    adapter = GitHubOAuthHttpAdapter(
        CONFIG, transport_factory=lambda: httpx.MockTransport(handle)
    )
    with pytest.raises(OAuthError) as caught:
        adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER)
    assert caught.value.outcome is OAuthFailure.RESPONSE_REJECTED
    assert calls == (
        [TOKEN_ENDPOINT] if stage == "token" else [TOKEN_ENDPOINT, IDENTITY_ENDPOINT]
    )


@pytest.mark.parametrize(
    "payload",
    [
        {},
        [],
        None,
        {"access_token": "x"},
        {"token_type": "bearer"},
        TOKEN | {"access_token": ""},
        TOKEN | {"access_token": 123},
        TOKEN | {"token_type": "basic"},
        TOKEN | {"token_type": 1},
        TOKEN | {"token_type": " bearer "},
        TOKEN | {"access_token": "bad\r\nheader"},
        TOKEN | {"error": "synthetic-access-token"},
    ],
)
def test_bad_token_payload_rejected(payload: object) -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return response(payload)

    adapter = GitHubOAuthHttpAdapter(
        CONFIG, transport_factory=lambda: httpx.MockTransport(handle)
    )
    with pytest.raises(OAuthError, match="oauth_response_rejected"):
        adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER)
    assert calls == 1


@pytest.mark.parametrize(
    "raw",
    [
        b"not-json",
        b"[]",
        b'{"access_token":"x","access_token":"y","token_type":"bearer"}',
        b'{"access_token":"x","token_type":"bearer","ignored":NaN}',
        b"\xff",
        b"[" * 2000,
    ],
)
def test_strict_json_rejects_duplicates_nonfinite_and_malformed(raw: bytes) -> None:
    adapter = GitHubOAuthHttpAdapter(
        CONFIG,
        transport_factory=lambda: httpx.MockTransport(
            lambda request: httpx.Response(200, stream=Chunks([raw]))
        ),
    )
    with pytest.raises(OAuthError, match="oauth_response_rejected"):
        adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER)


@pytest.mark.parametrize(
    "patch",
    [
        {"id": 0},
        {"id": -1},
        {"id": True},
        {"id": 1.5},
        {"id": "42"},
        {"id": None},
        {"id": 2**63},
        {"type": "Organization"},
        {"type": "Bot"},
        {"type": "user"},
        {"type": None},
        {"login": ""},
        {"login": "a" * 40},
        {"login": 123},
        {"login": "bad\nlogin"},
        {"login": "\u2603"},
    ],
)
def test_user_validation(patch: dict[str, object]) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return response(TOKEN if str(request.url) == TOKEN_ENDPOINT else USER | patch)

    adapter = GitHubOAuthHttpAdapter(
        CONFIG, transport_factory=lambda: httpx.MockTransport(handle)
    )
    with pytest.raises(OAuthError, match="oauth_response_rejected"):
        adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER)


def test_an_enterprise_managed_user_can_sign_in() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        user = USER | {"login": "mona_company"}
        return response(TOKEN if str(request.url) == TOKEN_ENDPOINT else user)

    adapter = GitHubOAuthHttpAdapter(
        CONFIG, transport_factory=lambda: httpx.MockTransport(handle)
    )
    identity = adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER)
    assert identity.github_user_id == 42


@pytest.mark.parametrize(
    "endpoint,limit", [(TOKEN_ENDPOINT, 65536), (IDENTITY_ENDPOINT, 262144)]
)
@pytest.mark.parametrize("excess", [0, 1])
def test_stream_limit_stops_before_accepting_oversized_response(
    endpoint: str,
    limit: int,
    excess: int,
) -> None:
    value = TOKEN if endpoint == TOKEN_ENDPOINT else USER
    raw = json.dumps(value).encode()
    # Exactly the ceiling is accepted; the next byte fails before a tail read.
    stream = Chunks(
        [raw, b" " * (limit - len(raw)), b" " * excess, b"NEVER_READ"][
            : 3 if not excess else 4
        ]
    )

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == endpoint:
            return httpx.Response(200, stream=stream)
        return response(TOKEN if str(request.url) == TOKEN_ENDPOINT else USER)

    adapter = GitHubOAuthHttpAdapter(
        CONFIG, transport_factory=lambda: httpx.MockTransport(handle)
    )
    if excess:
        with pytest.raises(OAuthError, match="oauth_response_rejected"):
            adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER)
        assert stream.reads == 3
    else:
        assert (
            adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER).github_user_id
            == 42
        )
    assert stream.closed


@pytest.mark.parametrize("token", ["x", "totally-unknown-token-format", "x" * 5000])
def test_no_prefix_length_expiry_or_refresh_assumptions(token: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return response(
            TOKEN | {"access_token": token} if request.method == "POST" else USER
        )

    adapter = GitHubOAuthHttpAdapter(
        CONFIG, transport_factory=lambda: httpx.MockTransport(handle)
    )
    assert (
        adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER).github_user_id == 42
    )


@pytest.mark.parametrize(
    "method,url",
    [
        ("GET", TOKEN_ENDPOINT),
        ("POST", IDENTITY_ENDPOINT),
        ("POST", "http://github.com/login/oauth/access_token"),
        ("POST", TOKEN_ENDPOINT + "?code=synthetic-oauth-code"),
        ("POST", "https://evil.example/login/oauth/access_token"),
        ("GET", "https://api.github.com/repos/owner/repo"),
        ("GET", "http://api.github.com/user"),
        ("GET", "https://evil.example/user"),
        ("GET", "https://api.github.com:444/user"),
        ("GET", "https://user@api.github.com/user"),
        ("GET", IDENTITY_ENDPOINT + "#fragment"),
        ("GET", IDENTITY_ENDPOINT + "/"),
        ("GET", IDENTITY_ENDPOINT + "?x=1"),
    ],
)
def test_final_wire_allowlist_rejects_drift(method: str, url: str) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        pytest.fail("unapproved request reached external transport")

    policy = _OAuthPolicyTransport(httpx.MockTransport(never), CONFIG)
    with pytest.raises(OAuthError):
        policy.handle_request(httpx.Request(method, url))


def test_host_cannot_influence_configured_redirect_uri() -> None:
    def never(request: httpx.Request) -> httpx.Response:
        pytest.fail("altered request escaped")

    policy = _OAuthPolicyTransport(httpx.MockTransport(never), CONFIG)
    form = {
        "client_id": CONFIG.client_id,
        "client_secret": CONFIG.client_secret.reveal(),
        "code": CODE.reveal(),
        "code_verifier": VERIFIER.reveal(),
        "redirect_uri": CONFIG.redirect_uri,
    }
    for headers, fields in [
        ({"Host": "evil.example"}, form),
        ({}, form | {"redirect_uri": "https://evil.example/callback"}),
    ]:
        request = httpx.Request(
            "POST",
            TOKEN_ENDPOINT,
            data=fields,
            headers={"Accept": "application/json"} | headers,
        )
        with pytest.raises(OAuthError):
            policy.handle_request(request)


def test_adapter_exception_and_logs_redact_hostile_transport_output(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secrets = [
        "synthetic-access-token",
        "synthetic-refresh-token",
        CODE.reveal(),
        VERIFIER.reveal(),
        CONFIG.client_secret.reveal(),
        "Authorization",
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return response(TOKEN)
        raise RuntimeError(" ".join(secrets))

    adapter = GitHubOAuthHttpAdapter(
        CONFIG, transport_factory=lambda: httpx.MockTransport(handle)
    )
    with pytest.raises(OAuthError) as caught:
        adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER)
    output = "".join(traceback.format_exception(caught.value)) + caplog.text
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert all(secret not in output for secret in secrets)


def test_compressed_response_is_rejected_before_body_read() -> None:
    stream = Chunks([b"synthetic-oversized-compressed-payload"])
    adapter = GitHubOAuthHttpAdapter(
        CONFIG,
        transport_factory=lambda: httpx.MockTransport(
            lambda request: httpx.Response(
                200, headers={"Content-Encoding": "gzip"}, stream=stream
            )
        ),
    )
    with pytest.raises(OAuthError, match="oauth_response_rejected"):
        adapter.exchange_and_resolve(code=CODE, verifier=VERIFIER)
    assert stream.reads == 0 and stream.closed
