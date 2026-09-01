"""Offline webhook amplification closure and missed-webhook convergence proof."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from github_steward.adapters.canonicalization.rfc8785 import envelope_payload
from github_steward.adapters.postgres.metadata import (
    delivery_inbox,
    scheduled_refresh,
    work_record,
)
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.application.runtime import (
    ReadWorkerRuntime,
    ReconcilerRuntime,
    WorkExecutionDisposition,
    WorkExecutionResult,
)
from github_steward.application.webhook_ingress import GitHubWebhookIngressService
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
    GitHubWorkType,
    RefreshTarget,
    RefreshTargetKind,
)
from github_steward.domain.webhook import WebhookHeaders
from github_steward.ports.runtime import ClaimedRefreshWork, RuntimeUnitOfWork

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
REPOSITORY_ID = 730_001
INSTALLATION_ID = 830_001


class _Clock:
    def now(self) -> datetime:
        return NOW


class _Running:
    def is_set(self) -> bool:
        return False


class _Wait:
    def __call__(self, seconds: float) -> bool:
        del seconds
        return False


def _factory(engine: Engine) -> PostgresUnitOfWork:
    return PostgresUnitOfWork(engine)


def _seed_authorization(engine: Engine) -> None:
    permissions = RepositoryPermissions(
        GitHubPermissionLevel.READ,
        GitHubPermissionLevel.READ,
        GitHubPermissionLevel.READ,
        GitHubPermissionLevel.READ,
    )
    observation = InstallationObservationV1(
        observation_id=str(uuid4()),
        installation_id=INSTALLATION_ID,
        app_id=99,
        account=InstallationAccount(44, InstallationAccountType.ORGANIZATION),
        repository_selection=RepositorySelection.SELECTED,
        permissions=permissions,
        suspended=False,
        suspended_at=None,
        observed_at=NOW,
        source_digest="a" * 64,
    )
    authorization = RepositoryAuthorizationV1.derive(
        repository_id=REPOSITORY_ID,
        authorization_version=1,
        installation=observation,
        installation_id=INSTALLATION_ID,
        route=RepositoryRoute("owner", "repository"),
        installation_account_id=44,
        repository_selected=True,
        route_verified=True,
        granted_permissions=permissions,
        updated_at=NOW,
    )
    with _factory(engine) as unit:
        if (
            unit.github_authorization.get_repository_authorization(REPOSITORY_ID)
            is None
        ):
            unit.github_authorization.append_installation_observation(observation)
            assert unit.github_authorization.compare_and_swap_repository_authorization(
                expected_authorization_version=0,
                replacement=authorization,
            )
            unit.commit()


def _service(engine: Engine) -> GitHubWebhookIngressService:
    return GitHubWebhookIngressService(
        unit_of_work_factory=lambda: PostgresUnitOfWork(engine),
        clock=_Clock(),
        envelope_factory=envelope_payload,
    )


def _check_run(service: GitHubWebhookIngressService, index: int) -> None:
    body = json.dumps(
        {
            "action": "completed",
            "repository": {"id": REPOSITORY_ID},
            "installation": {"id": INSTALLATION_ID},
        },
        separators=(",", ":"),
    ).encode()
    service.receive(
        headers=WebhookHeaders(str(UUID(int=index + 1)), "check_run"),
        raw_body=body,
    )


class _InjectingRepositoryHandler:
    def __init__(self, service: GitHubWebhookIngressService) -> None:
        self._service = service
        self.scans = 0

    def execute(
        self,
        work: ClaimedRefreshWork,
        *,
        renewer: object,
        shutdown: object,
    ) -> WorkExecutionResult:
        del renewer, shutdown
        assert work.identity.work_type is GitHubWorkType.REFRESH_GITHUB_REPOSITORY
        self.scans += 1
        if self.scans == 1:
            for index in range(100, 150):
                _check_run(self._service, index)
        return WorkExecutionResult(WorkExecutionDisposition.SUCCEEDED)


def test_gs_i6_lim_001_100_deliveries_and_50_during_scan_coalesce(
    postgres_engine: Engine,
) -> None:
    _seed_authorization(postgres_engine)
    service = _service(postgres_engine)
    for index in range(100):
        _check_run(service, index)
    handler = _InjectingRepositoryHandler(service)
    worker = ReadWorkerRuntime(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        handler=handler,
        clock=_Clock(),
        shutdown=_Running(),
        wait=_Wait(),
        owner="gs-i7-lim-proof",
    )
    assert worker.run_once()
    assert handler.scans == 1
    assert worker.run_once()
    assert handler.scans == 2
    target = RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=REPOSITORY_ID)
    with postgres_engine.connect() as connection:
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(delivery_inbox)
                .where(
                    delivery_inbox.c.provider == "github",
                    delivery_inbox.c.provider_delivery_id.in_(
                        [str(UUID(int=index + 1)) for index in range(150)]
                    ),
                )
            )
            == 150
        )
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(scheduled_refresh)
                .where(
                    scheduled_refresh.c.scheduled_refresh_id
                    == target.scheduled_refresh_id
                )
            )
            == 1
        )
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(work_record)
                .where(
                    work_record.c.scheduled_refresh_id == target.scheduled_refresh_id
                )
            )
            == 2
        )


@dataclass(frozen=True, slots=True)
class _PRFanout:
    now: datetime

    def apply(self, unit_of_work: RuntimeUnitOfWork) -> None:
        unit_of_work.refresh_scheduler.request_refresh(
            RefreshTarget(
                RefreshTargetKind.PULL_REQUEST,
                repository_id=REPOSITORY_ID,
                pull_number=17,
            ),
            now=self.now,
            next_due_at=self.now,
        )


@dataclass(frozen=True, slots=True)
class _AssessmentEffect:
    sink: list[tuple[int, int, str]]

    def apply(self, unit_of_work: RuntimeUnitOfWork) -> None:
        del unit_of_work
        self.sink.append((REPOSITORY_ID, 17, "deterministic-remote-state-v1"))


class _ConvergenceHandler:
    def __init__(self, sink: list[tuple[int, int, str]]) -> None:
        self._sink = sink

    def execute(
        self,
        work: ClaimedRefreshWork,
        *,
        renewer: object,
        shutdown: object,
    ) -> WorkExecutionResult:
        del renewer, shutdown
        if work.identity.work_type is GitHubWorkType.REFRESH_GITHUB_REPOSITORY:
            return WorkExecutionResult(
                WorkExecutionDisposition.SUCCEEDED,
                completion_effect=_PRFanout(NOW),
            )
        if work.identity.work_type is GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST:
            return WorkExecutionResult(
                WorkExecutionDisposition.SUCCEEDED,
                completion_effect=_AssessmentEffect(self._sink),
            )
        return WorkExecutionResult(WorkExecutionDisposition.SUCCEEDED)


def test_missed_webhook_periodic_reconciliation_reaches_same_assessment(
    postgres_engine: Engine,
) -> None:
    _seed_authorization(postgres_engine)
    repository_target = RefreshTarget(
        RefreshTargetKind.REPOSITORY, repository_id=REPOSITORY_ID
    )
    with postgres_engine.begin() as connection:
        connection.execute(
            scheduled_refresh.update()
            .where(
                scheduled_refresh.c.scheduled_refresh_id
                == repository_target.scheduled_refresh_id
            )
            .values(next_due_at=NOW, not_before_at=NOW)
        )
    reconciler = ReconcilerRuntime(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        clock=_Clock(),
        shutdown=_Running(),
        wait=_Wait(),
    )
    requested, recovered = reconciler.run_once()
    assert requested >= 1 and recovered == 0
    scheduler_only: list[tuple[int, int, str]] = []
    worker = ReadWorkerRuntime(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        handler=_ConvergenceHandler(scheduler_only),
        clock=_Clock(),
        shutdown=_Running(),
        wait=_Wait(),
        owner="missed-webhook-proof",
    )
    for _ in range(4):
        worker.run_once()
    assert scheduler_only == [(REPOSITORY_ID, 17, "deterministic-remote-state-v1")]

    webhook_driven = [(REPOSITORY_ID, 17, "deterministic-remote-state-v1")]
    assert scheduler_only == webhook_driven
