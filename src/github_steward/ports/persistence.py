"""Typed persistence boundaries without concrete repository implementations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import TracebackType
from typing import NewType, Protocol, Self

from github_steward.domain.canonical import (
    CanonicalValue,
    Digest,
    freeze_canonical_value,
)

ObservationVersionId = NewType("ObservationVersionId", str)
AnalysisViewId = NewType("AnalysisViewId", str)
PreparednessProfileId = NewType("PreparednessProfileId", str)
PreparednessAssessmentId = NewType("PreparednessAssessmentId", str)


@dataclass(frozen=True, slots=True, init=False)
class CanonicalObservationRecord:
    """An immutable canonical observation."""

    version_id: ObservationVersionId
    entity_kind: str
    entity_id: str
    schema_id: str
    schema_version: int
    observed_at: datetime
    payload: CanonicalValue
    digest: Digest

    def __init__(
        self,
        version_id: ObservationVersionId,
        entity_kind: str,
        entity_id: str,
        schema_id: str,
        schema_version: int,
        observed_at: datetime,
        payload: object,
        digest: Digest,
    ) -> None:
        object.__setattr__(self, "version_id", version_id)
        object.__setattr__(self, "entity_kind", entity_kind)
        object.__setattr__(self, "entity_id", entity_id)
        object.__setattr__(self, "schema_id", schema_id)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "observed_at", observed_at)
        object.__setattr__(self, "payload", freeze_canonical_value(payload))
        object.__setattr__(self, "digest", digest)


@dataclass(frozen=True, slots=True, init=False)
class ObservationPointer:
    """A current pointer represented as an immutable versioned value."""

    entity_kind: str
    entity_id: str
    observation_version_id: ObservationVersionId
    ordering_key: CanonicalValue
    pointer_version: int
    updated_at: datetime

    def __init__(
        self,
        *,
        entity_kind: str,
        entity_id: str,
        observation_version_id: ObservationVersionId,
        ordering_key: object,
        pointer_version: int,
        updated_at: datetime,
    ) -> None:
        object.__setattr__(self, "entity_kind", entity_kind)
        object.__setattr__(self, "entity_id", entity_id)
        object.__setattr__(self, "observation_version_id", observation_version_id)
        object.__setattr__(self, "ordering_key", freeze_canonical_value(ordering_key))
        object.__setattr__(self, "pointer_version", pointer_version)
        object.__setattr__(self, "updated_at", updated_at)


@dataclass(frozen=True, slots=True, init=False)
class AnalysisViewRecord:
    """An immutable analysis view and its observation-version references."""

    view_id: AnalysisViewId
    schema_id: str
    schema_version: int
    payload: CanonicalValue
    digest: Digest
    observation_versions: tuple[tuple[str, ObservationVersionId], ...]

    def __init__(
        self,
        view_id: AnalysisViewId,
        schema_id: str,
        schema_version: int,
        payload: object,
        digest: Digest,
        observation_versions: tuple[tuple[str, ObservationVersionId], ...],
    ) -> None:
        object.__setattr__(self, "view_id", view_id)
        object.__setattr__(self, "schema_id", schema_id)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "payload", freeze_canonical_value(payload))
        object.__setattr__(self, "digest", digest)
        object.__setattr__(self, "observation_versions", observation_versions)


@dataclass(frozen=True, slots=True, init=False)
class PreparednessProfileRecord:
    """An immutable, explicitly versioned preparedness profile."""

    profile_id: PreparednessProfileId
    version: int
    repository_id: int
    effective_from: datetime
    predecessor_profile_id: PreparednessProfileId | None
    predecessor_profile_version: int | None
    predecessor_digest: Digest | None
    payload: CanonicalValue
    digest: Digest

    def __init__(
        self,
        *,
        profile_id: PreparednessProfileId,
        version: int,
        repository_id: int,
        effective_from: datetime,
        predecessor_profile_id: PreparednessProfileId | None,
        predecessor_profile_version: int | None,
        predecessor_digest: Digest | None,
        payload: object,
        digest: Digest,
    ) -> None:
        object.__setattr__(self, "profile_id", profile_id)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "repository_id", repository_id)
        object.__setattr__(self, "effective_from", effective_from)
        object.__setattr__(
            self,
            "predecessor_profile_id",
            predecessor_profile_id,
        )
        object.__setattr__(
            self,
            "predecessor_profile_version",
            predecessor_profile_version,
        )
        object.__setattr__(self, "predecessor_digest", predecessor_digest)
        object.__setattr__(self, "payload", freeze_canonical_value(payload))
        object.__setattr__(self, "digest", digest)


@dataclass(frozen=True, slots=True, init=False)
class PreparednessAssessmentRecord:
    """An immutable assessment bound to exact profile and evidence versions."""

    assessment_id: PreparednessAssessmentId
    repository_id: int
    pull_number: int
    head_sha: str
    profile_id: PreparednessProfileId
    profile_version: int
    profile_digest: Digest
    analysis_view_id: AnalysisViewId
    analysis_view_digest: Digest
    evidence_sealed_at: datetime
    evaluated_at: datetime
    verdict: str
    payload: CanonicalValue
    digest: Digest
    evidence_observations: tuple[tuple[str, ObservationVersionId], ...]

    def __init__(
        self,
        *,
        assessment_id: PreparednessAssessmentId,
        repository_id: int,
        pull_number: int,
        head_sha: str,
        profile_id: PreparednessProfileId,
        profile_version: int,
        profile_digest: Digest,
        analysis_view_id: AnalysisViewId,
        analysis_view_digest: Digest,
        evidence_sealed_at: datetime,
        evaluated_at: datetime,
        verdict: str,
        payload: object,
        digest: Digest,
        evidence_observations: tuple[tuple[str, ObservationVersionId], ...],
    ) -> None:
        object.__setattr__(self, "assessment_id", assessment_id)
        object.__setattr__(self, "repository_id", repository_id)
        object.__setattr__(self, "pull_number", pull_number)
        object.__setattr__(self, "head_sha", head_sha)
        object.__setattr__(self, "profile_id", profile_id)
        object.__setattr__(self, "profile_version", profile_version)
        object.__setattr__(self, "profile_digest", profile_digest)
        object.__setattr__(self, "analysis_view_id", analysis_view_id)
        object.__setattr__(self, "analysis_view_digest", analysis_view_digest)
        object.__setattr__(self, "evidence_sealed_at", evidence_sealed_at)
        object.__setattr__(self, "evaluated_at", evaluated_at)
        object.__setattr__(self, "verdict", verdict)
        object.__setattr__(self, "payload", freeze_canonical_value(payload))
        object.__setattr__(self, "digest", digest)
        object.__setattr__(
            self,
            "evidence_observations",
            evidence_observations,
        )


class PointerCreateOutcome(StrEnum):
    """Create-if-absent outcomes."""

    CREATED = "CREATED"
    CONFLICT = "CONFLICT"


class CanonicalObservationRepository(Protocol):
    """Append-only immutable observation storage."""

    def append(self, observation: CanonicalObservationRecord) -> None:
        """Append an observation; no update or delete operation is exposed."""


class CurrentObservationPointerRepository(Protocol):
    """Current-pointer create and compare-and-swap storage."""

    def create_if_absent(
        self,
        pointer: ObservationPointer,
    ) -> PointerCreateOutcome:
        """Create version zero only when no entity pointer exists."""

    def get(self, *, entity_kind: str, entity_id: str) -> ObservationPointer | None:
        """Load the exact current pointer for source-order comparison."""

    def compare_and_swap(
        self,
        *,
        expected_version: int,
        replacement: ObservationPointer,
    ) -> bool:
        """Replace only when the persisted version equals the expected version."""


class AnalysisViewRepository(Protocol):
    """Immutable analysis-view storage."""

    def insert(self, view: AnalysisViewRecord) -> None:
        """Insert a view and immutable associations without update/delete."""


class PreparednessProfileRepository(Protocol):
    """Immutable profile storage with exact-identity lookup only."""

    def get(
        self,
        *,
        profile_id: PreparednessProfileId,
        version: int,
    ) -> PreparednessProfileRecord | None:
        """Load one explicit profile identity; never infer a current profile."""

    def get_successor(
        self,
        *,
        profile_id: PreparednessProfileId,
        version: int,
    ) -> PreparednessProfileRecord | None:
        """Load the unique successor of one explicit predecessor identity."""

    def insert(self, profile: PreparednessProfileRecord) -> None:
        """Insert a root or exact linear successor; an equal one may exist already."""


class PreparednessAssessmentRepository(Protocol):
    """Immutable assessment and explicit evidence-association storage."""

    def insert(self, assessment: PreparednessAssessmentRecord) -> None:
        """Insert one assessment and its exact analysis-view evidence links."""


class UnitOfWork(Protocol):
    """Explicit transaction boundary for repository operations."""

    def __enter__(self) -> Self:
        """Enter one local transaction."""

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        """Exit the transaction, rolling back on failure."""

    def commit(self) -> None:
        """Commit the transaction."""

    def rollback(self) -> None:
        """Roll back the transaction."""


class ProcessingUnitOfWork(UnitOfWork, Protocol):
    """The repositories that one saved check needs."""

    @property
    def observations(self) -> CanonicalObservationRepository:
        """Return the transaction-bound observation repository."""

    @property
    def pointers(self) -> CurrentObservationPointerRepository:
        """Return the transaction-bound pointer repository."""

    @property
    def views(self) -> AnalysisViewRepository:
        """Return the transaction-bound analysis-view repository."""

    @property
    def profiles(self) -> PreparednessProfileRepository:
        """Return exact-identity immutable profile storage."""

    @property
    def assessments(self) -> PreparednessAssessmentRepository:
        """Return immutable assessment and evidence storage."""
