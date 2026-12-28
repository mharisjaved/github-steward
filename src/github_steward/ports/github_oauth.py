"""Operator-only OAuth boundary; credentials never leave identity resolution."""

from dataclasses import dataclass
from enum import StrEnum
from typing import NoReturn, Protocol

from github_steward.domain.operator_identity import positive_id


class OAuthSecret:
    """Request-local input, deliberately incompatible with installation tokens."""

    __slots__ = ("__value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError("OAuth secret must be a non-empty string")
        self.__value = value

    def __repr__(self) -> str:
        return "<redacted OAuth secret>"

    def __str__(self) -> str:
        return "<redacted OAuth secret>"

    def __reduce__(self) -> NoReturn:
        raise TypeError("OAuth secrets cannot be serialized")

    def reveal(self) -> str:
        """Explicit extraction only at crypto or OAuth wire/cookie boundaries."""
        return self.__value


class OAuthFailure(StrEnum):
    INVALID_TRANSACTION = "invalid_oauth_transaction"
    CAPACITY_EXHAUSTED = "oauth_transaction_capacity_exhausted"
    TRANSPORT_BUSY = "oauth_transport_busy"
    TRANSPORT_FAILED = "oauth_transport_failed"
    RESPONSE_REJECTED = "oauth_response_rejected"
    PERSISTENCE_FAILED = "oauth_persistence_failed"


class OAuthError(Exception):
    def __init__(self, outcome: OAuthFailure) -> None:
        self.outcome = (
            outcome
            if isinstance(outcome, OAuthFailure)
            else OAuthFailure.TRANSPORT_FAILED
        )
        super().__init__(self.outcome.value)


@dataclass(frozen=True, slots=True)
class VerifiedGitHubUserIdentity:
    """Only the numeric ID is authority; login is bounded display metadata."""

    github_user_id: int
    login_snapshot: str

    def __post_init__(self) -> None:
        positive_id(self.github_user_id)
        if (
            not isinstance(self.login_snapshot, str)
            or not 1 <= len(self.login_snapshot) <= 39
            or not self.login_snapshot.isascii()
            or any(not (c.isalnum() or c in "-_") for c in self.login_snapshot)
        ):
            raise ValueError("GitHub login snapshot is invalid")


class GitHubOAuthTransport(Protocol):
    def exchange_and_resolve(
        self, *, code: OAuthSecret, verifier: OAuthSecret
    ) -> VerifiedGitHubUserIdentity:
        """Exchange code, then GET /user, disposing tokens inside this operation.

        Deliberately indivisible: no token handle or arbitrary request API crosses
        the port. Implementations must bound admission without an unbounded queue.
        """
        ...
