"""Clock values and the numbers about GitHub's limit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from github_steward.domain.errors import (
    DomainValidationError,
)
from github_steward.domain.processing import require_utc_datetime
from github_steward.domain.runtime import RateLimitHeaders
from github_steward.infrastructure.clock import SystemClock

NOW = datetime(2026, 7, 31, 10, 11, 12, 123456, tzinfo=UTC)


@pytest.mark.parametrize(
    "value",
    [
        datetime(2026, 7, 31, 10, 11, 12),
        datetime(2026, 7, 31, 10, 11, 12, tzinfo=timezone(timedelta(hours=1))),
    ],
)
def test_clock_values_must_be_aware_utc(value: datetime) -> None:
    with pytest.raises(DomainValidationError, match=r"must .*UTC"):
        require_utc_datetime(value)
    assert require_utc_datetime(NOW) is NOW


def test_standard_clock_returns_aware_utc() -> None:
    value = SystemClock().now()
    assert value.tzinfo is UTC
    assert value.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "name", ["limit", "remaining", "reset_epoch", "retry_after_seconds"]
)
@pytest.mark.parametrize("value", [-1, True, "1"])
def test_a_number_about_a_limit_is_a_whole_number_from_zero(
    name: str, value: object
) -> None:
    assert getattr(RateLimitHeaders(**{name: 0}), name) == 0  # type: ignore[arg-type]
    with pytest.raises(DomainValidationError, match=f"{name} must be nonnegative"):
        RateLimitHeaders(**{name: value})  # type: ignore[arg-type]
