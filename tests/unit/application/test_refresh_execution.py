"""Behavior tests for the real convergent GS-I7 work dispatcher."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

import pytest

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
    LeaseRenewer,
    ShutdownSignal,
    WorkExecutionDisposition,
    WorkExecutionResult,
)
from github_steward.domain.acquisition import AcquisitionError, AcquisitionOutcome
from github_steward.domain.github_authorization import (
    GitHubPermissionLevel,
    InstallationAccount,
    InstallationAccountType,
    InstallationObservationV1,
    RepositoryAuthorizationV1,
    RepositoryPermissions,
    RepositoryRoute,
    RepositorySelection,
)
from github_steward.domain.runtime import (
    GitHubWorkIdentity,
    GitHubWorkType,
    MaterializationDisposition,
    RateLimitHeaders,
    RefreshTarget,
    RefreshTargetKind,
    RuntimeMetrics,
    VerifiedAuthorizationRefresh,
    VerifiedInstallationFacts,
    VerifiedRepositoryRelationship,
    WorkOrigin,
)
from github_steward.ports.github import RepositoryScanLimits, RepositoryScanResult
from github_steward.ports.github_authorization import (
    MintReadTokenGrant,
    RuntimeCredentialBroker,
)
from github_steward.ports.persistence import LeaseToken, WorkLease, WorkRecordId
from github_steward.ports.runtime import (
    ClaimedRefreshWork,
    RefreshRequestResult,
    RuntimeUnitOfWork,
    RuntimeUnitOfWorkFactory,
)
from github_steward.ports.secrets import OpaqueBearerToken

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
REPOSITORY_ID = 780_001
INSTALLATION_ID = 880_001


def _permissions() -> RepositoryPermissions:
    return RepositoryPermissions(*([GitHubPermissionLevel.READ] * 4))


def _authorization(*, version: int = 1) -> RepositoryAuthorizationV1:
    observation = InstallationObservationV1(
        str(uuid4()),
        INSTALLATION_ID,
        99,
        InstallationAccount(44, InstallationAccountType.ORGANIZATION),
        RepositorySelection.SELECTED,
        _permissions(),
        False,
        None,
        NOW,
        "a" * 64,
    )
    return RepositoryAuthorizationV1.derive(
        repository_id=REPOSITORY_ID,
        authorization_version=version,
        installation=observation,
        installation_id=INSTALLATION_ID,
        route=RepositoryRoute("owner", "repository"),
        installation_account_id=44,
        repository_selected=True,
        route_verified=True,
        granted_permissions=_permissions(),
        updated_at=NOW,
    )


def _facts() -> VerifiedAuthorizationRefresh:
    return VerifiedAuthorizationRefresh(
        VerifiedInstallationFacts(
            INSTALLATION_ID,
            99,
            InstallationAccount(44, InstallationAccountType.ORGANIZATION),
            _permissions(),
            RepositorySelection.SELECTED,
            None,
            NOW,
            "b" * 64,
        ),
        (
            VerifiedRepositoryRelationship(
                REPOSITORY_ID,
                RepositoryRoute("owner", "repository"),
                1,
                True,
                INSTALLATION_ID,
                44,
                _permissions(),
                "c" * 64,
            ),
        ),
    )


def _work(work_type: GitHubWorkType) -> ClaimedRefreshWork:
    identifier = str(uuid4())
    repository_id = (
        None
        if work_type is GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION
        else REPOSITORY_ID
    )
    pull_number = (
        17 if work_type is GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST else None
    )
    installation_id = (
        INSTALLATION_ID
        if work_type is GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION
        else None
    )
    return ClaimedRefreshWork(
        GitHubWorkIdentity(
            identifier,
            "github",
            work_type,
            repository_id,
            pull_number,
            installation_id,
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


class _Clock:
    def now(self) -> datetime:
        return NOW


class _Shutdown:
    def is_set(self) -> bool:
        return False


class _Renewer:
    def __init__(self, *values: bool) -> None:
        self.values = list(values or (True, True))

    def renew(self) -> bool:
        return self.values.pop(0)


class _AuthorizationRepository:
    def __init__(self, value: RepositoryAuthorizationV1 | None) -> None:
        self.value = value

    def get_repository_authorization(
        self, repository_id: int
    ) -> RepositoryAuthorizationV1 | None:
        if self.value is not None and self.value.repository_id == repository_id:
            return self.value
        return None


class _Scheduler:
    def __init__(self, tracked: tuple[int, ...] = ()) -> None:
        self.tracked = tracked
        self.reject_tracked = False
        self.requests: list[RefreshTarget] = []

    def list_tracked_pull_numbers(
        self, repository_id: int, *, maximum: int
    ) -> tuple[int, ...]:
        del repository_id, maximum
        if self.reject_tracked:
            raise ValueError("tracked-set ceiling")
        return self.tracked

    def request_refresh(
        self,
        target: RefreshTarget,
        *,
        now: datetime,
        next_due_at: datetime,
    ) -> RefreshRequestResult:
        del now, next_due_at
        self.requests.append(target)
        return RefreshRequestResult(
            target.scheduled_refresh_id,
            1,
            MaterializationDisposition.MATERIALIZED,
            None,
        )


class _Unit:
    def __init__(
        self,
        authorization: RepositoryAuthorizationV1 | None,
        scheduler: _Scheduler,
    ) -> None:
        self.github_authorization = _AuthorizationRepository(authorization)
        self.refresh_scheduler = scheduler

    def __enter__(self) -> _Unit:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None


def _factory(
    authorization: RepositoryAuthorizationV1 | None, scheduler: _Scheduler
) -> RuntimeUnitOfWorkFactory:
    def create() -> RuntimeUnitOfWork:
        return cast(RuntimeUnitOfWork, _Unit(authorization, scheduler))

    return create


class _Broker:
    def __init__(self, facts: VerifiedAuthorizationRefresh) -> None:
        self.facts = facts
        self.mints = 0
        self.invalidations = 0

    def MintReadToken(self, work_record_id: str) -> MintReadTokenGrant:
        del work_record_id
        self.mints += 1
        return MintReadTokenGrant(
            OpaqueBearerToken(f"synthetic-token-{self.mints}"),
            REPOSITORY_ID,
            1,
            NOW + timedelta(hours=1),
        )

    def ObserveAuthorization(self, work_record_id: str) -> VerifiedAuthorizationRefresh:
        del work_record_id
        return self.facts

    def InvalidateReadToken(self, work_record_id: str) -> None:
        del work_record_id
        self.invalidations += 1


class _Reader:
    def __init__(
        self,
        outcomes: list[RepositoryScanResult | AcquisitionError],
        headers: RateLimitHeaders | None = None,
    ) -> None:
        self.outcomes = outcomes
        self._headers = headers

    @property
    def last_rate_limits(self) -> RateLimitHeaders | None:
        return self._headers

    def read_repository_open_pulls(
        self, *, limits: RepositoryScanLimits
    ) -> RepositoryScanResult:
        del limits
        value = self.outcomes.pop(0)
        if isinstance(value, AcquisitionError):
            raise value
        return value

    def __enter__(self) -> _Reader:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _ReaderFactory:
    def __init__(self, reader: _Reader) -> None:
        self.reader = reader

    def __call__(self, **kwargs: object) -> _Reader:
        del kwargs
        return self.reader


class _Effect:
    def __init__(self) -> None:
        self.applied = 0

    def apply(self, unit_of_work: RuntimeUnitOfWork) -> None:
        del unit_of_work
        self.applied += 1


class _Kernel:
    def __init__(self, value: _Effect | AcquisitionError) -> None:
        self.value = value

    def acquire(self, **kwargs: object) -> CompletionEffect:
        del kwargs
        if isinstance(self.value, AcquisitionError):
            raise self.value
        return self.value


class _Writer:
    def __init__(self, changed: tuple[int, ...] = ()) -> None:
        self.changed = changed
        self.calls = 0

    def apply_in_unit(
        self, facts: VerifiedAuthorizationRefresh, unit_of_work: object
    ) -> AuthorizationApplyResult:
        del facts, unit_of_work
        self.calls += 1
        return AuthorizationApplyResult((), self.changed, ())


def _handler(
    *,
    reader: _Reader | None = None,
    kernel: _Kernel | None = None,
    writer: _Writer | None = None,
    authorization: RepositoryAuthorizationV1 | None = None,
    scheduler: _Scheduler | None = None,
    broker: _Broker | None = None,
    limits: RepositoryScanLimits | None = None,
    metrics: RuntimeMetrics | None = None,
) -> tuple[ConvergentGitHubRefreshHandler, _Scheduler, _Broker, _Writer]:
    selected_scheduler = _Scheduler() if scheduler is None else scheduler
    selected_broker = _Broker(_facts()) if broker is None else broker
    selected_writer = _Writer() if writer is None else writer
    selected_reader = (
        _Reader([RepositoryScanResult(REPOSITORY_ID, (), (), ())])
        if reader is None
        else reader
    )
    selected_kernel = _Kernel(_Effect()) if kernel is None else kernel
    handler = ConvergentGitHubRefreshHandler(
        unit_of_work_factory=_factory(
            _authorization() if authorization is None else authorization,
            selected_scheduler,
        ),
        broker=cast(RuntimeCredentialBroker, selected_broker),
        repository_reader_factory=cast(
            RepositoryReaderFactory, _ReaderFactory(selected_reader)
        ),
        pull_request_kernel=cast(PullRequestRefreshKernel, selected_kernel),
        authorization_writer=cast(
            ApplyVerifiedAuthorizationObservation, selected_writer
        ),
        clock=_Clock(),
        repository_limits=limits,
        metrics=metrics,
    )
    return handler, selected_scheduler, selected_broker, selected_writer


def _execute(
    handler: ConvergentGitHubRefreshHandler,
    work_type: GitHubWorkType,
    renewer: _Renewer | None = None,
) -> WorkExecutionResult:
    return handler.execute(
        _work(work_type),
        renewer=cast(LeaseRenewer, _Renewer() if renewer is None else renewer),
        shutdown=cast(ShutdownSignal, _Shutdown()),
    )


def test_repository_success_unions_remote_and_tracked_then_fans_out_atomically() -> (
    None
):
    metrics = RuntimeMetrics()
    scheduler = _Scheduler((2, 3))
    handler, _, _, _ = _handler(
        reader=_Reader([RepositoryScanResult(REPOSITORY_ID, (1, 2), ("a" * 64,), ())]),
        scheduler=scheduler,
        metrics=metrics,
    )
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY)
    assert result.disposition is WorkExecutionDisposition.SUCCEEDED
    assert result.completion_effect is not None
    result.completion_effect.apply(cast(RuntimeUnitOfWork, _Unit(None, scheduler)))
    assert [item.pull_number for item in scheduler.requests] == [1, 2, 3]
    assert metrics.counters == {"repository_scans": 1, "pr_refresh_demand": 3}


@pytest.mark.parametrize("renewals", [(False,), (True, False)])
def test_repository_lost_renewal_retries_without_remote_fanout(
    renewals: tuple[bool, ...],
) -> None:
    handler, scheduler, _, _ = _handler()
    result = _execute(
        handler,
        GitHubWorkType.REFRESH_GITHUB_REPOSITORY,
        _Renewer(*renewals),
    )
    assert result.disposition is WorkExecutionDisposition.RETRY
    assert scheduler.requests == []


def test_repository_local_and_fanout_ceilings_are_terminal_and_all_or_nothing() -> None:
    scheduler = _Scheduler((1, 2))
    scheduler.reject_tracked = True
    handler, _, _, _ = _handler(scheduler=scheduler)
    assert (
        _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY).disposition
        is WorkExecutionDisposition.TERMINAL
    )
    scheduler.reject_tracked = False
    handler, _, _, _ = _handler(
        scheduler=scheduler,
        reader=_Reader([RepositoryScanResult(REPOSITORY_ID, (1, 2), (), ())]),
        limits=RepositoryScanLimits(maximum_pr_refreshes_materialized_per_pass=1),
    )
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY)
    assert result.disposition is WorkExecutionDisposition.TERMINAL
    assert scheduler.requests == []


@pytest.mark.parametrize(
    "outcome",
    [
        AcquisitionOutcome.TRANSPORT_ERROR,
        AcquisitionOutcome.TIMEOUT,
        AcquisitionOutcome.UPSTREAM_SERVER_ERROR,
    ],
)
def test_repository_transient_failures_retry_after_floor(
    outcome: AcquisitionOutcome,
) -> None:
    handler, _, _, _ = _handler(reader=_Reader([AcquisitionError(outcome, "fake")]))
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY)
    assert result.disposition is WorkExecutionDisposition.RETRY
    assert result.not_before_at == NOW + timedelta(seconds=60)


def test_repository_rate_limit_obeys_reset_and_records_metrics() -> None:
    metrics = RuntimeMetrics()
    headers = RateLimitHeaders(remaining=0, reset_epoch=int(NOW.timestamp()) + 90)
    handler, _, _, _ = _handler(
        reader=_Reader(
            [AcquisitionError(AcquisitionOutcome.RATE_LIMITED, "fake")], headers
        ),
        metrics=metrics,
    )
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY)
    assert result.not_before_at == NOW + timedelta(seconds=90)
    assert metrics.counters == {"primary_rate_limit": 1}
    assert metrics.gauges == {"rate_limit_delay": 90.0}


def test_repository_credential_is_invalidated_and_reminted_once() -> None:
    reader = _Reader(
        [
            AcquisitionError(AcquisitionOutcome.FORBIDDEN, "stale"),
            RepositoryScanResult(REPOSITORY_ID, (), (), ()),
        ]
    )
    handler, _, broker, _ = _handler(reader=reader)
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY)
    assert result.disposition is WorkExecutionDisposition.SUCCEEDED
    assert (broker.invalidations, broker.mints) == (1, 2)


def test_second_credential_failure_is_terminal_and_requests_authorization() -> None:
    scheduler = _Scheduler()
    reader = _Reader(
        [
            AcquisitionError(AcquisitionOutcome.FORBIDDEN, "stale"),
            AcquisitionError(AcquisitionOutcome.FORBIDDEN, "fresh"),
        ]
    )
    handler, _, _, _ = _handler(reader=reader, scheduler=scheduler)
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY)
    assert result.disposition is WorkExecutionDisposition.TERMINAL
    assert result.completion_effect is not None
    result.completion_effect.apply(cast(RuntimeUnitOfWork, _Unit(None, scheduler)))
    assert scheduler.requests == [
        RefreshTarget(RefreshTargetKind.AUTHORIZATION, installation_id=INSTALLATION_ID)
    ]


def test_repository_permanent_acquisition_failure_has_zero_fanout() -> None:
    scheduler = _Scheduler()
    handler, _, _, _ = _handler(
        reader=_Reader(
            [AcquisitionError(AcquisitionOutcome.MALFORMED_RESPONSE, "fake")]
        ),
        scheduler=scheduler,
    )
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY)
    assert result.disposition is WorkExecutionDisposition.TERMINAL
    assert scheduler.requests == []


def test_pull_request_success_returns_kernel_effect() -> None:
    effect = _Effect()
    handler, _, _, _ = _handler(kernel=_Kernel(effect))
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST)
    assert result.disposition is WorkExecutionDisposition.SUCCEEDED
    assert result.completion_effect is effect


@pytest.mark.parametrize(
    ("outcome", "disposition", "delay"),
    [
        (
            AcquisitionOutcome.RATE_LIMITED,
            WorkExecutionDisposition.RETRY,
            timedelta(seconds=60),
        ),
        (
            AcquisitionOutcome.TRANSPORT_ERROR,
            WorkExecutionDisposition.RETRY,
            timedelta(seconds=60),
        ),
        (
            AcquisitionOutcome.MALFORMED_RESPONSE,
            WorkExecutionDisposition.TERMINAL,
            None,
        ),
    ],
)
def test_pull_request_failure_classification(
    outcome: AcquisitionOutcome,
    disposition: WorkExecutionDisposition,
    delay: timedelta | None,
) -> None:
    handler, _, _, _ = _handler(kernel=_Kernel(AcquisitionError(outcome, "fake")))
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST)
    assert result.disposition is disposition
    assert result.not_before_at == (None if delay is None else NOW + delay)


def test_authorization_observation_applies_locally_and_requests_changed_repo() -> None:
    scheduler = _Scheduler()
    writer = _Writer((REPOSITORY_ID,))
    metrics = RuntimeMetrics()
    handler, _, _, _ = _handler(scheduler=scheduler, writer=writer, metrics=metrics)
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION)
    assert result.disposition is WorkExecutionDisposition.SUCCEEDED
    assert result.completion_effect is not None
    result.completion_effect.apply(cast(RuntimeUnitOfWork, _Unit(None, scheduler)))
    assert writer.calls == 1
    assert scheduler.requests == [
        RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=REPOSITORY_ID)
    ]
    assert metrics.counters == {"authorization_refresh": 1}


def test_missing_or_changed_authorization_epoch_fails_closed() -> None:
    scheduler = _Scheduler()
    handler, _, _, _ = _handler(authorization=None, scheduler=scheduler)
    # The helper's None means use the normal authorization; explicitly replace
    # the factory to exercise absent trusted state.
    handler._factory = _factory(None, scheduler)
    with pytest.raises(RuntimeError, match="epoch changed"):
        _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY)
    changed = _authorization(version=2)
    handler._factory = _factory(changed, scheduler)
    with pytest.raises(RuntimeError, match="epoch changed"):
        _execute(handler, GitHubWorkType.REFRESH_GITHUB_REPOSITORY)
