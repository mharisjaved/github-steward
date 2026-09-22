"""Offline OAuth fake with counts, bounded admission and request-local fixtures."""

from collections.abc import Callable
from threading import BoundedSemaphore, Lock

from github_steward.ports.github_oauth import (
    OAuthError,
    OAuthFailure,
    OAuthSecret,
    VerifiedGitHubUserIdentity,
)


class FakeOAuthTransport:
    def __init__(
        self,
        *,
        maximum_concurrent_operations: int = 8,
        on_exchange: Callable[[], None] | None = None,
        fail_at: str | None = None,
    ) -> None:
        self.exchange_calls = 0
        self.user_calls = 0
        self.active = 0
        self.maximum_active = 0
        self._permits = BoundedSemaphore(maximum_concurrent_operations)
        self._lock = Lock()
        self._on_exchange = on_exchange
        self._fail_at = fail_at

    def exchange_and_resolve(
        self, *, code: OAuthSecret, verifier: OAuthSecret
    ) -> VerifiedGitHubUserIdentity:
        if not self._permits.acquire(blocking=False):
            raise OAuthError(OAuthFailure.TRANSPORT_BUSY)
        with self._lock:
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
            self.exchange_calls += 1
        try:
            if self._on_exchange is not None:
                self._on_exchange()
            if self._fail_at == "exchange":
                raise OAuthError(OAuthFailure.TRANSPORT_FAILED)
            transient = OAuthSecret("synthetic-access-token")
            with self._lock:
                self.user_calls += 1
            del transient
            if self._fail_at == "user":
                raise OAuthError(OAuthFailure.RESPONSE_REJECTED)
            return VerifiedGitHubUserIdentity(42, "synthetic-login")
        finally:
            with self._lock:
                self.active -= 1
            self._permits.release()
