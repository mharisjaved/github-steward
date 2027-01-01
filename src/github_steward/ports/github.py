"""Project-owned port for public GitHub reads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from github_steward.domain.acquisition import (
    AcquisitionOutcome,
    CoherentAnalysisView,
    PullRequestAnchor,
    RepositoryTarget,
)
from github_steward.domain.canonical import CanonicalEnvelope
from github_steward.domain.preparedness import PreparednessReasonCode
from github_steward.domain.runtime import RateLimitHeaders
from github_steward.ports.persistence import DeliveryIngressResult


@dataclass(frozen=True, slots=True)
class GitHubResponse:
    """Validated JSON response plus authoritative raw-body provenance."""

    value: object
    raw_sha256: str
    next_url: str | None
    path: str
    response_bytes: int = 0
    # The highest page that this answer names, 0 if it names none.
    last_page: int = 0


@dataclass(frozen=True, slots=True)
class RequestAudit:
    """Credential-free request fact suitable for evidence."""

    method: str
    host: str
    path: str
    classification: str
    scheme: str = "https"
    port_classification: str = "default_https"
    query: tuple[tuple[str, str], ...] = ()
    application_headers: tuple[str, ...] = ()
    credentials_absent: bool = True
    raw_response_sha256: str | None = None
    raw_target: str = ""
    endpoint_kind: str = ""
    semantic_identity: tuple[tuple[str, str], ...] = ()
    current_page: int = 1
    next_page: int | None = None


class GitHubReadPort(Protocol):
    """Only the operation required by GS-I3; no mutation surface exists."""

    @property
    def audit(self) -> tuple[RequestAudit, ...]: ...

    def get(self, path_or_url: str) -> GitHubResponse: ...


class DecodedMappingIntake(Protocol):
    """Existing GS-I2 decoded-mapping durable intake shape."""

    def receive(
        self, *, provider_delivery_id: str, mapping: Mapping[str, object]
    ) -> DeliveryIngressResult: ...


class EvidenceFacet(StrEnum):
    """The complete, fixed GS-I4 coherent-acquisition facet inventory."""

    FILES = "files"
    COMMITS = "commits"
    REVIEWS = "reviews"
    REQUESTED_REVIEWERS = "requested_reviewers"
    CHECK_SUITE_COUNT = "check_suite_count"
    CHECK_RUNS = "check_runs"
    COMMIT_STATUSES = "commit_statuses"


@dataclass(frozen=True, slots=True)
class RecordedGitHubResponse:
    """One already-recorded response and its bounded provenance."""

    value: object
    raw_sha256: str
    response_bytes: int


@dataclass(frozen=True, slots=True)
class RecordedFacet:
    """One complete recorded facet, independent of pagination boundaries."""

    value: object
    raw_responses: tuple[RecordedGitHubResponse, ...]
    total_count: int | None = None
    complete: bool = True


class GitHubEvidencePort(Protocol):
    """Read-only evidence source shared by recorded and authenticated adapters."""

    def read_anchor(self, target: RepositoryTarget) -> RecordedGitHubResponse:
        """Return one pull-request anchor read."""

    def read_facet(
        self,
        target: RepositoryTarget,
        *,
        head_sha: str,
        facet: EvidenceFacet,
    ) -> RecordedFacet:
        """Return one complete exact-head facet acquisition."""


@dataclass(frozen=True, slots=True)
class RepositoryScanLimits:
    maximum_pages: int = 10
    maximum_open_prs: int = 500
    maximum_local_tracked_prs: int = 5_000
    maximum_pr_refreshes_materialized_per_pass: int = 1_000

    def __post_init__(self) -> None:
        for value in (
            self.maximum_pages,
            self.maximum_open_prs,
            self.maximum_local_tracked_prs,
            self.maximum_pr_refreshes_materialized_per_pass,
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError("repository scan limits must be positive integers")


@dataclass(frozen=True, slots=True)
class RepositoryScanResult:
    repository_id: int
    open_pull_numbers: tuple[int, ...]
    response_digests: tuple[str, ...]
    rate_limits: tuple[RateLimitHeaders, ...]


class RepositoryReadPort(Protocol):
    @property
    def last_rate_limits(self) -> RateLimitHeaders | None: ...

    def read_repository_open_pulls(
        self, *, limits: RepositoryScanLimits
    ) -> RepositoryScanResult: ...


# GS-I4 compatibility name.  The protocol is structural, so existing recorded/fake
# adapters and tests continue to satisfy the exact same two-operation contract.
RecordedGitHubEvidencePort = GitHubEvidencePort


class CoherentAcquisitionFailure(RuntimeError):
    """A precise fail-closed acquisition outcome safe for assessment reporting."""

    def __init__(
        self,
        reason: PreparednessReasonCode,
        message: str,
        *,
        outcome: AcquisitionOutcome | None = None,
        rate_limits: RateLimitHeaders | None = None,
        anchor: PullRequestAnchor | None = None,
    ) -> None:
        super().__init__(message)
        # The last look at the pull request itself, if there was one.
        self.anchor = anchor
        self.reason = reason
        self.outcome = outcome
        self.rate_limits = rate_limits


@dataclass(frozen=True, slots=True)
class CoherentAcquisitionResult:
    """One sealed coherent analysis view plus deterministic digest evidence."""

    view: CoherentAnalysisView
    view_envelope: CanonicalEnvelope
    attempts: int
    facet_envelopes: Mapping[str, CanonicalEnvelope]
    # What GitHub said last. Only people are told, so it is neither saved nor compared.
    conflict: bool = False
    merged: bool = False


class CoherentAcquisitionPort(Protocol):
    """Application-facing bounded coherent-acquisition result."""

    def acquire(self, target: RepositoryTarget) -> CoherentAcquisitionResult:
        """Return one coherent view or raise CoherentAcquisitionFailure."""
