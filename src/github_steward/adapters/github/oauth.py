"""Two fixed OAuth requests; no user token escapes this request-local boundary."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from threading import BoundedSemaphore
from typing import Final
from urllib.parse import parse_qs, urlsplit

import httpx

from github_steward.ports.github_oauth import (
    OAuthError,
    OAuthFailure,
    OAuthSecret,
    VerifiedGitHubUserIdentity,
)

TOKEN_ENDPOINT: Final = "https://github.com/login/oauth/access_token"
IDENTITY_ENDPOINT: Final = "https://api.github.com/user"
TOKEN_RESPONSE_LIMIT: Final = 65536
IDENTITY_RESPONSE_LIMIT: Final = 262144
API_VERSION: Final = "2026-03-10"
_FORM_FIELDS: Final = {
    "client_id",
    "client_secret",
    "code",
    "redirect_uri",
    "code_verifier",
}


@dataclass(frozen=True, slots=True)
class GitHubOAuthConfiguration:
    client_id: str
    client_secret: OAuthSecret
    redirect_uri: str
    maximum_concurrent_operations: int = 8

    def __post_init__(self) -> None:
        uri = urlsplit(self.redirect_uri)
        if (
            not self.client_id
            or not isinstance(self.client_secret, OAuthSecret)
            or uri.scheme != "https"
            or not uri.netloc
            or uri.username is not None
            or uri.password is not None
            or uri.query
            or uri.fragment
            or type(self.maximum_concurrent_operations) is not int
            or self.maximum_concurrent_operations < 1
        ):
            raise ValueError("invalid GitHub OAuth configuration")


def _reject() -> None:
    raise OAuthError(OAuthFailure.RESPONSE_REJECTED)


class _OAuthPolicyTransport(httpx.BaseTransport):
    """Check the final request before delegation, including exact form inventory."""

    def __init__(
        self, underlying: httpx.BaseTransport, configuration: GitHubOAuthConfiguration
    ) -> None:
        self._underlying = underlying
        self._configuration = configuration

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url)
        if (request.method, endpoint) == ("POST", TOKEN_ENDPOINT):
            form = parse_qs(request.read().decode("ascii"), keep_blank_values=True)
            if (
                set(form) != _FORM_FIELDS
                or any(len(v) != 1 or not v[0] for v in form.values())
                or form["redirect_uri"] != [self._configuration.redirect_uri]
                or form["client_id"] != [self._configuration.client_id]
                or "authorization" in request.headers
                or request.headers.get("content-type")
                != "application/x-www-form-urlencoded"
                or request.headers.get("accept") != "application/json"
            ):
                _reject()
        elif (request.method, endpoint) == ("GET", IDENTITY_ENDPOINT):
            if (
                request.read()
                or not request.headers.get("authorization", "").startswith("Bearer ")
                or request.headers.get("accept") != "application/vnd.github+json"
                or request.headers.get("x-github-api-version") != API_VERSION
            ):
                _reject()
        else:
            _reject()
        if (
            request.headers.get("host") != request.url.host
            or "cookie" in request.headers
            or "proxy-authorization" in request.headers
        ):
            _reject()
        return self._underlying.handle_request(request)

    def close(self) -> None:
        self._underlying.close()


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _reject()
        result[key] = value
    return result


def _constant(value: str) -> None:
    _reject()


def _json_object(raw: bytes) -> dict[str, object]:
    value: object = json.loads(
        raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant
    )
    if not isinstance(value, dict):
        raise OAuthError(OAuthFailure.RESPONSE_REJECTED)
    return value


def _access_token(payload: dict[str, object]) -> str:
    # No token response DTO: refresh credentials and every unrelated field die
    # in this stack frame. The opaque access token stays inside the adapter.
    payload.pop("refresh_token", None)
    token, kind = payload.get("access_token"), payload.get("token_type")
    if (
        "error" in payload
        or not isinstance(token, str)
        or not token
        or not isinstance(kind, str)
        or kind.casefold() != "bearer"
    ):
        raise OAuthError(OAuthFailure.RESPONSE_REJECTED)
    # HTTP header safety, not a token prefix/length/expiry assumption.
    if any(ord(c) < 0x21 or ord(c) > 0x7E for c in token):
        raise OAuthError(OAuthFailure.RESPONSE_REJECTED)
    return token


class GitHubOAuthHttpAdapter:
    """Share one instance per application process to share the admission bound.

    Admission is immediate (zero queued waiters). A permit covers both requests.
    Each request owns a fresh client, so response cookies and user credentials
    cannot be retained on a shared client or reused on a later operation.
    Python does not promise secure memory zeroization; disposal means no retained
    token references on this adapter, the application, or a returned object.
    """

    def __init__(
        self,
        configuration: GitHubOAuthConfiguration,
        *,
        transport_factory: Callable[[], httpx.BaseTransport] | None = None,
    ) -> None:
        self._configuration = configuration
        self._transport_factory = transport_factory
        self._permits = BoundedSemaphore(configuration.maximum_concurrent_operations)

    def exchange_and_resolve(
        self, *, code: OAuthSecret, verifier: OAuthSecret
    ) -> VerifiedGitHubUserIdentity:
        if not self._permits.acquire(blocking=False):
            raise OAuthError(OAuthFailure.TRANSPORT_BUSY)
        failure = OAuthFailure.TRANSPORT_FAILED
        try:
            return self._resolve(code=code, verifier=verifier)
        except OAuthError as exc:
            failure = exc.outcome
        except (ValueError, TypeError, UnicodeError, RecursionError):
            failure = OAuthFailure.RESPONSE_REJECTED
        except Exception:
            pass
        finally:
            self._permits.release()
        # Raise outside the handler: underlying response/request exceptions,
        # their bodies and request credentials are not chained into our output.
        raise OAuthError(failure)

    def _resolve(
        self, *, code: OAuthSecret, verifier: OAuthSecret
    ) -> VerifiedGitHubUserIdentity:
        token = _access_token(
            self._request(
                "POST",
                TOKEN_ENDPOINT,
                TOKEN_RESPONSE_LIMIT,
                headers={"Accept": "application/json"},
                form={
                    "client_id": self._configuration.client_id,
                    "client_secret": self._configuration.client_secret.reveal(),
                    "code": code.reveal(),
                    "redirect_uri": self._configuration.redirect_uri,
                    "code_verifier": verifier.reveal(),
                },
            )
        )
        try:
            payload = self._request(
                "GET",
                IDENTITY_ENDPOINT,
                IDENTITY_RESPONSE_LIMIT,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": API_VERSION,
                },
            )
        finally:
            del token
        identifier, login = payload.get("id"), payload.get("login")
        if (
            type(identifier) is not int
            or not isinstance(login, str)
            or payload.get("type") != "User"
        ):
            raise OAuthError(OAuthFailure.RESPONSE_REJECTED)
        return VerifiedGitHubUserIdentity(identifier, login)

    def _request(
        self,
        method: str,
        endpoint: str,
        limit: int,
        *,
        headers: dict[str, str],
        form: dict[str, str] | None = None,
    ) -> dict[str, object]:
        underlying = (
            self._transport_factory()
            if self._transport_factory is not None
            else httpx.HTTPTransport(trust_env=False, retries=0)
        )
        with (
            httpx.Client(
                transport=_OAuthPolicyTransport(underlying, self._configuration),
                trust_env=False,
                follow_redirects=False,
                auth=None,
                timeout=httpx.Timeout(10, connect=5),
            ) as client,
            client.stream(
                method,
                endpoint,
                headers=headers | {"Accept-Encoding": "identity"},
                data=form,
                follow_redirects=False,
            ) as response,
        ):
            if (
                response.status_code != 200
                or response.headers.get("content-encoding", "identity") != "identity"
            ):
                _reject()
            body = bytearray()
            for chunk in response.iter_raw():
                if len(body) + len(chunk) > limit:
                    _reject()
                body.extend(chunk)
            return _json_object(bytes(body))
