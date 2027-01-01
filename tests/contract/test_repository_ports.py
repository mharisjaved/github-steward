"""Repository interface shape and immutability contracts."""

from __future__ import annotations

import dataclasses
import inspect
import operator
from collections.abc import Callable, Mapping, MutableMapping
from datetime import UTC, datetime
from typing import cast

import pytest

from github_steward.domain.canonical import Digest
from github_steward.ports.persistence import (
    AnalysisViewId,
    AnalysisViewRecord,
    AnalysisViewRepository,
    CanonicalObservationRecord,
    CanonicalObservationRepository,
    CurrentObservationPointerRepository,
    ObservationVersionId,
    PreparednessAssessmentId,
    PreparednessAssessmentRecord,
    PreparednessAssessmentRepository,
    PreparednessProfileId,
    PreparednessProfileRecord,
    PreparednessProfileRepository,
    UnitOfWork,
)

NOW = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)
type ImmutableRecord = (
    CanonicalObservationRecord
    | AnalysisViewRecord
    | PreparednessProfileRecord
    | PreparednessAssessmentRecord
)


def _public_methods(protocol: type[object]) -> set[str]:
    return {
        name
        for name, value in inspect.getmembers(protocol, inspect.isfunction)
        if not name.startswith("_")
    }


def test_append_only_ports_expose_no_update_or_delete() -> None:
    assert _public_methods(CanonicalObservationRepository) == {"append"}
    assert _public_methods(AnalysisViewRepository) == {"insert"}
    assert _public_methods(PreparednessProfileRepository) == {
        "get",
        "get_successor",
        "insert",
    }
    assert _public_methods(PreparednessAssessmentRepository) == {"insert"}


def test_the_pointer_is_replaced_only_by_comparison() -> None:
    assert _public_methods(CurrentObservationPointerRepository) == {
        "compare_and_swap",
        "create_if_absent",
        "get",
    }
    assert _public_methods(UnitOfWork) == {"commit", "rollback"}


def test_immutable_port_records_are_frozen_values() -> None:
    for record in (
        CanonicalObservationRecord,
        AnalysisViewRecord,
        PreparednessProfileRecord,
        PreparednessAssessmentRecord,
    ):
        assert dataclasses.is_dataclass(record)
        assert vars(record)["__dataclass_params__"].frozen


@pytest.mark.parametrize(
    "record",
    [
        CanonicalObservationRecord(
            version_id=ObservationVersionId("observation-1"),
            entity_kind="pull_request",
            entity_id="1",
            schema_id="github.pull-request",
            schema_version=1,
            observed_at=NOW,
            payload={"items": [{"value": 1}]},
            digest=Digest("a" * 64),
        ),
        AnalysisViewRecord(
            view_id=AnalysisViewId("view-1"),
            schema_id="github.analysis",
            schema_version=1,
            payload={"items": [{"value": 1}]},
            digest=Digest("b" * 64),
            observation_versions=(
                ("pull_request", ObservationVersionId("observation-1")),
            ),
        ),
        PreparednessProfileRecord(
            profile_id=PreparednessProfileId("profile-1"),
            version=1,
            repository_id=1,
            effective_from=NOW,
            predecessor_profile_id=None,
            predecessor_profile_version=None,
            predecessor_digest=None,
            payload={"items": [{"value": 1}]},
            digest=Digest("1" * 64),
        ),
        PreparednessAssessmentRecord(
            assessment_id=PreparednessAssessmentId("assessment-1"),
            repository_id=1,
            pull_number=17,
            head_sha="a" * 40,
            profile_id=PreparednessProfileId("profile-1"),
            profile_version=1,
            profile_digest=Digest("1" * 64),
            analysis_view_id=AnalysisViewId("view-1"),
            analysis_view_digest=Digest("b" * 64),
            evidence_sealed_at=NOW,
            evaluated_at=NOW,
            verdict="READY_FOR_HUMAN_REVIEW",
            payload={"items": [{"value": 1}]},
            digest=Digest("2" * 64),
            evidence_observations=(
                ("pull_request", ObservationVersionId("observation-1")),
            ),
        ),
    ],
    ids=[
        "canonical-observation",
        "analysis-view",
        "preparedness-profile",
        "preparedness-assessment",
    ],
)
def test_immutable_port_record_payloads_reject_nested_mutation(
    record: ImmutableRecord,
) -> None:
    payload = record.payload
    assert isinstance(payload, Mapping)
    with pytest.raises(TypeError):
        operator.setitem(cast(MutableMapping[str, object], payload), "items", ())
    items = payload["items"]
    assert isinstance(items, tuple)
    nested = items[0]
    assert isinstance(nested, Mapping)
    with pytest.raises(TypeError):
        operator.setitem(cast(MutableMapping[str, object], nested), "value", 2)


@pytest.mark.parametrize(
    "record_factory",
    [
        lambda payload: CanonicalObservationRecord(
            version_id=ObservationVersionId("observation-2"),
            entity_kind="pull_request",
            entity_id="2",
            schema_id="github.pull-request",
            schema_version=1,
            observed_at=NOW,
            payload=payload,
            digest=Digest("d" * 64),
        ),
        lambda payload: AnalysisViewRecord(
            view_id=AnalysisViewId("view-2"),
            schema_id="github.analysis",
            schema_version=1,
            payload=payload,
            digest=Digest("e" * 64),
            observation_versions=(),
        ),
        lambda payload: PreparednessProfileRecord(
            profile_id=PreparednessProfileId("profile-2"),
            version=1,
            repository_id=2,
            effective_from=NOW,
            predecessor_profile_id=None,
            predecessor_profile_version=None,
            predecessor_digest=None,
            payload=payload,
            digest=Digest("1" * 64),
        ),
        lambda payload: PreparednessAssessmentRecord(
            assessment_id=PreparednessAssessmentId("assessment-2"),
            repository_id=2,
            pull_number=18,
            head_sha="b" * 40,
            profile_id=PreparednessProfileId("profile-2"),
            profile_version=1,
            profile_digest=Digest("1" * 64),
            analysis_view_id=AnalysisViewId("view-2"),
            analysis_view_digest=Digest("e" * 64),
            evidence_sealed_at=NOW,
            evaluated_at=NOW,
            verdict="INDETERMINATE",
            payload=payload,
            digest=Digest("2" * 64),
            evidence_observations=(),
        ),
    ],
    ids=[
        "canonical-observation",
        "analysis-view",
        "preparedness-profile",
        "preparedness-assessment",
    ],
)
def test_immutable_port_records_copy_caller_owned_payload(
    record_factory: Callable[[object], ImmutableRecord],
) -> None:
    source = {"items": [{"value": 1}]}
    record = record_factory(source)

    source["items"][0]["value"] = 2
    source["items"].append({"value": 3})

    payload = record.payload
    assert isinstance(payload, Mapping)
    items = payload["items"]
    assert isinstance(items, tuple)
    nested = items[0]
    assert isinstance(nested, Mapping)
    assert nested["value"] == 1
    assert len(items) == 1


def test_repositories_never_expose_transaction_control() -> None:
    repositories = (
        CanonicalObservationRepository,
        CurrentObservationPointerRepository,
        AnalysisViewRepository,
        PreparednessProfileRepository,
        PreparednessAssessmentRepository,
    )
    for repository in repositories:
        methods = _public_methods(repository)
        assert "commit" not in methods
        assert "rollback" not in methods
