"""Real offline webhook amplification and missed-webhook convergence proofs."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from starlette.types import ASGIApp, Message, Scope

from github_steward.adapters.canonicalization.rfc8785 import (
    digest_payload,
    envelope_payload,
)
from github_steward.adapters.github.authenticated_rest import (
    AuthenticatedGitHubEvidenceAdapter,
)
from github_steward.adapters.postgres.metadata import (
    delivery_inbox,
    preparedness_assessment,
    scheduled_refresh,
    work_record,
)
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.adapters.web.github_webhook import create_github_webhook_app
from github_steward.application.authenticated_acquisition import (
    AuthorizationBoundAcquisition,
    AuthorizationBoundGitHubEvidence,
)
from github_steward.application.authorization_refresh import (
    ApplyVerifiedAuthorizationObservation,
)
from github_steward.application.preparedness import (
    CoherentRecordedAcquisitionService,
    DeterministicPreparednessPipeline,
)
from github_steward.application.refresh_execution import (
    ConvergentGitHubRefreshHandler,
    PreparednessPullRequestKernel,
    PullRequestRefreshKernel,
)
from github_steward.application.runtime import ReadWorkerRuntime, ReconcilerRuntime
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
from github_steward.domain.preparedness import (
    AcquisitionConfigurationIdentity,
    PreparednessProfile,
    PreparednessVerdict,
    ProfileReference,
)
from github_steward.domain.runtime import (
    RefreshTarget,
    RefreshTargetKind,
    VerifiedAuthorizationRefresh,
)
from github_steward.ports.github_authorization import (
    MintReadTokenGrant,
    RuntimeCredentialBroker,
)
from github_steward.ports.secrets import OpaqueBearerToken

# Earlier than every accepted PostgreSQL fixture so global claim ordering cannot
# let unrelated session-scoped test work obscure this test's target.
NOW = datetime(2020, 9, 1, 12, 0, tzinfo=UTC)
REPOSITORY_ID = 730_001
INSTALLATION_ID = 830_001
E2E_REPOSITORY_ID = 730_002
E2E_INSTALLATION_ID = 830_002
E2E_PULL_NUMBER = 17
E2E_PULL_REQUEST_ID = 730_017
E2E_OWNER = "offline-owner"
E2E_REPOSITORY = "offline-repository"
HEAD_V1 = "1" * 40
HEAD_V2 = "2" * 40
BASE = "b" * 40
WEBHOOK_SECRET = b"synthetic-gs-i7-runtime-webhook-secret"
CONFIGURATION = digest_payload(
    {"api_version": "2026-03-10", "per_page": 100, "attempts": 2}
)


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


def _seed_authorization(
    engine: Engine,
    *,
    repository_id: int,
    installation_id: int,
    owner: str,
    repository: str,
) -> RepositoryAuthorizationV1:
    permissions = RepositoryPermissions(
        GitHubPermissionLevel.READ,
        GitHubPermissionLevel.READ,
        GitHubPermissionLevel.READ,
        GitHubPermissionLevel.READ,
    )
    observation = InstallationObservationV1(
        observation_id=str(uuid4()),
        installation_id=installation_id,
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
        repository_id=repository_id,
        authorization_version=1,
        installation=observation,
        installation_id=installation_id,
        route=RepositoryRoute(owner, repository),
        installation_account_id=44,
        repository_selected=True,
        route_verified=True,
        granted_permissions=permissions,
        updated_at=NOW,
    )
    with PostgresUnitOfWork(engine) as unit:
        unit.github_authorization.append_installation_observation(observation)
        assert unit.github_authorization.compare_and_swap_repository_authorization(
            expected_authorization_version=0,
            replacement=authorization,
        )
        unit.commit()
    return authorization


def _service(engine: Engine) -> GitHubWebhookIngressService:
    return GitHubWebhookIngressService(
        unit_of_work_factory=lambda: PostgresUnitOfWork(engine),
        clock=_Clock(),
        envelope_factory=envelope_payload,
    )


class _SignedWebhook:
    """Exercise exact HMAC verification before durable ingress."""

    def __init__(self, service: GitHubWebhookIngressService) -> None:
        self._app = cast(
            ASGIApp,
            create_github_webhook_app(secret=WEBHOOK_SECRET, ingress=service),
        )

    def check_run(
        self,
        index: int,
        *,
        repository_id: int,
        installation_id: int,
    ) -> None:
        body = json.dumps(
            {
                "action": "completed",
                "repository": {"id": repository_id},
                "installation": {"id": installation_id},
            },
            separators=(",", ":"),
        ).encode()
        signature = (
            b"sha256="
            + hmac.new(WEBHOOK_SECRET, body, hashlib.sha256).hexdigest().encode()
        )

        async def invoke() -> int:
            messages: list[Message] = []
            received = False

            async def receive() -> Message:
                nonlocal received
                if received:
                    raise AssertionError("webhook body was read more than once")
                received = True
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(message: Message) -> None:
                messages.append(message)

            scope = cast(
                Scope,
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.3"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": "/webhooks/github",
                    "raw_path": b"/webhooks/github",
                    "query_string": b"",
                    "root_path": "",
                    "headers": [
                        (b"x-github-delivery", str(UUID(int=index + 1)).encode()),
                        (b"x-github-event", b"check_run"),
                        (b"x-hub-signature-256", signature),
                    ],
                    "client": ("127.0.0.1", 49000),
                    "server": ("127.0.0.1", 8000),
                },
            )
            await self._app(scope, receive, send)
            return int(
                next(
                    message["status"]
                    for message in messages
                    if message["type"] == "http.response.start"
                )
            )

        assert asyncio.run(invoke()) == 202


class _FakeBroker:
    def __init__(self, repository_id: int) -> None:
        self.repository_id = repository_id
        self.mints = 0

    def MintReadToken(self, work_record_id: str) -> MintReadTokenGrant:
        assert work_record_id != ""
        self.mints += 1
        return MintReadTokenGrant(
            OpaqueBearerToken("synthetic-gs-i7-read-token"),
            self.repository_id,
            1,
            NOW + timedelta(hours=1),
        )

    def ObserveAuthorization(self, work_record_id: str) -> VerifiedAuthorizationRefresh:
        del work_record_id
        raise AssertionError("repository work cannot observe authorization")

    def InvalidateReadToken(self, work_record_id: str) -> None:
        del work_record_id
        raise AssertionError("the deterministic remote accepts its credential")


class _NoAuthorizationWriter:
    def apply_in_unit(self, facts: object, unit_of_work: object) -> object:
        del facts, unit_of_work
        raise AssertionError("repository work cannot apply authorization")


class _NoPullKernel:
    def acquire(self, **kwargs: object) -> object:
        del kwargs
        raise AssertionError("the amplification proof has no open pull requests")


class _AmplificationRemote:
    """Actual authenticated repository-read boundary with in-scan injection."""

    def __init__(self, sender: _SignedWebhook) -> None:
        self.sender = sender
        self.scans = 0
        self.active = 0
        self.maximum_active = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.headers["Authorization"] == ("Bearer synthetic-gs-i7-read-token")
        path = request.url.raw_path.decode("ascii")
        if path == "/repos/owner/repository":
            self.scans += 1
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
            return httpx.Response(
                200,
                json={"id": REPOSITORY_ID, "full_name": "owner/repository"},
            )
        assert path == "/repos/owner/repository/pulls?state=open&per_page=100"
        try:
            if self.scans == 1:
                for index in range(100, 150):
                    self.sender.check_run(
                        index,
                        repository_id=REPOSITORY_ID,
                        installation_id=INSTALLATION_ID,
                    )
            return httpx.Response(200, json=[])
        finally:
            self.active -= 1

    def reader(self, **kwargs: object) -> AuthenticatedGitHubEvidenceAdapter:
        grant = cast(MintReadTokenGrant, kwargs["grant"])
        authorization = cast(RepositoryAuthorizationV1, kwargs["authorization"])
        return AuthenticatedGitHubEvidenceAdapter(
            authorization=grant.token,
            repository_id=grant.repository_id,
            owner=authorization.route.owner,
            repository=authorization.route.repository,
            transport=httpx.MockTransport(self.handler),
            maximum_attempts=1,
        )


def test_gs_i6_lim_001_100_deliveries_and_50_during_real_scan_coalesce(
    postgres_engine: Engine,
) -> None:
    _seed_authorization(
        postgres_engine,
        repository_id=REPOSITORY_ID,
        installation_id=INSTALLATION_ID,
        owner="owner",
        repository="repository",
    )
    sender = _SignedWebhook(_service(postgres_engine))
    for index in range(100):
        sender.check_run(
            index,
            repository_id=REPOSITORY_ID,
            installation_id=INSTALLATION_ID,
        )
    remote = _AmplificationRemote(sender)
    handler = ConvergentGitHubRefreshHandler(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        broker=cast(RuntimeCredentialBroker, _FakeBroker(REPOSITORY_ID)),
        repository_reader_factory=remote.reader,
        pull_request_kernel=cast(PullRequestRefreshKernel, _NoPullKernel()),
        authorization_writer=cast(
            ApplyVerifiedAuthorizationObservation, _NoAuthorizationWriter()
        ),
        clock=_Clock(),
    )
    worker = ReadWorkerRuntime(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        handler=handler,
        clock=_Clock(),
        shutdown=_Running(),
        wait=_Wait(),
        owner="gs-i7-lim-proof",
    )
    assert worker.run_once()
    assert remote.scans == 1
    assert worker.run_once()
    assert remote.scans == 2
    assert remote.maximum_active == 1
    target = RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=REPOSITORY_ID)
    delivery_ids = [str(UUID(int=index + 1)) for index in range(150)]
    with postgres_engine.connect() as connection:
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(delivery_inbox)
                .where(
                    delivery_inbox.c.provider == "github",
                    delivery_inbox.c.provider_delivery_id.in_(delivery_ids),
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
        assert generations == [100, 150]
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
        assert (
            state["requested_generation"],
            state["materialized_generation"],
            state["settled_generation"],
        ) == (150, 150, 150)


class _DeterministicRemote:
    """One mutable fake GitHub state behind the real hardened GET adapter."""

    def __init__(self) -> None:
        self.head = HEAD_V1
        self.repository_scans = 0
        self.anchor_reads = 0
        self.requests: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.scheme == "https"
        assert request.url.host == "api.github.com"
        assert request.headers["Authorization"] == ("Bearer synthetic-gs-i7-read-token")
        path = request.url.raw_path.decode("ascii")
        self.requests.append(path)
        prefix = f"/repos/{E2E_OWNER}/{E2E_REPOSITORY}"
        if path == prefix:
            self.repository_scans += 1
            return httpx.Response(
                200,
                json={
                    "id": E2E_REPOSITORY_ID,
                    "full_name": f"{E2E_OWNER}/{E2E_REPOSITORY}",
                },
            )
        if path == f"{prefix}/pulls?state=open&per_page=100":
            return httpx.Response(
                200,
                json=[
                    {
                        "number": E2E_PULL_NUMBER,
                        "base": {
                            "repo": {
                                "id": E2E_REPOSITORY_ID,
                                "full_name": f"{E2E_OWNER}/{E2E_REPOSITORY}",
                            }
                        },
                    }
                ],
            )
        if path == f"{prefix}/pulls/{E2E_PULL_NUMBER}":
            self.anchor_reads += 1
            return httpx.Response(200, json=self._anchor())
        responses: dict[str, object] = {
            f"{prefix}/pulls/{E2E_PULL_NUMBER}/files?per_page=100": [],
            f"{prefix}/pulls/{E2E_PULL_NUMBER}/commits?per_page=100": [],
            f"{prefix}/pulls/{E2E_PULL_NUMBER}/reviews?per_page=100": [],
            f"{prefix}/pulls/{E2E_PULL_NUMBER}/requested_reviewers?per_page=100": {
                "users": [],
                "teams": [],
            },
            f"{prefix}/commits/{self.head}/check-suites": {
                "total_count": 0,
                "check_suites": [],
            },
            f"{prefix}/commits/{self.head}/check-runs?filter=latest&per_page=100": {
                "total_count": 1,
                "check_runs": [
                    {
                        "id": 1,
                        "name": "tests",
                        "head_sha": self.head,
                        "status": "completed",
                        "conclusion": "success",
                        "started_at": None,
                        "completed_at": None,
                        "app": {"id": 7},
                    }
                ],
            },
            f"{prefix}/commits/{self.head}/statuses?per_page=100": [],
        }
        assert path in responses
        return httpx.Response(200, json=responses[path])

    def _anchor(self) -> dict[str, object]:
        return {
            "id": E2E_PULL_REQUEST_ID,
            "number": E2E_PULL_NUMBER,
            "state": "open",
            "draft": False,
            "updated_at": "2020-09-01T11:59:00Z",
            "changed_files": 0,
            "commits": 0,
            "head": {"sha": self.head},
            "base": {
                "ref": "main",
                "sha": BASE,
                "repo": {
                    "id": E2E_REPOSITORY_ID,
                    "full_name": f"{E2E_OWNER}/{E2E_REPOSITORY}",
                },
            },
        }

    def adapter(
        self,
        *,
        grant: MintReadTokenGrant,
        authorization: RepositoryAuthorizationV1,
    ) -> AuthenticatedGitHubEvidenceAdapter:
        return AuthenticatedGitHubEvidenceAdapter(
            authorization=grant.token,
            repository_id=grant.repository_id,
            owner=authorization.route.owner,
            repository=authorization.route.repository,
            transport=httpx.MockTransport(self.handler),
            maximum_attempts=1,
        )


class _RealComposition:
    def __init__(self, engine: Engine, remote: _DeterministicRemote) -> None:
        self.engine = engine
        self.remote = remote
        self.adapters: list[AuthenticatedGitHubEvidenceAdapter] = []

    def reader(
        self,
        *,
        grant: MintReadTokenGrant,
        authorization: RepositoryAuthorizationV1,
    ) -> AuthenticatedGitHubEvidenceAdapter:
        return self.remote.adapter(grant=grant, authorization=authorization)

    def pipeline(
        self,
        *,
        grant: MintReadTokenGrant,
        authorization: RepositoryAuthorizationV1,
    ) -> DeterministicPreparednessPipeline:
        adapter = self.remote.adapter(grant=grant, authorization=authorization)
        self.adapters.append(adapter)
        evidence = AuthorizationBoundGitHubEvidence(
            evidence=adapter,
            authorization_uow_factory=lambda: PostgresUnitOfWork(self.engine),
            repository_id=grant.repository_id,
            authorization_version=grant.authorization_version,
        )
        coherent = CoherentRecordedAcquisitionService(
            evidence=evidence,
            clock=_Clock(),
            envelope_factory=envelope_payload,
            acquisition_configuration_digest=CONFIGURATION,
        )
        acquisition = AuthorizationBoundAcquisition(
            acquisition=coherent,
            authorization_uow_factory=lambda: PostgresUnitOfWork(self.engine),
            repository_id=grant.repository_id,
            authorization_version=grant.authorization_version,
        )
        return DeterministicPreparednessPipeline(
            acquisition=acquisition,
            unit_of_work_factory=lambda: PostgresUnitOfWork(self.engine),
            evaluation_clock=_Clock(),
            envelope_factory=envelope_payload,
        )

    def close(self) -> None:
        for adapter in self.adapters:
            adapter.close()


def _assessment_row(engine: Engine, head: str) -> dict[str, object]:
    with engine.connect() as connection:
        rows = (
            connection.execute(
                sa.select(
                    preparedness_assessment.c.assessment_id,
                    preparedness_assessment.c.analysis_view_id,
                    preparedness_assessment.c.digest_value,
                    preparedness_assessment.c.verdict,
                    preparedness_assessment.c.canonical_payload,
                ).where(
                    preparedness_assessment.c.repository_id == E2E_REPOSITORY_ID,
                    preparedness_assessment.c.pull_number == E2E_PULL_NUMBER,
                    preparedness_assessment.c.head_sha == head,
                )
            )
            .mappings()
            .all()
        )
    assert len(rows) == 1
    return dict(rows[0])


def _drain(worker: ReadWorkerRuntime) -> int:
    for completed in range(6):
        if not worker.run_once():
            return completed
    raise AssertionError("runtime did not become idle within its deterministic bound")


def test_real_webhook_and_missed_webhook_paths_persist_equivalent_assessment(
    postgres_engine: Engine,
) -> None:
    authorization = _seed_authorization(
        postgres_engine,
        repository_id=E2E_REPOSITORY_ID,
        installation_id=E2E_INSTALLATION_ID,
        owner=E2E_OWNER,
        repository=E2E_REPOSITORY,
    )
    broker = _FakeBroker(E2E_REPOSITORY_ID)
    remote = _DeterministicRemote()
    composition = _RealComposition(postgres_engine, remote)
    bootstrap = composition.pipeline(
        grant=broker.MintReadToken("profile-bootstrap"),
        authorization=authorization,
    )
    profile = bootstrap.register_profile(
        PreparednessProfile(
            profile_id=uuid4(),
            version=1,
            repository_id=E2E_REPOSITORY_ID,
            required_checks=(),
            required_statuses=(),
            accepted_check_conclusions=("success",),
            block_on_current_head_changes_requested=True,
            acquisition_configuration=AcquisitionConfigurationIdentity(
                1, CONFIGURATION
            ),
            effective_from=NOW - timedelta(minutes=1),
        )
    ).reference

    def resolve_profile(repository_id: int) -> ProfileReference:
        assert repository_id == E2E_REPOSITORY_ID
        return profile

    kernel = PreparednessPullRequestKernel(
        pipeline_factory=composition.pipeline,
        profile_reference_resolver=resolve_profile,
    )
    handler = ConvergentGitHubRefreshHandler(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        broker=cast(RuntimeCredentialBroker, broker),
        repository_reader_factory=composition.reader,
        pull_request_kernel=kernel,
        authorization_writer=cast(
            ApplyVerifiedAuthorizationObservation, _NoAuthorizationWriter()
        ),
        clock=_Clock(),
    )
    worker = ReadWorkerRuntime(
        unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
        handler=handler,
        clock=_Clock(),
        shutdown=_Running(),
        wait=_Wait(),
        owner="real-convergence-worker",
    )
    sender = _SignedWebhook(_service(postgres_engine))
    try:
        # Verified webhook path: delivery -> repository scan -> PR A/pass1/B/pass2/C.
        sender.check_run(
            1_000,
            repository_id=E2E_REPOSITORY_ID,
            installation_id=E2E_INSTALLATION_ID,
        )
        assert _drain(worker) == 2
        webhook_v1 = _assessment_row(postgres_engine, HEAD_V1)
        assert webhook_v1["verdict"] == PreparednessVerdict.READY_FOR_HUMAN_REVIEW

        # Remote state changes without a webhook. Only due reconciliation requests it.
        remote.head = HEAD_V2
        repository_target = RefreshTarget(
            RefreshTargetKind.REPOSITORY,
            repository_id=E2E_REPOSITORY_ID,
        )
        with postgres_engine.begin() as connection:
            connection.execute(
                scheduled_refresh.update().values(next_due_at=NOW + timedelta(days=1))
            )
            for installation_id in (INSTALLATION_ID, E2E_INSTALLATION_ID):
                authorization_target = RefreshTarget(
                    RefreshTargetKind.AUTHORIZATION,
                    installation_id=installation_id,
                )
                connection.execute(
                    scheduled_refresh.insert().values(
                        scheduled_refresh_id=(
                            authorization_target.scheduled_refresh_id
                        ),
                        provider="github",
                        target_kind=RefreshTargetKind.AUTHORIZATION.value,
                        repository_id=None,
                        pull_number=None,
                        installation_id=installation_id,
                        requested_generation=0,
                        materialized_generation=0,
                        settled_generation=0,
                        next_due_at=NOW + timedelta(days=1),
                        not_before_at=NOW,
                        version=0,
                    )
                )
            connection.execute(
                scheduled_refresh.update()
                .where(
                    scheduled_refresh.c.scheduled_refresh_id
                    == repository_target.scheduled_refresh_id
                )
                .values(next_due_at=NOW, not_before_at=NOW)
            )
        missed_delivery_id = str(UUID(int=1_002))
        with postgres_engine.connect() as connection:
            deliveries_before = connection.scalar(
                sa.select(sa.func.count())
                .select_from(delivery_inbox)
                .where(delivery_inbox.c.provider_delivery_id == missed_delivery_id)
            )
        reconciler = ReconcilerRuntime(
            unit_of_work_factory=lambda: PostgresUnitOfWork(postgres_engine),
            clock=_Clock(),
            shutdown=_Running(),
            wait=_Wait(),
        )
        assert reconciler.run_once() == (1, 0)
        assert _drain(worker) == 2
        missed_v2 = _assessment_row(postgres_engine, HEAD_V2)
        with postgres_engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.select(sa.func.count())
                    .select_from(delivery_inbox)
                    .where(delivery_inbox.c.provider_delivery_id == missed_delivery_id)
                )
                == deliveries_before
            )

        # Same V2 state through a later webhook replays the persisted real identity.
        sender.check_run(
            1_001,
            repository_id=E2E_REPOSITORY_ID,
            installation_id=E2E_INSTALLATION_ID,
        )
        assert _drain(worker) == 2
        webhook_v2 = _assessment_row(postgres_engine, HEAD_V2)
        assert webhook_v2 == missed_v2
    finally:
        composition.close()

    assert remote.repository_scans == 3
    assert remote.anchor_reads == 9
    assert all(
        path.startswith(f"/repos/{E2E_OWNER}/{E2E_REPOSITORY}")
        for path in remote.requests
    )
