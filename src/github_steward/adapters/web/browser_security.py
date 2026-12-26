"""Configured browser authority, strict parsing, cookies, and response policy."""

from dataclasses import dataclass, field
from typing import Final, cast
from urllib.parse import parse_qsl, urlsplit

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Scope

from github_steward.adapters.github.oauth import GitHubOAuthConfiguration
from github_steward.application.operator_sessions import OperatorSessionPolicy

OAUTH_STATE_COOKIE: Final = "__Host-gs-oauth-state"
OAUTH_PKCE_COOKIE: Final = "__Host-gs-oauth-pkce"
SESSION_COOKIE: Final = "__Host-gs-session"
CSRF_COOKIE: Final = "__Host-gs-csrf"

_CSP: Final = (
    "default-src 'none'; style-src 'self'; img-src 'self' data:; "
    "script-src 'none'; connect-src 'self'; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'none';"
)
_BROWSER_HEADERS: Final = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": _CSP,
    # Not no-referrer: browsers would then post forms with "Origin: null", which
    # the protected forms refuse. Other sites still receive no referrer.
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": (
        "accelerometer=(), camera=(), geolocation=(), gyroscope=(), "
        "magnetometer=(), microphone=(), payment=(), usb=()"
    ),
}
_HEX = frozenset(b"0123456789abcdefABCDEF")
_COOKIE_CHARS = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)


@dataclass(frozen=True, slots=True)
class OAuthCallbackLimits:
    maximum_query_bytes: int = 4096
    maximum_code_length: int = 1024
    maximum_state_length: int = 1024

    def __post_init__(self) -> None:
        values = (
            self.maximum_query_bytes,
            self.maximum_code_length,
            self.maximum_state_length,
        )
        if any(type(value) is not int or not 1 <= value <= 65536 for value in values):
            raise ValueError("invalid OAuth callback limits")


@dataclass(frozen=True, slots=True)
class OperatorWebConfiguration:
    """Configured authorities; GitHub client credentials remain adapter-owned."""

    public_origin: str
    oauth_callback_url: str
    github_oauth: GitHubOAuthConfiguration
    session: OperatorSessionPolicy = field(default_factory=OperatorSessionPolicy)
    oauth_cookie_max_age_seconds: int = 600
    callback_limits: OAuthCallbackLimits = field(default_factory=OAuthCallbackLimits)

    def __post_init__(self) -> None:
        origin = urlsplit(self.public_origin)
        callback = urlsplit(self.oauth_callback_url)
        if (
            origin.scheme != "https"
            or not origin.netloc
            or origin.username is not None
            or origin.password is not None
            or origin.path not in ("", "/")
            or origin.query
            or origin.fragment
            or callback.scheme != origin.scheme
            or callback.netloc != origin.netloc
            or callback.path != "/auth/github/callback"
            or callback.query
            or callback.fragment
            or self.github_oauth.redirect_uri != self.oauth_callback_url
            or type(self.oauth_cookie_max_age_seconds) is not int
            or not 1 <= self.oauth_cookie_max_age_seconds <= 600
        ):
            raise ValueError("invalid operator web configuration")

    @property
    def github_oauth_client_id(self) -> str:
        return self.github_oauth.client_id


class MalformedCallback(Exception):
    pass


class MalformedCookies(Exception):
    pass


def secure_response(response: Response) -> Response:
    response.headers.update(_BROWSER_HEADERS)
    return response


def set_host_cookie(
    response: Response,
    name: str,
    value: str,
    *,
    max_age: int,
) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def clear_oauth_cookies(response: Response) -> Response:
    for name in (OAUTH_STATE_COOKIE, OAUTH_PKCE_COOKIE):
        set_host_cookie(response, name, "", max_age=0)
    return response


def clear_session_cookies(response: Response) -> Response:
    for name in (SESSION_COOKIE, CSRF_COOKIE):
        set_host_cookie(response, name, "", max_age=0)
    return response


def _cookie_values(request: Request, name: str) -> tuple[str, ...]:
    target = name.encode("ascii")
    found: list[str] = []
    headers = cast(list[tuple[bytes, bytes]], request.scope["headers"])
    for key, raw in headers:
        if key.lower() != b"cookie":
            continue
        for part in raw.split(b";"):
            item = part.strip()
            cookie_name, separator, value = item.partition(b"=")
            if cookie_name == target:
                if (
                    not separator
                    or not value
                    or len(value) > 1024
                    or any(character not in _COOKIE_CHARS for character in value)
                ):
                    raise MalformedCookies
                try:
                    found.append(value.decode("ascii"))
                except UnicodeDecodeError as exc:
                    raise MalformedCookies from exc
    return tuple(found)


def one_cookie(request: Request, name: str, *, required: bool) -> str | None:
    values = _cookie_values(request, name)
    if len(values) > 1 or (required and len(values) != 1):
        raise MalformedCookies
    return values[0] if values else None


def strict_callback_query(scope: Scope, limits: OAuthCallbackLimits) -> tuple[str, str]:
    raw = cast(bytes, scope["query_string"])
    if len(raw) > limits.maximum_query_bytes:
        raise MalformedCallback
    for index, character in enumerate(raw):
        if character == ord("%") and (
            index + 2 >= len(raw)
            or raw[index + 1] not in _HEX
            or raw[index + 2] not in _HEX
        ):
            raise MalformedCallback
    try:
        text = raw.decode("ascii")
        pairs = parse_qsl(
            text,
            keep_blank_values=True,
            strict_parsing=True,
            encoding="utf-8",
            errors="strict",
            separator="&",
        )
    except (UnicodeError, ValueError) as exc:
        raise MalformedCallback from exc
    codes = [value for key, value in pairs if key == "code"]
    states = [value for key, value in pairs if key == "state"]
    if (
        len(codes) != 1
        or len(states) != 1
        or not codes[0]
        or not states[0]
        or len(codes[0]) > limits.maximum_code_length
        or len(states[0]) > limits.maximum_state_length
        or not codes[0].isascii()
        or not states[0].isascii()
    ):
        raise MalformedCallback
    return codes[0], states[0]
