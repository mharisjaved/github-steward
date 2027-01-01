"""Concrete PostgreSQL repository and transaction behavior."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from github_steward.adapters.postgres.metadata import (
    analysis_view,
    analysis_view_observation,
    canonical_observation,
    preparedness_assessment,
    preparedness_assessment_evidence,
    preparedness_profile,
)
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.domain.canonical import Digest
from github_steward.ports.persistence import (
    AnalysisViewId,
    AnalysisViewRecord,
    CanonicalObservationRecord,
    ObservationPointer,
    ObservationVersionId,
    PointerCreateOutcome,
    PreparednessAssessmentId,
    PreparednessAssessmentRecord,
    PreparednessProfileId,
    PreparednessProfileRecord,
)

NOW = datetime(2026, 7, 31, 12, 0, 0, 123456, tzinfo=UTC)


def factory(engine: Engine) -> Callable[[], PostgresUnitOfWork]:
    return lambda: PostgresUnitOfWork(engine)


def test_pointer_replacement_must_increment_exactly_one(
    postgres_engine: Engine,
) -> None:
    pointer = ObservationPointer(
        entity_kind="pull_request",
        entity_id="invalid-pointer-version",
        observation_version_id=ObservationVersionId(
            "00000000-0000-0000-0000-000000000040"
        ),
        ordering_key={"sequence": "1"},
        pointer_version=3,
        updated_at=NOW,
    )
    with (
        factory(postgres_engine)() as unit,
        pytest.raises(ValueError, match="increment"),
    ):
        unit.pointers.compare_and_swap(
            expected_version=0,
            replacement=pointer,
        )


def test_unit_of_work_rejects_invalid_lifecycle_operations(
    postgres_engine: Engine,
) -> None:
    unit = PostgresUnitOfWork(postgres_engine)
    with pytest.raises(RuntimeError, match="active transaction"):
        unit.commit()
    with unit:
        with pytest.raises(RuntimeError, match="entered twice"):
            unit.__enter__()
        unit.rollback()
        with pytest.raises(RuntimeError, match="active transaction"):
            unit.commit()
    with pytest.raises(RuntimeError, match="active transaction"):
        unit.rollback()
    assert unit.__exit__(None, None, None) is None


def test_pointer_can_be_loaded_for_exact_comparison(
    postgres_engine: Engine,
) -> None:
    observation_id = ObservationVersionId("00000000-0000-0000-0000-000000000060")
    pointer = ObservationPointer(
        entity_kind="github_pull_request",
        entity_id="1:17",
        observation_version_id=observation_id,
        ordering_key={"head_sha": "a" * 40},
        pointer_version=0,
        updated_at=NOW,
    )
    with factory(postgres_engine)() as unit:
        assert (
            unit.pointers.get(
                entity_kind=pointer.entity_kind,
                entity_id=pointer.entity_id,
            )
            is None
        )
        unit.observations.append(
            CanonicalObservationRecord(
                version_id=observation_id,
                entity_kind=pointer.entity_kind,
                entity_id=pointer.entity_id,
                schema_id="github-steward/coherent-analysis-view/v1",
                schema_version=1,
                observed_at=NOW,
                payload={"head_sha": "a" * 40},
                digest=Digest("6" * 64),
            )
        )
        assert unit.pointers.create_if_absent(pointer) is PointerCreateOutcome.CREATED
        assert (
            unit.pointers.get(
                entity_kind=pointer.entity_kind,
                entity_id=pointer.entity_id,
            )
            == pointer
        )
        unit.commit()


def test_an_older_reading_never_replaces_a_newer_one(postgres_engine: Engine) -> None:
    def pointer(number: int, version: int) -> ObservationPointer:
        return ObservationPointer(
            entity_kind="github_pull_request",
            entity_id="1:18",
            observation_version_id=ObservationVersionId(
                f"00000000-0000-0000-0000-00000000016{number}"
            ),
            ordering_key={"reading": str(number)},
            pointer_version=version,
            updated_at=NOW,
        )

    def newest() -> ObservationPointer | None:
        with factory(postgres_engine)() as unit:
            return unit.pointers.get(
                entity_kind="github_pull_request", entity_id="1:18"
            )

    first, second, late = pointer(1, 0), pointer(2, 1), pointer(3, 1)
    with factory(postgres_engine)() as unit:
        for number, item in enumerate((first, second, late), 1):
            unit.observations.append(
                CanonicalObservationRecord(
                    version_id=item.observation_version_id,
                    entity_kind=item.entity_kind,
                    entity_id=item.entity_id,
                    schema_id="github-steward/coherent-analysis-view/v1",
                    schema_version=1,
                    observed_at=NOW,
                    payload={"reading": str(number)},
                    digest=Digest(str(number) * 64),
                )
            )
        assert unit.pointers.create_if_absent(first) is PointerCreateOutcome.CREATED
        unit.commit()
    with factory(postgres_engine)() as unit:
        again = replace(late, pointer_version=0)
        assert unit.pointers.create_if_absent(again) is PointerCreateOutcome.CONFLICT
        unit.commit()
    assert newest() == first

    with factory(postgres_engine)() as unit:
        assert unit.pointers.compare_and_swap(expected_version=0, replacement=second)
        unit.commit()
    with factory(postgres_engine)() as unit:
        assert not unit.pointers.compare_and_swap(expected_version=0, replacement=late)
        unit.commit()
    assert newest() == second


def test_profile_and_assessment_are_immutable_and_explicitly_linked(
    postgres_engine: Engine,
) -> None:
    profile_id = PreparednessProfileId("00000000-0000-0000-0000-000000000070")
    observation_id = ObservationVersionId("00000000-0000-0000-0000-000000000071")
    view_id = AnalysisViewId("00000000-0000-0000-0000-000000000072")
    assessment_id = PreparednessAssessmentId("00000000-0000-0000-0000-000000000073")
    root = PreparednessProfileRecord(
        profile_id=profile_id,
        version=1,
        repository_id=5174,
        effective_from=NOW,
        predecessor_profile_id=None,
        predecessor_profile_version=None,
        predecessor_digest=None,
        payload={"profile_id": profile_id, "version": 1},
        digest=Digest("7" * 64),
    )
    successor = PreparednessProfileRecord(
        profile_id=profile_id,
        version=2,
        repository_id=5174,
        effective_from=NOW + timedelta(seconds=1),
        predecessor_profile_id=profile_id,
        predecessor_profile_version=1,
        predecessor_digest=Digest("7" * 64),
        payload={"profile_id": profile_id, "version": 2},
        digest=Digest("8" * 64),
    )
    assessment = PreparednessAssessmentRecord(
        assessment_id=assessment_id,
        repository_id=5174,
        pull_number=17,
        head_sha="a" * 40,
        profile_id=profile_id,
        profile_version=1,
        profile_digest=Digest("7" * 64),
        analysis_view_id=view_id,
        analysis_view_digest=Digest("b" * 64),
        evidence_sealed_at=NOW,
        evaluated_at=NOW,
        verdict="READY_FOR_HUMAN_REVIEW",
        payload={"assessment_id": assessment_id, "verdict": "READY"},
        digest=Digest("9" * 64),
        evidence_observations=(("pull_request", observation_id),),
    )
    observation = CanonicalObservationRecord(
        version_id=observation_id,
        entity_kind="github_pull_request",
        entity_id="5174:17",
        schema_id="github-steward/github-evidence/v1",
        schema_version=1,
        observed_at=NOW,
        payload={"head_sha": "a" * 40},
        digest=Digest("a" * 64),
    )
    view = AnalysisViewRecord(
        view_id=view_id,
        schema_id="github-steward/coherent-analysis-view/v1",
        schema_version=1,
        payload={"evidence_sealed_at": "2026-07-31T12:00:00.123456Z"},
        digest=Digest("b" * 64),
        observation_versions=(("pull_request", observation_id),),
    )

    with factory(postgres_engine)() as unit:
        assert unit.profiles.get(profile_id=profile_id, version=1) is None
        assert unit.profiles.get_successor(profile_id=profile_id, version=1) is None
        unit.profiles.insert(root)
        assert unit.profiles.get(profile_id=profile_id, version=1) == root
        unit.profiles.insert(root)  # Equal rules can be saved by two checks.
        unit.profiles.insert(successor)
        assert (
            unit.profiles.get_successor(profile_id=profile_id, version=1) == successor
        )
        unit.observations.append(observation)
        unit.views.insert(view)
        unit.assessments.insert(assessment)
        unit.commit()

    with factory(postgres_engine)() as unit:
        unit.observations.append(observation)
        unit.views.insert(view)
        unit.assessments.insert(assessment)
        unit.commit()

    with (
        pytest.raises(ValueError, match="different immutable content"),
        factory(postgres_engine)() as unit,
    ):
        unit.observations.append(replace(observation, digest=Digest("c" * 64)))

    with (
        pytest.raises(ValueError, match="profile digest did not match"),
        factory(postgres_engine)() as unit,
    ):
        unit.assessments.insert(replace(assessment, profile_digest=Digest("c" * 64)))

    with (
        pytest.raises(ValueError, match="analysis-view digest did not match"),
        factory(postgres_engine)() as unit,
    ):
        unit.assessments.insert(
            replace(assessment, analysis_view_digest=Digest("c" * 64))
        )

    with (
        pytest.raises(ValueError, match="different immutable content"),
        factory(postgres_engine)() as unit,
    ):
        unit.assessments.insert(
            replace(
                assessment,
                payload={"assessment_id": assessment_id, "verdict": "CHANGED"},
                digest=Digest("c" * 64),
            )
        )

    with postgres_engine.connect() as connection:
        profile_count = connection.scalar(
            sa.select(sa.func.count()).select_from(preparedness_profile)
        )
        assert profile_count is not None
        assert profile_count >= 2
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(canonical_observation)
                .where(canonical_observation.c.observation_version_id == observation_id)
            )
            == 1
        )
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(analysis_view)
                .where(analysis_view.c.analysis_view_id == view_id)
            )
            == 1
        )
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(analysis_view_observation)
                .where(analysis_view_observation.c.analysis_view_id == view_id)
            )
            == 1
        )
        exact_binding = connection.execute(
            sa.select(
                preparedness_assessment.c.profile_id,
                preparedness_assessment.c.profile_version,
                preparedness_assessment.c.profile_digest_format,
                preparedness_assessment.c.profile_digest_value,
                preparedness_assessment.c.analysis_view_id,
                preparedness_assessment.c.analysis_view_digest_format,
                preparedness_assessment.c.analysis_view_digest_value,
            ).where(preparedness_assessment.c.assessment_id == assessment_id)
        ).one()
        assert (
            str(exact_binding.profile_id),
            exact_binding.profile_version,
            exact_binding.profile_digest_format,
            exact_binding.profile_digest_value,
            str(exact_binding.analysis_view_id),
            exact_binding.analysis_view_digest_format,
            exact_binding.analysis_view_digest_value,
        ) == (
            str(profile_id),
            1,
            "jcs-sha256/v1",
            "7" * 64,
            str(view_id),
            "jcs-sha256/v1",
            "b" * 64,
        )
        assert (
            connection.scalar(
                sa.select(preparedness_assessment_evidence.c.facet_role_id).where(
                    preparedness_assessment_evidence.c.assessment_id == assessment_id
                )
            )
            == "pull_request"
        )


def test_different_rules_under_a_saved_identity_are_refused(
    postgres_engine: Engine,
) -> None:
    profile_id = PreparednessProfileId("00000000-0000-0000-0000-000000000081")
    first = PreparednessProfileRecord(
        profile_id=profile_id,
        version=1,
        repository_id=5182,
        effective_from=NOW,
        predecessor_profile_id=None,
        predecessor_profile_version=None,
        predecessor_digest=None,
        payload={"rules": "first"},
        digest=Digest("a" * 64),
    )
    other = replace(first, payload={"rules": "other"}, digest=Digest("b" * 64))
    with factory(postgres_engine)() as unit:
        unit.profiles.insert(first)
        unit.commit()
    with factory(postgres_engine)() as unit, pytest.raises(sa.exc.IntegrityError):
        unit.profiles.insert(other)
    with factory(postgres_engine)() as unit:
        assert unit.profiles.get(profile_id=profile_id, version=1) == first
        unit.rollback()


def test_profile_successor_validation_fails_closed(
    postgres_engine: Engine,
) -> None:
    profile_id = PreparednessProfileId("00000000-0000-0000-0000-000000000080")
    root = PreparednessProfileRecord(
        profile_id=profile_id,
        version=1,
        repository_id=5180,
        effective_from=NOW,
        predecessor_profile_id=None,
        predecessor_profile_version=None,
        predecessor_digest=None,
        payload={"version": 1},
        digest=Digest("c" * 64),
    )
    with factory(postgres_engine)() as unit:
        unit.profiles.insert(root)
        with pytest.raises(ValueError, match="all-or-none"):
            unit.profiles.insert(
                PreparednessProfileRecord(
                    profile_id=profile_id,
                    version=2,
                    repository_id=5180,
                    effective_from=NOW + timedelta(seconds=1),
                    predecessor_profile_id=profile_id,
                    predecessor_profile_version=None,
                    predecessor_digest=Digest("c" * 64),
                    payload={"version": 2},
                    digest=Digest("d" * 64),
                )
            )
        with pytest.raises(ValueError, match="does not exist"):
            unit.profiles.insert(
                PreparednessProfileRecord(
                    profile_id=profile_id,
                    version=3,
                    repository_id=5180,
                    effective_from=NOW + timedelta(seconds=2),
                    predecessor_profile_id=profile_id,
                    predecessor_profile_version=2,
                    predecessor_digest=Digest("e" * 64),
                    payload={"version": 3},
                    digest=Digest("e" * 64),
                )
            )
        with pytest.raises(ValueError, match="repository differs"):
            unit.profiles.insert(
                PreparednessProfileRecord(
                    profile_id=profile_id,
                    version=2,
                    repository_id=5181,
                    effective_from=NOW + timedelta(seconds=1),
                    predecessor_profile_id=profile_id,
                    predecessor_profile_version=1,
                    predecessor_digest=Digest("c" * 64),
                    payload={"version": 2},
                    digest=Digest("f" * 64),
                )
            )
        with pytest.raises(ValueError, match="effective later"):
            unit.profiles.insert(
                PreparednessProfileRecord(
                    profile_id=profile_id,
                    version=2,
                    repository_id=5180,
                    effective_from=NOW,
                    predecessor_profile_id=profile_id,
                    predecessor_profile_version=1,
                    predecessor_digest=Digest("c" * 64),
                    payload={"version": 2},
                    digest=Digest("0" * 64),
                )
            )
        with pytest.raises(ValueError, match="predecessor digest differs"):
            unit.profiles.insert(
                PreparednessProfileRecord(
                    profile_id=profile_id,
                    version=2,
                    repository_id=5180,
                    effective_from=NOW + timedelta(seconds=1),
                    predecessor_profile_id=profile_id,
                    predecessor_profile_version=1,
                    predecessor_digest=Digest("1" * 64),
                    payload={"version": 2},
                    digest=Digest("2" * 64),
                )
            )
        unit.rollback()
