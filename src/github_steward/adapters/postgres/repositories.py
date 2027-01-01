"""Synchronous SQLAlchemy Core PostgreSQL repository adapters."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC
from typing import cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection

from github_steward.adapters.postgres.metadata import (
    analysis_view,
    analysis_view_observation,
    canonical_observation,
    current_observation_pointer,
    preparedness_assessment,
    preparedness_assessment_evidence,
    preparedness_profile,
)
from github_steward.domain.canonical import Digest, to_json_compatible
from github_steward.ports.persistence import (
    AnalysisViewRecord,
    CanonicalObservationRecord,
    ObservationPointer,
    ObservationVersionId,
    PointerCreateOutcome,
    PreparednessAssessmentRecord,
    PreparednessProfileId,
    PreparednessProfileRecord,
)


def _uuid(value: str) -> UUID:
    return UUID(value)


def _require_exact_replay(
    existing: Mapping[str, object],
    expected: Mapping[str, object],
    label: str,
) -> None:
    if any(existing[key] != value for key, value in expected.items()):
        raise ValueError(f"{label} identity collided with different immutable content")


class PostgresCanonicalObservationRepository:
    """Append-only canonical-observation adapter."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def append(self, observation: CanonicalObservationRecord) -> None:
        values: dict[str, object] = {
            "observation_version_id": _uuid(observation.version_id),
            "entity_kind": observation.entity_kind,
            "entity_id": observation.entity_id,
            "schema_id": observation.schema_id,
            "schema_version": observation.schema_version,
            "observed_at": observation.observed_at,
            "canonical_payload": to_json_compatible(observation.payload),
            "digest_format": observation.digest.format,
            "digest_value": observation.digest.value,
        }
        inserted = self._connection.execute(
            pg_insert(canonical_observation)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[canonical_observation.c.observation_version_id]
            )
            .returning(canonical_observation.c.observation_version_id)
        ).scalar_one_or_none()
        if inserted is None:
            existing = (
                self._connection.execute(
                    sa.select(canonical_observation).where(
                        canonical_observation.c.observation_version_id
                        == values["observation_version_id"]
                    )
                )
                .mappings()
                .one()
            )
            _require_exact_replay(
                cast(Mapping[str, object], existing),
                values,
                "canonical observation",
            )
            return


