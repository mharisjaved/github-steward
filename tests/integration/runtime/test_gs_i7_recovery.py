"""Deterministic PostgreSQL crash, restart, and failure-boundary proofs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from github_steward.adapters.postgres.metadata import scheduled_refresh, work_record
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.application.authorization_refresh import (
    ApplyVerifiedAuthorizationObservation,
    AuthorizationApplyResult,
)
from github_steward.application.refresh_execution import (
    ConvergentGitHubRefreshHandler,
    PullRequestRefreshKernel,
    RepositoryReaderFactory,
)
from github_steward.application.runtime import (
    CompletionEffect,
    ReadWorkerRuntime,
    ReconcilerRuntime,
    RefreshWorkHandler,
    WorkExecutionDisposition,
    WorkExecutionResult,
)
from github_steward.domain.github_authorization import (
    GitHubPermissionLevel,
    InstallationAccount,
    InstallationAccountType,
    RepositoryPermissions,
    RepositorySelection,
)
from github_steward.domain.runtime import (
    RefreshTarget,
    RefreshTargetKind,
    VerifiedAuthorizationRefresh,
    VerifiedInstallationFacts,
)
from github_steward.ports.github_authorization import (
    RuntimeBrokerError,
    RuntimeBrokerFailureKind,
    RuntimeCredentialBroker,
)
from github_steward.ports.runtime import (
    ClaimedRefreshWork,
    RuntimeUnitOfWork,
    RuntimeUnitOfWorkFactory,
)

# Earlier than every accepted PostgreSQL fixture so claim_next selects each
# recovery scenario's explicitly requested work in the shared full-suite DB.
NOW = datetime(2020, 9, 1, 12, 0, tzinfo=UTC)


class _Clock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class _Running:
    def is_set(self) -> bool:
        return False


class _Wait:
    def __call__(self, seconds: float) -> bool:
        del seconds
        return False


class _SuccessHandler:
    def __init__(self, effect: CompletionEffect | None = None) -> None:
        self.effect = effect
        self.calls: list[ClaimedRefreshWork] = []

    def execute(
        self, work: ClaimedRefreshWork, **kwargs: object
    ) -> WorkExecutionResult:
        del kwargs
        self.calls.append(work)
        return WorkExecutionResult(
            WorkExecutionDisposition.SUCCEEDED,
            completion_effect=self.effect,
        )


class _RetryHandler:
    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.calls: list[ClaimedRefreshWork] = []

    def execute(
        self, work: ClaimedRefreshWork, **kwargs: object
    ) -> WorkExecutionResult:
        del kwargs
        self.calls.append(work)
        return WorkExecutionResult(
            WorkExecutionDisposition.RETRY,
            not_before_at=self.clock.now() + timedelta(seconds=60),
        )


class _DemandThenFailEffect:
    def __init__(self, child: RefreshTarget, *, fail: bool) -> None:
        self.child = child
        self.fail = fail
        self.calls = 0

    def apply(self, unit_of_work: RuntimeUnitOfWork) -> None:
        self.calls += 1
        unit_of_work.refresh_scheduler.request_refresh(
            self.child,
            now=NOW,
            next_due_at=NOW + timedelta(seconds=300),
        )
        if self.fail:
            raise RuntimeError("injected completion interruption")


class _FailBeforeCommitUnit(PostgresUnitOfWork):
    def commit(self) -> None:
        raise RuntimeError("injected database commit interruption")


class _CompletionFailingFactory:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.calls = 0

    def __call__(self) -> PostgresUnitOfWork:
        self.calls += 1
        if self.calls == 2:
            return _FailBeforeCommitUnit(self.engine)
        return PostgresUnitOfWork(self.engine)


def _request(engine: Engine, target: RefreshTarget) -> None:
    with PostgresUnitOfWork(engine) as unit:
        unit.refresh_scheduler.request_refresh(
            target,
            now=NOW,
            next_due_at=NOW + timedelta(seconds=300),
        )
        unit.commit()


def _worker(
    engine: Engine,
    *,
    handler: object,
    clock: _Clock,
    owner: str,
    factory: RuntimeUnitOfWorkFactory | None = None,
    lease_seconds: int = 5,
) -> ReadWorkerRuntime:
    return ReadWorkerRuntime(
        unit_of_work_factory=(
            (lambda: PostgresUnitOfWork(engine)) if factory is None else factory
        ),
        handler=cast(RefreshWorkHandler, handler),
        clock=clock,
        shutdown=_Running(),
        wait=_Wait(),
        owner=owner,
        lease_seconds=lease_seconds,
    )


def test_claim_committed_then_runtime_disappears_and_same_generation_recovers(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(
        RefreshTargetKind.PULL_REQUEST,
        repository_id=740_001,
        pull_number=17,
    )
    _request(postgres_engine, target)
    with PostgresUnitOfWork(postgres_engine) as unit:
        dead = unit.refresh_scheduler.claim_next(
            owner="disappeared-before-remote", now=NOW, lease_seconds=5
        )
        unit.commit()
    assert dead is not None

    recovered_clock = _Clock(NOW + timedelta(seconds=6))
    reconciler = ReconcilerRuntime(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        clock=recovered_clock,
        shutdown=_Running(),
        wait=_Wait(),
    )
    _, recovered = reconciler.run_once()
    assert recovered == 1
    live = _SuccessHandler()
    assert _worker(
        postgres_engine,
        handler=live,
        clock=recovered_clock,
        owner="replacement-worker",
    ).run_once()
    assert len(live.calls) == 1
    assert live.calls[0].identity.work_record_id == dead.identity.work_record_id
    assert (
        live.calls[0].identity.refresh_generation
        == dead.identity.refresh_generation
        == 1
    )
    with PostgresUnitOfWork(postgres_engine) as unit:
        state = unit.refresh_scheduler.get(target)
    assert state is not None
    assert state.settled_generation == state.materialized_generation == 1


def test_acquisition_failure_retries_without_false_success_then_worker_restarts(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(
        RefreshTargetKind.PULL_REQUEST,
        repository_id=740_002,
        pull_number=18,
    )
    _request(postgres_engine, target)
    clock = _Clock()
    failed = _RetryHandler(clock)
    assert _worker(
        postgres_engine,
        handler=failed,
        clock=clock,
        owner="acquisition-fails",
    ).run_once()
    with postgres_engine.connect() as connection:
        row = (
            connection.execute(
                sa.select(work_record).where(
                    work_record.c.scheduled_refresh_id == target.scheduled_refresh_id
                )
            )
            .mappings()
            .one()
        )
        scheduler = (
            connection.execute(
                sa.select(scheduled_refresh).where(
                    scheduled_refresh.c.scheduled_refresh_id
                    == target.scheduled_refresh_id
                )
            )
            .mappings()
            .one()
        )
    assert row["state"] == "RETRY_WAIT"
    assert scheduler["settled_generation"] == 0

    clock.value = NOW + timedelta(seconds=60)
    succeeded = _SuccessHandler()
    restarted = _worker(
        postgres_engine,
        handler=succeeded,
        clock=clock,
        owner="restarted-after-acquisition-failure",
    )
    assert restarted.run_once()
    assert len(succeeded.calls) == 1
    assert succeeded.calls[0].attempt_number == 2
    assert succeeded.calls[0].identity.work_record_id == str(row["work_record_id"])
    with PostgresUnitOfWork(postgres_engine) as unit:
        state = unit.refresh_scheduler.get(target)
    assert state is not None and state.settled_generation == 1


@pytest.mark.parametrize("failure_mode", ["effect", "database_commit"])
def test_remote_complete_before_local_commit_rolls_back_and_is_recoverable(
    postgres_engine: Engine,
    failure_mode: str,
) -> None:
    suffix = 3 if failure_mode == "effect" else 4
    target = RefreshTarget(
        RefreshTargetKind.PULL_REQUEST,
        repository_id=740_000 + suffix,
        pull_number=20 + suffix,
    )
    child = RefreshTarget(
        RefreshTargetKind.REPOSITORY,
        repository_id=750_000 + suffix,
    )
    _request(postgres_engine, target)
    effect = _DemandThenFailEffect(child, fail=failure_mode == "effect")
    handler = _SuccessHandler(effect)
    selected_factory: RuntimeUnitOfWorkFactory | None = None
    if failure_mode == "database_commit":
        selected_factory = cast(
            RuntimeUnitOfWorkFactory,
            _CompletionFailingFactory(postgres_engine),
        )
    with pytest.raises(RuntimeError, match="injected"):
        _worker(
            postgres_engine,
            handler=handler,
            clock=_Clock(),
            owner=f"interrupted-{failure_mode}",
            factory=selected_factory,
        ).run_once()
    assert len(handler.calls) == 1
    with PostgresUnitOfWork(postgres_engine) as unit:
        assert unit.refresh_scheduler.get(child) is None
        unsettled = unit.refresh_scheduler.get(target)
    assert unsettled is not None and unsettled.settled_generation == 0

    recovered_at = NOW + timedelta(seconds=6)
    with PostgresUnitOfWork(postgres_engine) as unit:
        assert unit.refresh_scheduler.recover_expired(now=recovered_at, limit=10) == 1
        unit.commit()
    replacement = _SuccessHandler()
    assert _worker(
        postgres_engine,
        handler=replacement,
        clock=_Clock(recovered_at),
        owner=f"replacement-{failure_mode}",
    ).run_once()
    assert len(replacement.calls) == 1
    assert (
        replacement.calls[0].identity.work_record_id
        == handler.calls[0].identity.work_record_id
    )
    with PostgresUnitOfWork(postgres_engine) as unit:
        settled = unit.refresh_scheduler.get(target)
    assert settled is not None and settled.settled_generation == 1


def test_success_commit_then_worker_restart_does_not_duplicate_terminal_outcome(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(
        RefreshTargetKind.PULL_REQUEST,
        repository_id=740_005,
        pull_number=25,
    )
    _request(postgres_engine, target)
    handler = _SuccessHandler()
    first = _worker(
        postgres_engine,
        handler=handler,
        clock=_Clock(),
        owner="first-runtime-object",
    )
    assert first.run_once()
    restarted = _worker(
        postgres_engine,
        handler=handler,
        clock=_Clock(),
        owner="restarted-runtime-object",
    )
    assert not restarted.run_once()
    assert len(handler.calls) == 1
    with PostgresUnitOfWork(postgres_engine) as unit:
        state = unit.refresh_scheduler.get(target)
    assert state is not None
    assert state.settled_generation == state.requested_generation == 1


class _RestartingBroker:
    def __init__(self, *, available: bool) -> None:
        self.available = available

    def MintReadToken(self, work_record_id: str) -> object:
        del work_record_id
        raise AssertionError("authorization work cannot mint")

    def ObserveAuthorization(self, work_record_id: str) -> VerifiedAuthorizationRefresh:
        del work_record_id
        if not self.available:
            raise RuntimeBrokerError(
                RuntimeBrokerFailureKind.TRANSIENT,
                "local broker unavailable",
            )
        permissions = RepositoryPermissions(
            GitHubPermissionLevel.READ,
            GitHubPermissionLevel.READ,
            GitHubPermissionLevel.READ,
            GitHubPermissionLevel.READ,
        )
        return VerifiedAuthorizationRefresh(
            VerifiedInstallationFacts(
                840_006,
                99,
                InstallationAccount(44, InstallationAccountType.ORGANIZATION),
                permissions,
                RepositorySelection.SELECTED,
                None,
                NOW,
                "c" * 64,
            ),
            (),
        )

    def InvalidateReadToken(self, work_record_id: str) -> None:
        del work_record_id
        raise AssertionError("authorization work cannot invalidate")


class _NoOpAuthorizationWriter:
    def __init__(self) -> None:
        self.calls = 0

    def apply_in_unit(
        self, facts: VerifiedAuthorizationRefresh, unit_of_work: object
    ) -> AuthorizationApplyResult:
        del facts, unit_of_work
        self.calls += 1
        return AuthorizationApplyResult((), (), ())


def _authorization_handler(
    engine: Engine,
    *,
    broker: _RestartingBroker,
    writer: _NoOpAuthorizationWriter,
    clock: _Clock,
) -> ConvergentGitHubRefreshHandler:
    return ConvergentGitHubRefreshHandler(
        unit_of_work_factory=lambda: PostgresUnitOfWork(engine),
        broker=cast(RuntimeCredentialBroker, broker),
        repository_reader_factory=cast(RepositoryReaderFactory, object()),
        pull_request_kernel=cast(PullRequestRefreshKernel, object()),
        authorization_writer=cast(ApplyVerifiedAuthorizationObservation, writer),
        clock=clock,
    )


def test_broker_unavailability_then_restart_has_no_false_success_or_expansion(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(
        RefreshTargetKind.AUTHORIZATION,
        installation_id=840_006,
    )
    _request(postgres_engine, target)
    clock = _Clock()
    writer = _NoOpAuthorizationWriter()
    unavailable = _authorization_handler(
        postgres_engine,
        broker=_RestartingBroker(available=False),
        writer=writer,
        clock=clock,
    )
    assert _worker(
        postgres_engine,
        handler=unavailable,
        clock=clock,
        owner="broker-unavailable",
    ).run_once()
    assert writer.calls == 0
    with PostgresUnitOfWork(postgres_engine) as unit:
        state = unit.refresh_scheduler.get(target)
    assert state is not None and state.settled_generation == 0

    clock.value = NOW + timedelta(seconds=60)
    restarted = _authorization_handler(
        postgres_engine,
        broker=_RestartingBroker(available=True),
        writer=writer,
        clock=clock,
    )
    assert _worker(
        postgres_engine,
        handler=restarted,
        clock=clock,
        owner="broker-restarted",
    ).run_once()
    assert writer.calls == 1
    with PostgresUnitOfWork(postgres_engine) as unit:
        state = unit.refresh_scheduler.get(target)
    assert state is not None and state.settled_generation == 1


def test_reconciler_restart_preserves_due_demand_without_duplicate_generation(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(
        RefreshTargetKind.REPOSITORY,
        repository_id=740_007,
    )
    _request(postgres_engine, target)
    with PostgresUnitOfWork(postgres_engine) as unit:
        first = unit.refresh_scheduler.claim_next(
            owner="settle-initial", now=NOW, lease_seconds=5
        )
        unit.commit()
    assert first is not None
    with PostgresUnitOfWork(postgres_engine) as unit:
        assert unit.refresh_scheduler.complete_success(work=first, now=NOW)
        unit.commit()
    with postgres_engine.begin() as connection:
        connection.execute(
            scheduled_refresh.update().values(next_due_at=NOW + timedelta(days=1))
        )
        connection.execute(
            scheduled_refresh.update()
            .where(
                scheduled_refresh.c.scheduled_refresh_id == target.scheduled_refresh_id
            )
            .values(next_due_at=NOW, not_before_at=NOW)
        )

    first_reconciler = ReconcilerRuntime(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        clock=_Clock(),
        shutdown=_Running(),
        wait=_Wait(),
    )
    assert first_reconciler.run_once()[0] == 1
    restarted_reconciler = ReconcilerRuntime(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        clock=_Clock(),
        shutdown=_Running(),
        wait=_Wait(),
    )
    assert restarted_reconciler.run_once()[0] == 0
    with postgres_engine.connect() as connection:
        state = (
            connection.execute(
                sa.select(scheduled_refresh).where(
                    scheduled_refresh.c.scheduled_refresh_id
                    == target.scheduled_refresh_id
                )
            )
            .mappings()
            .one()
        )
        generations = (
            connection.execute(
                sa.select(work_record.c.refresh_generation)
                .where(
                    work_record.c.scheduled_refresh_id == target.scheduled_refresh_id
                )
                .order_by(work_record.c.refresh_generation)
            )
            .scalars()
            .all()
        )
    assert (
        state["requested_generation"],
        state["materialized_generation"],
        state["settled_generation"],
    ) == (2, 2, 1)
    assert generations == [1, 2]
