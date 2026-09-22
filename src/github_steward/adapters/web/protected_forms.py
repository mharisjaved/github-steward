"""Bounded, route-local HTTP parsing for protected operator forms only."""

import ipaddress
import re
from asyncio import to_thread
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

from starlette.requests import ClientDisconnect, Request

from github_steward.adapters.web.browser_security import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    MalformedCookies,
    one_cookie,
)
from github_steward.application.operator_sessions import OperatorSessionAuthenticator
from github_steward.application.protected_posts import (
    CsrfFormView,
    ProtectedPostProof,
    csrf_proof,
    validated_csrf_view,
)
from github_steward.application.session_security import BrowserSecret


class InvalidProtectedForm(Exception):
    """Deliberately contains neither raw input nor chained decoder exceptions."""


@dataclass(frozen=True, slots=True)
class OperatorFormLimits:
    max_body_bytes: int = 4096
    max_fields: int = 8

    def __post_init__(self) -> None:
        if (
            type(self.max_body_bytes) is not int
            or not 1 <= self.max_body_bytes <= 4096
            or type(self.max_fields) is not int
            or not 1 <= self.max_fields <= 8
        ):
            raise ValueError("invalid operator form limits")


@dataclass(frozen=True, slots=True)
class ProtectedForm:
    proof: ProtectedPostProof
    fields: tuple[tuple[str, str], ...] = field(repr=False)


async def bounded_form(
    request: Request,
    limits: OperatorFormLimits,
    *,
    critical_fields: frozenset[str] = frozenset({"csrf_token"}),
) -> tuple[tuple[str, str], ...]:
    content_types = request.headers.getlist("content-type")
    if (
        len(content_types) != 1
        or re.fullmatch(
            r'application/x-www-form-urlencoded(?:\s*;\s*charset=(?:utf-8|"utf-8"))?',
            content_types[0],
            re.IGNORECASE,
        )
        is None
    ):
        raise InvalidProtectedForm
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(chunk) > limits.max_body_bytes - len(body):
                raise InvalidProtectedForm
            body.extend(chunk)
        raw = bytes(body)
        if re.search(rb"%(?![0-9a-fA-F]{2})", raw):
            raise InvalidProtectedForm
        pairs = tuple(
            parse_qsl(
                raw.decode("ascii"),
                keep_blank_values=True,
                strict_parsing=True,
                encoding="utf-8",
                errors="strict",
                max_num_fields=limits.max_fields,
                separator="&",
            )
        )
        required = critical_fields | {"csrf_token"}
        if any(sum(key == name for key, _ in pairs) != 1 for name in required):
            raise InvalidProtectedForm
        if any(
            not key or any(ord(c) < 32 or ord(c) == 127 for c in key + value)
            for key, value in pairs
        ):
            raise InvalidProtectedForm
        return pairs
    except (ValueError, UnicodeError, ClientDisconnect):
        pass
    raise InvalidProtectedForm


def _origin(value: str, *, referer: bool = False) -> tuple[str, str, int]:
    if (
        not value
        or not value.isascii()
        or any(ord(c) <= 32 or ord(c) == 127 for c in value)
        or any(c in value for c in '\\,#"<>{}|^`')
        or re.search(r"%(?![0-9a-fA-F]{2})", value)
    ):
        raise ValueError("invalid origin")
    parsed = urlsplit(value)
    host = parsed.hostname
    if (
        parsed.scheme not in {"https", "http"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or (not referer and (parsed.path or "?" in value))
        or parsed.netloc.endswith(":")
    ):
        raise ValueError("invalid origin")
    if ":" in host:
        if re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", parsed.netloc) is None:
            raise ValueError("invalid origin")
        host = str(ipaddress.IPv6Address(host))
    elif not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in host.split(".")
    ):
        raise ValueError("invalid origin")
    port = parsed.port
    if port is not None and port < 1:
        raise ValueError("invalid origin")
    return parsed.scheme, host, port or (443 if parsed.scheme == "https" else 80)


def same_origin(request: Request, public_origin: str) -> None:
    try:
        expected = _origin(public_origin.rstrip("/"))
        origins = request.headers.getlist("origin")
        if origins:
            if len(origins) != 1 or _origin(origins[0]) != expected:
                raise InvalidProtectedForm
        else:
            referers = request.headers.getlist("referer")
            if len(referers) != 1 or _origin(referers[0], referer=True) != expected:
                raise InvalidProtectedForm
        return
    except ValueError:
        pass
    raise InvalidProtectedForm


def _reject_duplicate_cookies(request: Request) -> None:
    for name in (SESSION_COOKIE, CSRF_COOKIE):
        count = sum(
            part.strip().partition("=")[0] == name
            for header in request.headers.getlist("cookie")
            for part in header.split(";")
        )
        if count > 1:
            raise InvalidProtectedForm


async def protected_form(
    request: Request,
    public_origin: str,
    *,
    limits: OperatorFormLimits | None = None,
    critical_fields: frozenset[str] = frozenset({"csrf_token"}),
) -> ProtectedForm:
    pairs = await bounded_form(
        request, limits or OperatorFormLimits(), critical_fields=critical_fields
    )
    _reject_duplicate_cookies(request)
    same_origin(request, public_origin)
    try:
        session = one_cookie(request, SESSION_COOKIE, required=True)
        csrf = one_cookie(request, CSRF_COOKIE, required=True)
        assert session is not None and csrf is not None
        form = next(value for key, value in pairs if key == "csrf_token")
        proof = csrf_proof(
            BrowserSecret(session), BrowserSecret(csrf), BrowserSecret(form)
        )
        return ProtectedForm(
            proof, tuple((k, v) for k, v in pairs if k != "csrf_token")
        )
    except (MalformedCookies, ValueError):
        pass
    raise InvalidProtectedForm


async def csrf_form_view(
    request: Request, authenticator: OperatorSessionAuthenticator
) -> CsrfFormView | None:
    try:
        _reject_duplicate_cookies(request)
        session = one_cookie(request, SESSION_COOKIE, required=True)
        csrf = one_cookie(request, CSRF_COOKIE, required=True)
        assert session is not None and csrf is not None
        return await to_thread(
            validated_csrf_view,
            authenticator,
            BrowserSecret(session),
            BrowserSecret(csrf),
        )
    except (InvalidProtectedForm, MalformedCookies, ValueError):
        return None
