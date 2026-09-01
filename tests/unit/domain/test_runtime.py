"""GS-I7 typed identity, generation, rate-limit, and metrics contracts."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from github_steward.domain.errors import DomainValidationError
from github_steward.domain.github_authorization import (
    GitHubPermissionLevel,
    InstallationAccount,
    InstallationAccountType,
    RepositoryPermissions,
    RepositoryRoute,
    RepositorySelection,
)
from github_steward.domain.runtime import (
    GitHubWorkIdentity,
    RateLimitHeaders,
    RefreshTarget,
    RefreshTargetKind,
    RuntimeFailureClass,
    RuntimeMetrics,
    ScheduledRefreshV1,
    VerifiedAuthorizationRefresh,
    VerifiedInstallationFacts,
    VerifiedRepositoryRelationship,
    WorkOrigin,
    rate_limit_not_before,
    scheduled_work_record_id,
)

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("kind", "repository_id", "pull_number", "installation_id"),
    [
        (RefreshTargetKind.PULL_REQUEST, 7, 11, None),
        (RefreshTargetKind.REPOSITORY, 7, None, None),
        (RefreshTargetKind.AUTHORIZATION, None, None, 13),
    ],
)
def test_typed_delivery_and_scheduler_identity_shapes(
    kind: RefreshTargetKind,
    repository_id: int | None,
    pull_number: int | None,
    installation_id: int | None,
) -> None:
    target = RefreshTarget(
        kind,
        repository_id=repository_id,
        pull_number=pull_number,
        installation_id=installation_id,
    )
    delivery = GitHubWorkIdentity(
        str(uuid4()),
        "github",
        target.work_type,
        repository_id,
        pull_number,
        installation_id,
        WorkOrigin.DELIVERY,
        None,
    )
    scheduled = GitHubWorkIdentity(
        str(uuid4()),
        "github",
        target.work_type,
        repository_id,
        pull_number,
        installation_id,
        WorkOrigin.SCHEDULED_REFRESH,
        0,
    )
    assert delivery.target == target
    assert scheduled.target == target
    assert 0 not in {
        value
        for value in (
            delivery.repository_id,
            delivery.pull_number,
            delivery.installation_id,
        )
        if value is not None
    }


@pytest.mark.parametrize(
    "target",
    [
        lambda: RefreshTarget(RefreshTargetKind.PULL_REQUEST, repository_id=1),
        lambda: RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=0),
        lambda: RefreshTarget(
            RefreshTargetKind.AUTHORIZATION,
            repository_id=1,
            installation_id=2,
        ),
    ],
)
def test_malformed_and_zero_sentinel_targets_fail_closed(
    target: Callable[[], object],
) -> None:
    with pytest.raises(DomainValidationError):
        target()


def test_generation_order_is_binding() -> None:
    target = RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=9)
    valid = ScheduledRefreshV1(
        target.scheduled_refresh_id,
        target,
        27,
        27,
        10,
        NOW,
        NOW,
        2,
    )
    assert valid.settled_generation == 10
    with pytest.raises(DomainValidationError, match="generation invariant"):
        ScheduledRefreshV1(
            target.scheduled_refresh_id,
            target,
            10,
            11,
            10,
            NOW,
            NOW,
            0,
        )


def test_primary_secondary_and_fallback_rate_limit_delays() -> None:
    primary = rate_limit_not_before(
        status_code=403,
        headers=RateLimitHeaders(
            remaining=0,
            reset_epoch=int(NOW.timestamp()) + 90,
            retry_after_seconds=17,
        ),
        now=NOW,
    )
    secondary = rate_limit_not_before(
        status_code=429,
        headers=RateLimitHeaders(retry_after_seconds=17),
        now=NOW,
    )
    secondary_reset = rate_limit_not_before(
        status_code=429,
        headers=RateLimitHeaders(
            remaining=5,
            reset_epoch=int(NOW.timestamp()) + 33,
        ),
        now=NOW,
    )
    fallback = rate_limit_not_before(
        status_code=403,
        headers=RateLimitHeaders(remaining=3),
        now=NOW,
        retry_number=2,
    )
    assert primary == (
        RuntimeFailureClass.PRIMARY_RATE_LIMIT,
        NOW + timedelta(seconds=90),
    )
    assert secondary == (
        RuntimeFailureClass.SECONDARY_RATE_LIMIT,
        NOW + timedelta(seconds=17),
    )
    assert secondary_reset == (
        RuntimeFailureClass.SECONDARY_RATE_LIMIT,
        NOW + timedelta(seconds=33),
    )
    assert fallback == (
        RuntimeFailureClass.SECONDARY_RATE_LIMIT,
        NOW + timedelta(seconds=240),
    )


def test_project_owned_metrics_need_no_export_dependency() -> None:
    metrics = RuntimeMetrics()
    metrics.increment("refresh_requested")
    metrics.increment("refresh_requested", 2)
    metrics.gauge("scheduler_lag", 4.5)
    assert metrics.counters == {"refresh_requested": 3}
    assert metrics.gauges == {"scheduler_lag": 4.5}
    with pytest.raises(ValueError):
        metrics.increment("bad", -1)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: RefreshTarget(
            RefreshTargetKind.REPOSITORY, repository_id=1, provider="gitlab"
        ),
        lambda: RefreshTarget("REPOSITORY", repository_id=1),  # type: ignore[arg-type]
        lambda: GitHubWorkIdentity(
            "not-a-uuid",
            "github",
            RefreshTargetKind.REPOSITORY,  # type: ignore[arg-type]
            1,
            None,
            None,
            WorkOrigin.DELIVERY,
            None,
        ),
        lambda: GitHubWorkIdentity(
            str(uuid4()),
            "gitlab",
            RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=1).work_type,
            1,
            None,
            None,
            WorkOrigin.DELIVERY,
            None,
        ),
        lambda: GitHubWorkIdentity(
            str(uuid4()),
            "github",
            "REFRESH_GITHUB_REPOSITORY",  # type: ignore[arg-type]
            1,
            None,
            None,
            WorkOrigin.DELIVERY,
            None,
        ),
        lambda: GitHubWorkIdentity(
            str(uuid4()),
            "github",
            RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=1).work_type,
            1,
            None,
            None,
            "DELIVERY",  # type: ignore[arg-type]
            None,
        ),
        lambda: GitHubWorkIdentity(
            str(uuid4()),
            "github",
            RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=1).work_type,
            1,
            None,
            None,
            WorkOrigin.DELIVERY,
            1,
        ),
        lambda: GitHubWorkIdentity(
            str(uuid4()),
            "github",
            RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=1).work_type,
            1,
            None,
            None,
            WorkOrigin.SCHEDULED_REFRESH,
            None,
        ),
    ],
)
def test_invalid_target_and_work_authority_fields_fail_closed(
    factory: Callable[[], object],
) -> None:
    with pytest.raises(DomainValidationError):
        factory()


def test_scheduler_ids_timestamps_and_generations_fail_closed() -> None:
    with pytest.raises(DomainValidationError, match="UUID"):
        scheduled_work_record_id("not-a-uuid", 1)
    target = RefreshTarget(RefreshTargetKind.REPOSITORY, repository_id=10)
    with pytest.raises(DomainValidationError, match="canonical"):
        ScheduledRefreshV1(str(uuid4()), target, 1, 1, 1, NOW, NOW, 0)
    with pytest.raises(DomainValidationError, match="nonnegative"):
        ScheduledRefreshV1(target.scheduled_refresh_id, target, 1, 1, 1, NOW, NOW, -1)
    with pytest.raises(DomainValidationError, match="timezone-aware UTC"):
        ScheduledRefreshV1(
            target.scheduled_refresh_id,
            target,
            1,
            1,
            1,
            NOW,
            NOW,
            0,
            datetime(2026, 9, 1),
        )


def _verified_parts() -> tuple[
    VerifiedInstallationFacts, VerifiedRepositoryRelationship
]:
    permissions = RepositoryPermissions(*([GitHubPermissionLevel.READ] * 4))
    installation = VerifiedInstallationFacts(
        10,
        99,
        InstallationAccount(44, InstallationAccountType.ORGANIZATION),
        permissions,
        RepositorySelection.SELECTED,
        None,
        NOW,
        "a" * 64,
    )
    relationship = VerifiedRepositoryRelationship(
        20,
        RepositoryRoute("owner", "repository"),
        1,
        True,
        10,
        44,
        permissions,
        "b" * 64,
    )
    return installation, relationship


def test_verified_authorization_facts_reject_temporal_shape_and_digest_errors() -> None:
    installation, relationship = _verified_parts()
    with pytest.raises(DomainValidationError, match="suspension followed"):
        VerifiedInstallationFacts(
            installation.installation_id,
            installation.app_id,
            installation.account,
            installation.permissions,
            installation.repository_selection,
            NOW + timedelta(seconds=1),
            NOW,
            "a" * 64,
        )
    with pytest.raises(DomainValidationError, match="digest"):
        VerifiedInstallationFacts(
            installation.installation_id,
            installation.app_id,
            installation.account,
            installation.permissions,
            installation.repository_selection,
            None,
            NOW,
            "INVALID",
        )
    with pytest.raises(DomainValidationError, match="selected"):
        VerifiedRepositoryRelationship(
            relationship.repository_id,
            relationship.route,
            relationship.expected_authorization_version,
            1,  # type: ignore[arg-type]
            relationship.installation_id,
            relationship.installation_account_id,
            relationship.permissions,
            relationship.response_digest,
        )
    with pytest.raises(DomainValidationError, match="digest"):
        VerifiedRepositoryRelationship(
            relationship.repository_id,
            relationship.route,
            relationship.expected_authorization_version,
            relationship.selected,
            relationship.installation_id,
            relationship.installation_account_id,
            relationship.permissions,
            "INVALID",
        )
    with pytest.raises(DomainValidationError, match="unique and ordered"):
        VerifiedAuthorizationRefresh(installation, (relationship, relationship))


def test_rate_limit_headers_and_non_limit_status_fail_closed_or_decline() -> None:
    with pytest.raises(DomainValidationError, match="nonnegative"):
        RateLimitHeaders(remaining=-1)
    assert (
        rate_limit_not_before(status_code=200, headers=RateLimitHeaders(), now=NOW)
        is None
    )
    with pytest.raises(DomainValidationError, match="timezone-aware UTC"):
        rate_limit_not_before(
            status_code=429,
            headers=RateLimitHeaders(),
            now=datetime(2026, 9, 1),
        )
