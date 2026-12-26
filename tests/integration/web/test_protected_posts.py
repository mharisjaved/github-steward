"""Adversarial protected-form boundary cases, shared with PostgreSQL proofs."""

from collections.abc import Iterator
from dataclasses import fields
from typing import cast

import httpx
import pytest
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Scope
from tests.integration.web.test_operator_auth import (
    FakeOAuthLogin,
    FakeSurfaceReader,
    assert_browser_headers,
    configuration,
    cookie_headers,
    run_asgi,
    web_client,
)
from tests.integration.web.test_operator_auth import (
    app as surface_app,
)
from tests.unit.application.test_operator_sessions import (
    MemoryIdentityUnit,
    authorization,
    services,
)

from github_steward.adapters.web.browser_security import CSRF_COOKIE, SESSION_COOKIE
from github_steward.adapters.web.operator_auth import create_operator_web_app
from github_steward.adapters.web.protected_forms import (
    InvalidProtectedForm,
    OperatorFormLimits,
    bounded_form,
    csrf_form_view,
    protected_form,
    same_origin,
)
from github_steward.application.oauth_login import OAuthLoginService
from github_steward.application.operator_sessions import (
    NewOperatorSession,
    OperatorLoginService,
    OperatorSessionAuthenticator,
)
from github_steward.application.protected_posts import (
    CsrfFormView,
    ManualRefreshService,
    ProtectedOperatorPosts,
    ProtectedPostError,
    ProtectedPostFailure,
    ProtectedPostProof,
)
from github_steward.ports.github_oauth import VerifiedGitHubUserIdentity
from github_steward.ports.operator_identity import OperatorIdentityUnitOfWork

REJECTIONS = (
    "missing_form",
    "wrong_form",
    "missing_csrf_cookie",
    "wrong_cookie",
    "mismatch",
    "stored_digest",
    "foreign_origin",
    "invalid_origin",
    "origin_no_fallback",
    "foreign_referer",
    "invalid_referer",
    "missing_origin",
    "duplicate_form",
    "encoded_duplicate_form",
    "duplicate_csrf_cookie",
    "duplicate_session_cookie",
    "oversized",
    "too_many_fields",
    "multipart",
    "json",
    "text",
    "missing_content_type",
    "invalid_percent",
    "short_percent",
    "invalid_utf8",
    "raw_non_ascii",
    "bare_field",
    "empty_csrf_cookie",
    "malformed_csrf_cookie",
    "empty_form",
    "missing_session_cookie",
    "malformed_session_cookie",
    "overlong_session_cookie",
    "control_encoding",
    "malformed_referer_percent",
)


