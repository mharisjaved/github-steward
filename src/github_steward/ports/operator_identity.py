"""Digest-only repositories; callers own transactions and lock ordering."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from github_steward.domain.github_authorization import RepositoryAuthorizationV1
from github_steward.domain.operator_identity import (
    OAuthLoginTransactionV1,
    OperatorAuditEventV1,
    OperatorAuthorizationV1,
    OperatorSessionV1,
)
from github_steward.ports.github_authorization import GitHubAuthorizationRepository
from github_steward.ports.persistence import (
    CurrentObservationPointerRepository,
    UnitOfWork,
)
from github_steward.ports.runtime import RefreshSchedulerRepository


class OAuthLoginTransactionRepository(Protocol):
    def serialize_capacity(self) -> None:
        """Hold the shared OAuth capacity guard until root commit/rollback."""
        ...

    def insert(self, transaction: OAuthLoginTransactionV1) -> None: ...

    def get_by_state_digest(
        self, digest: str, *, lock: bool = False
    ) -> OAuthLoginTransactionV1 | None: ...

    def mark_consumed(self, transaction_id: UUID, *, now: datetime) -> bool:
        """Consume only a pending, unexpired transaction, once."""
        ...

    def cleanup(
        self, *, now: datetime, limit: int, consumed_retention_seconds: int = 3600
    ) -> int:
        """Delete at most limit expired pending or retention-aged consumed rows."""
        ...

    def count_pending(self, *, now: datetime) -> int: ...

    def evict_oldest_pending(self, *, now: datetime, limit: int) -> int:
        """Delete at most limit unexpired pending rows, oldest first.

        Rows locked by a login that is completing right now are left alone.
        """
        ...


class OperatorAuthorizationRepository(Protocol):
    def get(self, github_user_id: int) -> OperatorAuthorizationV1 | None: ...

    def lock(self, github_user_id: int) -> OperatorAuthorizationV1 | None:
        """Serialize this identity including first creation, then lock its row."""
        ...

    def grant(self, github_user_id: int, *, now: datetime) -> OperatorAuthorizationV1:
        """Caller holds the identity lock; grant/regrant without active churn."""
        ...

    def revoke(
        self, github_user_id: int, *, now: datetime
    ) -> OperatorAuthorizationV1 | None:
        """Caller holds the identity lock; absent/revoked identities are no-ops."""
        ...

    def list(self) -> tuple[OperatorAuthorizationV1, ...]: ...


class OperatorSessionRepository(Protocol):
    def create(self, value: OperatorSessionV1) -> None:
        """Caller holds authorization lock before creating or locking sessions."""
        ...

    def get_by_token_digest(
        self, digest: str, *, lock: bool = False
    ) -> OperatorSessionV1 | None: ...

    def get(
        self, session_id: UUID, *, lock: bool = False
    ) -> OperatorSessionV1 | None: ...

    def list_active(
        self, github_user_id: int, *, lock: bool = False
    ) -> tuple[OperatorSessionV1, ...]:
        """All unrevoked rows, including expired ones, ordered by session UUID."""
        ...

    def revoke(self, session_id: UUID, *, now: datetime) -> bool: ...

    def touch(
        self,
        session_id: UUID,
        *,
        expected_version: int,
        last_seen_at: datetime,
        idle_expires_at: datetime,
    ) -> bool:
        """Advance bounded activity only for the expected unrevoked row version."""
        ...

    def revoke_all_active(self, github_user_id: int, *, now: datetime) -> int:
        """Lock unrevoked sessions in UUID order, then revoke each."""
        ...

    def cleanup(self, *, now: datetime, limit: int, retention_seconds: int) -> int:
        """Delete only retention-aged invalid rows; validity never needs deletion."""
        ...


class OperatorAuditRepository(Protocol):
    def append(self, event: OperatorAuditEventV1) -> None: ...


class OperatorIdentityUnitOfWork(UnitOfWork, Protocol):
    @property
    def oauth_transactions(self) -> OAuthLoginTransactionRepository: ...

    @property
    def operator_authorizations(self) -> OperatorAuthorizationRepository: ...

    @property
    def operator_sessions(self) -> OperatorSessionRepository: ...

    @property
    def operator_audits(self) -> OperatorAuditRepository: ...


class LockingRepositoryAuthorization(GitHubAuthorizationRepository, Protocol):
    def lock_repository_authorization(
        self, repository_id: int
    ) -> RepositoryAuthorizationV1 | None:
        """Lock the current row, then apply the existing authorization validation."""
        ...


class ManualRefreshUnitOfWork(OperatorIdentityUnitOfWork, Protocol):
    @property
    def github_authorization(self) -> LockingRepositoryAuthorization: ...

    @property
    def pointers(self) -> CurrentObservationPointerRepository: ...

    @property
    def refresh_scheduler(self) -> RefreshSchedulerRepository: ...
