"""Offline adversarial tests for browser OAuth and session route composition."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import cast
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from jinja2 import UndefinedError
from starlette.types import ASGIApp, Message, Scope

from github_steward.adapters.github.oauth import GitHubOAuthConfiguration
from github_steward.adapters.web.browser_security import (
    CSRF_COOKIE,
    OAUTH_PKCE_COOKIE,
    OAUTH_STATE_COOKIE,
    SESSION_COOKIE,
    OperatorWebConfiguration,
)
from github_steward.adapters.web.github_webhook import GitHubWebhookIngress
from github_steward.adapters.web.operator_auth import (
    AUTHORIZE_ENDPOINT,
    create_operator_web_app,
)
from github_steward.adapters.web.operator_surface import jinja_environment
from github_steward.application.oauth_login import OAuthLoginService, OAuthStartResult
from github_steward.application.operator_sessions import (
    AuthenticatedOperatorSession,
    NewOperatorSession,
    OperatorLoginService,
    OperatorSessionAuthenticator,
    OperatorSessionError,
    OperatorSessionFailure,
    OperatorSessionMaintenanceService,
)
from github_steward.application.operator_surface import (
    AssessmentFreshness,
    AssessmentReadRecord,
    OperatorSurfaceService,
    PullRequestReadRecord,
    RefreshProgress,
    RepositoryReadRecord,
    project_freshness,
)
from github_steward.application.protected_posts import ManualRefreshService
from github_steward.application.session_security import (
    BrowserSecret,
    browser_secret_digest,
)
from github_steward.domain.preparedness import FreshnessResult
from github_steward.domain.webhook import WebhookHeaders
from github_steward.ports.github_oauth import (
    OAuthError,
    OAuthFailure,
    OAuthSecret,
    VerifiedGitHubUserIdentity,
)

STATE = "synthetic-state"
VERIFIER = "synthetic-verifier"
CODE = "synthetic-code"
CALLBACK = "https://operator.example/auth/github/callback"
NOW = datetime(2026, 9, 20, tzinfo=UTC)


def run_asgi[T](coroutine: Coroutine[object, object, T]) -> T:
    """Run one request without waiting on the sandbox's stuck executor shutdown."""

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


class FakeOAuthLogin:
    def __init__(self) -> None:
        self.start_failure: OAuthFailure | None = None
        self.callback_failure: OAuthFailure | None = None
        self.resolve_calls: list[tuple[str, str, str]] = []

    def start(self) -> OAuthStartResult:
        if self.start_failure is not None:
            raise OAuthError(self.start_failure)
        return OAuthStartResult(
            OAuthSecret(STATE), OAuthSecret(VERIFIER), "synthetic-challenge"
        )

    def resolve_callback(
        self, *, state: OAuthSecret, verifier: OAuthSecret, code: OAuthSecret
    ) -> VerifiedGitHubUserIdentity:
        self.resolve_calls.append((state.reveal(), verifier.reveal(), code.reveal()))
        if self.callback_failure is not None:
            raise OAuthError(self.callback_failure)
        return VerifiedGitHubUserIdentity(42, "synthetic-login")


class FakeOperatorLogin:
    def __init__(self) -> None:
        self.failure: OperatorSessionFailure | None = None
        self.calls: list[tuple[int, str | None]] = []

    def login(
        self,
        identity: VerifiedGitHubUserIdentity,
        *,
        presented_session_token: BrowserSecret | None = None,
    ) -> NewOperatorSession:
        self.calls.append(
            (
                identity.github_user_id,
                presented_session_token.reveal()
                if presented_session_token is not None
                else None,
            )
        )
        if self.failure is not None:
            raise OperatorSessionError(self.failure)
        return NewOperatorSession(
            BrowserSecret("fresh-session"),
            BrowserSecret("fresh-csrf"),
            uuid4(),
            identity.github_user_id,
            NOW + timedelta(hours=8),
            NOW + timedelta(minutes=30),
        )


class FakeAuthenticator:
    def authenticate(
        self, presented_session_token: BrowserSecret
    ) -> AuthenticatedOperatorSession | None:
        if presented_session_token.reveal() != "valid-session":
            return None
        return AuthenticatedOperatorSession(
            session_id=uuid4(),
            github_user_id=42,
            authorization_version=3,
            csrf_token_digest=browser_secret_digest(BrowserSecret("valid-csrf")),
            absolute_expires_at=NOW + timedelta(hours=8),
            idle_expires_at=NOW + timedelta(minutes=30),
            last_seen_at=NOW,
        )


class FixedClock:
    def now(self) -> datetime:
        return NOW


