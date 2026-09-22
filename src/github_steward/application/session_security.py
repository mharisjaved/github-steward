"""Request-local browser secrets and one-way session persistence values."""

import base64
import hashlib
import secrets
from typing import NoReturn


class BrowserSecret:
    """A non-serializable raw browser credential with redacted display."""

    __slots__ = ("__value",)

    def __init__(self, value: str) -> None:
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 1024
            or not value.isascii()
        ):
            raise ValueError("browser secret is invalid")
        self.__value = value

    def __repr__(self) -> str:
        return "<redacted browser secret>"

    def __str__(self) -> str:
        return "<redacted browser secret>"

    def __reduce__(self) -> NoReturn:
        raise TypeError("browser secrets cannot be serialized")

    def reveal(self) -> str:
        """Extract only at cookie, hashing, or request-boundary code."""
        return self.__value


def generate_browser_secret() -> BrowserSecret:
    """Generate 256 random bits encoded without padding."""

    return BrowserSecret(
        base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    )


def browser_secret_digest(value: BrowserSecret) -> str:
    """Return the sole representation permitted in durable storage."""

    if not isinstance(value, BrowserSecret):
        raise ValueError("browser secret is invalid")
    return hashlib.sha256(value.reveal().encode("ascii")).hexdigest()