def request_case(
    case: str, created: NewOperatorSession
) -> tuple[bytes, dict[str, str]]:
    session, csrf = created.session_token.reveal(), created.csrf_token.reveal()
    body = f"csrf_token={csrf}".encode()
    headers = {
        "content-type": "application/x-www-form-urlencoded",
        "origin": "https://operator.example",
        "cookie": f"{SESSION_COOKIE}={session}; {CSRF_COOKIE}={csrf}",
    }
    if case == "missing_form":
        body = b"other=x"
    elif case in {"wrong_form", "mismatch"}:
        body = b"csrf_token=synthetic-wrong-form"
    elif case == "missing_csrf_cookie":
        headers["cookie"] = f"{SESSION_COOKIE}={session}"
    elif case in {"wrong_cookie", "empty_csrf_cookie", "malformed_csrf_cookie"}:
        value = {
            "wrong_cookie": "wrong",
            "empty_csrf_cookie": "",
            "malformed_csrf_cookie": '"quoted"',
        }[case]
        headers["cookie"] = f"{SESSION_COOKIE}={session}; {CSRF_COOKIE}={value}"
    elif case == "stored_digest":
        headers["cookie"] = f"{SESSION_COOKIE}={session}; {CSRF_COOKIE}=wrong"
        body = b"csrf_token=wrong"
    elif case in {"foreign_origin", "invalid_origin", "origin_no_fallback"}:
        headers["origin"] = "null" if case == "invalid_origin" else "https://evil.test"
        headers["referer"] = "https://operator.example/form"
    elif case in {
        "foreign_referer",
        "invalid_referer",
        "missing_origin",
        "malformed_referer_percent",
    }:
        del headers["origin"]
        if case != "missing_origin":
            headers["referer"] = (
                "not-a-url" if case == "invalid_referer" else "https://evil.test/form"
            )
        if case == "malformed_referer_percent":
            headers["referer"] = "https://operator.example/%GG"
    elif case in {"duplicate_form", "encoded_duplicate_form"}:
        body += (
            b"&csrf_token=second" if case == "duplicate_form" else b"&csrf%5Ftoken=x"
        )
    elif case == "duplicate_csrf_cookie":
        headers["cookie"] += f"; {CSRF_COOKIE}={csrf}"
    elif case == "duplicate_session_cookie":
        headers["cookie"] += f"; {SESSION_COOKIE}={session}"
    elif case == "oversized":
        body += b"&padding=" + b"x" * 4096
    elif case == "too_many_fields":
        body += b"&x=1" * 8
    elif case in {"multipart", "json", "text"}:
        headers["content-type"] = {
            "multipart": "multipart/form-data; boundary=x",
            "json": "application/json",
            "text": "text/plain",
        }[case]
    elif case == "missing_content_type":
        del headers["content-type"]
    elif case in {
        "invalid_percent",
        "short_percent",
        "invalid_utf8",
        "raw_non_ascii",
        "bare_field",
        "control_encoding",
        "empty_form",
    }:
        body = {
            "invalid_percent": b"csrf_token=%GG",
            "short_percent": b"csrf_token=%A",
            "invalid_utf8": b"csrf_token=%ff",
            "raw_non_ascii": b"csrf_token=\xff",
            "bare_field": b"csrf_token",
            "control_encoding": b"csrf_token=%00",
            "empty_form": b"csrf_token=",
        }[case]
    elif case == "missing_session_cookie":
        headers["cookie"] = f"{CSRF_COOKIE}={csrf}"
    elif case in {"malformed_session_cookie", "overlong_session_cookie"}:
        value = "bad!" if case == "malformed_session_cookie" else "s" * 1025
        headers["cookie"] = f"{SESSION_COOKIE}={value}; {CSRF_COOKIE}={csrf}"
    return body, headers


def application(
    login: OperatorLoginService,
    authenticator: OperatorSessionAuthenticator,
    posts: ProtectedOperatorPosts,
) -> ASGIApp:
    return create_operator_web_app(
        configuration=configuration(),
        oauth_login=cast(OAuthLoginService, FakeOAuthLogin()),
        operator_login=login,
        authenticator=authenticator,
        protected_posts=posts,
    )


def memory_app() -> tuple[ASGIApp, NewOperatorSession, MemoryIdentityUnit]:
    unit = MemoryIdentityUnit()
    unit.authorizations[42] = authorization()
    login, authenticator, _, clock = services(unit)
    created = login.login(VerifiedGitHubUserIdentity(42, "synthetic"))
    posts = ProtectedOperatorPosts(
        unit_of_work_factory=lambda: cast(OperatorIdentityUnitOfWork, unit), clock=clock
    )
    unit.calls.clear()
    return application(login, authenticator, posts), created, unit


@pytest.mark.parametrize("case", REJECTIONS)
def test_rejected_posts_are_generic_and_never_commit(
    case: str, caplog: pytest.LogCaptureFixture
) -> None:
    app, created, unit = memory_app()
    before = (dict(unit.sessions), dict(unit.authorizations), list(unit.events))
    body, headers = request_case(case, created)
    response = web_client(app).post("/logout", content=body, headers=headers)
    assert response.status_code == 403
    assert "location" not in response.headers
    assert response.content == b""
    assert before == (unit.sessions, unit.authorizations, unit.events)
    assert "commit" not in unit.calls and "session_touch" not in unit.calls
    if case != "stored_digest":
        assert unit.calls == []
    assert_browser_headers(response)
    output = response.text + repr(response.headers) + caplog.text
    assert created.csrf_token.reveal() not in output
    assert created.session_token.reveal() not in output