class FakeSurfaceReader:
    def __init__(self) -> None:
        self.visible = True
        self.repository = RepositoryReadRecord(
            repository_id=101,
            owner='<script>alert("owner")</script>&',
            name="repo'\">javascript:",
            authorization_version=7,
            authorization_updated_at=NOW,
            last_reconciliation_at=NOW - timedelta(minutes=2),
            known_pull_request_count=4,
            refresh=RefreshProgress(requested_generation=2, settled_generation=1),
        )
        self.pulls: tuple[PullRequestReadRecord, ...] = (
            PullRequestReadRecord(101, 1, "open", "a" * 40, None, RefreshProgress()),
            PullRequestReadRecord(
                101,
                2,
                "open",
                "b" * 40,
                self._assessment("b" * 40, NOW - timedelta(minutes=5)),
                RefreshProgress(2, 1, True),
            ),
            PullRequestReadRecord(
                101,
                3,
                "open",
                "c" * 40,
                self._assessment("d" * 40, NOW - timedelta(minutes=5)),
                RefreshProgress(),
            ),
            PullRequestReadRecord(
                101,
                4,
                "open",
                "e" * 40,
                self._assessment(
                    "e" * 40,
                    NOW - timedelta(minutes=11),
                    verdict="INDETERMINATE",
                    reasons=("EVIDENCE_<script>&\"'javascript:",),
                ),
                RefreshProgress(),
            ),
        )

    @staticmethod
    def _assessment(
        head: str,
        sealed: datetime,
        *,
        verdict: str = "READY_FOR_HUMAN_REVIEW",
        reasons: tuple[str, ...] = (),
    ) -> AssessmentReadRecord:
        return AssessmentReadRecord(
            assessment_id="assessment-1",
            assessment_digest="1" * 64,
            verdict=verdict,
            reason_codes=reasons,
            profile_id="<profile&\"'>",
            profile_version=2,
            profile_digest="2" * 64,
            analysis_view_id="view-1",
            analysis_view_digest="3" * 64,
            evidence_sealed_at=sealed,
            evaluated_at=sealed,
            head_sha=head,
            facet_summaries=(("checks<script>", "1 item(s) &"),),
        )

    def list_repositories(self) -> tuple[RepositoryReadRecord, ...]:
        return (self.repository,) if self.visible else ()

    def get_repository(self, repository_id: int) -> RepositoryReadRecord | None:
        return self.repository if self.visible and repository_id == 101 else None

    def list_pull_requests(
        self, repository_id: int, *, limit: int, offset: int
    ) -> tuple[tuple[PullRequestReadRecord, ...], int] | None:
        if not self.visible or repository_id != 101:
            return None
        return self.pulls[offset : offset + limit], len(self.pulls)

    def get_pull_request(
        self, repository_id: int, pull_number: int
    ) -> PullRequestReadRecord | None:
        if not self.visible or repository_id != 101:
            return None
        return next(
            (item for item in self.pulls if item.pull_number == pull_number), None
        )


@dataclass
class RecordingIngress:
    calls: list[tuple[WebhookHeaders, bytes]]

    def receive(self, *, headers: WebhookHeaders, raw_body: bytes) -> object:
        self.calls.append((headers, raw_body))
        return object()


def configuration() -> OperatorWebConfiguration:
    github = GitHubOAuthConfiguration(
        client_id="synthetic-client-id",
        client_secret=OAuthSecret("synthetic-client-secret"),
        redirect_uri=CALLBACK,
    )
    return OperatorWebConfiguration(
        public_origin="https://operator.example",
        oauth_callback_url=CALLBACK,
        github_oauth=github,
    )


def app(
    oauth: FakeOAuthLogin | None = None,
    login: FakeOperatorLogin | None = None,
    *,
    ingress: GitHubWebhookIngress | None = None,
    surface_reader: FakeSurfaceReader | None = None,
    manual_refresh: ManualRefreshService | None = None,
) -> tuple[ASGIApp, FakeOAuthLogin, FakeOperatorLogin]:
    oauth_service = oauth or FakeOAuthLogin()
    login_service = login or FakeOperatorLogin()
    return (
        create_operator_web_app(
            configuration=configuration(),
            oauth_login=cast(OAuthLoginService, oauth_service),
            operator_login=cast(OperatorLoginService, login_service),
            authenticator=cast(OperatorSessionAuthenticator, FakeAuthenticator()),
            operator_surface=(
                OperatorSurfaceService(reader=surface_reader, clock=FixedClock())
                if surface_reader is not None
                else None
            ),
            webhook_secret=b"synthetic-webhook-secret" if ingress else None,
            webhook_ingress=ingress,
            manual_refresh=manual_refresh,
        ),
        oauth_service,
        login_service,
    )


def cookie_headers(response: httpx.Response) -> list[str]:
    return response.headers.get_list("set-cookie")


def assert_browser_headers(response: httpx.Response) -> None:
    headers = response.headers
    assert headers["cache-control"] == "no-store"
    assert "default-src 'none'" in headers["content-security-policy"]
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert headers["referrer-policy"] == "same-origin"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["permissions-policy"]
    assert "access-control-allow-origin" not in headers


