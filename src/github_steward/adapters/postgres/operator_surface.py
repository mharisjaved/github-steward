"""Bounded PostgreSQL queries for the credential-free operator surface."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import cast

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine, RowMapping

from github_steward.adapters.postgres.metadata import (
    analysis_view,
    canonical_observation,
    current_observation_pointer,
    preparedness_assessment,
    repository_authorization,
    scheduled_refresh,
    work_record,
)
from github_steward.application.operator_surface import (
    AssessmentReadRecord,
    PullRequestReadRecord,
    RefreshProgress,
    RepositoryReadRecord,
)

_AUTHORIZED = (
    repository_authorization.c.capability == "AUTHORIZED_READ",
    repository_authorization.c.write_enabled.is_(False),
)


class PostgresOperatorSurfaceReader:
    """Read current local truth while rechecking repository authority per call."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def list_repositories(self) -> tuple[RepositoryReadRecord, ...]:
        with self._engine.connect() as connection:
            rows = connection.execute(
                sa.select(repository_authorization)
                .where(*_AUTHORIZED)
                .order_by(
                    repository_authorization.c.route_owner,
                    repository_authorization.c.route_repository,
                    repository_authorization.c.repository_id,
                )
                .limit(10_000)
            ).mappings()
            return tuple(self._repository(connection, row) for row in rows)

    def get_repository(self, repository_id: int) -> RepositoryReadRecord | None:
        checked = _positive(repository_id, "repository_id")
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    sa.select(repository_authorization).where(
                        repository_authorization.c.repository_id == checked,
                        *_AUTHORIZED,
                    )
                )
                .mappings()
                .one_or_none()
            )
            return None if row is None else self._repository(connection, row)

    def list_pull_requests(
        self, repository_id: int, *, limit: int, offset: int
    ) -> tuple[tuple[PullRequestReadRecord, ...], int] | None:
        checked = _positive(repository_id, "repository_id")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if type(offset) is not int or not 0 <= offset <= 1_000_000:
            raise ValueError("offset was outside its bound")
        with self._engine.connect() as connection:
            if not self._authorized(connection, checked):
                return None
            subject = f"{checked}:%"
            predicate = sa.and_(
                current_observation_pointer.c.entity_kind == "github_pull_request",
                current_observation_pointer.c.entity_id.like(subject),
            )
            total = int(
                connection.scalar(
                    sa.select(sa.func.count())
                    .select_from(current_observation_pointer)
                    .where(predicate)
                )
                or 0
            )
            rows = connection.execute(
                sa.select(canonical_observation.c.canonical_payload)
                .join(
                    current_observation_pointer,
                    current_observation_pointer.c.observation_version_id
                    == canonical_observation.c.observation_version_id,
                )
                .where(predicate)
                .order_by(
                    canonical_observation.c.canonical_payload["anchor"][
                        "pull_number"
                    ].as_integer()
                )
                .limit(limit)
                .offset(offset)
            ).mappings()
            records = tuple(
                self._pull_from_payload(connection, checked, row["canonical_payload"])
                for row in rows
            )
            return records, total

    def get_pull_request(
        self, repository_id: int, pull_number: int
    ) -> PullRequestReadRecord | None:
        checked_repository = _positive(repository_id, "repository_id")
        checked_pull = _positive(pull_number, "pull_number")
        with self._engine.connect() as connection:
            if not self._authorized(connection, checked_repository):
                return None
            row = (
                connection.execute(
                    sa.select(canonical_observation.c.canonical_payload)
                    .join(
                        current_observation_pointer,
                        current_observation_pointer.c.observation_version_id
                        == canonical_observation.c.observation_version_id,
                    )
                    .where(
                        current_observation_pointer.c.entity_kind
                        == "github_pull_request",
                        current_observation_pointer.c.entity_id
                        == f"{checked_repository}:{checked_pull}",
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            return self._pull_from_payload(
                connection, checked_repository, row["canonical_payload"]
            )

    @staticmethod
    def _authorized(connection: Connection, repository_id: int) -> bool:
        return bool(
            connection.scalar(
                sa.select(sa.literal(True)).where(
                    sa.exists(
                        sa.select(repository_authorization.c.repository_id).where(
                            repository_authorization.c.repository_id == repository_id,
                            *_AUTHORIZED,
                        )
                    )
                )
            )
        )

    def _repository(
        self, connection: Connection, row: RowMapping
    ) -> RepositoryReadRecord:
        repository_id = int(row["repository_id"])
        count = int(
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(current_observation_pointer)
                .where(
                    current_observation_pointer.c.entity_kind == "github_pull_request",
                    current_observation_pointer.c.entity_id.like(f"{repository_id}:%"),
                )
            )
            or 0
        )
        refresh, last_success = self._refresh(
            connection, repository_id, pull_number=None
        )
        return RepositoryReadRecord(
            repository_id=repository_id,
            owner=str(row["route_owner"]),
            name=str(row["route_repository"]),
            authorization_version=int(row["authorization_version"]),
            authorization_updated_at=_as_utc(row["updated_at"]),
            last_reconciliation_at=last_success,
            known_pull_request_count=count,
            refresh=refresh,
        )

    def _pull_from_payload(
        self, connection: Connection, repository_id: int, raw: object
    ) -> PullRequestReadRecord:
        payload = _mapping(raw, "current analysis view")
        anchor = _mapping(payload.get("anchor"), "current anchor")
        persisted_repository = _positive(anchor.get("repository_id"), "repository_id")
        if persisted_repository != repository_id:
            raise RuntimeError("current pull request crossed repository authority")
        pull_number = _positive(anchor.get("pull_number"), "pull_number")
        head_sha = _text(anchor.get("head_sha"), "head_sha")
        state = _text(anchor.get("state"), "state")
        assessment = self._assessment(connection, repository_id, pull_number)
        refresh, _ = self._refresh(connection, repository_id, pull_number=pull_number)
        return PullRequestReadRecord(
            repository_id=repository_id,
            pull_number=pull_number,
            state=state,
            head_sha=head_sha,
            assessment=assessment,
            refresh=refresh,
        )

    @staticmethod
    def _assessment(
        connection: Connection, repository_id: int, pull_number: int
    ) -> AssessmentReadRecord | None:
        row = (
            connection.execute(
                sa.select(
                    preparedness_assessment,
                    analysis_view.c.canonical_payload.label("view_payload"),
                )
                .join(
                    analysis_view,
                    analysis_view.c.analysis_view_id
                    == preparedness_assessment.c.analysis_view_id,
                )
                .where(
                    preparedness_assessment.c.repository_id == repository_id,
                    preparedness_assessment.c.pull_number == pull_number,
                )
                .order_by(
                    preparedness_assessment.c.evaluated_at.desc(),
                    preparedness_assessment.c.assessment_id.desc(),
                )
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        assessment_payload = _mapping(row["canonical_payload"], "assessment")
        reasons_raw = assessment_payload.get("reason_codes", [])
        if not isinstance(reasons_raw, list) or not all(
            isinstance(item, str) for item in reasons_raw
        ):
            raise RuntimeError("persisted assessment reasons were invalid")
        view_payload = _mapping(row["view_payload"], "analysis view")
        facets = _mapping(view_payload.get("facets"), "analysis facets")
        summaries = tuple(
            (name, _facet_summary(value)) for name, value in sorted(facets.items())
        )
        return AssessmentReadRecord(
            assessment_id=str(row["assessment_id"]),
            assessment_digest=str(row["digest_value"]),
            verdict=str(row["verdict"]),
            reason_codes=tuple(reasons_raw),
            profile_id=str(row["profile_id"]),
            profile_version=int(row["profile_version"]),
            profile_digest=str(row["profile_digest_value"]),
            analysis_view_id=str(row["analysis_view_id"]),
            analysis_view_digest=str(row["analysis_view_digest_value"]),
            evidence_sealed_at=_as_utc(row["evidence_sealed_at"]),
            evaluated_at=_as_utc(row["evaluated_at"]),
            head_sha=str(row["head_sha"]),
            facet_summaries=summaries,
        )

    @staticmethod
    def _refresh(
        connection: Connection, repository_id: int, *, pull_number: int | None
    ) -> tuple[RefreshProgress, datetime | None]:
        conditions: list[sa.ColumnElement[bool]] = [
            scheduled_refresh.c.provider == "github",
            scheduled_refresh.c.repository_id == repository_id,
        ]
        if pull_number is None:
            conditions.extend(
                [
                    scheduled_refresh.c.target_kind == "REPOSITORY",
                    scheduled_refresh.c.pull_number.is_(None),
                ]
            )
        else:
            conditions.extend(
                [
                    scheduled_refresh.c.target_kind == "PULL_REQUEST",
                    scheduled_refresh.c.pull_number == pull_number,
                ]
            )
        row = (
            connection.execute(sa.select(scheduled_refresh).where(*conditions))
            .mappings()
            .one_or_none()
        )
        if row is None:
            return RefreshProgress(), None
        settled = int(row["settled_generation"])

        def has_work(state: str, generation: sa.ColumnElement[bool]) -> bool:
            return bool(
                connection.scalar(
                    sa.select(
                        sa.exists().where(
                            work_record.c.scheduled_refresh_id
                            == row["scheduled_refresh_id"],
                            work_record.c.state == state,
                            generation,
                        )
                    )
                )
            )

        return (
            RefreshProgress(
                requested_generation=int(row["requested_generation"]),
                settled_generation=settled,
                processing=has_work(
                    "PROCESSING", work_record.c.refresh_generation > settled
                ),
                failed=has_work("FAILED", work_record.c.refresh_generation == settled),
            ),
            None if row["last_success_at"] is None else _as_utc(row["last_success_at"]),
        )


def _as_utc(value: datetime) -> datetime:
    # The driver answers in the time zone of the database server.
    return value.astimezone(UTC)


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise RuntimeError(f"persisted {label} was invalid")
    return cast(Mapping[str, object], value)


def _positive(value: object, label: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"persisted {label} was invalid")
    return value


def _facet_summary(value: object) -> str:
    if isinstance(value, list):
        return f"{len(value)} item(s)"
    if isinstance(value, Mapping):
        return f"{len(value)} field(s)"
    if type(value) is int:
        return str(value)
    return "present"
