"""Behavior tests for the real convergent GS-I7 work dispatcher."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

import pytest

from github_steward.adapters.canonicalization.rfc8785 import envelope_payload
from github_steward.application.authorization_refresh import (
    ApplyVerifiedAuthorizationObservation,
    AuthorizationApplyResult,
)
from github_steward.application.preparedness import CoherentRecordedAcquisitionService
from github_steward.application.refresh_execution import (
    ConvergentGitHubRefreshHandler,
    PreparednessPipelineFactory,
    PreparednessPullRequestKernel,
    ProfileReferenceResolver,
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
from github_steward.domain.acquisition import (
    AcquisitionError,
    AcquisitionOutcome,
    RepositoryTarget,
)
from github_steward.domain.canonical import Digest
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
from github_steward.domain.preparedness import PreparednessReasonCode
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
from github_steward.ports.github import (
    CoherentAcquisitionFailure,
    EvidenceFacet,
    RecordedFacet,
    RecordedGitHubResponse,
    RepositoryScanLimits,
    RepositoryScanResult,
)
from github_steward.ports.github_authorization import (
    MintReadTokenGrant,
    RuntimeBrokerError,
    RuntimeBrokerFailureKind,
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


def _work(work_type: GitHubWorkType, *, attempt_number: int = 1) -> ClaimedRefreshWork:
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
        attempt_number,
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
    def __init__(
        self,
        facts: VerifiedAuthorizationRefresh,
        *,
        mint_failures: tuple[RuntimeBrokerError | None, ...] = (),
        observation_failure: RuntimeBrokerError | None = None,
    ) -> None:
        self.facts = facts
        self.mint_failures = list(mint_failures)
        self.observation_failure = observation_failure
        self.mints = 0
        self.invalidations = 0

    def MintReadToken(self, work_record_id: str) -> MintReadTokenGrant:
        del work_record_id
        self.mints += 1
        if self.mint_failures:
            failure = self.mint_failures.pop(0)
            if failure is not None:
                raise failure
        return MintReadTokenGrant(
            OpaqueBearerToken(f"synthetic-token-{self.mints}"),
            REPOSITORY_ID,
            1,
            NOW + timedelta(hours=1),
        )

    def ObserveAuthorization(self, work_record_id: str) -> VerifiedAuthorizationRefresh:
        del work_record_id
        if self.observation_failure is not None:
            raise self.observation_failure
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
    def __init__(self, *values: _Effect | CoherentAcquisitionFailure) -> None:
        self.values = list(values)
        self.calls = 0

    def acquire(self, **kwargs: object) -> CompletionEffect:
        del kwargs
        self.calls += 1
        value = self.values.pop(0)
        if isinstance(value, CoherentAcquisitionFailure):
            raise value
        return value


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
    *,
    attempt_number: int = 1,
) -> WorkExecutionResult:
    return handler.execute(
        _work(work_type, attempt_number=attempt_number),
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


def test_pull_request_lost_lease_is_bounded_before_remote_acquisition() -> None:
    def no_pipeline(**kwargs: object) -> object:
        del kwargs
        raise AssertionError("lost ownership must prevent acquisition")

    kernel = PreparednessPullRequestKernel(
        pipeline_factory=cast(PreparednessPipelineFactory, no_pipeline),
        profile_reference_resolver=cast(ProfileReferenceResolver, lambda _: None),
    )
    handler, _, _, _ = _handler(kernel=cast(_Kernel, kernel))
    result = _execute(
        handler,
        GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST,
        _Renewer(False),
    )
    assert result.disposition is WorkExecutionDisposition.RETRY
    assert result.not_before_at == NOW
    assert result.completion_effect is None


def _coherent_failure(
    outcome: AcquisitionOutcome,
    *,
    headers: RateLimitHeaders | None = None,
) -> CoherentAcquisitionFailure:
    reason = {
        AcquisitionOutcome.FORBIDDEN: PreparednessReasonCode.EVIDENCE_PERMISSION_DENIED,
        AcquisitionOutcome.RATE_LIMITED: PreparednessReasonCode.EVIDENCE_RATE_LIMITED,
        AcquisitionOutcome.TRANSPORT_ERROR: (
            PreparednessReasonCode.EVIDENCE_TRANSPORT_UNCERTAIN
        ),
        AcquisitionOutcome.UPSTREAM_SERVER_ERROR: (
            PreparednessReasonCode.EVIDENCE_TRANSPORT_UNCERTAIN
        ),
        AcquisitionOutcome.MALFORMED_RESPONSE: (
            PreparednessReasonCode.EVIDENCE_MALFORMED_RESPONSE
        ),
    }[outcome]
    return CoherentAcquisitionFailure(
        reason,
        "secret-free classified failure",
        outcome=outcome,
        rate_limits=headers,
    )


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
    handler, _, _, _ = _handler(kernel=_Kernel(_coherent_failure(outcome)))
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST)
    assert result.disposition is disposition
    assert result.not_before_at == (None if delay is None else NOW + delay)


class _FailingRealEvidence:
    def __init__(
        self,
        outcome: AcquisitionOutcome,
        headers: RateLimitHeaders | None = None,
    ) -> None:
        self.outcome = outcome
        self.headers = headers

    def read_anchor(self, target: RepositoryTarget) -> RecordedGitHubResponse:
        del target
        raise AcquisitionError(
            self.outcome,
            "bounded real acquisition failure",
            rate_limits=self.headers,
        )

    def read_facet(
        self,
        target: RepositoryTarget,
        *,
        head_sha: str,
        facet: EvidenceFacet,
    ) -> RecordedFacet:
        del target, head_sha, facet
        raise AssertionError("facets must not be read after anchor failure")


class _RealServiceKernel:
    def __init__(self, service: CoherentRecordedAcquisitionService) -> None:
        self.service = service

    def acquire(self, **kwargs: object) -> CompletionEffect:
        del kwargs
        self.service.acquire(RepositoryTarget("owner", "repository", 17))
        raise AssertionError("the failing service cannot return")


def test_real_gs_i4_failure_boundary_reaches_runtime_classification() -> None:
    headers = RateLimitHeaders(
        remaining=0,
        reset_epoch=int(NOW.timestamp()) + 75,
        resource="core",
    )
    service = CoherentRecordedAcquisitionService(
        evidence=_FailingRealEvidence(AcquisitionOutcome.RATE_LIMITED, headers),
        clock=_Clock(),
        envelope_factory=envelope_payload,
        acquisition_configuration_digest=Digest("d" * 64),
    )
    handler, _, _, _ = _handler(kernel=cast(_Kernel, _RealServiceKernel(service)))
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST)
    assert result.disposition is WorkExecutionDisposition.RETRY
    assert result.not_before_at == NOW + timedelta(seconds=75)
    assert result.completion_effect is None


def test_pull_request_invalidates_and_remints_once_then_restarts_acquisition() -> None:
    effect = _Effect()
    kernel = _Kernel(_coherent_failure(AcquisitionOutcome.FORBIDDEN), effect)
    handler, _, broker, _ = _handler(kernel=kernel)
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST)
    assert result.disposition is WorkExecutionDisposition.SUCCEEDED
    assert result.completion_effect is effect
    assert (kernel.calls, broker.invalidations, broker.mints) == (2, 1, 2)


def test_pull_request_second_credential_failure_stops_and_reconciles() -> None:
    scheduler = _Scheduler()
    kernel = _Kernel(
        _coherent_failure(AcquisitionOutcome.FORBIDDEN),
        _coherent_failure(AcquisitionOutcome.FORBIDDEN),
    )
    handler, _, broker, _ = _handler(kernel=kernel, scheduler=scheduler)
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST)
    assert result.disposition is WorkExecutionDisposition.TERMINAL
    assert (kernel.calls, broker.invalidations, broker.mints) == (2, 1, 2)
    assert result.completion_effect is not None
    result.completion_effect.apply(cast(RuntimeUnitOfWork, _Unit(None, scheduler)))
    assert scheduler.requests == [
        RefreshTarget(RefreshTargetKind.AUTHORIZATION, installation_id=INSTALLATION_ID)
    ]


@pytest.mark.parametrize(
    ("headers", "attempt_number", "delay", "metric"),
    [
        (
            RateLimitHeaders(remaining=0, reset_epoch=int(NOW.timestamp()) + 90),
            1,
            90,
            "primary_rate_limit",
        ),
        (
            RateLimitHeaders(remaining=10, retry_after_seconds=45),
            1,
            45,
            "secondary_rate_limit",
        ),
        (
            RateLimitHeaders(remaining=10, reset_epoch=int(NOW.timestamp()) + 120),
            1,
            120,
            "secondary_rate_limit",
        ),
        (RateLimitHeaders(), 1, 60, "secondary_rate_limit"),
        (RateLimitHeaders(), 2, 120, "secondary_rate_limit"),
        (RateLimitHeaders(), 3, 240, "secondary_rate_limit"),
        (RateLimitHeaders(), 20, 900, "secondary_rate_limit"),
    ],
)
def test_pull_request_rate_limit_policy_uses_headers_and_attempt_progression(
    headers: RateLimitHeaders,
    attempt_number: int,
    delay: int,
    metric: str,
) -> None:
    metrics = RuntimeMetrics()
    handler, _, _, _ = _handler(
        kernel=_Kernel(
            _coherent_failure(AcquisitionOutcome.RATE_LIMITED, headers=headers)
        ),
        metrics=metrics,
    )
    result = _execute(
        handler,
        GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST,
        attempt_number=attempt_number,
    )
    assert result.disposition is WorkExecutionDisposition.RETRY
    assert result.not_before_at == NOW + timedelta(seconds=delay)
    assert result.completion_effect is None
    assert metrics.counters == {metric: 1}


@pytest.mark.parametrize(
    ("kind", "disposition"),
    [
        (RuntimeBrokerFailureKind.TRANSIENT, WorkExecutionDisposition.RETRY),
        (RuntimeBrokerFailureKind.AUTHORIZATION, WorkExecutionDisposition.TERMINAL),
        (RuntimeBrokerFailureKind.TERMINAL, WorkExecutionDisposition.TERMINAL),
    ],
)
def test_expected_broker_failures_are_bounded_not_successful(
    kind: RuntimeBrokerFailureKind,
    disposition: WorkExecutionDisposition,
) -> None:
    broker = _Broker(
        _facts(),
        mint_failures=(RuntimeBrokerError(kind, "secret-free broker failure"),),
    )
    handler, _, _, _ = _handler(broker=broker)
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST)
    assert result.disposition is disposition
    assert (
        result.completion_effect is None
        or kind is RuntimeBrokerFailureKind.AUTHORIZATION
    )


def test_authorization_broker_unavailability_is_retryable_not_successful() -> None:
    broker = _Broker(
        _facts(),
        observation_failure=RuntimeBrokerError(
            RuntimeBrokerFailureKind.TRANSIENT, "broker unavailable"
        ),
    )
    handler, _, _, _ = _handler(broker=broker)
    result = _execute(handler, GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION)
    assert result.disposition is WorkExecutionDisposition.RETRY
    assert result.not_before_at == NOW + timedelta(seconds=60)
    assert result.completion_effect is None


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


@pytest.mark.parametrize(
    "work_type",
    [
        GitHubWorkType.REFRESH_GITHUB_REPOSITORY,
        GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST,
    ],
)
def test_missing_or_changed_authorization_epoch_is_bounded_and_fails_closed(
    work_type: GitHubWorkType,
) -> None:
    scheduler = _Scheduler()
    handler, _, _, _ = _handler(authorization=None, scheduler=scheduler)
    # The helper's None means use the normal authorization; explicitly replace
    # the factory to exercise absent trusted state.
    handler._factory = _factory(None, scheduler)
    missing = _execute(handler, work_type)
    assert missing.disposition is WorkExecutionDisposition.TERMINAL
    assert missing.completion_effect is None
    changed = _authorization(version=2)
    handler._factory = _factory(changed, scheduler)
    mismatched = _execute(handler, work_type)
    assert mismatched.disposition is WorkExecutionDisposition.TERMINAL
    assert mismatched.completion_effect is not None
    mismatched.completion_effect.apply(cast(RuntimeUnitOfWork, _Unit(None, scheduler)))
    assert scheduler.requests == [
        RefreshTarget(RefreshTargetKind.AUTHORIZATION, installation_id=INSTALLATION_ID)
    ]