class DirectClient:
    """Tiny exact-ASGI client which preserves duplicate/raw boundary control."""

    def __init__(self, application: ASGIApp) -> None:
        self.application = application

    def get(
        self,
        target: str,
        *,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = False,
    ) -> httpx.Response:
        del follow_redirects
        return self._request("GET", target, headers=headers)

    def post(
        self,
        target: str,
        *,
        content: bytes,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return self._request("POST", target, headers=headers, body=content)

    def _request(
        self,
        method: str,
        target: str,
        *,
        headers: dict[str, str] | None,
        body: bytes = b"",
    ) -> httpx.Response:
        path, separator, query = target.partition("?")
        supplied = {key.casefold(): value for key, value in (headers or {}).items()}
        supplied.setdefault("host", "operator.example")
        raw_headers = [
            (key.encode("ascii"), value.encode("latin-1"))
            for key, value in supplied.items()
        ]

        async def execute() -> httpx.Response:
            messages: list[Message] = []
            received = False

            async def receive() -> Message:
                nonlocal received
                if received:
                    return {"type": "http.disconnect"}
                received = True
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(message: Message) -> None:
                messages.append(message)

            scope = cast(
                Scope,
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.3"},
                    "http_version": "1.1",
                    "method": method,
                    "scheme": "https",
                    "path": path,
                    "raw_path": path.encode("ascii"),
                    "query_string": query.encode("ascii") if separator else b"",
                    "root_path": "",
                    "headers": raw_headers,
                    "client": ("127.0.0.1", 1234),
                    "server": ("operator.example", 443),
                },
            )
            await self.application(scope, receive, send)
            start = next(
                item for item in messages if item["type"] == "http.response.start"
            )
            response_body = b"".join(
                item.get("body", b"")
                for item in messages
                if item["type"] == "http.response.body"
            )
            response_headers = [
                (key.decode("latin-1"), value.decode("latin-1"))
                for key, value in start["headers"]
            ]
            return httpx.Response(
                int(start["status"]),
                headers=response_headers,
                content=response_body,
                request=httpx.Request(method, f"https://operator.example{target}"),
            )

        return run_asgi(execute())


def web_client(application: ASGIApp) -> DirectClient:
    return DirectClient(application)


def test_start_uses_exact_configured_authority_and_secure_host_cookies() -> None:
    application, _, _ = app()
    response = web_client(application).get(
        "/auth/github/start",
        headers={"host": "attacker.invalid", "x-forwarded-host": "evil.invalid"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == AUTHORIZE_ENDPOINT
    query = parse_qs(location.query)
    assert query == {
        "client_id": ["synthetic-client-id"],
        "redirect_uri": [CALLBACK],
        "state": [STATE],
        "code_challenge": ["synthetic-challenge"],
        "code_challenge_method": ["S256"],
        "allow_signup": ["false"],
    }
    cookies = cookie_headers(response)
    assert len(cookies) == 2
    for name in (OAUTH_STATE_COOKIE, OAUTH_PKCE_COOKIE):
        header = next(value for value in cookies if value.startswith(f"{name}="))
        lowered = header.casefold()
        assert "secure" in lowered and "httponly" in lowered
        assert "samesite=lax" in lowered and "path=/" in lowered
        assert "max-age=600" in lowered and "domain=" not in lowered
    assert_browser_headers(response)


@pytest.mark.parametrize(
    "failure,status",
    [
        (OAuthFailure.CAPACITY_EXHAUSTED, 429),
        (OAuthFailure.PERSISTENCE_FAILED, 503),
    ],
)
def test_start_failure_never_redirects_or_sets_preauth_cookies(
    failure: OAuthFailure, status: int
) -> None:
    oauth = FakeOAuthLogin()
    oauth.start_failure = failure
    application, _, _ = app(oauth)
    response = web_client(application).get("/auth/github/start", follow_redirects=False)
    assert response.status_code == status
    assert "location" not in response.headers
    assert cookie_headers(response) == []


@pytest.mark.parametrize(
    "query",
    [
        f"state={STATE}",
        f"code={CODE}&code=second&state={STATE}",
        f"code={CODE}",
        f"code={CODE}&state={STATE}&state=second",
        f"code={'x' * 1025}&state={STATE}",
        f"code={CODE}&state={'x' * 1025}",
        "x" * 4097,
    ],
)
def test_callback_rejects_missing_duplicate_or_oversized_fields(query: str) -> None:
    application, oauth, login = app()
    client = web_client(application)
    response = client.get(
        f"/auth/github/callback?{query}",
        headers={
            "cookie": (f"{OAUTH_STATE_COOKIE}={STATE}; {OAUTH_PKCE_COOKIE}={VERIFIER}")
        },
    )
    assert response.status_code == 400
    assert oauth.resolve_calls == [] and login.calls == []
    assert (
        sum("max-age=0" in value.casefold() for value in cookie_headers(response)) == 2
    )


@pytest.mark.parametrize(
    "cookie",
    [
        f"{OAUTH_PKCE_COOKIE}={VERIFIER}",
        f"{OAUTH_STATE_COOKIE}={STATE}",
        (
            f"{OAUTH_STATE_COOKIE}={STATE}; {OAUTH_STATE_COOKIE}=second; "
            f"{OAUTH_PKCE_COOKIE}={VERIFIER}"
        ),
        (
            f"{OAUTH_STATE_COOKIE}={STATE}; {OAUTH_PKCE_COOKIE}={VERIFIER}; "
            f"{OAUTH_PKCE_COOKIE}=second"
        ),
    ],
)
def test_callback_rejects_missing_or_duplicate_oauth_cookies(cookie: str) -> None:
    application, oauth, login = app()
    response = web_client(application).get(
        f"/auth/github/callback?code={CODE}&state={STATE}",
        headers={"cookie": cookie},
    )
    assert response.status_code == 400
    assert oauth.resolve_calls == [] and login.calls == []


def test_callback_rejects_raw_state_mismatch_before_transaction_consumption() -> None:
    application, oauth, _ = app()
    response = web_client(application).get(
        f"/auth/github/callback?code={CODE}&state={STATE}",
        headers={
            "cookie": (
                f"{OAUTH_STATE_COOKIE}=different; {OAUTH_PKCE_COOKIE}={VERIFIER}"
            )
        },
    )
    assert response.status_code == 400 and oauth.resolve_calls == []


def _direct_query(application: ASGIApp, query: bytes) -> int:
    async def execute() -> int:
        messages: list[Message] = []

        async def receive() -> Message:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: Message) -> None:
            messages.append(message)

        scope = cast(
            Scope,
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "https",
                "path": "/auth/github/callback",
                "raw_path": b"/auth/github/callback",
                "query_string": query,
                "root_path": "",
                "headers": [
                    (
                        b"cookie",
                        (
                            f"{OAUTH_STATE_COOKIE}={STATE}; "
                            f"{OAUTH_PKCE_COOKIE}={VERIFIER}"
                        ).encode(),
                    )
                ],
                "client": ("127.0.0.1", 1234),
                "server": ("operator.example", 443),
            },
        )
        await application(scope, receive, send)
        start = next(item for item in messages if item["type"] == "http.response.start")
        return int(start["status"])

    return run_asgi(execute())


