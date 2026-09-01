"""Work-type dispatch for read-only GitHub refresh execution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from types import TracebackType
from typing import Protocol, cast

from github_steward.application.authorization_refresh import (
    ApplyVerifiedAuthorizationObservation,
)
from github_steward.application.preparedness import (
    DeterministicPreparednessPipeline,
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
from github_steward.domain.github_authorization import RepositoryAuthorizationV1
from github_steward.domain.preparedness import (
    PreparednessReasonCode,
    ProfileReference,
    PullRequestIdentity,
)
from github_steward.domain.runtime import (
    GitHubWorkType,
    RateLimitHeaders,
    RefreshTarget,
    RefreshTargetKind,
    RuntimeMetrics,
    VerifiedAuthorizationRefresh,
    rate_limit_not_before,
)
from github_steward.ports.clock import Clock
from github_steward.ports.github import (
    CoherentAcquisitionFailure,
    CoherentAcquisitionResult,
    RepositoryReadPort,
    RepositoryScanLimits,
    RepositoryScanResult,
)
from github_steward.ports.github_authorization import (
    MintReadTokenGrant,
    RuntimeBrokerError,
    RuntimeBrokerFailureKind,
    RuntimeCredentialBroker,
)
from github_steward.ports.persistence import ProcessingUnitOfWork
from github_steward.ports.runtime import (
    ClaimedRefreshWork,
    RuntimeUnitOfWork,
    RuntimeUnitOfWorkFactory,
)


class RepositoryReaderContext(Protocol):
    def __enter__(self) -> RepositoryReadPort: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


class RepositoryReaderFactory(Protocol):
    def __call__(
        self,
        *,
        grant: MintReadTokenGrant,
        authorization: RepositoryAuthorizationV1,
    ) -> RepositoryReaderContext: ...


class PullRequestRefreshKernel(Protocol):
    """Compose GS-I4 A/pass1/B/pass2/C and return atomic local writes."""

    def acquire(
        self,
        *,
        work: ClaimedRefreshWork,
        grant: MintReadTokenGrant,
        authorization: RepositoryAuthorizationV1,
        renewer: LeaseRenewer,
        shutdown: ShutdownSignal,
    ) -> CompletionEffect: ...


class PreparednessPipelineFactory(Protocol):
    def __call__(
        self,
        *,
        grant: MintReadTokenGrant,
        authorization: RepositoryAuthorizationV1,
    ) -> DeterministicPreparednessPipeline: ...


class ProfileReferenceResolver(Protocol):
    def __call__(self, repository_id: int) -> ProfileReference: ...


class _LeaseOwnershipLost(RuntimeError):
    """Expected bounded loss of the accepted GS-I2 lease."""


@dataclass(frozen=True, slots=True)
class _PreparednessCompletionEffect:
    pipeline: DeterministicPreparednessPipeline
    acquired: CoherentAcquisitionResult
    expected_identity: PullRequestIdentity
    profile_reference: ProfileReference

    def apply(self, unit_of_work: RuntimeUnitOfWork) -> None:
        self.pipeline.persist_acquired(
            unit=cast(ProcessingUnitOfWork, unit_of_work),
            acquired=self.acquired,
            expected_identity=self.expected_identity,
            profile_reference=self.profile_reference,
        )


class PreparednessPullRequestKernel:
    """Bind scheduler identity to authenticated GS-I4 coherent acquisition."""

    def __init__(
        self,
        *,
        pipeline_factory: PreparednessPipelineFactory,
        profile_reference_resolver: ProfileReferenceResolver,
    ) -> None:
        self._pipeline_factory = pipeline_factory
        self._profile_reference_resolver = profile_reference_resolver

    def acquire(
        self,
        *,
        work: ClaimedRefreshWork,
        grant: MintReadTokenGrant,
        authorization: RepositoryAuthorizationV1,
        renewer: LeaseRenewer,
        shutdown: ShutdownSignal,
    ) -> CompletionEffect:
        del shutdown
        pull_number = work.identity.pull_number
        repository_id = work.identity.repository_id
        if pull_number is None or repository_id is None:
            raise RuntimeError("pull-request work identity was incomplete")
        if not renewer.renew():
            raise _LeaseOwnershipLost("lease was lost before coherent acquisition")
        pipeline = self._pipeline_factory(grant=grant, authorization=authorization)
        acquired = pipeline.acquire_for_completion(
            RepositoryTarget(
                authorization.route.owner,
                authorization.route.repository,
                pull_number,
            )
        )
        anchor = acquired.view.anchor
        if anchor.repository_id != repository_id or anchor.pull_number != pull_number:
            raise CoherentAcquisitionFailure(
                PreparednessReasonCode.EVIDENCE_IDENTITY_MISMATCH,
                "coherent acquisition changed the work identity",
                outcome=AcquisitionOutcome.MALFORMED_RESPONSE,
            )
        if not renewer.renew():
            raise _LeaseOwnershipLost("lease was lost after coherent acquisition")
        expected = PullRequestIdentity(
            repository_id=anchor.repository_id,
            pull_request_id=anchor.pull_request_id,
            pull_number=anchor.pull_number,
            head_sha=anchor.head_sha,
            base_repository_id=anchor.base_repository_id,
            base_ref=anchor.base_ref,
            base_sha=anchor.base_sha,
        )
        return _PreparednessCompletionEffect(
            pipeline,
            acquired,
            expected,
            self._profile_reference_resolver(repository_id),
        )


@dataclass(frozen=True, slots=True)
class _PullFanoutEffect:
    repository_id: int
    pull_numbers: tuple[int, ...]
    now: datetime

    def apply(self, unit_of_work: RuntimeUnitOfWork) -> None:
        for pull_number in self.pull_numbers:
            unit_of_work.refresh_scheduler.request_refresh(
                RefreshTarget(
                    RefreshTargetKind.PULL_REQUEST,
                    repository_id=self.repository_id,
                    pull_number=pull_number,
                ),
                now=self.now,
                next_due_at=self.now + timedelta(seconds=300),
            )


@dataclass(frozen=True, slots=True)
class _AuthorizationReconciliationEffect:
    installation_id: int
    now: datetime

    def apply(self, unit_of_work: RuntimeUnitOfWork) -> None:
        unit_of_work.refresh_scheduler.request_refresh(
            RefreshTarget(
                RefreshTargetKind.AUTHORIZATION,
                installation_id=self.installation_id,
            ),
            now=self.now,
            next_due_at=self.now + timedelta(seconds=900),
        )


@dataclass(frozen=True, slots=True)
class _AuthorizationApplyEffect:
    writer: ApplyVerifiedAuthorizationObservation
    facts: VerifiedAuthorizationRefresh
    now: datetime

    def apply(self, unit_of_work: RuntimeUnitOfWork) -> None:
        result = self.writer.apply_in_unit(self.facts, unit_of_work)
        for repository_id in result.materially_changed_repository_ids:
            unit_of_work.refresh_scheduler.request_refresh(
                RefreshTarget(
                    RefreshTargetKind.REPOSITORY,
                    repository_id=repository_id,
                ),
                now=self.now,
                next_due_at=self.now + timedelta(seconds=300),
            )


class ConvergentGitHubRefreshHandler:
    """Execute exactly the three authorized refresh work types."""

    def __init__(
        self,
        *,
        unit_of_work_factory: RuntimeUnitOfWorkFactory,
        broker: RuntimeCredentialBroker,
        repository_reader_factory: RepositoryReaderFactory,
        pull_request_kernel: PullRequestRefreshKernel,
        authorization_writer: ApplyVerifiedAuthorizationObservation,
        clock: Clock,
        repository_limits: RepositoryScanLimits | None = None,
        metrics: RuntimeMetrics | None = None,
    ) -> None:
        self._factory = unit_of_work_factory
        self._broker = broker
        self._repository_reader_factory = repository_reader_factory
        self._pull_request_kernel = pull_request_kernel
        self._authorization_writer = authorization_writer
        self._clock = clock
        self._limits = (
            RepositoryScanLimits() if repository_limits is None else repository_limits
        )
        self._metrics = RuntimeMetrics() if metrics is None else metrics

    def execute(
        self,
        work: ClaimedRefreshWork,
        *,
        renewer: LeaseRenewer,
        shutdown: ShutdownSignal,
    ) -> WorkExecutionResult:
        work_type = work.identity.work_type
        if work_type is GitHubWorkType.REFRESH_GITHUB_REPOSITORY:
            return self._repository(work, renewer=renewer)
        if work_type is GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST:
            return self._pull_request(work, renewer=renewer, shutdown=shutdown)
        if work_type is GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION:
            try:
                facts = self._broker.ObserveAuthorization(work.identity.work_record_id)
            except RuntimeBrokerError as exc:
                return self._broker_failure(work, exc)
            self._metrics.increment("authorization_refresh")
            return WorkExecutionResult(
                WorkExecutionDisposition.SUCCEEDED,
                completion_effect=_AuthorizationApplyEffect(
                    self._authorization_writer, facts, self._clock.now()
                ),
            )
        raise RuntimeError("claimed an unauthorized GitHub work type")

    def _authorization(
        self, repository_id: int, expected_version: int
    ) -> RepositoryAuthorizationV1 | WorkExecutionResult:
        with self._factory() as unit_of_work:
            value = unit_of_work.github_authorization.get_repository_authorization(
                repository_id
            )
        if value is None:
            self._metrics.increment("authorization_epoch_missing")
            return WorkExecutionResult(WorkExecutionDisposition.TERMINAL)
        if value.authorization_version != expected_version:
            self._metrics.increment("authorization_epoch_changed")
            return WorkExecutionResult(
                WorkExecutionDisposition.TERMINAL,
                completion_effect=_AuthorizationReconciliationEffect(
                    value.installation_id, self._clock.now()
                ),
            )
        return value

    def _repository(
        self, work: ClaimedRefreshWork, *, renewer: LeaseRenewer
    ) -> WorkExecutionResult:
        repository_id = work.identity.repository_id
        if repository_id is None:
            raise RuntimeError("repository work lost its repository identity")
        grant = self._mint(work)
        if isinstance(grant, WorkExecutionResult):
            return grant
        authorization = self._authorization(repository_id, grant.authorization_version)
        if isinstance(authorization, WorkExecutionResult):
            return authorization
        if not renewer.renew():
            return WorkExecutionResult(
                WorkExecutionDisposition.RETRY, self._clock.now()
            )
        result = self._scan_repository(
            work=work, grant=grant, authorization=authorization, remint=True
        )
        if isinstance(result, WorkExecutionResult):
            return result
        if not renewer.renew():
            return WorkExecutionResult(
                WorkExecutionDisposition.RETRY, self._clock.now()
            )
        with self._factory() as unit_of_work:
            try:
                tracked = unit_of_work.refresh_scheduler.list_tracked_pull_numbers(
                    repository_id,
                    maximum=self._limits.maximum_local_tracked_prs,
                )
            except ValueError:
                return WorkExecutionResult(WorkExecutionDisposition.TERMINAL)
        demand = tuple(sorted(set(result.open_pull_numbers).union(tracked)))
        if len(demand) > self._limits.maximum_pr_refreshes_materialized_per_pass:
            return WorkExecutionResult(WorkExecutionDisposition.TERMINAL)
        self._metrics.increment("repository_scans")
        self._metrics.increment("pr_refresh_demand", len(demand))
        return WorkExecutionResult(
            WorkExecutionDisposition.SUCCEEDED,
            completion_effect=_PullFanoutEffect(
                repository_id, demand, self._clock.now()
            ),
        )

    def _scan_repository(
        self,
        *,
        work: ClaimedRefreshWork,
        grant: MintReadTokenGrant,
        authorization: RepositoryAuthorizationV1,
        remint: bool,
    ) -> RepositoryScanResult | WorkExecutionResult:
        with self._repository_reader_factory(
            grant=grant, authorization=authorization
        ) as reader:
            try:
                return reader.read_repository_open_pulls(limits=self._limits)
            except AcquisitionError as exc:
                if exc.outcome is AcquisitionOutcome.RATE_LIMITED:
                    return self._rate_limited(reader.last_rate_limits, work=work)
                if exc.outcome is AcquisitionOutcome.FORBIDDEN and remint:
                    try:
                        self._broker.InvalidateReadToken(work.identity.work_record_id)
                        fresh = self._broker.MintReadToken(work.identity.work_record_id)
                    except RuntimeBrokerError as broker_failure:
                        return self._broker_failure(work, broker_failure)
                    current = self._authorization(
                        authorization.repository_id,
                        fresh.authorization_version,
                    )
                    if isinstance(current, WorkExecutionResult):
                        return current
                    return self._scan_repository(
                        work=work,
                        grant=fresh,
                        authorization=current,
                        remint=False,
                    )
                if exc.outcome is AcquisitionOutcome.FORBIDDEN:
                    return WorkExecutionResult(
                        WorkExecutionDisposition.TERMINAL,
                        completion_effect=_AuthorizationReconciliationEffect(
                            authorization.installation_id, self._clock.now()
                        ),
                    )
                if exc.outcome in {
                    AcquisitionOutcome.TRANSPORT_ERROR,
                    AcquisitionOutcome.TIMEOUT,
                    AcquisitionOutcome.UPSTREAM_SERVER_ERROR,
                }:
                    return WorkExecutionResult(
                        WorkExecutionDisposition.RETRY,
                        self._clock.now() + timedelta(seconds=60),
                    )
                return WorkExecutionResult(WorkExecutionDisposition.TERMINAL)

    def _rate_limited(
        self,
        headers: RateLimitHeaders | None,
        *,
        work: ClaimedRefreshWork,
    ) -> WorkExecutionResult:
        parsed = RateLimitHeaders() if headers is None else headers
        decision = rate_limit_not_before(
            status_code=403 if parsed.remaining == 0 else 429,
            headers=parsed,
            now=self._clock.now(),
            retry_number=max(0, work.attempt_number - 1),
        )
        if decision is None:
            raise RuntimeError("rate-limit classification disappeared")
        failure, not_before = decision
        self._metrics.increment(failure.value.lower())
        self._metrics.gauge(
            "rate_limit_delay", (not_before - self._clock.now()).total_seconds()
        )
        return WorkExecutionResult(
            WorkExecutionDisposition.RETRY, not_before_at=not_before
        )

    def _pull_request(
        self,
        work: ClaimedRefreshWork,
        *,
        renewer: LeaseRenewer,
        shutdown: ShutdownSignal,
    ) -> WorkExecutionResult:
        repository_id = work.identity.repository_id
        if repository_id is None:
            raise RuntimeError("pull-request work lost repository identity")
        grant = self._mint(work)
        if isinstance(grant, WorkExecutionResult):
            return grant
        authorization = self._authorization(repository_id, grant.authorization_version)
        if isinstance(authorization, WorkExecutionResult):
            return authorization
        return self._acquire_pull_request(
            work,
            grant=grant,
            authorization=authorization,
            renewer=renewer,
            shutdown=shutdown,
            remint=True,
        )

    def _acquire_pull_request(
        self,
        work: ClaimedRefreshWork,
        *,
        grant: MintReadTokenGrant,
        authorization: RepositoryAuthorizationV1,
        renewer: LeaseRenewer,
        shutdown: ShutdownSignal,
        remint: bool,
    ) -> WorkExecutionResult:
        try:
            effect = self._pull_request_kernel.acquire(
                work=work,
                grant=grant,
                authorization=authorization,
                renewer=renewer,
                shutdown=shutdown,
            )
        except _LeaseOwnershipLost:
            return WorkExecutionResult(
                WorkExecutionDisposition.RETRY,
                not_before_at=self._clock.now(),
            )
        except CoherentAcquisitionFailure as exc:
            if exc.reason is PreparednessReasonCode.EVIDENCE_PERMISSION_DENIED:
                if remint:
                    try:
                        self._broker.InvalidateReadToken(work.identity.work_record_id)
                        fresh = self._broker.MintReadToken(work.identity.work_record_id)
                    except RuntimeBrokerError as broker_failure:
                        return self._broker_failure(work, broker_failure)
                    current = self._authorization(
                        authorization.repository_id,
                        fresh.authorization_version,
                    )
                    if isinstance(current, WorkExecutionResult):
                        return current
                    return self._acquire_pull_request(
                        work,
                        grant=fresh,
                        authorization=current,
                        renewer=renewer,
                        shutdown=shutdown,
                        remint=False,
                    )
                return WorkExecutionResult(
                    WorkExecutionDisposition.TERMINAL,
                    completion_effect=_AuthorizationReconciliationEffect(
                        authorization.installation_id, self._clock.now()
                    ),
                )
            if exc.reason is PreparednessReasonCode.EVIDENCE_RATE_LIMITED:
                return self._rate_limited(exc.rate_limits, work=work)
            if (
                exc.outcome
                in {
                    AcquisitionOutcome.TRANSPORT_ERROR,
                    AcquisitionOutcome.TIMEOUT,
                    AcquisitionOutcome.UPSTREAM_SERVER_ERROR,
                }
                or exc.reason is PreparednessReasonCode.EVIDENCE_TRANSPORT_UNCERTAIN
            ):
                return WorkExecutionResult(
                    WorkExecutionDisposition.RETRY,
                    self._clock.now()
                    + timedelta(seconds=self._bounded_retry_seconds(work)),
                )
            return WorkExecutionResult(WorkExecutionDisposition.TERMINAL)
        return WorkExecutionResult(
            WorkExecutionDisposition.SUCCEEDED, completion_effect=effect
        )

    def _mint(
        self, work: ClaimedRefreshWork
    ) -> MintReadTokenGrant | WorkExecutionResult:
        try:
            return self._broker.MintReadToken(work.identity.work_record_id)
        except RuntimeBrokerError as exc:
            return self._broker_failure(work, exc)

    def _broker_failure(
        self, work: ClaimedRefreshWork, failure: RuntimeBrokerError
    ) -> WorkExecutionResult:
        if failure.kind is RuntimeBrokerFailureKind.TRANSIENT:
            self._metrics.increment("broker_transient_failure")
            return WorkExecutionResult(
                WorkExecutionDisposition.RETRY,
                self._clock.now()
                + timedelta(seconds=self._bounded_retry_seconds(work)),
            )
        if failure.kind is RuntimeBrokerFailureKind.AUTHORIZATION:
            self._metrics.increment("broker_authorization_failure")
            repository_id = work.identity.repository_id
            if repository_id is not None:
                with self._factory() as unit_of_work:
                    authorization = (
                        unit_of_work.github_authorization.get_repository_authorization(
                            repository_id
                        )
                    )
                if authorization is not None:
                    return WorkExecutionResult(
                        WorkExecutionDisposition.TERMINAL,
                        completion_effect=_AuthorizationReconciliationEffect(
                            authorization.installation_id,
                            self._clock.now(),
                        ),
                    )
        self._metrics.increment("broker_terminal_failure")
        return WorkExecutionResult(WorkExecutionDisposition.TERMINAL)

    @staticmethod
    def _bounded_retry_seconds(work: ClaimedRefreshWork) -> int:
        exponent = min(max(0, work.attempt_number - 1), 4)
        return min(900, 60 * (1 << exponent))
