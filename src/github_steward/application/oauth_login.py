"""Durable OAuth transactions, independent of the future browser composition."""

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from github_steward.application.oauth_security import (
    generate_secret,
    pkce_challenge,
    secret_digest,
)
from github_steward.domain.operator_identity import (
    OAuthLoginTransactionV1,
    OAuthTransactionStatus,
)
from github_steward.ports.clock import Clock
from github_steward.ports.github_oauth import (
    GitHubOAuthTransport,
    OAuthError,
    OAuthFailure,
    OAuthSecret,
    VerifiedGitHubUserIdentity,
)
from github_steward.ports.operator_identity import OperatorIdentityUnitOfWork


@dataclass(frozen=True, slots=True)
class OAuthTransactionPolicy:
    ttl_seconds: int = 600
    maximum_pending: int = 1024
    cleanup_batch_size: int = 256
    consumed_retention_seconds: int = 3600

    def __post_init__(self) -> None:
        values = (
            self.ttl_seconds,
            self.maximum_pending,
            self.cleanup_batch_size,
            self.consumed_retention_seconds,
        )
        if (
            any(type(v) is not int or v < 1 for v in values)
            or self.ttl_seconds > 600
            or self.cleanup_batch_size > 1000
        ):
            raise ValueError("invalid OAuth transaction policy")


@dataclass(frozen=True, slots=True)
class OAuthStartResult:
    state: OAuthSecret
    verifier: OAuthSecret
    challenge: str
    code_challenge_method: str = "S256"


class OAuthLoginService:
    def __init__(
        self,
        *,
        unit_of_work_factory: Callable[[], OperatorIdentityUnitOfWork],
        clock: Clock,
        transport: GitHubOAuthTransport,
        policy: OAuthTransactionPolicy | None = None,
    ) -> None:
        self._factory = unit_of_work_factory
        self._clock = clock
        self._transport = transport
        self._policy = policy if policy is not None else OAuthTransactionPolicy()

    def start(self) -> OAuthStartResult:
        state, verifier = generate_secret(), generate_secret()
        result = OAuthStartResult(state, verifier, pkce_challenge(verifier))
        failure = OAuthFailure.PERSISTENCE_FAILED
        try:
            with self._factory() as unit:
                repository = unit.oauth_transactions
                repository.serialize_capacity()
                # Read server time after waiting for the serialization guard.
                now = self._clock.now()
                repository.cleanup(
                    now=now,
                    limit=self._policy.cleanup_batch_size,
                    consumed_retention_seconds=self._policy.consumed_retention_seconds,
                )
                excess = (
                    repository.count_pending(now=now) - self._policy.maximum_pending + 1
                )
                # Anyone can start a login, so refusing at capacity would let
                # abandoned starts block every operator. Drop the oldest instead.
                if excess > 0 and excess > repository.evict_oldest_pending(
                    now=now, limit=min(excess, self._policy.cleanup_batch_size)
                ):
                    unit.commit()  # Retain bounded cleanup even at capacity.
                    raise OAuthError(OAuthFailure.CAPACITY_EXHAUSTED)
                repository.insert(
                    OAuthLoginTransactionV1(
                        uuid4(),
                        secret_digest(state),
                        secret_digest(verifier),
                        OAuthTransactionStatus.PENDING,
                        now,
                        now + timedelta(seconds=self._policy.ttl_seconds),
                    )
                )
                unit.commit()
            return result
        except OAuthError as exc:
            failure = exc.outcome
        except Exception:
            pass
        # No driver exception chain or parameter text crosses our boundary.
        raise OAuthError(failure)

    def consume(self, *, state: OAuthSecret, verifier: OAuthSecret) -> UUID:
        """Return exchange eligibility only after the root transaction commits."""
        state_digest, verifier_digest = secret_digest(state), secret_digest(verifier)
        failure = OAuthFailure.PERSISTENCE_FAILED
        try:
            with self._factory() as unit:
                repository = unit.oauth_transactions
                transaction = repository.get_by_state_digest(state_digest, lock=True)
                now = self._clock.now()
                if (
                    transaction is None
                    or transaction.status is not OAuthTransactionStatus.PENDING
                    or now > transaction.expires_at
                    or not hmac.compare_digest(
                        transaction.pkce_verifier_digest, verifier_digest
                    )
                    or not repository.mark_consumed(
                        transaction.oauth_transaction_id, now=now
                    )
                ):
                    raise OAuthError(OAuthFailure.INVALID_TRANSACTION)
                unit.commit()
            return transaction.oauth_transaction_id
        except OAuthError as exc:
            failure = exc.outcome
        except Exception:
            pass
        raise OAuthError(failure)

    def resolve_callback(
        self, *, state: OAuthSecret, verifier: OAuthSecret, code: OAuthSecret
    ) -> VerifiedGitHubUserIdentity:
        self.consume(state=state, verifier=verifier)
        failure = OAuthFailure.TRANSPORT_FAILED
        try:
            return self._transport.exchange_and_resolve(code=code, verifier=verifier)
        except OAuthError as exc:
            failure = exc.outcome
        except Exception:
            pass
        raise OAuthError(failure)