class RecordingManualRefresh:
    def __init__(self, failure: ProtectedPostFailure | None = None) -> None:
        self.calls: list[tuple[ProtectedPostProof, int, int | None]] = []
        self.failure = failure

    def refresh(
        self,
        proof: ProtectedPostProof,
        repository_id: int,
        pull_number: int | None = None,
    ) -> None:
        self.calls.append((proof, repository_id, pull_number))
        if self.failure is not None:
            raise ProtectedPostError(self.failure)


@pytest.mark.parametrize("pull", [False, True])
@pytest.mark.parametrize(
    "case", [case for case in REJECTIONS if case != "stored_digest"]
)
def test_manual_refresh_forms_reject_before_application_entry(
    case: str, pull: bool
) -> None:
    _, created, _ = memory_app()
    refresh = RecordingManualRefresh()
    app, oauth, _ = surface_app(
        surface_reader=FakeSurfaceReader(),
        manual_refresh=cast(ManualRefreshService, refresh),
    )
    body, headers = request_case(case, created)
    path = "/repositories/101/pulls/2/refresh" if pull else "/repositories/101/refresh"
    response = web_client(app).post(path, content=body, headers=headers)
    assert response.status_code == 403 and response.content == b""
    assert refresh.calls == [] and oauth.resolve_calls == []
    assert_browser_headers(response)


@pytest.mark.parametrize("pull", [False, True])
@pytest.mark.parametrize("failure", [None, *ProtectedPostFailure])
def test_manual_refresh_browser_flow_is_bounded_and_token_free(
    pull: bool, failure: ProtectedPostFailure | None
) -> None:
    refresh = RecordingManualRefresh(failure)
    app, _, _ = surface_app(
        surface_reader=FakeSurfaceReader(),
        manual_refresh=cast(ManualRefreshService, refresh),
    )
    path = "/repositories/101/pulls/2" if pull else "/repositories/101"
    headers = {"cookie": f"{SESSION_COOKIE}=valid-session; {CSRF_COOKIE}=valid-csrf"}
    client = web_client(app)
    page = client.get(path, headers=headers)
    assert page.status_code == 200
    assert f'method="POST" action="{path}/refresh"' in page.text
    assert 'name="csrf_token" value="valid-csrf"' in page.text
    assert "valid-session" not in page.text and "<script>" not in page.text
    response = client.post(
        path + "/refresh",
        content=b"csrf_token=valid-csrf",
        headers={
            **headers,
            "origin": "https://operator.example",
            "content-type": "application/x-www-form-urlencoded",
        },
    )
    assert len(refresh.calls) == 1
    proof, repository_id, pull_number = refresh.calls[0]
    assert repository_id == 101 and pull_number == (2 if pull else None)
    assert len(proof.session_digest) == len(proof.csrf_digest) == 64
    expected = {
        None: 303,
        ProtectedPostFailure.INVALID_SESSION: 401,
        ProtectedPostFailure.INVALID_CSRF: 403,
        ProtectedPostFailure.RESOURCE_NOT_FOUND: 404,
        ProtectedPostFailure.PERSISTENCE_FAILED: 503,
    }[failure]
    assert response.status_code == expected
    assert_browser_headers(response)
    if failure is None:
        assert response.headers["location"] == path
    else:
        assert "location" not in response.headers
    assert "valid-session" not in response.text + repr(response.headers)
    assert "valid-csrf" not in response.text + repr(response.headers)
    assert client.get(path + "/refresh", headers=headers).status_code == 405


def assert_cleared(response_headers: list[str]) -> None:
    assert len(response_headers) == 2
    assert {value.split("=", 1)[0] for value in response_headers} == {
        SESSION_COOKIE,
        CSRF_COOKIE,
    }
    for value in response_headers:
        lowered = value.lower()
        assert "max-age=0" in lowered and "path=/" in lowered
        assert "secure" in lowered and "httponly" in lowered
        assert "samesite=lax" in lowered and "domain=" not in lowered


