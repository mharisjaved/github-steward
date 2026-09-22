"""Request-local CSRF proofs and transaction-owned operator POST authorization."""

import hmac
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import cast
from uuid import uuid4

from github_steward.application.operator_sessions import (
    AuthenticatedOperatorSession,
    OperatorSessionAuthenticator,
    _authenticated,
    _valid_session,
)
from github_steward.application.session_security import (
    BrowserSecret,
    browser_secret_digest,
)
from github_steward.domain.github_authorization import AuthorizationCapability
from github_steward.domain.operator_identity import (
    OperatorAuditEventV1,
    OperatorAuditKind,
    OperatorAuditResult,
    OperatorAuthorizationStatus,
    OperatorCapability,
)
from github_steward.domain.runtime import RefreshTarget, RefreshTargetKind
from github_steward.ports.clock import Clock
from github_steward.ports.operator_identity import (
    ManualRefreshUnitOfWork,
    OperatorIdentityUnitOfWork,
)
from github_steward.ports.runtime import RefreshRequestResult


class ProtectedPostFailure(StrEnum):
    INVALID_SESSION = "invalid_operator_session"
    INVALID_CSRF = "invalid_operator_csrf"
    PERSISTENCE_FAILED = "protected_post_persistence_failed"
    RESOURCE_NOT_FOUND = "protected_resource_not_found"


class ProtectedPostError(Exception):
    def __init__(self, outcome: ProtectedPostFailure) -> None:
        self.outcome = outcome
        super().__init__(outcome.value)


@dataclass(frozen=True, slots=True)
class ProtectedPostProof:
    """Digests only; created after the web adapter validates request structure."""

    session_digest: str = field(repr=False)
    csrf_digest: str = field(repr=False)


def csrf_proof(
    session: BrowserSecret, cookie: BrowserSecret, form: BrowserSecret
) -> ProtectedPostProof:
    if not hmac.compare_digest(cookie.reveal(), form.reveal()):
        raise ProtectedPostError(ProtectedPostFailure.INVALID_CSRF)
    return ProtectedPostProof(
        browser_secret_digest(session), browser_secret_digest(cookie)
    )


@dataclass(frozen=True, slots=True)
class CsrfFormView:
    """The sole raw value allowed across the later form-rendering boundary."""

    csrf_value: str = field(repr=False)


def validated_csrf_view(
    authenticator: OperatorSessionAuthenticator,
    session: BrowserSecret,
    csrf: BrowserSecret,
) -> CsrfFormView | None:
    authenticated = authenticator.authenticate(session)
    if authenticated is None or not hmac.compare_digest(
        browser_secret_digest(csrf), authenticated.csrf_token_digest
    ):
        return None
    return CsrfFormView(csrf.reveal())


class ProtectedOperatorPosts:
    """Own authorization and mutation in one transaction; never maintain on entry.

    Future mutations may continue after these locks with repository authorization
    and scheduler guards, then mandatory audit and permitted maintenance, before
    committing this same unit of work. A rejected request never commits.
    """

    def __init__(
        self,
        *,
        unit_of_work_factory: Callable[[], OperatorIdentityUnitOfWork],
        clock: Clock,
    ) -> None:
        self._factory = unit_of_work_factory
        self._clock = clock

    def execute[T](
        self,
        proof: ProtectedPostProof,
        mutation: Callable[
            [OperatorIdentityUnitOfWork, AuthenticatedOperatorSession], T
        ],
    ) -> T:
        try:
            with self._factory() as unit:
                # An unlocked digest lookup discovers the identity only. Every
                # authority/validity decision uses fresh values under both locks.
                candidate = unit.operator_sessions.get_by_token_digest(
                    proof.session_digest
                )
                if candidate is None:
                    raise ProtectedPostError(ProtectedPostFailure.INVALID_SESSION)
                authorization = unit.operator_authorizations.lock(
                    candidate.github_user_id
                )
                if (
                    authorization is None
                    or authorization.status is not OperatorAuthorizationStatus.ACTIVE
                    or authorization.capability
                    is not OperatorCapability.READ_ONLY_OPERATOR
                ):
                    raise ProtectedPostError(ProtectedPostFailure.INVALID_SESSION)
                session = unit.operator_sessions.get(candidate.session_id, lock=True)
                if (
                    not _valid_session(session, authorization, self._clock.now())
                    or session is None
                    or session.github_user_id != candidate.github_user_id
                ):
                    raise ProtectedPostError(ProtectedPostFailure.INVALID_SESSION)
                assert session is not None
                if not hmac.compare_digest(
                    session.session_token_digest, proof.session_digest
                ):
                    raise ProtectedPostError(ProtectedPostFailure.INVALID_SESSION)
                if not hmac.compare_digest(
                    session.csrf_token_digest, proof.csrf_digest
                ):
                    raise ProtectedPostError(ProtectedPostFailure.INVALID_CSRF)
                result = mutation(unit, _authenticated(session))
                unit.commit()
                return result
        except ProtectedPostError:
            raise
        except Exception:
            pass
        # Never attach persistence exceptions (which may carry credentials).
        raise ProtectedPostError(ProtectedPostFailure.PERSISTENCE_FAILED)

    def logout(self, proof: ProtectedPostProof) -> None:
        def revoke_and_audit(
            unit: OperatorIdentityUnitOfWork, session: AuthenticatedOperatorSession
        ) -> None:
            now = self._clock.now()
            if not unit.operator_sessions.revoke(session.session_id, now=now):
                raise ProtectedPostError(ProtectedPostFailure.INVALID_SESSION)
            unit.operator_audits.append(
                OperatorAuditEventV1(
                    audit_event_id=uuid4(),
                    event_kind=OperatorAuditKind.LOGOUT,
                    occurred_at=now,
                    result=OperatorAuditResult.SUCCEEDED,
                    github_user_id=session.github_user_id,
                    session_id=session.session_id,
                    authorization_version=session.authorization_version,
                )
            )
            # Revoked sessions require no idle maintenance.

        self.execute(proof, revoke_and_audit)


