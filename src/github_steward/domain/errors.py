"""Domain error types."""

from __future__ import annotations


class DomainValidationError(ValueError):
    """A value violates a project-owned domain contract."""


class CanonicalizationError(DomainValidationError):
    """A value cannot cross the strict canonicalization boundary."""
