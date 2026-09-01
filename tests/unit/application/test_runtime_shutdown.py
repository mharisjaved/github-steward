"""Deterministic read-worker/reconciler role and shutdown safety tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

from github_steward.application.runtime import (
    LeaseRenewer,
    ReadWorkerRuntime,
    ReconcilerRuntime,
    ShutdownSignal,
    WorkExecutionDisposition,
    WorkExecutionResult,
)
from github_steward.domain.runtime import (
    GitHubWorkIdentity,
    GitHubWorkType,
    RuntimeHealth,
    WorkOrigin,
)
from github_steward.ports.persistence import LeaseToken, WorkLease, WorkRecordId
from github_steward.ports.runtime import (
    ClaimedRefreshWork,
    RuntimeUnitOfWork,
    RuntimeUnitOfWorkFactory,
)
from github_steward.runtime import run_read_worker, run_reconciler

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


class _Clock:
    def now(self) -> datetime:
        return NOW


class _Signal:
    def __init__(self, value: bool = False) -> None:
        self.value = value

    def is_set(self) -> bool:
        return self.value


class _Wait:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> bool:
        self.calls.append(seconds)
        return False


def _work() -> ClaimedRefreshWork:
    identifier = str(uuid4())
    return ClaimedRefreshWork(
        GitHubWorkIdentity(
            identifier,
            "github",
            GitHubWorkType.REFRESH_GITHUB_REPOSITORY,
            770_001,
            None,
            None,
            WorkOrigin.SCHEDULED_REFRESH,
            1,
        ),
        WorkLease(
            WorkRecordId(identifier),
            "worker",
            LeaseToken(str(uuid4())),
            NOW + timedelta(minutes=5),
            1,
        ),
        1,
    )


class _Scheduler:
    def __init__(self, work: ClaimedRefreshWork | None = None) -> None:
        self.pending = work
        self.claims = 0
        self.successes = 0
        self.retries = 0
        self.terminals = 0
        self.renewable = True
        self.due = 0
        self.recovered = 0

    def claim_next(
        self, *, owner: str, now: datetime, lease_seconds: int
    ) -> ClaimedRefreshWork | None:
        del owner, now, lease_seconds
        self.claims += 1
        value, self.pending = self.pending, None
        return value

    def renew(
        self,
        *,
        work: ClaimedRefreshWork,
        now: datetime,
        lease_seconds: int,
    ) -> ClaimedRefreshWork | None:
        del now, lease_seconds
        return work if self.renewable else None

    def complete_success(self, *, work: ClaimedRefreshWork, now: datetime) -> bool:
        del work, now
        self.successes += 1
        return True

    def complete_retry(
        self,
        *,
        work: ClaimedRefreshWork,
        now: datetime,
        not_before_at: datetime,
    ) -> bool:
        del work, now, not_before_at
        self.retries += 1
        return True

    def complete_terminal(self, *, work: ClaimedRefreshWork, now: datetime) -> bool:
        del work, now
        self.terminals += 1
        return True

    def recover_expired(self, *, now: datetime, limit: int) -> int:
        del now, limit
        return self.recovered

    def request_due(
        self,
        *,
        now: datetime,
        repository_interval_seconds: int,
        installation_interval_seconds: int,
        limit: int,
    ) -> int:
        del now, repository_interval_seconds, installation_interval_seconds, limit
        return self.due


class _Unit:
    def __init__(self, scheduler: _Scheduler) -> None:
        self.refresh_scheduler = scheduler
        self.github_authorization = object()
        self.commits = 0
        self.rollbacks = 0

    def __enter__(self) -> _Unit:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


def _factory(scheduler: _Scheduler) -> RuntimeUnitOfWorkFactory:
    def create() -> RuntimeUnitOfWork:
        return cast(RuntimeUnitOfWork, _Unit(scheduler))

    return create


class _CompleteDuringGrace:
    def __init__(self, signal: _Signal) -> None:
        self.signal = signal

    def execute(
        self,
        work: ClaimedRefreshWork,
        *,
        renewer: LeaseRenewer,
        shutdown: ShutdownSignal,
    ) -> WorkExecutionResult:
        del work, renewer, shutdown
        self.signal.value = True
        return WorkExecutionResult(WorkExecutionDisposition.SUCCEEDED)


class _Interrupted:
    def execute(
        self,
        work: ClaimedRefreshWork,
        *,
        renewer: LeaseRenewer,
        shutdown: ShutdownSignal,
    ) -> WorkExecutionResult:
        del work, renewer
        cast(_Signal, shutdown).value = True
        return WorkExecutionResult(
            WorkExecutionDisposition.RETRY,
            NOW + timedelta(seconds=60),
        )


def test_shutdown_idle_roles_exit_cleanly_without_claim_or_reconcile() -> None:
    signal = _Signal(True)
    wait = _Wait()
    scheduler = _Scheduler(_work())
    worker_health = RuntimeHealth()
    worker = ReadWorkerRuntime(
        unit_of_work_factory=_factory(scheduler),
        handler=_CompleteDuringGrace(signal),
        clock=_Clock(),
        shutdown=signal,
        wait=wait,
        owner="worker",
        health=worker_health,
    )
    run_read_worker(worker)
    assert scheduler.claims == 0
    assert not worker_health.worker_loop_alive

    reconciler_health = RuntimeHealth()
    reconciler = ReconcilerRuntime(
        unit_of_work_factory=_factory(scheduler),
        clock=_Clock(),
        shutdown=signal,
        wait=wait,
        health=reconciler_health,
    )
    run_reconciler(reconciler)
    assert scheduler.due == 0
    assert not reconciler_health.reconciler_loop_alive


def test_claimed_bounded_operation_completes_then_shutdown_prevents_new_claim() -> None:
    signal = _Signal()
    scheduler = _Scheduler(_work())
    worker = ReadWorkerRuntime(
        unit_of_work_factory=_factory(scheduler),
        handler=_CompleteDuringGrace(signal),
        clock=_Clock(),
        shutdown=signal,
        wait=_Wait(),
        owner="worker",
    )
    assert worker.run_once()
    assert scheduler.successes == 1
    assert not worker.run_once()
    assert scheduler.claims == 1


def test_interrupted_operation_records_no_false_success_and_remains_retryable() -> None:
    signal = _Signal()
    scheduler = _Scheduler(_work())
    worker = ReadWorkerRuntime(
        unit_of_work_factory=_factory(scheduler),
        handler=_Interrupted(),
        clock=_Clock(),
        shutdown=signal,
        wait=_Wait(),
        owner="worker",
    )
    assert worker.run_once()
    assert scheduler.retries == 1
    assert scheduler.successes == 0


def test_failed_renewal_prevents_final_completion() -> None:
    scheduler = _Scheduler(_work())
    scheduler.renewable = False

    class _LoseLease:
        def execute(
            self,
            work: ClaimedRefreshWork,
            *,
            renewer: LeaseRenewer,
            shutdown: ShutdownSignal,
        ) -> WorkExecutionResult:
            del work, shutdown
            assert not renewer.renew()
            return WorkExecutionResult(WorkExecutionDisposition.SUCCEEDED)

    worker = ReadWorkerRuntime(
        unit_of_work_factory=_factory(scheduler),
        handler=_LoseLease(),
        clock=_Clock(),
        shutdown=_Signal(),
        wait=_Wait(),
        owner="worker",
    )
    assert worker.run_once()
    assert scheduler.successes == 0


def test_reconciler_reports_bounded_recovery_and_due_demand() -> None:
    scheduler = _Scheduler()
    scheduler.due = 3
    scheduler.recovered = 2
    reconciler = ReconcilerRuntime(
        unit_of_work_factory=_factory(scheduler),
        clock=_Clock(),
        shutdown=_Signal(),
        wait=_Wait(),
        batch_limit=5,
    )
    assert reconciler.run_once() == (3, 2)
    assert reconciler.metrics.counters == {
        "lease_recoveries": 2,
        "refresh_requested": 3,
    }
