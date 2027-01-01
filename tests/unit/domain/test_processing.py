"""Clock values."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from github_steward.domain.errors import (
    DomainValidationError,
)
from github_steward.domain.processing import require_utc_datetime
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
