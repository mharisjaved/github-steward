"""Local operator grant/revoke/list with mandatory atomic audit persistence."""

from collections.abc import Callable
from uuid import uuid4

from github_steward.domain.operator_identity import (
    OperatorAuditEventV1,
    OperatorAuditKind,
    OperatorAuditResult,
    OperatorAuthorizationStatus,
    OperatorAuthorizationV1,
    positive_id,
)
from github_steward.ports.clock import Clock
from github_steward.ports.operator_identity import OperatorIdentityUnitOfWork


class OperatorAdminService:
    def __init__(
        self,
        *,
        unit_of_work_factory: Callable[[], OperatorIdentityUnitOfWork],
        clock: Clock,
    ) -> None:
        self._factory = unit_of_work_factory
        self._clock = clock

    def grant(self, github_user_id: int) -> OperatorAuthorizationV1:
        positive_id(github_user_id)
        with self._factory() as unit:
            current = unit.operator_authorizations.lock(github_user_id)
            if (
                current is not None
                and current.status is OperatorAuthorizationStatus.ACTIVE
            ):
                return current
            now = self._clock.now()
            granted = unit.operator_authorizations.grant(github_user_id, now=now)
            unit.operator_audits.append(
                OperatorAuditEventV1(
                    audit_event_id=uuid4(),
                    event_kind=OperatorAuditKind.OPERATOR_GRANTED,
                    occurred_at=now,
                    result=OperatorAuditResult.SUCCEEDED,
                    github_user_id=github_user_id,
                    authorization_version=granted.version,
                )
            )
            unit.commit()
            return granted

    def revoke(self, github_user_id: int) -> OperatorAuthorizationV1 | None:
        positive_id(github_user_id)
        with self._factory() as unit:
            current = unit.operator_authorizations.lock(github_user_id)
            if current is None or current.status is OperatorAuthorizationStatus.REVOKED:
                return current
            now = self._clock.now()
            revoked = unit.operator_authorizations.revoke(github_user_id, now=now)
            assert revoked is not None
            unit.operator_sessions.revoke_all_active(github_user_id, now=now)
            unit.operator_audits.append(
                OperatorAuditEventV1(
                    audit_event_id=uuid4(),
                    event_kind=OperatorAuditKind.OPERATOR_REVOKED,
                    occurred_at=now,
                    result=OperatorAuditResult.SUCCEEDED,
                    github_user_id=github_user_id,
                    authorization_version=revoked.version,
                )
            )
            unit.commit()
            return revoked

    def list(self) -> tuple[OperatorAuthorizationV1, ...]:
        with self._factory() as unit:
            return unit.operator_authorizations.list()