class PostgresCurrentObservationPointerRepository:
    """Entity-coupled pointer create and compare-and-swap adapter."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def create_if_absent(
        self,
        pointer: ObservationPointer,
    ) -> PointerCreateOutcome:
        inserted = self._connection.execute(
            pg_insert(current_observation_pointer)
            .values(**self._values(pointer))
            .on_conflict_do_nothing(
                index_elements=[
                    current_observation_pointer.c.entity_kind,
                    current_observation_pointer.c.entity_id,
                ]
            )
            .returning(current_observation_pointer.c.pointer_version)
        ).scalar_one_or_none()
        if inserted is None:
            return PointerCreateOutcome.CONFLICT
        return PointerCreateOutcome.CREATED

    def get(self, *, entity_kind: str, entity_id: str) -> ObservationPointer | None:
        row = (
            self._connection.execute(
                sa.select(current_observation_pointer).where(
                    current_observation_pointer.c.entity_kind == entity_kind,
                    current_observation_pointer.c.entity_id == entity_id,
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        return ObservationPointer(
            entity_kind=str(row["entity_kind"]),
            entity_id=str(row["entity_id"]),
            observation_version_id=ObservationVersionId(
                str(row["observation_version_id"])
            ),
            ordering_key=row["ordering_key"],
            pointer_version=int(row["pointer_version"]),
            updated_at=row["updated_at"],
        )

    def compare_and_swap(
        self,
        *,
        expected_version: int,
        replacement: ObservationPointer,
    ) -> bool:
        if replacement.pointer_version != expected_version + 1:
            raise ValueError("replacement pointer version must increment by one")
        result = self._connection.execute(
            current_observation_pointer.update()
            .where(
                current_observation_pointer.c.entity_kind == replacement.entity_kind,
                current_observation_pointer.c.entity_id == replacement.entity_id,
                current_observation_pointer.c.pointer_version == expected_version,
            )
            .values(**self._values(replacement))
        )
        return result.rowcount == 1

    @staticmethod
    def _values(pointer: ObservationPointer) -> dict[str, object]:
        return {
            "entity_kind": pointer.entity_kind,
            "entity_id": pointer.entity_id,
            "observation_version_id": _uuid(pointer.observation_version_id),
            "ordering_key": to_json_compatible(pointer.ordering_key),
            "pointer_version": pointer.pointer_version,
            "updated_at": pointer.updated_at,
        }


class PostgresAnalysisViewRepository:
    """Append-only analysis view and association adapter."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def insert(self, view: AnalysisViewRecord) -> None:
        values: dict[str, object] = {
            "analysis_view_id": _uuid(view.view_id),
            "schema_id": view.schema_id,
            "schema_version": view.schema_version,
            "canonical_payload": to_json_compatible(view.payload),
            "digest_format": view.digest.format,
            "digest_value": view.digest.value,
        }
        inserted = self._connection.execute(
            pg_insert(analysis_view)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[analysis_view.c.analysis_view_id])
            .returning(analysis_view.c.analysis_view_id)
        ).scalar_one_or_none()
        if inserted is None:
            existing = (
                self._connection.execute(
                    sa.select(analysis_view).where(
                        analysis_view.c.analysis_view_id == values["analysis_view_id"]
                    )
                )
                .mappings()
                .one()
            )
            _require_exact_replay(
                cast(Mapping[str, object], existing), values, "analysis view"
            )
            existing_associations = set(
                self._connection.execute(
                    sa.select(
                        analysis_view_observation.c.facet_role_id,
                        analysis_view_observation.c.observation_version_id,
                    ).where(
                        analysis_view_observation.c.analysis_view_id
                        == values["analysis_view_id"]
                    )
                ).tuples()
            )
            expected_associations = {
                (facet_role_id, _uuid(observation_id))
                for facet_role_id, observation_id in view.observation_versions
            }
            if existing_associations != expected_associations:
                raise ValueError(
                    "analysis view identity collided with different evidence links"
                )
            return
        for facet_role_id, observation_id in view.observation_versions:
            self._connection.execute(
                analysis_view_observation.insert().values(
                    analysis_view_id=_uuid(view.view_id),
                    observation_version_id=_uuid(observation_id),
                    facet_role_id=facet_role_id,
                )
            )


