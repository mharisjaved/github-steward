"""What GitHub says about its request limit."""

from __future__ import annotations

from dataclasses import dataclass

from github_steward.domain.errors import DomainValidationError


@dataclass(frozen=True, slots=True)
class RateLimitHeaders:
    limit: int | None = None
    remaining: int | None = None
    reset_epoch: int | None = None
    resource: str | None = None
    retry_after_seconds: int | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("limit", self.limit),
            ("remaining", self.remaining),
            ("reset_epoch", self.reset_epoch),
            ("retry_after_seconds", self.retry_after_seconds),
        ):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise DomainValidationError(f"{name} must be nonnegative")