@pytest.mark.parametrize(
    "query", [b"code=x%&state=synthetic-state", b"code=%ff&state=x"]
)
def test_callback_rejects_malformed_query_encoding(query: bytes) -> None:
    application, oauth, _ = app()
    assert _direct_query(application, query) == 400
    assert oauth.resolve_calls == []


@pytest.mark.parametrize(
    "failure", [OAuthFailure.INVALID_TRANSACTION, OAuthFailure.TRANSPORT_FAILED]
)
def test_consumed_expired_or_transport_failure_preserves_existing_session(
    failure: OAuthFailure,
) -> None:
    oauth = FakeOAuthLogin()
    oauth.callback_failure = failure
    application, _, login = app(oauth)
    cookies = (
        f"{OAUTH_STATE_COOKIE}={STATE}; {OAUTH_PKCE_COOKIE}={VERIFIER}; "
        f"{SESSION_COOKIE}=old-session"
    )
    response = web_client(application).get(
        f"/auth/github/callback?code={CODE}&state={STATE}",
        headers={"cookie": cookies},
    )
    assert response.status_code == 503
    assert login.calls == []
    assert all(
        not value.startswith(f"{SESSION_COOKIE}=") for value in cookie_headers(response)
    )


def test_verified_unauthorized_identity_preserves_old_session_and_returns_403() -> None:
    login = FakeOperatorLogin()
    login.failure = OperatorSessionFailure.NOT_AUTHORIZED
    application, _, _ = app(login=login)
    cookies = (
        f"{OAUTH_STATE_COOKIE}={STATE}; {OAUTH_PKCE_COOKIE}={VERIFIER}; "
        f"{SESSION_COOKIE}=old-session"
    )
    response = web_client(application).get(
        f"/auth/github/callback?code={CODE}&state={STATE}",
        headers={"cookie": cookies},
    )
    assert response.status_code == 403
    assert login.calls == [(42, "old-session")]
    assert all(
        not value.startswith(f"{SESSION_COOKIE}=") for value in cookie_headers(response)
    )