class ManualRefreshService:
    """Authorize local targets and atomically request scheduler demand plus audit.

    The factory supplies the richer UoW to the shared protected POST boundary.
    No second transaction or session maintenance is needed for manual refresh.
    """

    def __init__(
        self,
        *,
        unit_of_work_factory: Callable[[], ManualRefreshUnitOfWork],
        clock: Clock,
    ) -> None:
        self._posts = ProtectedOperatorPosts(
            unit_of_work_factory=unit_of_work_factory, clock=clock
        )
        self._clock = clock

    def refresh(
        self,
        proof: ProtectedPostProof,
        repository_id: int,
        pull_number: int | None = None,
    ) -> RefreshRequestResult:
        def schedule_and_audit(
            identity_unit: OperatorIdentityUnitOfWork,
            session: AuthenticatedOperatorSession,
        ) -> RefreshRequestResult:
            # The constructor's factory guarantees this extension on the same unit.
            unit = cast(ManualRefreshUnitOfWork, identity_unit)
            try:
                target = RefreshTarget(
                    RefreshTargetKind.REPOSITORY
                    if pull_number is None
                    else RefreshTargetKind.PULL_REQUEST,
                    repository_id=repository_id,
                    pull_number=pull_number,
                )
                authority = unit.github_authorization.lock_repository_authorization(
                    repository_id
                )
            except (ValueError, RuntimeError):
                raise ProtectedPostError(
                    ProtectedPostFailure.RESOURCE_NOT_FOUND
                ) from None
            if (
                authority is None
                or authority.capability is not AuthorizationCapability.AUTHORIZED_READ
                or authority.write_enabled
            ):
                raise ProtectedPostError(ProtectedPostFailure.RESOURCE_NOT_FOUND)
            if (
                pull_number is not None
                and unit.pointers.get(
                    entity_kind="github_pull_request",
                    entity_id=f"{repository_id}:{pull_number}",
                )
                is None
            ):
                raise ProtectedPostError(ProtectedPostFailure.RESOURCE_NOT_FOUND)
            now = self._clock.now()
            result = unit.refresh_scheduler.request_refresh(
                target, now=now, next_due_at=now
            )
            unit.operator_audits.append(
                OperatorAuditEventV1(
                    audit_event_id=uuid4(),
                    event_kind=OperatorAuditKind.REPOSITORY_REFRESH_REQUESTED
                    if pull_number is None
                    else OperatorAuditKind.PR_REFRESH_REQUESTED,
                    occurred_at=now,
                    result=OperatorAuditResult.SUCCEEDED,
                    github_user_id=session.github_user_id,
                    session_id=session.session_id,
                    repository_id=repository_id,
                    authorization_version=session.authorization_version,
                    pull_number=pull_number,
                )
            )
            return result

        return self._posts.execute(proof, schedule_and_audit)
