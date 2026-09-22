"""Minimal request-local state and RFC 7636 S256 helpers."""

import base64
import hashlib
import secrets

from github_steward.ports.github_oauth import OAuthError, OAuthFailure, OAuthSecret

ENTROPY_BYTES = 32


def generate_secret() -> OAuthSecret:
    # 32 random bytes, encoded without loss: 256 bits, 43 URL-safe characters.
    return OAuthSecret(secrets.token_urlsafe(ENTROPY_BYTES))


def secret_digest(value: OAuthSecret) -> str:
    try:
        raw = value.reveal().encode("ascii")
    except (AttributeError, UnicodeError):
        pass
    else:
        if 1 <= len(raw) <= 1024:
            return hashlib.sha256(raw).hexdigest()
    raise OAuthError(OAuthFailure.INVALID_TRANSACTION)


def pkce_challenge(verifier: OAuthSecret) -> str:
    digest = bytes.fromhex(secret_digest(verifier))
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