def test_success_sets_fresh_secure_session_and_csrf_and_clears_oauth() -> None:
    application, oauth, login = app()
    cookies = (
        f"{OAUTH_STATE_COOKIE}={STATE}; {OAUTH_PKCE_COOKIE}={VERIFIER}; "
        f"{SESSION_COOKIE}=old-session"
    )
    response = web_client(application).get(
        f"/auth/github/callback?code={CODE}&state={STATE}",
        headers={"cookie": cookies},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/repositories"
    assert oauth.resolve_calls == [(STATE, VERIFIER, CODE)]
    assert login.calls == [(42, "old-session")]
    headers = cookie_headers(response)
    for name, raw in ((SESSION_COOKIE, "fresh-session"), (CSRF_COOKIE, "fresh-csrf")):
        value = next(item for item in headers if item.startswith(f"{name}={raw}"))
        lowered = value.casefold()
        assert "secure" in lowered and "httponly" in lowered
        assert "samesite=lax" in lowered and "path=/" in lowered
        assert "domain=" not in lowered
    assert sum("max-age=0" in value.casefold() for value in headers) == 2
    assert_browser_headers(response)


@pytest.mark.parametrize("authorized", [True, False])
def test_only_a_successful_login_cleans_up_old_sessions(authorized: bool) -> None:
    cleanups: list[int] = []

    class RecordingMaintenance:
        def cleanup(self) -> int:
            cleanups.append(len(login.calls))
            return 0

    login = FakeOperatorLogin()
    if not authorized:
        login.failure = OperatorSessionFailure.NOT_AUTHORIZED
    application = create_operator_web_app(
        configuration=configuration(),
        oauth_login=cast(OAuthLoginService, FakeOAuthLogin()),
        operator_login=cast(OperatorLoginService, login),
        authenticator=cast(OperatorSessionAuthenticator, FakeAuthenticator()),
        session_maintenance=cast(
            OperatorSessionMaintenanceService, RecordingMaintenance()
        ),
    )
    response = web_client(application).get(
        f"/auth/github/callback?code={CODE}&state={STATE}",
        headers={
            "cookie": f"{OAUTH_STATE_COOKIE}={STATE}; {OAUTH_PKCE_COOKIE}={VERIFIER}"
        },
    )
    assert response.status_code == (303 if authorized else 403)
    assert cleanups == ([1] if authorized else [])


def test_duplicate_session_cookie_is_rejected_without_exchange() -> None:
    application, oauth, _ = app()
    cookies = (
        f"{OAUTH_STATE_COOKIE}={STATE}; {OAUTH_PKCE_COOKIE}={VERIFIER}; "
        f"{SESSION_COOKIE}=one; {SESSION_COOKIE}=two"
    )
    response = web_client(application).get(
        f"/auth/github/callback?code={CODE}&state={STATE}",
        headers={"cookie": cookies},
    )
    assert response.status_code == 400 and oauth.resolve_calls == []


def test_root_redirects_without_rendering_dynamic_data() -> None:
    application, _, _ = app()
    client = web_client(application)
    anonymous = client.get("/", follow_redirects=False)
    valid = client.get(
        "/",
        headers={"cookie": f"{SESSION_COOKIE}=valid-session"},
        follow_redirects=False,
    )
    duplicate = client.get(
        "/",
        headers={"cookie": f"{SESSION_COOKIE}=valid-session; {SESSION_COOKIE}=second"},
        follow_redirects=False,
    )
    assert anonymous.headers["location"] == "/login"
    assert valid.headers["location"] == "/repositories"
    assert duplicate.headers["location"] == "/login"


def test_browser_composition_does_not_wrap_or_alter_webhook_ingress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ingress = RecordingIngress([])

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError(
            "webhook must not reach operator security or manual refresh"
        )

    monkeypatch.setattr(FakeAuthenticator, "authenticate", forbidden)
    monkeypatch.setattr(ManualRefreshService, "refresh", forbidden)
    monkeypatch.setattr(FakeSurfaceReader, "get_repository", forbidden)
    monkeypatch.setattr(
        "github_steward.adapters.web.operator_surface.protected_form", forbidden
    )
    monkeypatch.setattr(
        "github_steward.adapters.web.operator_auth.protected_form", forbidden
    )
    application, _, _ = app(
        ingress=ingress,
        surface_reader=FakeSurfaceReader(),
        manual_refresh=cast(ManualRefreshService, object()),
    )
    body = b'{"synthetic":true}'
    signature = hmac.new(b"synthetic-webhook-secret", body, hashlib.sha256).hexdigest()
    response = web_client(application).post(
        "/webhooks/github",
        content=body,
        headers={
            "x-github-delivery": "01234567-89ab-cdef-0123-456789abcdef",
            "x-github-event": "ping",
            "x-hub-signature-256": f"sha256={signature}",
        },
    )
    assert response.status_code == 202
    assert ingress.calls[0][1] == body
    assert "content-security-policy" not in response.headers


def test_webhook_is_accepted_while_logins_occupy_every_login_thread() -> None:
    entered, release = Event(), Event()

    class SlowOAuthLogin(FakeOAuthLogin):
        def start(self) -> OAuthStartResult:
            entered.set()
            release.wait(timeout=10)
            return super().start()

    ingress = RecordingIngress([])
    application, _, _ = app(SlowOAuthLogin(), ingress=ingress)
    body = b'{"synthetic":true}'
    signature = hmac.new(b"synthetic-webhook-secret", body, hashlib.sha256).hexdigest()

    async def execute() -> tuple[int, int]:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(application),
            base_url="https://operator.example",
        ) as client:
            login = asyncio.create_task(client.get("/auth/github/start"))
            try:
                while not entered.is_set():
                    await asyncio.sleep(0.01)
                delivered = await asyncio.wait_for(
                    client.post(
                        "/webhooks/github",
                        content=body,
                        headers={
                            "x-github-delivery": "01234567-89ab-cdef-0123-456789abcdef",
                            "x-github-event": "ping",
                            "x-hub-signature-256": f"sha256={signature}",
                        },
                    ),
                    timeout=3,
                )
            finally:
                release.set()
                started = await login
            return delivered.status_code, started.status_code

    assert run_asgi(execute()) == (202, 303)
    assert len(ingress.calls) == 1