class PostgresPreparednessProfileRepository:
    """Immutable exact-profile storage with linear-successor validation."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def get(
        self,
        *,
        profile_id: PreparednessProfileId,
        version: int,
    ) -> PreparednessProfileRecord | None:
        row = (
            self._connection.execute(
                sa.select(preparedness_profile)
                .where(
                    preparedness_profile.c.profile_id == _uuid(profile_id),
                    preparedness_profile.c.profile_version == version,
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        predecessor = row["predecessor_profile_id"]
        return PreparednessProfileRecord(
            profile_id=PreparednessProfileId(str(row["profile_id"])),
            version=int(row["profile_version"]),
            repository_id=int(row["repository_id"]),
            effective_from=row["effective_from"].astimezone(UTC),
            predecessor_profile_id=(
                PreparednessProfileId(str(predecessor))
                if predecessor is not None
                else None
            ),
            predecessor_profile_version=(
                int(row["predecessor_profile_version"])
                if row["predecessor_profile_version"] is not None
                else None
            ),
            predecessor_digest=(
                Digest(
                    format=str(row["predecessor_digest_format"]),
                    value=str(row["predecessor_digest_value"]),
                )
                if row["predecessor_digest_format"] is not None
                and row["predecessor_digest_value"] is not None
                else None
            ),
            payload=row["canonical_payload"],
            digest=Digest(
                value=str(row["digest_value"]),
                format=str(row["digest_format"]),
            ),
        )

    def get_successor(
        self,
        *,
        profile_id: PreparednessProfileId,
        version: int,
    ) -> PreparednessProfileRecord | None:
        successor_identity = (
            self._connection.execute(
                sa.select(
                    preparedness_profile.c.profile_id,
                    preparedness_profile.c.profile_version,
                ).where(
                    preparedness_profile.c.predecessor_profile_id == _uuid(profile_id),
                    preparedness_profile.c.predecessor_profile_version == version,
                )
            )
            .tuples()
            .one_or_none()
        )
        if successor_identity is None:
            return None
        successor_id, successor_version = successor_identity
        return self.get(
            profile_id=PreparednessProfileId(str(successor_id)),
            version=int(successor_version),
        )

    def insert(self, profile: PreparednessProfileRecord) -> None:
        predecessor_id = profile.predecessor_profile_id
        predecessor_version = profile.predecessor_profile_version
        predecessor_digest = profile.predecessor_digest
        if (
            len(
                {
                    predecessor_id is None,
                    predecessor_version is None,
                    predecessor_digest is None,
                }
            )
            != 1
        ):
            raise ValueError("profile predecessor identity must be all-or-none")
        if (
            predecessor_id is not None
            and predecessor_version is not None
            and predecessor_digest is not None
        ):
            predecessor = (
                self._connection.execute(
                    sa.select(
                        preparedness_profile.c.repository_id,
                        preparedness_profile.c.effective_from,
                        preparedness_profile.c.digest_format,
                        preparedness_profile.c.digest_value,
                    )
                    .where(
                        preparedness_profile.c.profile_id == _uuid(predecessor_id),
                        preparedness_profile.c.profile_version == predecessor_version,
                    )
                    .with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if predecessor is None:
                raise ValueError("exact predecessor profile does not exist")
            if int(predecessor["repository_id"]) != profile.repository_id:
                raise ValueError("profile successor repository differs")
            if (
                Digest(
                    format=str(predecessor["digest_format"]),
                    value=str(predecessor["digest_value"]),
                )
                != predecessor_digest
            ):
                raise ValueError("profile successor predecessor digest differs")
            if profile.effective_from <= predecessor["effective_from"]:
                raise ValueError("profile successor must become effective later")
            latest_assessment_seal = self._connection.scalar(
                sa.select(
                    sa.func.max(preparedness_assessment.c.evidence_sealed_at)
                ).where(
                    preparedness_assessment.c.profile_id == _uuid(predecessor_id),
                    preparedness_assessment.c.profile_version == predecessor_version,
                )
            )
            if (
                latest_assessment_seal is not None
                and profile.effective_from <= latest_assessment_seal
            ):
                raise ValueError(
                    "profile successor cannot retroactively invalidate an assessment"
                )

        statement = pg_insert(preparedness_profile).values(
            profile_id=_uuid(profile.profile_id),
            profile_version=profile.version,
            repository_id=profile.repository_id,
            effective_from=profile.effective_from,
            predecessor_profile_id=(
                _uuid(predecessor_id) if predecessor_id is not None else None
            ),
            predecessor_profile_version=predecessor_version,
            predecessor_digest_format=(
                predecessor_digest.format if predecessor_digest is not None else None
            ),
            predecessor_digest_value=(
                predecessor_digest.value if predecessor_digest is not None else None
            ),
            schema_id="github-steward/preparedness-profile/v1",
            canonical_payload=to_json_compatible(profile.payload),
            digest_format=profile.digest.format,
            digest_value=profile.digest.value,
        )
        saved = self._connection.execute(
            # No constraint is named: in a tie, any of the unique ones can be hit first.
            statement.on_conflict_do_nothing().returning(
                preparedness_profile.c.profile_id
            )
        ).scalar_one_or_none()
        if saved is None:
            # Two first checks can save equal rules at the same moment.
            existing = self.get(profile_id=profile.profile_id, version=profile.version)
            if existing is None or existing.digest != profile.digest:
                self._connection.execute(statement)  # Different rules are refused.


class PostgresPreparednessAssessmentRepository:
    """Immutable assessment storage bound to explicit analysis-view evidence."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def insert(self, assessment: PreparednessAssessmentRecord) -> None:
        locked_profile = (
            self._connection.execute(
                sa.select(
                    preparedness_profile.c.effective_from,
                    preparedness_profile.c.digest_format,
                    preparedness_profile.c.digest_value,
                )
                .where(
                    preparedness_profile.c.profile_id == _uuid(assessment.profile_id),
                    preparedness_profile.c.profile_version
                    == assessment.profile_version,
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if locked_profile is None:
            raise ValueError("exact assessment profile does not exist")
        if (
            Digest(
                format=str(locked_profile["digest_format"]),
                value=str(locked_profile["digest_value"]),
            )
            != assessment.profile_digest
        ):
            raise ValueError("exact assessment profile digest did not match")
        view_digest = (
            self._connection.execute(
                sa.select(
                    analysis_view.c.digest_format,
                    analysis_view.c.digest_value,
                ).where(
                    analysis_view.c.analysis_view_id
                    == _uuid(assessment.analysis_view_id)
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            view_digest is None
            or Digest(
                format=str(view_digest["digest_format"]),
                value=str(view_digest["digest_value"]),
            )
            != assessment.analysis_view_digest
        ):
            raise ValueError("exact assessment analysis-view digest did not match")
        values: dict[str, object] = {
            "assessment_id": _uuid(assessment.assessment_id),
            "repository_id": assessment.repository_id,
            "pull_number": assessment.pull_number,
            "head_sha": assessment.head_sha,
            "profile_id": _uuid(assessment.profile_id),
            "profile_version": assessment.profile_version,
            "profile_digest_format": assessment.profile_digest.format,
            "profile_digest_value": assessment.profile_digest.value,
            "analysis_view_id": _uuid(assessment.analysis_view_id),
            "analysis_view_digest_format": assessment.analysis_view_digest.format,
            "analysis_view_digest_value": assessment.analysis_view_digest.value,
            "evidence_sealed_at": assessment.evidence_sealed_at,
            "evaluated_at": assessment.evaluated_at,
            "verdict": assessment.verdict,
            "schema_id": "github-steward/preparedness-assessment/v1",
            "canonical_payload": to_json_compatible(assessment.payload),
            "digest_format": assessment.digest.format,
            "digest_value": assessment.digest.value,
        }
        inserted = self._connection.execute(
            pg_insert(preparedness_assessment)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[preparedness_assessment.c.assessment_id]
            )
            .returning(preparedness_assessment.c.assessment_id)
        ).scalar_one_or_none()
        if inserted is None:
            existing = (
                self._connection.execute(
                    sa.select(preparedness_assessment).where(
                        preparedness_assessment.c.assessment_id
                        == values["assessment_id"]
                    )
                )
                .mappings()
                .one()
            )
            _require_exact_replay(
                cast(Mapping[str, object], existing),
                values,
                "preparedness assessment",
            )
            existing_evidence = set(
                self._connection.execute(
                    sa.select(
                        preparedness_assessment_evidence.c.facet_role_id,
                        preparedness_assessment_evidence.c.observation_version_id,
                    ).where(
                        preparedness_assessment_evidence.c.assessment_id
                        == values["assessment_id"]
                    )
                ).tuples()
            )
            expected_evidence = {
                (facet_role_id, _uuid(observation_id))
                for facet_role_id, observation_id in assessment.evidence_observations
            }
            if existing_evidence != expected_evidence:
                raise ValueError(
                    "preparedness assessment identity collided with different evidence"
                )
            return
        for facet_role_id, observation_id in assessment.evidence_observations:
            self._connection.execute(
                preparedness_assessment_evidence.insert().values(
                    assessment_id=_uuid(assessment.assessment_id),
                    analysis_view_id=_uuid(assessment.analysis_view_id),
                    observation_version_id=_uuid(observation_id),
                    facet_role_id=facet_role_id,
                )
            )
