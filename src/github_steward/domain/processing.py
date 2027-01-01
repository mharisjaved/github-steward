"""Clock values."""

from __future__ import annotations

from datetime import UTC, datetime

from github_steward.domain.errors import DomainValidationError


def require_utc_datetime(value: datetime, field: str = "timestamp") -> datetime:
    """Reject naive or non-UTC clock values while preserving microseconds."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise DomainValidationError(f"{field} must be timezone-aware UTC")
    if value.utcoffset() != UTC.utcoffset(value):
        raise DomainValidationError(f"{field} must use UTC")
    return value
