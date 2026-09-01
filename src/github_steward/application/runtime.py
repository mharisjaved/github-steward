"""Deterministic single-concurrency read worker and network-free reconciler."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from github_steward.domain.runtime import RuntimeHealth, RuntimeMetrics
from github_steward.ports.clock import Clock
from github_steward.ports.runtime import (
    ClaimedRefreshWork,
    RuntimeUnitOfWork,
    RuntimeUnitOfWorkFactory,
)


class ShutdownSignal(Protocol):
    def is_set(self) -> bool: ...


class WaitPrimitive(Protocol):
    def __call__(self, seconds: float) -> bool: ...


class CompletionEffect(Protocol):
    """Apply accepted local outcome inside the guarded completion transaction."""

    def apply(self, unit_of_work: RuntimeUnitOfWork) -> None: ...


class WorkExecutionDisposition(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    RETRY = "RETRY"
    TERMINAL = "TERMINAL"


@dataclass(frozen=True, slots=True)
class WorkExecutionResult:
    disposition: WorkExecutionDisposition
    not_before_at: datetime | None = None
    completion_effect: CompletionEffect | None = None

    def __post_init__(self) -> None:
        if (self.disposition is WorkExecutionDisposition.RETRY) != (
            self.not_before_at is not None
        ):
            raise ValueError("only retry results require not_before_at")


class RefreshWorkHandler(Protocol):
    def execute(
        self,
        work: ClaimedRefreshWork,
        *,
        renewer: LeaseRenewer,
        shutdown: ShutdownSignal,
    ) -> WorkExecutionResult: ...


class LeaseRenewer:
    """Bounded current-owner renewal; failure permanently marks ownership lost."""

    def __init__(
        self,
        *,
        unit_of_work_factory: RuntimeUnitOfWorkFactory,
        work: ClaimedRefreshWork,
        clock: Clock,
        lease_seconds: int,
        metrics: RuntimeMetrics,
    ) -> None:
        self._factory = unit_of_work_factory
        self._work = work
        self._clock = clock
        self._lease_seconds = lease_seconds
        self._metrics = metrics
        self._lost = False

    @property
    def work(self) -> ClaimedRefreshWork:
        return self._work

    @property
    def lost(self) -> bool:
        return self._lost

    def renew(self) -> bool:
        if self._lost:
            return False
        with self._factory() as unit_of_work:
            renewed = unit_of_work.refresh_scheduler.renew(
                work=self._work,
                now=self._clock.now(),
                lease_seconds=self._lease_seconds,
            )
            if renewed is None:
                self._lost = True
                return False
            unit_of_work.commit()
        self._work = renewed
        self._metrics.increment("lease_renewals")
        return True


class ReadWorkerRuntime:
    """One synchronous GitHub operation at a time with committed ownership."""

    def __init__(
        self,
        *,
        unit_of_work_factory: RuntimeUnitOfWorkFactory,
        handler: RefreshWorkHandler,
        clock: Clock,
        shutdown: ShutdownSignal,
        wait: WaitPrimitive,
        owner: str,
        lease_seconds: int = 300,
        idle_wait_seconds: float = 1.0,
        metrics: RuntimeMetrics | None = None,
        health: RuntimeHealth | None = None,
    ) -> None:
        if owner == "" or lease_seconds < 1 or idle_wait_seconds < 0:
            raise ValueError("worker bounds and owner were invalid")
        self._factory = unit_of_work_factory
        self._handler = handler
        self._clock = clock
        self._shutdown = shutdown
        self._wait = wait
        self._owner = owner
        self._lease_seconds = lease_seconds
        self._idle_wait_seconds = idle_wait_seconds
        self.metrics = RuntimeMetrics() if metrics is None else metrics
        self.health = RuntimeHealth() if health is None else health

    def run_once(self) -> bool:
        if self._shutdown.is_set():
            return False
        with self._factory() as unit_of_work:
            work = unit_of_work.refresh_scheduler.claim_next(
                owner=self._owner,
                now=self._clock.now(),
                lease_seconds=self._lease_seconds,
            )
            if work is None:
                unit_of_work.commit()
                self.health.database_last_success = self._clock.now()
                return False
            unit_of_work.commit()
        self.metrics.increment("work_claimed")
        self.health.last_claim_at = self._clock.now()
        renewer = LeaseRenewer(
            unit_of_work_factory=self._factory,
            work=work,
            clock=self._clock,
            lease_seconds=self._lease_seconds,
            metrics=self.metrics,
        )
        result = self._handler.execute(work, renewer=renewer, shutdown=self._shutdown)
        if renewer.lost:
            self.metrics.increment("lease_lost")
            return True
        current = renewer.work
        now = self._clock.now()
        with self._factory() as unit_of_work:
            if result.completion_effect is not None:
                result.completion_effect.apply(unit_of_work)
            if result.disposition is WorkExecutionDisposition.SUCCEEDED:
                completed = unit_of_work.refresh_scheduler.complete_success(
                    work=current, now=now
                )
                metric = "work_succeeded"
            elif result.disposition is WorkExecutionDisposition.RETRY:
                not_before = result.not_before_at
                if not_before is None:
                    raise RuntimeError("retry result lost its delay")
                completed = unit_of_work.refresh_scheduler.complete_retry(
                    work=current,
                    now=now,
                    not_before_at=not_before,
                )
                metric = "work_retried"
            else:
                completed = unit_of_work.refresh_scheduler.complete_terminal(
                    work=current, now=now
                )
                metric = "work_failed"
            if not completed:
                unit_of_work.rollback()
                self.metrics.increment("stale_completion_rejected")
                return True
            unit_of_work.commit()
        self.metrics.increment(metric)
        self.health.database_last_success = now
        if result.disposition is WorkExecutionDisposition.SUCCEEDED:
            self.health.last_success_at = now
        return True

    def run(self) -> None:
        self.health.worker_loop_alive = True
        try:
            while not self._shutdown.is_set():
                if not self.run_once():
                    self._wait(self._idle_wait_seconds)
        finally:
            self.health.worker_loop_alive = False


class ReconcilerRuntime:
    """Request due demand and recover leases without any GitHub dependency."""

    def __init__(
        self,
        *,
        unit_of_work_factory: RuntimeUnitOfWorkFactory,
        clock: Clock,
        shutdown: ShutdownSignal,
        wait: WaitPrimitive,
        repository_refresh_seconds: int = 300,
        installation_refresh_seconds: int = 900,
        batch_limit: int = 100,
        loop_wait_seconds: float = 1.0,
        metrics: RuntimeMetrics | None = None,
        health: RuntimeHealth | None = None,
    ) -> None:
        if (
            min(
                repository_refresh_seconds,
                installation_refresh_seconds,
                batch_limit,
            )
            < 1
            or loop_wait_seconds < 0
        ):
            raise ValueError("reconciler bounds were invalid")
        self._factory = unit_of_work_factory
        self._clock = clock
        self._shutdown = shutdown
        self._wait = wait
        self._repository_seconds = repository_refresh_seconds
        self._installation_seconds = installation_refresh_seconds
        self._batch_limit = batch_limit
        self._loop_wait_seconds = loop_wait_seconds
        self.metrics = RuntimeMetrics() if metrics is None else metrics
        self.health = RuntimeHealth() if health is None else health

    def run_once(self) -> tuple[int, int]:
        if self._shutdown.is_set():
            return 0, 0
        now = self._clock.now()
        with self._factory() as unit_of_work:
            recovered = unit_of_work.refresh_scheduler.recover_expired(
                now=now, limit=self._batch_limit
            )
            requested = unit_of_work.refresh_scheduler.request_due(
                now=now,
                repository_interval_seconds=self._repository_seconds,
                installation_interval_seconds=self._installation_seconds,
                limit=self._batch_limit,
            )
            unit_of_work.commit()
        if recovered:
            self.metrics.increment("lease_recoveries", recovered)
            self.health.last_recovery_at = now
        if requested:
            self.metrics.increment("refresh_requested", requested)
        self.health.database_last_success = now
        return requested, recovered

    def run(self) -> None:
        self.health.reconciler_loop_alive = True
        try:
            while not self._shutdown.is_set():
                self.run_once()
                self._wait(self._loop_wait_seconds)
        finally:
            self.health.reconciler_loop_alive = False
