"""Local authority orchestration; PostgreSQL rollback is tested separately."""

from dataclasses import replace
from datetime import UTC, datetime
from types import TracebackType
from typing import cast

import pytest

from github_steward.application.operator_admin import OperatorAdminService
from github_steward.domain.errors import DomainValidationError
from github_steward.domain.operator_identity import (
    OperatorAuditEventV1,
    OperatorAuditKind,
    OperatorAuthorizationStatus,
    OperatorAuthorizationV1,
    OperatorCapability,
)
from github_steward.ports.operator_identity import OperatorIdentityUnitOfWork

NOW = datetime(2026, 9, 8, tzinfo=UTC)
ACTIVE = OperatorAuthorizationV1(
    42,
    OperatorCapability.READ_ONLY_OPERATOR,
    OperatorAuthorizationStatus.ACTIVE,
    1,
    NOW,
    None,
    NOW,
)
REVOKED = replace(
    ACTIVE, status=OperatorAuthorizationStatus.REVOKED, version=2, revoked_at=NOW
)


class RecordingUnit:
    def __init__(
        self, current: OperatorAuthorizationV1 | None, *, fail_audit: bool = False
    ) -> None:
        self.current = current
        self.fail_audit = fail_audit
        self.calls: list[str] = []
        self.events: list[OperatorAuditEventV1] = []
        self.operator_authorizations = self
        self.operator_sessions = self
        self.operator_audits = self

    def __enter__(self) -> "RecordingUnit":
        self.calls.append("enter")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.calls.append("exit_with_error" if exc_type else "exit")

    def lock(self, github_user_id: int) -> OperatorAuthorizationV1 | None:
        assert github_user_id == 42
        self.calls.append("authorization_lock")
        return self.current

    def grant(self, github_user_id: int, *, now: datetime) -> OperatorAuthorizationV1:
        assert github_user_id == 42 and now == NOW
        self.calls.append("grant")
        return replace(ACTIVE, version=self.current.version + 1 if self.current else 1)

    def revoke(self, github_user_id: int, *, now: datetime) -> OperatorAuthorizationV1:
        assert github_user_id == 42 and now == NOW
        self.calls.append("revoke")
        return REVOKED

    def revoke_all_active(self, github_user_id: int, *, now: datetime) -> int:
        assert github_user_id == 42 and now == NOW
        self.calls.append("session_revocations")
        return 2

    def append(self, event: OperatorAuditEventV1) -> None:
        self.calls.append("audit")
        if self.fail_audit:
            raise RuntimeError("audit failed")
        self.events.append(event)

    def commit(self) -> None:
        self.calls.append("commit")

    def now(self) -> datetime:
        self.calls.append("clock")
        return NOW

    def list(self) -> tuple[OperatorAuthorizationV1, ...]:
        self.calls.append("list")
        return (self.current,) if self.current else ()


def _service(unit: RecordingUnit) -> OperatorAdminService:
    return OperatorAdminService(
        unit_of_work_factory=lambda: cast(OperatorIdentityUnitOfWork, unit), clock=unit
    )


@pytest.mark.parametrize("current,version", [(None, 1), (REVOKED, 3)])
def test_grant_audits_before_commit(
    current: OperatorAuthorizationV1 | None, version: int
) -> None:
    unit = RecordingUnit(current)
    result = _service(unit).grant(42)
    assert result.version == version
    assert unit.calls == [
        "enter",
        "authorization_lock",
        "clock",
        "grant",
        "audit",
        "commit",
        "exit",
    ]
    assert unit.events[0].event_kind is OperatorAuditKind.OPERATOR_GRANTED
    assert unit.events[0].authorization_version == version


def test_revoke_locks_authority_before_session_revocation_and_audit() -> None:
    unit = RecordingUnit(ACTIVE)
    assert _service(unit).revoke(42) == REVOKED
    assert unit.calls == [
        "enter",
        "authorization_lock",
        "clock",
        "revoke",
        "session_revocations",
        "audit",
        "commit",
        "exit",
    ]
    assert unit.events[0].event_kind is OperatorAuditKind.OPERATOR_REVOKED
    assert unit.events[0].authorization_version == 2


@pytest.mark.parametrize(
    "current,action", [(ACTIVE, "grant"), (REVOKED, "revoke"), (None, "revoke")]
)
def test_idempotent_noops_do_not_mutate_audit_or_read_clock(
    current: OperatorAuthorizationV1 | None,
    action: str,
) -> None:
    unit = RecordingUnit(current)
    assert getattr(_service(unit), action)(42) == current
    assert unit.calls == ["enter", "authorization_lock", "exit"]
    assert unit.events == []


@pytest.mark.parametrize(
    "current,action", [(None, "grant"), (REVOKED, "grant"), (ACTIVE, "revoke")]
)
def test_audit_failure_propagates_to_root_context_without_commit(
    current: OperatorAuthorizationV1 | None,
    action: str,
) -> None:
    unit = RecordingUnit(current, fail_audit=True)
    with pytest.raises(RuntimeError, match="audit failed"):
        getattr(_service(unit), action)(42)
    assert "commit" not in unit.calls
    assert unit.calls[-1] == "exit_with_error"


def test_list_is_read_only() -> None:
    unit = RecordingUnit(ACTIVE)
    assert _service(unit).list() == (ACTIVE,)
    assert unit.calls == ["enter", "list", "exit"]


@pytest.mark.parametrize("action", ["grant", "revoke"])
def test_invalid_id_fails_before_transaction(action: str) -> None:
    unit = RecordingUnit(None)
    with pytest.raises(DomainValidationError):
        getattr(_service(unit), action)(0)
    assert unit.calls == []
