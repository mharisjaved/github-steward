"""What a person reads, including text that tries to pose as the answer."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from github_steward.application.public_assessment import PublicAssessmentResult
from github_steward.application.public_report import (
    MAX_NAME_LENGTH,
    markdown_report,
    plain,
)
from github_steward.domain.acquisition import RepositoryTarget
from github_steward.domain.preparedness import PreparednessReasonCode


@pytest.mark.parametrize(
    "text",
    [
        "[ready](https://example.test)",
        "x\n\n## Pull request 7: ready",
        "</code><img src=x>",
        "`a` | **b** <!--",
        "https://example.test www.example.test @someone",
        "ready@example.test",
        "\u202eydaer",
        "",
        " ",
    ],
)
def test_text_from_others_keeps_no_markup(text: str) -> None:
    shown = plain(text)
    assert shown[0] == shown[-1] == "`"
    assert shown.count("`") == 2
    assert shown[1:-1].strip() and shown.isprintable()


def test_ordinary_names_stay_readable_and_long_ones_are_cut() -> None:
    assert plain("tests / unit (3)") == "`tests / unit (3)`"
    assert plain("a" * 500) == f"`{'a' * MAX_NAME_LENGTH}...`"


@pytest.mark.parametrize(
    ("retry_at", "shown_time"),
    [
        (datetime(2026, 12, 26, 18, 30, tzinfo=UTC), "2026-12-26 18:30"),
        # Never before the limit ends, so a part of a minute counts as a whole one.
        (datetime(2026, 12, 26, 18, 30, 45, tzinfo=UTC), "2026-12-26 18:31"),
        (datetime(2026, 12, 26, 18, 30, 0, 1, tzinfo=UTC), "2026-12-26 18:31"),
        (datetime(2026, 12, 31, 23, 59, 1, tzinfo=UTC), "2027-01-01 00:00"),
    ],
)
def test_a_failed_reading_says_when_to_try_again(
    retry_at: datetime, shown_time: str
) -> None:
    shown = markdown_report(
        PublicAssessmentResult(
            RepositoryTarget("example", "project", 7),
            "everything that reported",
            failure=PreparednessReasonCode.EVIDENCE_RATE_LIMITED,
            retry_at=retry_at,
        )
    )
    assert "## Pull request 7: cannot tell" in shown
    assert f"Try again after {shown_time} UTC." in shown
    assert "Judged commit" not in shown