@pytest.mark.parametrize("origin", ["origin", "referer", "canonical"])
def test_valid_logout_and_cookie_clearing(origin: str) -> None:
    app, created, unit = memory_app()
    body, headers = request_case("valid", created)
    if origin == "referer":
        del headers["origin"]
        headers["referer"] = "https://operator.example/form?query=1"
    elif origin == "canonical":
        headers["origin"] = "https://OPERATOR.EXAMPLE:443"
    headers["host"] = "attacker.invalid"
    headers["x-forwarded-host"] = "attacker.invalid"
    response = web_client(app).post("/logout", content=body, headers=headers)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert unit.sessions[created.session_id].revoked_at is not None
    assert unit.events[-1].event_kind.value == "LOGOUT"
    assert_cleared(cookie_headers(response))
    assert_browser_headers(response)


def origin_sent_by_browser(page: httpx.Response) -> str:
    """The Origin a browser puts on a same-origin form POST from this page.

    Fetch standard, "append a request Origin header": a page whose referrer policy
    is no-referrer posts the literal origin "null", even to its own site.
    """

    policy = page.headers["referrer-policy"]
    return "null" if policy == "no-referrer" else "https://operator.example"


def test_forms_are_accepted_with_the_origin_a_browser_derives_from_the_page() -> None:
    logout_app, created, _ = memory_app()
    refresh = RecordingManualRefresh()
    surface, _, _ = surface_app(
        surface_reader=FakeSurfaceReader(),
        manual_refresh=cast(ManualRefreshService, refresh),
    )
    cookies = f"{SESSION_COOKIE}=valid-session; {CSRF_COOKIE}=valid-csrf"
    page = web_client(surface).get("/repositories/101", headers={"cookie": cookies})
    assert page.status_code == 200
    origin = origin_sent_by_browser(page)

    refreshed = web_client(surface).post(
        "/repositories/101/refresh",
        content=b"csrf_token=valid-csrf",
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "cookie": cookies,
            "origin": origin,
        },
    )
    assert refreshed.status_code == 303 and len(refresh.calls) == 1

    body, headers = request_case("valid", created)
    headers["origin"] = origin
    signed_out = web_client(logout_app).post("/logout", content=body, headers=headers)
    assert signed_out.status_code < 400


def request(
    body: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
    chunks: Iterator[bytes] | None = None,
) -> Request:
    async def receive() -> Message:
        if chunks is not None:
            return {"type": "http.request", "body": next(chunks), "more_body": True}
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(cast(Scope, {"type": "http", "headers": headers or []}), receive)


def test_stream_limit_stops_receiving_on_overflow() -> None:
    reads: list[int] = []

    def chunks() -> Iterator[bytes]:
        for size in (2048, 2048, 1):
            reads.append(size)
            yield b"x" * size
        pytest.fail("read continued beyond the body bound")

    req = request(
        headers=[(b"content-type", b"application/x-www-form-urlencoded")],
        chunks=chunks(),
    )
    with pytest.raises(InvalidProtectedForm):
        run_asgi(bounded_form(req, OperatorFormLimits()))
    assert reads == [2048, 2048, 1]


def test_exact_body_and_field_limits_and_extensible_critical_fields() -> None:
    body = b"csrf_token=x&target=42" + b"&p=" + b"x" * (4096 - 25)
    assert len(body) == 4096
    headers = [(b"content-type", b"application/x-www-form-urlencoded; charset=UTF-8")]
    parsed = run_asgi(
        bounded_form(
            request(body, headers),
            OperatorFormLimits(),
            critical_fields=frozenset({"target"}),
        )
    )
    assert len(parsed) == 3
    eight = run_asgi(
        bounded_form(
            request(b"csrf_token=x" + b"&x=1" * 7, headers), OperatorFormLimits()
        )
    )
    assert len(eight) == 8
    for suffix in (b"&target=43", b"&x=1" * 7):
        with pytest.raises(InvalidProtectedForm):
            run_asgi(
                bounded_form(
                    request(b"csrf_token=x&target=42" + suffix, headers),
                    OperatorFormLimits(),
                    critical_fields=frozenset({"target"}),
                )
            )


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "null",
        "https://operator.example/",
        "https://operator.example?",
        "https://operator.example#",
        "https://operator.example:bad",
        "https://operator.example:0",
        "https://operator.example:444",
        "https://user@operator.example",
        "https://operator.example\\evil",
        "https://operator.example,https://operator.example",
        "https://operator.example\n",
        "http://operator.example",
        "https://operator.example.evil",
        "https://%6fperator.example",
    ],
)
def test_origin_rejects_ambiguous_values_without_referer_fallback(origin: str) -> None:
    req = request(
        headers=[
            (b"origin", origin.encode()),
            (b"referer", b"https://operator.example/form"),
        ]
    )
    with pytest.raises(InvalidProtectedForm):
        same_origin(req, "https://operator.example")


