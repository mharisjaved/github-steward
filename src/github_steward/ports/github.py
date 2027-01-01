"""Project-owned port for public GitHub reads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from github_steward.domain.acquisition import (
    AcquisitionOutcome,
    CoherentAnalysisView,
    RepositoryTarget,
)
from github_steward.domain.canonical import CanonicalEnvelope
from github_steward.domain.preparedness import PreparednessReasonCode
from github_steward.domain.runtime import RateLimitHeaders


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
    """The one reading operation; nothing here can write."""

    @property
    def audit(self) -> tuple[RequestAudit, ...]: ...

    def get(self, path_or_url: str) -> GitHubResponse: ...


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
    """Read-only evidence source; the tests put a recorded one in its place."""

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


class CoherentAcquisitionFailure(RuntimeError):
    """A precise fail-closed acquisition outcome safe for assessment reporting."""

    def __init__(
        self,
        reason: PreparednessReasonCode,
        message: str,
        *,
        outcome: AcquisitionOutcome | None = None,
        rate_limits: RateLimitHeaders | None = None,
    ) -> None:
        super().__init__(message)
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


class CoherentAcquisitionPort(Protocol):
    """Application-facing bounded coherent-acquisition result."""

    def acquire(self, target: RepositoryTarget) -> CoherentAcquisitionResult:
        """Return one coherent view or raise CoherentAcquisitionFailure."""