def test_failure_paths_do_not_log_or_render_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    leaked = "synthetic-secret-that-must-not-escape"
    oauth = FakeOAuthLogin()
    oauth.callback_failure = OAuthFailure.TRANSPORT_FAILED
    application, _, _ = app(oauth)
    response = web_client(application).get(
        f"/auth/github/callback?code={leaked}&state={STATE}",
        headers={
            "cookie": (f"{OAUTH_STATE_COOKIE}={STATE}; {OAUTH_PKCE_COOKIE}={VERIFIER}")
        },
    )
    output = response.text + repr(response.headers) + caplog.text
    assert leaked not in output
    assert VERIFIER not in output


def _operator_cookie(*, csrf: str = "valid-csrf") -> dict[str, str]:
    return {"cookie": f"{SESSION_COOKIE}=valid-session; {CSRF_COOKIE}={csrf}"}


def test_operator_surface_authentication_headers_and_safe_local_views() -> None:
    reader = FakeSurfaceReader()
    application, _, _ = app(surface_reader=reader)
    client = web_client(application)

    anonymous = client.get("/repositories")
    assert anonymous.status_code == 303
    assert anonymous.headers["location"] == "/login"

    response = client.get("/repositories", headers=_operator_cookie())
    assert response.status_code == 200
    assert "Authorized repositories" in response.text
    assert "REFRESH_PENDING" in response.text
    assert "<script>" not in response.text
    assert "&lt;script&gt;" in response.text
    assert_browser_headers(response)

    detail = client.get("/repositories/101", headers=_operator_cookie())
    assert detail.status_code == 200
    assert "AUTHORIZED_READ, version 7" in detail.text
    assert "/repositories/101/pulls" in detail.text


def test_operator_pull_pages_present_persisted_truth_freshness_and_overlays() -> None:
    application, _, _ = app(surface_reader=FakeSurfaceReader())
    client = web_client(application)
    headers = _operator_cookie()

    listing = client.get("/repositories/101/pulls?page=1&page_size=2", headers=headers)
    assert listing.status_code == 200
    assert "Not assessed yet" in listing.text
    assert "CURRENT_FRESH" in listing.text
    assert "REFRESH_PROCESSING" in listing.text
    assert "Next" in listing.text

    ready = client.get("/repositories/101/pulls/2", headers=headers)
    assert ready.status_code == 200
    assert "Ready for human review" in ready.text
    assert "does not mean merge ready, approved, correct, secure" in ready.text
    assert "CURRENT_FRESH" in ready.text
    assert "REFRESH_PROCESSING" in ready.text

    superseded = client.get("/repositories/101/pulls/3", headers=headers)
    assert superseded.status_code == 200
    assert "SUPERSEDED_HEAD" in superseded.text
    assert "Previous assessment" in superseded.text

    stale = client.get("/repositories/101/pulls/4", headers=headers)
    assert stale.status_code == 200
    assert "CURRENT_STALE" in stale.text
    assert "INDETERMINATE" in stale.text
    assert "EVIDENCE_&lt;script&gt;&amp;&#34;&#39;javascript:" in stale.text
    assert "<script>" not in stale.text
    assert "profile&amp;" in stale.text


@pytest.mark.parametrize(
    "target",
    [
        "/repositories/999",
        "/repositories/999/pulls",
        "/repositories/101/pulls/999",
        "/repositories/999/pulls/2",
    ],
)
def test_operator_surface_idor_targets_share_404(target: str) -> None:
    application, _, _ = app(surface_reader=FakeSurfaceReader())
    response = web_client(application).get(target, headers=_operator_cookie())
    assert response.status_code == 404
    assert response.text == "Not found"


