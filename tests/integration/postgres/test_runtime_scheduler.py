"""PostgreSQL GS-I7 coalescing, ownership, and no-lost-refresh proofs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from threading import Barrier, Lock, Thread
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from github_steward.adapters.postgres.metadata import (
    delivery_inbox,
    scheduled_refresh,
    work_record,
)
from github_steward.adapters.postgres.unit_of_work import PostgresUnitOfWork
from github_steward.domain.runtime import (
    GitHubWorkType,
    RefreshTarget,
    RefreshTargetKind,
    WorkOrigin,
)

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


def _factory(engine: Engine) -> PostgresUnitOfWork:
    return PostgresUnitOfWork(engine)


def test_gs_i6_lim_001_100_then_50_dirty_triggers_need_two_scans_at_most(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=710_001)
    with _factory(postgres_engine) as unit:
        results = [
            unit.refresh_scheduler.request_refresh(
                target, now=NOW, next_due_at=NOW + timedelta(seconds=300)
            )
            for _ in range(100)
        ]
        unit.commit()
    assert sum(result.work_record_id is not None for result in results) == 1
    with postgres_engine.connect() as connection:
        scheduler = (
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
            scheduler["requested_generation"],
            scheduler["materialized_generation"],
        ) == (100, 1)
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(work_record)
                .where(
                    work_record.c.scheduled_refresh_id == target.scheduled_refresh_id
                )
            )
            == 1
        )

    with _factory(postgres_engine) as unit:
        first = unit.refresh_scheduler.claim_next(
            owner="worker-a", now=NOW, lease_seconds=300
        )
        unit.commit()
    assert first is not None
    assert first.identity.refresh_generation == 100

    with _factory(postgres_engine) as unit:
        for _ in range(50):
            unit.refresh_scheduler.request_refresh(
                target, now=NOW, next_due_at=NOW + timedelta(seconds=300)
            )
        unit.commit()
    with _factory(postgres_engine) as unit:
        assert (
            unit.refresh_scheduler.claim_next(
                owner="parallel", now=NOW, lease_seconds=300
            )
            is None
        )
        unit.commit()
    with _factory(postgres_engine) as unit:
        assert unit.refresh_scheduler.complete_success(work=first, now=NOW)
        unit.commit()

    with _factory(postgres_engine) as unit:
        follow_up = unit.refresh_scheduler.claim_next(
            owner="worker-b", now=NOW, lease_seconds=300
        )
        unit.commit()
    assert follow_up is not None
    assert follow_up.identity.refresh_generation == 150
    with _factory(postgres_engine) as unit:
        assert unit.refresh_scheduler.complete_success(work=follow_up, now=NOW)
        unit.commit()
    with postgres_engine.connect() as connection:
        row = (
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
            row["settled_generation"],
            row["materialized_generation"],
            row["requested_generation"],
        ) == (150, 150, 150)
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


def test_ten_concurrent_requests_materialize_once_and_two_workers_claim_once(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=710_002)
    barrier = Barrier(10)
    failures: list[BaseException] = []
    failure_lock = Lock()

    def request() -> None:
        try:
            barrier.wait()
            with _factory(postgres_engine) as unit:
                unit.refresh_scheduler.request_refresh(
                    target, now=NOW, next_due_at=NOW + timedelta(seconds=300)
                )
                unit.commit()
        except BaseException as exc:  # pragma: no cover - diagnostic collection
            with failure_lock:
                failures.append(exc)

    threads = [Thread(target=request) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == []

    claim_barrier = Barrier(2)
    claims: list[object] = []

    def claim(owner: str) -> None:
        claim_barrier.wait()
        with _factory(postgres_engine) as unit:
            value = unit.refresh_scheduler.claim_next(
                owner=owner, now=NOW, lease_seconds=300
            )
            unit.commit()
        with failure_lock:
            claims.append(value)

    workers = [Thread(target=claim, args=(f"worker-{index}",)) for index in range(2)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join()
    assert sum(value is not None for value in claims) == 1


def test_stale_owner_cannot_renew_or_complete_after_recovery(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(
        RefreshTargetKind.PULL_REQUEST, repository_id=710_003, pull_number=17
    )
    with _factory(postgres_engine) as unit:
        unit.refresh_scheduler.request_refresh(
            target, now=NOW, next_due_at=NOW + timedelta(seconds=300)
        )
        first = unit.refresh_scheduler.claim_next(
            owner="dead", now=NOW, lease_seconds=5
        )
        unit.commit()
    assert first is not None
    expired = NOW + timedelta(seconds=6)
    with _factory(postgres_engine) as unit:
        assert unit.refresh_scheduler.recover_expired(now=expired, limit=10) == 1
        unit.commit()
    with _factory(postgres_engine) as unit:
        assert (
            unit.refresh_scheduler.renew(work=first, now=expired, lease_seconds=5)
            is None
        )
        assert not unit.refresh_scheduler.complete_success(work=first, now=expired)
        unit.commit()
    with _factory(postgres_engine) as unit:
        second = unit.refresh_scheduler.claim_next(
            owner="live", now=expired, lease_seconds=5
        )
        unit.commit()
    assert second is not None
    assert second.identity.refresh_generation == first.identity.refresh_generation
    with _factory(postgres_engine) as unit:
        assert unit.refresh_scheduler.complete_success(work=second, now=expired)
        unit.commit()


def test_scheduler_and_completion_rollback_do_not_create_false_state(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=710_004)
    with _factory(postgres_engine) as unit:
        unit.refresh_scheduler.request_refresh(
            target, now=NOW, next_due_at=NOW + timedelta(seconds=300)
        )
        unit.rollback()
    with _factory(postgres_engine) as unit:
        assert unit.refresh_scheduler.get(target) is None
    with _factory(postgres_engine) as unit:
        unit.refresh_scheduler.request_refresh(
            target, now=NOW, next_due_at=NOW + timedelta(seconds=300)
        )
        unit.commit()
    with _factory(postgres_engine) as unit:
        claim = unit.refresh_scheduler.claim_next(
            owner="rollback", now=NOW, lease_seconds=300
        )
        unit.commit()
    assert claim is not None
    with _factory(postgres_engine) as unit:
        assert unit.refresh_scheduler.complete_success(work=claim, now=NOW)
        unit.rollback()
    with _factory(postgres_engine) as unit:
        state = unit.refresh_scheduler.get(target)
    assert state is not None and state.settled_generation == 0


def test_retryable_generation_uses_existing_three_attempt_fail_closed_model(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=710_009)
    instant = NOW
    with _factory(postgres_engine) as unit:
        unit.refresh_scheduler.request_refresh(
            target, now=instant, next_due_at=instant + timedelta(seconds=300)
        )
        unit.commit()
    for attempt in range(1, 4):
        with _factory(postgres_engine) as unit:
            work = unit.refresh_scheduler.claim_next(
                owner=f"retry-{attempt}", now=instant, lease_seconds=300
            )
            unit.commit()
        assert work is not None and work.attempt_number == attempt
        not_before = instant + timedelta(seconds=1)
        with _factory(postgres_engine) as unit:
            assert unit.refresh_scheduler.complete_retry(
                work=work, now=instant, not_before_at=not_before
            )
            unit.commit()
        instant = not_before
    with _factory(postgres_engine) as unit:
        state = unit.refresh_scheduler.get(target)
        assert state is not None
        assert state.settled_generation == state.materialized_generation == 1
        assert (
            unit.refresh_scheduler.claim_next(
                owner="fourth", now=instant, lease_seconds=300
            )
            is None
        )


def test_database_rejects_both_neither_and_partial_scheduler_origins(
    postgres_engine: Engine,
) -> None:
    target = RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=710_005)
    with _factory(postgres_engine) as unit:
        unit.refresh_scheduler.request_refresh(
            target, now=NOW, next_due_at=NOW + timedelta(seconds=300)
        )
        unit.commit()
    delivery_id = uuid4()
    with postgres_engine.begin() as connection:
        connection.execute(
            delivery_inbox.insert().values(
                delivery_id=delivery_id,
                provider="synthetic",
                provider_delivery_id=str(uuid4()),
                payload_digest="0" * 64,
                received_at=NOW,
                payload_schema_id="synthetic",
                payload_schema_version=1,
                canonical_payload={"value": 1},
                payload_digest_format="jcs-sha256/v1",
            )
        )
    invalid: list[dict[str, object]] = [
        {"delivery_id": None, "scheduled_refresh_id": None, "refresh_generation": None},
        {
            "delivery_id": delivery_id,
            "scheduled_refresh_id": target.scheduled_refresh_id,
            "refresh_generation": 2,
        },
        {
            "delivery_id": None,
            "scheduled_refresh_id": target.scheduled_refresh_id,
            "refresh_generation": None,
        },
        {"delivery_id": None, "scheduled_refresh_id": None, "refresh_generation": 2},
    ]
    for origin in invalid:
        with pytest.raises(IntegrityError), postgres_engine.begin() as connection:
            connection.execute(
                work_record.insert().values(
                    work_record_id=uuid4(),
                    work_type=GitHubWorkType.REFRESH_GITHUB_REPOSITORY.value,
                    state="AVAILABLE",
                    available_at=NOW,
                    **origin,
                )
            )


def test_historical_and_scheduled_typed_work_identity_and_no_fake_delivery(
    postgres_engine: Engine,
) -> None:
    shapes = [
        (
            GitHubWorkType.REFRESH_GITHUB_PULL_REQUEST,
            "github_pull_request",
            "720001:21",
            (720001, 21, None),
        ),
        (
            GitHubWorkType.REFRESH_GITHUB_REPOSITORY,
            "github_repository",
            "720002",
            (720002, None, None),
        ),
        (
            GitHubWorkType.REFRESH_GITHUB_AUTHORIZATION,
            "github_authorization",
            "820001",
            (None, None, 820001),
        ),
    ]
    historical_ids: list[tuple[str, tuple[int | None, int | None, int | None]]] = []
    with postgres_engine.begin() as connection:
        for work_type, kind, entity_id, expected in shapes:
            delivery_id = uuid4()
            persisted_work_id = uuid4()
            connection.execute(
                delivery_inbox.insert().values(
                    delivery_id=delivery_id,
                    provider="github",
                    provider_delivery_id=str(uuid4()),
                    payload_digest="1" * 64,
                    received_at=NOW,
                    payload_schema_id="historical",
                    payload_schema_version=1,
                    canonical_payload={"entity_kind": kind, "entity_id": entity_id},
                    payload_digest_format="jcs-sha256/v1",
                )
            )
            connection.execute(
                work_record.insert().values(
                    work_record_id=persisted_work_id,
                    delivery_id=delivery_id,
                    work_type=work_type.value,
                    state="AVAILABLE",
                    available_at=NOW,
                )
            )
            historical_ids.append((str(persisted_work_id), expected))
    with _factory(postgres_engine) as unit:
        for historical_work_id, expected in historical_ids:
            identity = unit.github_authorization.get_work_identity(historical_work_id)
            assert identity is not None
            assert identity.origin is WorkOrigin.DELIVERY
            assert (
                identity.repository_id,
                identity.pull_number,
                identity.installation_id,
            ) == expected

        unit_connection = unit._connection
        assert unit_connection is not None
        delivery_count = unit_connection.scalar(
            sa.select(sa.func.count()).select_from(delivery_inbox)
        )
        target = RefreshTarget(RefreshTargetKind.AUTHORIZATION, installation_id=820002)
        result = unit.refresh_scheduler.request_refresh(
            target, now=NOW, next_due_at=NOW + timedelta(seconds=900)
        )
        scheduled = unit.github_authorization.get_work_identity(
            result.work_record_id or ""
        )
        assert scheduled is not None
        assert scheduled.origin is WorkOrigin.SCHEDULED_REFRESH
        assert scheduled.installation_id == 820002
        assert (
            unit_connection.scalar(
                sa.select(sa.func.count()).select_from(delivery_inbox)
            )
            == delivery_count
        )
        unit.rollback()
