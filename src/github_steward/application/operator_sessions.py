"""Verified-identity login and independently invoked session lifecycle services."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from github_steward.application.session_security import (
    BrowserSecret,
    browser_secret_digest,
    generate_browser_secret,
)
from github_steward.domain.operator_identity import (
    OperatorAuditEventV1,
    OperatorAuditKind,
    OperatorAuditResult,
    OperatorAuthorizationStatus,
    OperatorAuthorizationV1,
    OperatorCapability,
    OperatorSessionV1,
)
from github_steward.ports.clock import Clock
from github_steward.ports.github_oauth import VerifiedGitHubUserIdentity
from github_steward.ports.operator_identity import OperatorIdentityUnitOfWork


@dataclass(frozen=True, slots=True)
class OperatorSessionPolicy:
    absolute_lifetime_seconds: int = 28800
    idle_lifetime_seconds: int = 1800
    maintenance_interval_seconds: int = 300
    cleanup_batch_size: int = 256
    expired_or_revoked_retention_seconds: int = 604800

    def __post_init__(self) -> None:
        values = (
            self.absolute_lifetime_seconds,
            self.idle_lifetime_seconds,
            self.maintenance_interval_seconds,
            self.cleanup_batch_size,
            self.expired_or_revoked_retention_seconds,
        )
        if (
            any(type(value) is not int or value < 1 for value in values)
            or self.idle_lifetime_seconds > self.absolute_lifetime_seconds
            or self.maintenance_interval_seconds > self.idle_lifetime_seconds
            or self.cleanup_batch_size > 1000
        ):
            raise ValueError("invalid operator session policy")


@dataclass(frozen=True, slots=True)
class NewOperatorSession:
    session_token: BrowserSecret
    csrf_token: BrowserSecret
    session_id: UUID
    github_user_id: int
    absolute_expires_at: datetime
    idle_expires_at: datetime


@dataclass(frozen=True, slots=True)
class AuthenticatedOperatorSession:
    session_id: UUID
    github_user_id: int
    authorization_version: int
    csrf_token_digest: str
    absolute_expires_at: datetime
    idle_expires_at: datetime
    last_seen_at: datetime


class OperatorSessionFailure(StrEnum):
    NOT_AUTHORIZED = "operator_not_authorized"
    PERSISTENCE_FAILED = "operator_session_persistence_failed"


class OperatorSessionError(Exception):
    def __init__(self, outcome: OperatorSessionFailure) -> None:
        self.outcome = outcome
        super().__init__(outcome.value)


def _current_authority(
    authorization: OperatorAuthorizationV1 | None,
    session: OperatorSessionV1,
) -> bool:
    return bool(
        authorization is not None
        and authorization.status is OperatorAuthorizationStatus.ACTIVE
        and authorization.capability is OperatorCapability.READ_ONLY_OPERATOR
        and session.authorization_version == authorization.version
    )


def _valid_session(
    session: OperatorSessionV1 | None,
    authorization: OperatorAuthorizationV1 | None,
    now: datetime,
) -> bool:
    return bool(
        session is not None
        and session.revoked_at is None
        and now < session.idle_expires_at
        and now < session.absolute_expires_at
        and _current_authority(authorization, session)
    )


def _authenticated(session: OperatorSessionV1) -> AuthenticatedOperatorSession:
    return AuthenticatedOperatorSession(
        session.session_id,
        session.github_user_id,
        session.authorization_version,
        session.csrf_token_digest,
        session.absolute_expires_at,
        session.idle_expires_at,
        session.last_seen_at,
    )


class OperatorLoginService:
    """Turn one genuinely verified GitHub identity into local session state."""

    def __init__(
        self,
        *,
        unit_of_work_factory: Callable[[], OperatorIdentityUnitOfWork],
        clock: Clock,
        policy: OperatorSessionPolicy | None = None,
    ) -> None:
        self._factory = unit_of_work_factory
        self._clock = clock
        self._policy = policy if policy is not None else OperatorSessionPolicy()

    def login(
        self,
        identity: VerifiedGitHubUserIdentity,
        *,
        presented_session_token: BrowserSecret | None = None,
    ) -> NewOperatorSession:
        """Authorize by numeric ID and atomically replace only a valid presented session."""

        denied = False
        failure = OperatorSessionFailure.PERSISTENCE_FAILED
        try:
            with self._factory() as unit:
                authorization = unit.operator_authorizations.lock(
                    identity.github_user_id
                )
                now = self._clock.now()
                if (
                    authorization is None
                    or authorization.status is not OperatorAuthorizationStatus.ACTIVE
                    or authorization.capability
                    is not OperatorCapability.READ_ONLY_OPERATOR
                ):
                    unit.operator_audits.append(
                        OperatorAuditEventV1(
                            audit_event_id=uuid4(),
                            event_kind=OperatorAuditKind.LOGIN_DENIED_NOT_AUTHORIZED,
                            occurred_at=now,
                            result=OperatorAuditResult.DENIED,
                            github_user_id=identity.github_user_id,
                            authorization_version=(
                                authorization.version if authorization else None
                            ),
                        )
                    )
                    unit.commit()
                    denied = True
                else:
                    if presented_session_token is not None:
                        previous = unit.operator_sessions.get_by_token_digest(
                            browser_secret_digest(presented_session_token), lock=True
                        )
                        previous_authorization = (
                            unit.operator_authorizations.get(previous.github_user_id)
                            if previous is not None
                            else None
                        )
                        if _valid_session(previous, previous_authorization, now):
                            assert previous is not None
                            unit.operator_sessions.revoke(previous.session_id, now=now)

                    session_token = generate_browser_secret()
                    csrf_token = generate_browser_secret()
                    absolute_expires_at = now + timedelta(
                        seconds=self._policy.absolute_lifetime_seconds
                    )
                    idle_expires_at = min(
                        absolute_expires_at,
                        now + timedelta(seconds=self._policy.idle_lifetime_seconds),
                    )
                    session = OperatorSessionV1(
                        session_id=uuid4(),
                        session_token_digest=browser_secret_digest(session_token),
                        github_user_id=identity.github_user_id,
                        authorization_version=authorization.version,
                        csrf_token_digest=browser_secret_digest(csrf_token),
                        created_at=now,
                        last_seen_at=now,
                        idle_expires_at=idle_expires_at,
                        absolute_expires_at=absolute_expires_at,
                        revoked_at=None,
                        version=1,
                    )
                    unit.operator_sessions.create(session)
                    unit.operator_audits.append(
                        OperatorAuditEventV1(
                            audit_event_id=uuid4(),
                            event_kind=OperatorAuditKind.LOGIN_SUCCEEDED,
                            occurred_at=now,
                            result=OperatorAuditResult.SUCCEEDED,
                            github_user_id=identity.github_user_id,
                            session_id=session.session_id,
                            authorization_version=authorization.version,
                        )
                    )
                    unit.commit()
                    return NewOperatorSession(
                        session_token,
                        csrf_token,
                        session.session_id,
                        session.github_user_id,
                        absolute_expires_at,
                        idle_expires_at,
                    )
        except Exception:
            pass
        if denied:
            failure = OperatorSessionFailure.NOT_AUTHORIZED
        raise OperatorSessionError(failure)


class OperatorSessionAuthenticator:
    """Read-only validation; it deliberately performs no session maintenance."""

    def __init__(
        self,
        *,
        unit_of_work_factory: Callable[[], OperatorIdentityUnitOfWork],
        clock: Clock,
    ) -> None:
        self._factory = unit_of_work_factory
        self._clock = clock

    def authenticate(
        self, presented_session_token: BrowserSecret
    ) -> AuthenticatedOperatorSession | None:
        """None means signed out. A failed reading is an error, never a sign-out."""

        digest = browser_secret_digest(presented_session_token)
        try:
            with self._factory() as unit:
                session = unit.operator_sessions.get_by_token_digest(digest)
                authorization = (
                    unit.operator_authorizations.get(session.github_user_id)
                    if session is not None
                    else None
                )
                if not _valid_session(session, authorization, self._clock.now()):
                    return None
                assert session is not None
                return _authenticated(session)
        except Exception:
            pass
        raise OperatorSessionError(OperatorSessionFailure.PERSISTENCE_FAILED)


class OperatorSessionMaintenanceService:
    """Explicitly permitted, bounded idle maintenance and storage hygiene."""

    def __init__(
        self,
        *,
        unit_of_work_factory: Callable[[], OperatorIdentityUnitOfWork],
        clock: Clock,
        policy: OperatorSessionPolicy | None = None,
    ) -> None:
        self._factory = unit_of_work_factory
        self._clock = clock
        self._policy = policy if policy is not None else OperatorSessionPolicy()

    def maintain(
        self, authenticated: AuthenticatedOperatorSession
    ) -> AuthenticatedOperatorSession | None:
        """None means signed out. A failed update is an error, never a sign-out."""

        try:
            with self._factory() as unit:
                session = unit.operator_sessions.get(
                    authenticated.session_id, lock=True
                )
                authorization = (
                    unit.operator_authorizations.get(session.github_user_id)
                    if session is not None
                    else None
                )
                now = self._clock.now()
                if not _valid_session(session, authorization, now):
                    return None
                assert session is not None
                due = session.last_seen_at + timedelta(
                    seconds=self._policy.maintenance_interval_seconds
                )
                if now < due:
                    return _authenticated(session)
                idle_expires_at = min(
                    session.absolute_expires_at,
                    now + timedelta(seconds=self._policy.idle_lifetime_seconds),
                )
                if not unit.operator_sessions.touch(
                    session.session_id,
                    expected_version=session.version,
                    last_seen_at=now,
                    idle_expires_at=idle_expires_at,
                ):
                    return None
                unit.commit()
                return _authenticated(
                    OperatorSessionV1(
                        session_id=session.session_id,
                        session_token_digest=session.session_token_digest,
                        github_user_id=session.github_user_id,
                        authorization_version=session.authorization_version,
                        csrf_token_digest=session.csrf_token_digest,
                        created_at=session.created_at,
                        last_seen_at=now,
                        idle_expires_at=idle_expires_at,
                        absolute_expires_at=session.absolute_expires_at,
                        revoked_at=None,
                        version=session.version + 1,
                    )
                )
        except Exception:
            pass
        raise OperatorSessionError(OperatorSessionFailure.PERSISTENCE_FAILED)

    def cleanup(self) -> int:
        try:
            with self._factory() as unit:
                deleted = unit.operator_sessions.cleanup(
                    now=self._clock.now(),
                    limit=self._policy.cleanup_batch_size,
                    retention_seconds=(
                        self._policy.expired_or_revoked_retention_seconds
                    ),
                )
                unit.commit()
                return deleted
        except Exception:
            return 0