@pytest.mark.parametrize("error", [ValueError, RuntimeError, KeyError])
@pytest.mark.parametrize(
    ("target", "reading"),
    [
        ("/repositories", "list_repositories"),
        ("/repositories/101", "get_repository"),
        ("/repositories/101/pulls", "list_pull_requests"),
        ("/repositories/101/pulls/2", "get_pull_request"),
    ],
)
def test_unreadable_data_is_an_error_and_not_missing(
    monkeypatch: pytest.MonkeyPatch, target: str, reading: str, error: type[Exception]
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise error("synthetic-detail")

    monkeypatch.setattr(FakeSurfaceReader, reading, fail)
    application, _, _ = app(surface_reader=FakeSurfaceReader())
    response = web_client(application).get(target, headers=_operator_cookie())
    assert response.status_code == 503 and response.content == b""


@pytest.mark.parametrize(
    "target", ["/repositories/0", "/repositories/00/pulls", "/repositories/101/pulls/0"]
)
def test_number_zero_is_not_found(target: str) -> None:
    application, _, _ = app(surface_reader=FakeSurfaceReader())
    response = web_client(application).get(target, headers=_operator_cookie())
    assert response.status_code == 404


@pytest.mark.parametrize("digits", [19, 4_300, 4_301, 20_000])
@pytest.mark.parametrize(
    "target",
    ["/repositories/{}", "/repositories/{}/pulls", "/repositories/101/pulls/{}"],
)
def test_overlong_path_numbers_are_not_found_without_login(
    target: str, digits: int
) -> None:
    application, _, _ = app(surface_reader=FakeSurfaceReader())
    response = web_client(application).get(target.format("9" * digits))
    assert response.status_code == 404


def test_longest_accepted_path_number_reaches_the_login_check() -> None:
    application, _, _ = app(surface_reader=FakeSurfaceReader())
    response = web_client(application).get(f"/repositories/{'9' * 18}")
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_repository_authority_is_rechecked_and_csrf_is_required_each_get() -> None:
    reader = FakeSurfaceReader()
    application, _, _ = app(surface_reader=reader)
    client = web_client(application)
    assert (
        client.get("/repositories/101", headers=_operator_cookie()).status_code == 200
    )

    reader.visible = False
    listing = client.get("/repositories", headers=_operator_cookie())
    detail = client.get("/repositories/101", headers=_operator_cookie())
    pull = client.get("/repositories/101/pulls/2", headers=_operator_cookie())
    assert "No authorized repositories" in listing.text
    assert detail.status_code == pull.status_code == 404

    assert (
        client.get(
            "/repositories",
            headers={"cookie": f"{SESSION_COOKIE}=valid-session"},
        ).status_code
        == 403
    )
    assert (
        client.get("/repositories", headers=_operator_cookie(csrf="wrong")).status_code
        == 403
    )


@pytest.mark.parametrize(
    "query",
    ["?page=0", "?page=x", "?page=1&page=2", "?page_size=101", "?page_size=0"],
)
def test_pull_pagination_rejects_unbounded_or_ambiguous_values(query: str) -> None:
    application, _, _ = app(surface_reader=FakeSurfaceReader())
    response = web_client(application).get(
        f"/repositories/101/pulls{query}", headers=_operator_cookie()
    )
    assert response.status_code == 400


def test_operator_jinja_environment_is_strict_and_autoescaping() -> None:
    environment = jinja_environment()
    assert environment.from_string("{{ value }}").render(value="<script>") == (
        "&lt;script&gt;"
    )
    with pytest.raises(UndefinedError):
        environment.from_string("{{ missing }}").render()


def test_operator_freshness_delegates_to_gs_i4_evaluator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[datetime, datetime]] = []

    def existing(sealed: datetime, evaluated: datetime) -> FreshnessResult:
        calls.append((sealed, evaluated))
        return FreshnessResult.STALE

    monkeypatch.setattr(
        "github_steward.application.operator_surface.evaluate_freshness", existing
    )
    assessment = FakeSurfaceReader._assessment("a" * 40, NOW)
    assert (
        project_freshness(assessment, "a" * 40, NOW)
        is AssessmentFreshness.CURRENT_STALE
    )
    assert calls == [(NOW, NOW)]
    calls.clear()
    assert (
        project_freshness(assessment, "b" * 40, NOW)
        is AssessmentFreshness.SUPERSEDED_HEAD
    )
    assert calls == []


