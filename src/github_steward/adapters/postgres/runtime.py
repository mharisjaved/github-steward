"""PostgreSQL authority for refresh generations and runtime leases."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from github_steward.adapters.postgres.metadata import (
    preparedness_assessment,
    repository_authorization,
    scheduled_refresh,
    work_attempt,
    work_record,
)
from github_steward.domain.processing import (
    MAXIMUM_ATTEMPTS,
    AttemptState,
    WorkState,
    retry_work_state,
    work_attempt_id,
)
from github_steward.domain.runtime import (
    GITHUB_PROVIDER,
    GitHubWorkIdentity,
    MaterializationDisposition,
    RefreshTarget,
    RefreshTargetKind,
    ScheduledRefreshV1,
    WorkOrigin,
    scheduled_work_record_id,
)
from github_steward.ports.persistence import LeaseToken, WorkLease, WorkRecordId
from github_steward.ports.runtime import (
    ClaimedRefreshWork,
    RefreshRequestResult,
)


def _uuid(value: str) -> UUID:
    return UUID(value)


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _target_predicates(
    target: RefreshTarget,
) -> tuple[sa.ColumnElement[bool], ...]:
    return (
        scheduled_refresh.c.provider == target.provider,
        scheduled_refresh.c.target_kind == target.target_kind.value,
        scheduled_refresh.c.repository_id.is_(target.repository_id)
        if target.repository_id is None
        else scheduled_refresh.c.repository_id == target.repository_id,
        scheduled_refresh.c.pull_number.is_(target.pull_number)
        if target.pull_number is None
        else scheduled_refresh.c.pull_number == target.pull_number,
        scheduled_refresh.c.installation_id.is_(target.installation_id)
        if target.installation_id is None
        else scheduled_refresh.c.installation_id == target.installation_id,
    )


def _target_from_row(row: sa.RowMapping) -> RefreshTarget:
    return RefreshTarget(
        target_kind=RefreshTargetKind(str(row["target_kind"])),
        repository_id=(
            None if row["repository_id"] is None else int(row["repository_id"])
        ),
        pull_number=None if row["pull_number"] is None else int(row["pull_number"]),
        installation_id=(
            None if row["installation_id"] is None else int(row["installation_id"])
        ),
    )


class PostgresRefreshSchedulerRepository:
    """Serialize each semantic target and atomically materialize its demand."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def request_refresh(
        self,
        target: RefreshTarget,
        *,
        now: datetime,
        next_due_at: datetime,
    ) -> RefreshRequestResult:
        self._connection.execute(
            sa.select(
                sa.func.pg_advisory_xact_lock(sa.func.hashtext(target.semantic_key))
            )
        )
        row = (
            self._connection.execute(
                sa.select(scheduled_refresh)
                .where(*_target_predicates(target))
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            self._connection.execute(
                scheduled_refresh.insert().values(
                    scheduled_refresh_id=_uuid(target.scheduled_refresh_id),
                    provider=target.provider,
                    target_kind=target.target_kind.value,
                    repository_id=target.repository_id,
                    pull_number=target.pull_number,
                    installation_id=target.installation_id,
                    requested_generation=1,
                    materialized_generation=0,
                    settled_generation=0,
                    next_due_at=next_due_at,
                    not_before_at=now,
                    version=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            requested = 1
        else:
            requested = int(row["requested_generation"]) + 1
            self._connection.execute(
                scheduled_refresh.update()
                .where(
                    scheduled_refresh.c.scheduled_refresh_id
                    == row["scheduled_refresh_id"]
                )
                .values(
                    requested_generation=requested,
                    version=scheduled_refresh.c.version + 1,
                    updated_at=now,
                )
            )
        work_id = self._materialize_if_idle(target, now=now)
        return RefreshRequestResult(
            scheduled_refresh_id=target.scheduled_refresh_id,
            requested_generation=requested,
            disposition=(
                MaterializationDisposition.MATERIALIZED
                if work_id is not None
                else MaterializationDisposition.COALESCED
            ),
            work_record_id=work_id,
        )

    def _materialize_if_idle(
        self, target: RefreshTarget, *, now: datetime
    ) -> str | None:
        row = (
            self._connection.execute(
                sa.select(scheduled_refresh)
                .where(*_target_predicates(target))
                .with_for_update()
            )
            .mappings()
            .one()
        )
        requested = int(row["requested_generation"])
        materialized = int(row["materialized_generation"])
        settled = int(row["settled_generation"])
        if (
            settled != materialized
            or requested <= materialized
            or row["not_before_at"] > now
        ):
            return None
        work_id = scheduled_work_record_id(str(row["scheduled_refresh_id"]), requested)
        self._connection.execute(
            scheduled_refresh.update()
            .where(
                scheduled_refresh.c.scheduled_refresh_id == row["scheduled_refresh_id"]
            )
            .values(
                materialized_generation=requested,
                version=scheduled_refresh.c.version + 1,
                updated_at=now,
            )
        )
        self._connection.execute(
            work_record.insert().values(
                work_record_id=_uuid(work_id),
                delivery_id=None,
                scheduled_refresh_id=row["scheduled_refresh_id"],
                refresh_generation=requested,
                work_type=target.work_type.value,
                state=WorkState.AVAILABLE.value,
                available_at=now,
                version=0,
                created_at=now,
                updated_at=now,
            )
        )
        return work_id

    def claim_next(
        self, *, owner: str, now: datetime, lease_seconds: int
    ) -> ClaimedRefreshWork | None:
        if owner == "" or lease_seconds < 1:
            raise ValueError("owner and lease_seconds must be positive")
        row = (
            self._connection.execute(
                sa.select(
                    work_record.c.work_record_id,
                    work_record.c.scheduled_refresh_id,
                    work_record.c.refresh_generation,
                    work_record.c.version,
                    scheduled_refresh.c.provider,
                    scheduled_refresh.c.target_kind,
                    scheduled_refresh.c.repository_id,
                    scheduled_refresh.c.pull_number,
                    scheduled_refresh.c.installation_id,
                    scheduled_refresh.c.requested_generation,
                )
                .join(
                    scheduled_refresh,
                    scheduled_refresh.c.scheduled_refresh_id
                    == work_record.c.scheduled_refresh_id,
                )
                .where(
                    work_record.c.delivery_id.is_(None),
                    work_record.c.state.in_(
                        [WorkState.AVAILABLE.value, WorkState.RETRY_WAIT.value]
                    ),
                    work_record.c.available_at <= now,
                    scheduled_refresh.c.not_before_at <= now,
                )
                .order_by(work_record.c.available_at, work_record.c.work_record_id)
                .with_for_update(skip_locked=True, of=work_record)
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        scheduler_row = (
            self._connection.execute(
                sa.select(scheduled_refresh)
                .where(
                    scheduled_refresh.c.scheduled_refresh_id
                    == row["scheduled_refresh_id"]
                )
                .with_for_update()
            )
            .mappings()
            .one()
        )
        generation = int(scheduler_row["requested_generation"])
        if generation > int(row["refresh_generation"]):
            self._connection.execute(
                work_record.update()
                .where(work_record.c.work_record_id == row["work_record_id"])
                .values(refresh_generation=generation)
            )
            self._connection.execute(
                scheduled_refresh.update()
                .where(
                    scheduled_refresh.c.scheduled_refresh_id
                    == row["scheduled_refresh_id"]
                )
                .values(
                    materialized_generation=generation,
                    version=scheduled_refresh.c.version + 1,
                    updated_at=now,
                )
            )
        attempt_number = (
            int(
                self._connection.scalar(
                    sa.select(
                        sa.func.coalesce(sa.func.max(work_attempt.c.attempt_number), 0)
                    ).where(work_attempt.c.work_record_id == row["work_record_id"])
                )
                or 0
            )
            + 1
        )
        token = str(uuid4())
        expires_at = now + timedelta(seconds=lease_seconds)
        new_version = int(row["version"]) + 1
        self._connection.execute(
            work_record.update()
            .where(
                work_record.c.work_record_id == row["work_record_id"],
                work_record.c.version == row["version"],
            )
            .values(
                state=WorkState.PROCESSING.value,
                lease_owner=owner,
                lease_token=_uuid(token),
                lease_expires_at=expires_at,
                version=new_version,
                updated_at=now,
            )
        )
        attempt_identifier = work_attempt_id(str(row["work_record_id"]), attempt_number)
        self._connection.execute(
            work_attempt.insert().values(
                work_attempt_id=_uuid(attempt_identifier),
                work_record_id=row["work_record_id"],
                attempt_number=attempt_number,
                state=AttemptState.STARTED.value,
                started_at=now,
            )
        )
        target = _target_from_row(scheduler_row)
        identity = GitHubWorkIdentity(
            work_record_id=str(row["work_record_id"]),
            provider=GITHUB_PROVIDER,
            work_type=target.work_type,
            repository_id=target.repository_id,
            pull_number=target.pull_number,
            installation_id=target.installation_id,
            origin=WorkOrigin.SCHEDULED_REFRESH,
            refresh_generation=generation,
        )
        return ClaimedRefreshWork(
            identity=identity,
            lease=WorkLease(
                work_record_id=WorkRecordId(identity.work_record_id),
                owner=owner,
                token=LeaseToken(token),
                expires_at=expires_at,
                version=new_version,
            ),
            attempt_number=attempt_number,
        )

    def renew(
        self, *, work: ClaimedRefreshWork, now: datetime, lease_seconds: int
    ) -> ClaimedRefreshWork | None:
        expires_at = now + timedelta(seconds=lease_seconds)
        version = self._connection.execute(
            work_record.update()
            .where(
                *self._ownership(work),
                work_record.c.lease_expires_at > now,
            )
            .values(
                lease_expires_at=expires_at,
                version=work_record.c.version + 1,
                updated_at=now,
            )
            .returning(work_record.c.version)
        ).scalar_one_or_none()
        if version is None:
            return None
        return ClaimedRefreshWork(
            identity=work.identity,
            lease=WorkLease(
                work_record_id=work.lease.work_record_id,
                owner=work.lease.owner,
                token=work.lease.token,
                expires_at=expires_at,
                version=int(version),
            ),
            attempt_number=work.attempt_number,
        )

    def complete_success(self, *, work: ClaimedRefreshWork, now: datetime) -> bool:
        return self._complete(work=work, now=now, terminal=WorkState.SUCCEEDED)

    def complete_terminal(self, *, work: ClaimedRefreshWork, now: datetime) -> bool:
        return self._complete(work=work, now=now, terminal=WorkState.FAILED)

    def _complete(
        self, *, work: ClaimedRefreshWork, now: datetime, terminal: WorkState
    ) -> bool:
        locked = self._connection.execute(
            sa.select(work_record.c.work_record_id)
            .where(*self._ownership(work), work_record.c.lease_expires_at > now)
            .with_for_update()
        ).scalar_one_or_none()
        if locked is None:
            return False
        attempt_state = (
            AttemptState.SUCCEEDED
            if terminal is WorkState.SUCCEEDED
            else AttemptState.TERMINAL_FAILURE
        )
        attempt_count = self._connection.execute(
            work_attempt.update()
            .where(
                work_attempt.c.work_record_id == _uuid(work.identity.work_record_id),
                work_attempt.c.attempt_number == work.attempt_number,
                work_attempt.c.state == AttemptState.STARTED.value,
            )
            .values(state=attempt_state.value, completed_at=now)
        ).rowcount
        if attempt_count != 1:
            return False
        self._connection.execute(
            work_record.update()
            .where(*self._ownership(work))
            .values(
                state=terminal.value,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                version=work_record.c.version + 1,
                updated_at=now,
            )
        )
        scheduler_id = work.identity.target.scheduled_refresh_id
        scheduler_row = (
            self._connection.execute(
                sa.select(scheduled_refresh)
                .where(scheduled_refresh.c.scheduled_refresh_id == _uuid(scheduler_id))
                .with_for_update()
            )
            .mappings()
            .one()
        )
        generation = work.identity.refresh_generation
        if (
            generation is None
            or int(scheduler_row["materialized_generation"]) != generation
        ):
            raise RuntimeError(
                "claimed generation no longer matched scheduler authority"
            )
        values: dict[str, object] = {
            "settled_generation": generation,
            "version": scheduled_refresh.c.version + 1,
            "updated_at": now,
        }
        if terminal is WorkState.SUCCEEDED:
            values["last_success_at"] = now
        self._connection.execute(
            scheduled_refresh.update()
            .where(scheduled_refresh.c.scheduled_refresh_id == _uuid(scheduler_id))
            .values(**values)
        )
        self._materialize_if_idle(work.identity.target, now=now)
        return True

    def complete_retry(
        self,
        *,
        work: ClaimedRefreshWork,
        now: datetime,
        not_before_at: datetime,
    ) -> bool:
        if work.attempt_number >= MAXIMUM_ATTEMPTS:
            return self._complete(work=work, now=now, terminal=WorkState.FAILED)
        locked = self._connection.execute(
            sa.select(work_record.c.work_record_id)
            .where(*self._ownership(work), work_record.c.lease_expires_at > now)
            .with_for_update()
        ).scalar_one_or_none()
        if locked is None:
            return False
        attempts = self._connection.execute(
            work_attempt.update()
            .where(
                work_attempt.c.work_record_id == _uuid(work.identity.work_record_id),
                work_attempt.c.attempt_number == work.attempt_number,
                work_attempt.c.state == AttemptState.STARTED.value,
            )
            .values(state=AttemptState.RETRYABLE_FAILURE.value, completed_at=now)
        ).rowcount
        if attempts != 1:
            return False
        self._connection.execute(
            work_record.update()
            .where(*self._ownership(work))
            .values(
                state=WorkState.RETRY_WAIT.value,
                available_at=not_before_at,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
                version=work_record.c.version + 1,
                updated_at=now,
            )
        )
        self._connection.execute(
            scheduled_refresh.update()
            .where(
                scheduled_refresh.c.scheduled_refresh_id
                == _uuid(work.identity.target.scheduled_refresh_id)
            )
            .values(
                not_before_at=not_before_at,
                version=scheduled_refresh.c.version + 1,
                updated_at=now,
            )
        )
        return True

    def recover_expired(self, *, now: datetime, limit: int) -> int:
        if limit < 1:
            raise ValueError("recovery limit must be positive")
        rows = list(
            self._connection.execute(
                sa.select(
                    work_record.c.work_record_id,
                    work_record.c.version,
                    work_record.c.scheduled_refresh_id,
                    work_record.c.refresh_generation,
                )
                .where(
                    work_record.c.delivery_id.is_(None),
                    work_record.c.state == WorkState.PROCESSING.value,
                    work_record.c.lease_expires_at <= now,
                )
                .order_by(work_record.c.lease_expires_at)
                .with_for_update(skip_locked=True)
                .limit(limit)
            ).mappings()
        )
        for row in rows:
            attempt = self._connection.scalar(
                sa.select(sa.func.max(work_attempt.c.attempt_number)).where(
                    work_attempt.c.work_record_id == row["work_record_id"]
                )
            )
            if attempt is None:
                raise RuntimeError("leased refresh work had no attempt")
            self._connection.execute(
                work_attempt.update()
                .where(
                    work_attempt.c.work_record_id == row["work_record_id"],
                    work_attempt.c.attempt_number == attempt,
                    work_attempt.c.state == AttemptState.STARTED.value,
                )
                .values(state=AttemptState.ABANDONED.value, completed_at=now)
            )
            state = retry_work_state(int(attempt))
            values: dict[str, object] = {
                "state": state.value,
                "lease_owner": None,
                "lease_token": None,
                "lease_expires_at": None,
                "version": work_record.c.version + 1,
                "updated_at": now,
            }
            if state is WorkState.RETRY_WAIT:
                values["available_at"] = now
            self._connection.execute(
                work_record.update()
                .where(
                    work_record.c.work_record_id == row["work_record_id"],
                    work_record.c.version == row["version"],
                )
                .values(**values)
            )
            if state is WorkState.FAILED:
                scheduler_row = (
                    self._connection.execute(
                        sa.select(scheduled_refresh)
                        .where(
                            scheduled_refresh.c.scheduled_refresh_id
                            == row["scheduled_refresh_id"]
                        )
                        .with_for_update()
                    )
                    .mappings()
                    .one()
                )
                generation = int(row["refresh_generation"])
                if int(scheduler_row["materialized_generation"]) != generation:
                    raise RuntimeError(
                        "expired work generation no longer matched scheduler"
                    )
                self._connection.execute(
                    scheduled_refresh.update()
                    .where(
                        scheduled_refresh.c.scheduled_refresh_id
                        == row["scheduled_refresh_id"]
                    )
                    .values(
                        settled_generation=generation,
                        version=scheduled_refresh.c.version + 1,
                        updated_at=now,
                    )
                )
                self._materialize_if_idle(_target_from_row(scheduler_row), now=now)
        return len(rows)

    def request_due(
        self,
        *,
        now: datetime,
        repository_interval_seconds: int,
        installation_interval_seconds: int,
        limit: int,
    ) -> int:
        if min(repository_interval_seconds, installation_interval_seconds, limit) < 1:
            raise ValueError("reconciliation bounds must be positive")
        repository_target_exists = sa.exists(
            sa.select(sa.literal(1)).where(
                scheduled_refresh.c.provider == GITHUB_PROVIDER,
                scheduled_refresh.c.target_kind == RefreshTargetKind.REPOSITORY.value,
                scheduled_refresh.c.repository_id
                == repository_authorization.c.repository_id,
            )
        )
        repository_bootstrap = list(
            self._connection.execute(
                sa.select(
                    repository_authorization.c.repository_id,
                )
                .where(
                    repository_authorization.c.capability == "AUTHORIZED_READ",
                    ~repository_target_exists,
                )
                .order_by(repository_authorization.c.repository_id)
                .limit(limit)
            ).mappings()
        )
        requested = 0
        for item in repository_bootstrap:
            repository_id = int(item["repository_id"])
            self.request_refresh(
                RefreshTarget(
                    RefreshTargetKind.REPOSITORY, repository_id=repository_id
                ),
                now=now,
                next_due_at=now + timedelta(seconds=repository_interval_seconds),
            )
            requested += 1
        remaining = max(0, limit - requested)
        if remaining == 0:
            return requested
        authorization_target_exists = sa.exists(
            sa.select(sa.literal(1)).where(
                scheduled_refresh.c.provider == GITHUB_PROVIDER,
                scheduled_refresh.c.target_kind
                == RefreshTargetKind.AUTHORIZATION.value,
                scheduled_refresh.c.installation_id
                == repository_authorization.c.installation_id,
            )
        )
        installation_bootstrap = self._connection.execute(
            sa.select(repository_authorization.c.installation_id)
            .where(~authorization_target_exists)
            .distinct()
            .order_by(repository_authorization.c.installation_id)
            .limit(remaining)
        ).scalars()
        for installation_id in installation_bootstrap:
            self.request_refresh(
                RefreshTarget(
                    RefreshTargetKind.AUTHORIZATION,
                    installation_id=int(installation_id),
                ),
                now=now,
                next_due_at=now + timedelta(seconds=installation_interval_seconds),
            )
            requested += 1
        remaining = max(0, limit - requested)
        if remaining == 0:
            return requested
        due_rows = list(
            self._connection.execute(
                sa.select(scheduled_refresh)
                .where(
                    scheduled_refresh.c.target_kind.in_(
                        [
                            RefreshTargetKind.REPOSITORY.value,
                            RefreshTargetKind.AUTHORIZATION.value,
                        ]
                    ),
                    scheduled_refresh.c.next_due_at <= now,
                    scheduled_refresh.c.not_before_at <= now,
                )
                .order_by(scheduled_refresh.c.next_due_at)
                .with_for_update(skip_locked=True)
                .limit(remaining)
            ).mappings()
        )
        for row in due_rows:
            target = _target_from_row(row)
            interval = (
                repository_interval_seconds
                if target.target_kind is RefreshTargetKind.REPOSITORY
                else installation_interval_seconds
            )
            generation = int(row["requested_generation"]) + 1
            self._connection.execute(
                scheduled_refresh.update()
                .where(
                    scheduled_refresh.c.scheduled_refresh_id
                    == row["scheduled_refresh_id"]
                )
                .values(
                    requested_generation=generation,
                    next_due_at=now + timedelta(seconds=interval),
                    version=scheduled_refresh.c.version + 1,
                    updated_at=now,
                )
            )
            self._materialize_if_idle(target, now=now)
            requested += 1
        return requested

    def get(self, target: RefreshTarget) -> ScheduledRefreshV1 | None:
        row = (
            self._connection.execute(
                sa.select(scheduled_refresh).where(*_target_predicates(target))
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return ScheduledRefreshV1(
            scheduled_refresh_id=str(row["scheduled_refresh_id"]),
            target=target,
            requested_generation=int(row["requested_generation"]),
            materialized_generation=int(row["materialized_generation"]),
            settled_generation=int(row["settled_generation"]),
            next_due_at=_as_utc(row["next_due_at"]),
            not_before_at=_as_utc(row["not_before_at"]),
            version=int(row["version"]),
            last_success_at=(
                None
                if row["last_success_at"] is None
                else _as_utc(row["last_success_at"])
            ),
        )

    def list_tracked_pull_numbers(
        self, repository_id: int, *, maximum: int
    ) -> tuple[int, ...]:
        if (
            isinstance(repository_id, bool)
            or not isinstance(repository_id, int)
            or repository_id < 1
            or maximum < 1
        ):
            raise ValueError("tracked PR identity and maximum must be positive")
        values = tuple(
            int(value)
            for value in self._connection.scalars(
                sa.select(preparedness_assessment.c.pull_number)
                .where(preparedness_assessment.c.repository_id == repository_id)
                .distinct()
                .order_by(preparedness_assessment.c.pull_number)
                .limit(maximum + 1)
            )
        )
        if len(values) > maximum:
            raise ValueError("local tracked-PR set exceeded its ceiling")
        return values

    @staticmethod
    def _ownership(
        work: ClaimedRefreshWork,
    ) -> tuple[sa.ColumnElement[bool], ...]:
        return (
            work_record.c.work_record_id == _uuid(work.identity.work_record_id),
            work_record.c.state == WorkState.PROCESSING.value,
            work_record.c.lease_owner == work.lease.owner,
            work_record.c.lease_token == _uuid(work.lease.token),
            work_record.c.version == work.lease.version,
        )
