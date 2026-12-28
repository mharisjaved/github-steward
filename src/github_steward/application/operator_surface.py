"""Credential-free read projection for the authenticated operator surface."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from github_steward.domain.preparedness import FreshnessResult, evaluate_freshness
from github_steward.ports.clock import Clock


class AssessmentFreshness(StrEnum):
    NO_ASSESSMENT = "NO_ASSESSMENT"
    CURRENT_FRESH = "CURRENT_FRESH"
    CURRENT_STALE = "CURRENT_STALE"
    SUPERSEDED_HEAD = "SUPERSEDED_HEAD"


class RefreshState(StrEnum):
    REFRESH_NONE = "REFRESH_NONE"
    REFRESH_PENDING = "REFRESH_PENDING"
    REFRESH_PROCESSING = "REFRESH_PROCESSING"
    REFRESH_FAILED = "REFRESH_FAILED"


@dataclass(frozen=True, slots=True)
class RefreshProgress:
    requested_generation: int = 0
    settled_generation: int = 0
    processing: bool = False
    # The newest settled refresh ended in a failure that is not tried again.
    failed: bool = False


@dataclass(frozen=True, slots=True)
class AssessmentReadRecord:
    assessment_id: str
    assessment_digest: str
    verdict: str
    reason_codes: tuple[str, ...]
    profile_id: str
    profile_version: int
    profile_digest: str
    analysis_view_id: str
    analysis_view_digest: str
    evidence_sealed_at: datetime
    evaluated_at: datetime
    head_sha: str
    facet_summaries: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class PullRequestReadRecord:
    repository_id: int
    pull_number: int
    state: str
    head_sha: str
    assessment: AssessmentReadRecord | None
    refresh: RefreshProgress


@dataclass(frozen=True, slots=True)
class RepositoryReadRecord:
    repository_id: int
    owner: str
    name: str
    authorization_version: int
    authorization_updated_at: datetime
    last_reconciliation_at: datetime | None
    known_pull_request_count: int
    refresh: RefreshProgress


class OperatorSurfaceReader(Protocol):
    def list_repositories(self) -> tuple[RepositoryReadRecord, ...]: ...

    def get_repository(self, repository_id: int) -> RepositoryReadRecord | None: ...

    def list_pull_requests(
        self, repository_id: int, *, limit: int, offset: int
    ) -> tuple[tuple[PullRequestReadRecord, ...], int] | None: ...

    def get_pull_request(
        self, repository_id: int, pull_number: int
    ) -> PullRequestReadRecord | None: ...


@dataclass(frozen=True, slots=True)
class AssessmentOperatorView:
    assessment_id: str
    assessment_digest: str
    verdict: str
    verdict_label: str
    reason_codes: tuple[str, ...]
    profile_id: str
    profile_version: int
    profile_digest: str
    analysis_view_id: str
    analysis_view_digest: str
    evidence_sealed_at: datetime
    evaluated_at: datetime
    head_sha: str
    facet_summaries: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class AssessmentHistoryView:
    label: str
    assessment: AssessmentOperatorView


@dataclass(frozen=True, slots=True)
class PullRequestOperatorView:
    repository_id: int
    pull_number: int
    state: str
    head_sha: str
    freshness: AssessmentFreshness
    refresh_state: RefreshState
    assessment_history: AssessmentHistoryView | None


@dataclass(frozen=True, slots=True)
class RepositoryOperatorView:
    repository_id: int
    owner: str
    name: str
    authorization_version: int
    authorization_updated_at: datetime
    last_reconciliation_at: datetime | None
    known_pull_request_count: int
    refresh_state: RefreshState


@dataclass(frozen=True, slots=True)
class PullRequestPage:
    repository: RepositoryOperatorView
    pull_requests: tuple[PullRequestOperatorView, ...]
    page: int
    page_size: int
    total: int
    has_previous: bool
    has_next: bool


def project_refresh(progress: RefreshProgress) -> RefreshState:
    if progress.processing:
        return RefreshState.REFRESH_PROCESSING
    if progress.requested_generation > progress.settled_generation:
        return RefreshState.REFRESH_PENDING
    if progress.failed:
        return RefreshState.REFRESH_FAILED
    return RefreshState.REFRESH_NONE


def project_freshness(
    assessment: AssessmentReadRecord | None,
    current_head_sha: str,
    now: datetime,
) -> AssessmentFreshness:
    if assessment is None:
        return AssessmentFreshness.NO_ASSESSMENT
    if assessment.head_sha != current_head_sha:
        return AssessmentFreshness.SUPERSEDED_HEAD
    existing = evaluate_freshness(assessment.evidence_sealed_at, now)
    if existing is FreshnessResult.FRESH:
        return AssessmentFreshness.CURRENT_FRESH
    return AssessmentFreshness.CURRENT_STALE


def _verdict_label(verdict: str) -> str:
    if verdict == "READY_FOR_HUMAN_REVIEW":
        return "Ready for human review"
    return verdict.replace("_", " ").capitalize()


class OperatorSurfaceService:
    """Build explicit views without re-evaluating preparedness semantics."""

    def __init__(self, *, reader: OperatorSurfaceReader, clock: Clock) -> None:
        self._reader = reader
        self._clock = clock

    def repositories(self) -> tuple[RepositoryOperatorView, ...]:
        return tuple(
            self._repository(item) for item in self._reader.list_repositories()
        )

    def repository(self, repository_id: int) -> RepositoryOperatorView | None:
        item = self._reader.get_repository(repository_id)
        return None if item is None else self._repository(item)

    def pulls(
        self, repository_id: int, *, page: int, page_size: int
    ) -> PullRequestPage | None:
        repository = self._reader.get_repository(repository_id)
        if repository is None:
            return None
        result = self._reader.list_pull_requests(
            repository_id, limit=page_size, offset=(page - 1) * page_size
        )
        if result is None:
            return None
        records, total = result
        return PullRequestPage(
            repository=self._repository(repository),
            pull_requests=tuple(self._pull(item) for item in records),
            page=page,
            page_size=page_size,
            total=total,
            has_previous=page > 1,
            has_next=page * page_size < total,
        )

    def pull(
        self, repository_id: int, pull_number: int
    ) -> tuple[RepositoryOperatorView, PullRequestOperatorView] | None:
        repository = self._reader.get_repository(repository_id)
        if repository is None:
            return None
        pull = self._reader.get_pull_request(repository_id, pull_number)
        if pull is None:
            return None
        return self._repository(repository), self._pull(pull)

    @staticmethod
    def _repository(item: RepositoryReadRecord) -> RepositoryOperatorView:
        return RepositoryOperatorView(
            repository_id=item.repository_id,
            owner=item.owner,
            name=item.name,
            authorization_version=item.authorization_version,
            authorization_updated_at=item.authorization_updated_at,
            last_reconciliation_at=item.last_reconciliation_at,
            known_pull_request_count=item.known_pull_request_count,
            refresh_state=project_refresh(item.refresh),
        )

    def _pull(self, item: PullRequestReadRecord) -> PullRequestOperatorView:
        freshness = project_freshness(item.assessment, item.head_sha, self._clock.now())
        history = None
        if item.assessment is not None:
            assessment = item.assessment
            history = AssessmentHistoryView(
                label=(
                    "Previous assessment"
                    if freshness is AssessmentFreshness.SUPERSEDED_HEAD
                    else "Current-head assessment"
                ),
                assessment=AssessmentOperatorView(
                    assessment_id=assessment.assessment_id,
                    assessment_digest=assessment.assessment_digest,
                    verdict=assessment.verdict,
                    verdict_label=_verdict_label(assessment.verdict),
                    reason_codes=assessment.reason_codes,
                    profile_id=assessment.profile_id,
                    profile_version=assessment.profile_version,
                    profile_digest=assessment.profile_digest,
                    analysis_view_id=assessment.analysis_view_id,
                    analysis_view_digest=assessment.analysis_view_digest,
                    evidence_sealed_at=assessment.evidence_sealed_at,
                    evaluated_at=assessment.evaluated_at,
                    head_sha=assessment.head_sha,
                    facet_summaries=assessment.facet_summaries,
                ),
            )
        return PullRequestOperatorView(
            repository_id=item.repository_id,
            pull_number=item.pull_number,
            state=item.state,
            head_sha=item.head_sha,
            freshness=freshness,
            refresh_state=project_refresh(item.refresh),
            assessment_history=history,
        )