@pytest.mark.parametrize("header", ["origin", "referer", "content-type", "cookie"])
def test_duplicate_header_lines_rejected(header: str) -> None:
    _, created, _ = memory_app()
    body, values = request_case("valid", created)
    if header == "referer":
        del values["origin"]
        values["referer"] = "https://operator.example/form"
    headers = [(k.encode(), v.encode()) for k, v in values.items()]
    headers.append((header.encode(), values[header].encode()))
    with pytest.raises(InvalidProtectedForm):
        run_asgi(protected_form(request(body, headers), "https://operator.example"))


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "missing_csrf_cookie",
        "duplicate_csrf_cookie",
        "stored_digest",
        "invalid_session",
    ],
)
def test_csrf_rendering_boundary_exposes_only_validated_value(case: str) -> None:
    _, created, unit = memory_app()
    _, authenticator, _, _ = services(unit)
    _, headers = request_case(case, created)
    if case == "invalid_session":
        unit.sessions.clear()
    req = request(headers=[(b"cookie", headers["cookie"].encode())])
    view = run_asgi(csrf_form_view(req, authenticator))
    if case != "valid":
        assert view is None
    else:
        assert isinstance(view, CsrfFormView)
        assert [f.name for f in fields(view)] == ["csrf_value"]
        assert view.csrf_value == created.csrf_token.reveal()
        assert created.session_token.reveal() not in repr(view)
        assert created.csrf_token.reveal() not in repr(view)


def test_audit_failure_keeps_cookies_and_has_no_secret_output(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app, created, unit = memory_app()
    unit.fail_audit = True
    body, headers = request_case("valid", created)
    response = web_client(app).post("/logout", content=body, headers=headers)
    assert response.status_code == 503
    assert cookie_headers(response) == []
    assert unit.sessions[created.session_id].revoked_at is None
    assert "synthetic audit failure" not in response.text + caplog.text
    assert_browser_headers(response)


@pytest.mark.parametrize(
    "origin", ["https://[::1]evil", "https://[::1]:bad", "https://[::1]:"]
)
def test_malformed_ipv6_authority_rejected(origin: str) -> None:
    with pytest.raises(InvalidProtectedForm):
        same_origin(request(headers=[(b"origin", origin.encode())]), "https://[::1]")


def test_ipv6_origin_canonicalization() -> None:
    same_origin(
        request(headers=[(b"origin", b"https://[0:0:0:0:0:0:0:1]:443")]),
        "https://[::1]",
    )


@pytest.mark.parametrize("body", [b"csrf_token=%ff", b"csrf_token=synthetic%GG"])
def test_invalid_form_diagnostics_discard_raw_decoder_exception(body: bytes) -> None:
    with pytest.raises(InvalidProtectedForm) as caught:
        run_asgi(
            bounded_form(
                request(
                    body, [(b"content-type", b"application/x-www-form-urlencoded")]
                ),
                OperatorFormLimits(),
            )
        )
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert "synthetic" not in str(caught.value)


@pytest.mark.parametrize(
    "limits",
    [
        {"max_body_bytes": 0},
        {"max_body_bytes": 4097},
        {"max_fields": 0},
        {"max_fields": 9},
        {"max_fields": True},
    ],
)
def test_form_limits_cannot_exceed_security_ceiling(limits: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="invalid operator form limits"):
        OperatorFormLimits(**limits)