@pytest.mark.parametrize("freshness", list(AssessmentFreshness))
@pytest.mark.parametrize(
    "refresh", [RefreshProgress(), RefreshProgress(2, 1), RefreshProgress(2, 1, True)]
)
@pytest.mark.parametrize("verdict", ["READY_FOR_HUMAN_REVIEW", "INDETERMINATE"])
def test_freshness_truth_is_independent_of_refresh_and_historical_verdict(
    freshness: AssessmentFreshness, refresh: RefreshProgress, verdict: str
) -> None:
    reader = FakeSurfaceReader()
    assessment = (
        None
        if freshness is AssessmentFreshness.NO_ASSESSMENT
        else reader._assessment(
            "b" * 40 if freshness is AssessmentFreshness.SUPERSEDED_HEAD else "a" * 40,
            NOW
            - timedelta(
                minutes=11 if freshness is AssessmentFreshness.CURRENT_STALE else 1
            ),
            verdict=verdict,
        )
    )
    reader.pulls = (
        replace(
            reader.pulls[0], head_sha="a" * 40, assessment=assessment, refresh=refresh
        ),
    )
    application, _, _ = app(surface_reader=reader)
    response = web_client(application).get(
        "/repositories/101/pulls/1", headers=_operator_cookie()
    )
    assert response.status_code == 200
    assert f"<dd>{freshness.value}</dd>" in response.text
    expected_overlay = (
        "REFRESH_PROCESSING"
        if refresh.processing
        else "REFRESH_PENDING"
        if refresh.requested_generation > refresh.settled_generation
        else "REFRESH_NONE"
    )
    assert f"<dd>{expected_overlay}</dd>" in response.text
    if freshness is AssessmentFreshness.SUPERSEDED_HEAD:
        assert "<h2>Previous assessment</h2>" in response.text
        assert "Current-head assessment" not in response.text
        assert "CURRENT_FRESH" not in response.text
    elif freshness is AssessmentFreshness.NO_ASSESSMENT:
        assert "Not assessed yet" in response.text and verdict not in response.text
    else:
        assert "<h2>Current-head assessment</h2>" in response.text


@pytest.mark.parametrize(
    "case",
    [
        "missing_signature",
        "wrong_signature",
        "unsigned_malformed",
        "signed_malformed",
        "oversized",
    ],
)
def test_integrated_webhook_authenticates_before_real_parser_without_browser_dependencies(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from collections.abc import Mapping

    from tests.unit.application.test_webhook_ingress import (
        _AuthorizationRepository,
        _DeliveryRepository,
        _service,
        _UnitOfWork,
    )

    from github_steward.adapters.web import github_webhook
    from github_steward.application import webhook_ingress
    from github_steward.domain.webhook import DeliveryClassification, parse_payload

    order: list[str] = []
    original_verify = github_webhook.verify_hmac_sha256
    original_parse = parse_payload

    def verify(*, secret: bytes, raw_body: bytes, supplied_signature: bytes) -> bool:
        order.append("hmac")
        return original_verify(
            secret=secret, raw_body=raw_body, supplied_signature=supplied_signature
        )

    def parse(raw_body: bytes) -> Mapping[str, object]:
        order.append("parse")
        assert raw_body == body
        return original_parse(raw_body)

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail(
            "webhook reached browser security, projection, templates or refresh"
        )

    monkeypatch.setattr(github_webhook, "verify_hmac_sha256", verify)
    monkeypatch.setattr(webhook_ingress, "parse_payload", parse)
    monkeypatch.setattr(FakeAuthenticator, "authenticate", forbidden)
    monkeypatch.setattr(FakeOperatorLogin, "login", forbidden)
    monkeypatch.setattr(ManualRefreshService, "refresh", forbidden)
    monkeypatch.setattr(OperatorSurfaceService, "repositories", forbidden)
    monkeypatch.setattr("jinja2.Environment.get_template", forbidden)
    deliveries = _DeliveryRepository()
    unit = _UnitOfWork(deliveries, _AuthorizationRepository(None))
    application, _, _ = app(ingress=_service(unit), surface_reader=FakeSurfaceReader())
    body = b"{" if "malformed" in case else b'{"zen":"synthetic"}'
    if case == "oversized":
        body = b"x" * (github_webhook.DEFAULT_MAX_BODY_BYTES + 1)
    signature = hmac.new(b"synthetic-webhook-secret", body, hashlib.sha256).hexdigest()
    headers = {
        "x-github-delivery": "01234567-89ab-cdef-0123-456789abcdef",
        "x-github-event": "ping",
        "x-hub-signature-256": f"sha256={signature}",
    }
    if case in {"missing_signature", "unsigned_malformed"}:
        del headers["x-hub-signature-256"]
    elif case == "wrong_signature":
        headers["x-hub-signature-256"] = "sha256=" + "0" * 64
    response = web_client(application).post(
        "/webhooks/github", content=body, headers=headers
    )
    assert response.status_code == (
        202 if case == "signed_malformed" else 413 if case == "oversized" else 403
    )
    assert "content-security-policy" not in response.headers
    if case == "signed_malformed":
        assert order == ["hmac", "parse"]
        assert (
            deliveries.deliveries[0].classification
            is DeliveryClassification.SIGNED_SCHEMA_INVALID
        )
        assert unit.commits == 1 and deliveries.works == []
    else:
        assert order == (["hmac"] if case == "wrong_signature" else [])
        assert deliveries.deliveries == [] and unit.commits == 0
