"""Show one answer to a person as Markdown."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Final, cast

from github_steward.application.public_assessment import (
    REASON_MEANINGS,
    PublicAssessmentResult,
)
from github_steward.domain.preparedness import PreparednessReasonCode

MAX_NAMES: Final = 50
MAX_NAME_LENGTH: Final = 100


def markdown_report(result: PublicAssessmentResult) -> str:
    """Only `plain` text from others goes in, so it cannot pose as the answer."""

    facts = result.as_mapping()
    reasons = cast(Sequence[Mapping[str, str]], facts["reasons"])
    lines = [f"## Pull request {result.target.pull_number}: {result.answer}", ""]
    lines += [f"- {reason['meaning']}" for reason in reasons]
    if result.retry_at is not None:
        # Rounded up to a whole minute, so nobody comes back too early.
        minute = result.retry_at.replace(second=0, microsecond=0)
        if minute < result.retry_at:
            minute += timedelta(minutes=1)
        lines += ["", f"Try again after {minute:%Y-%m-%d %H:%M} UTC."]
    if result.assessment is not None:
        outcomes = [
            *cast(Sequence[Mapping[str, str]], facts["checks"]),
            *cast(Sequence[Mapping[str, str]], facts["statuses"]),
        ]
        open_items = [item for item in outcomes if item["outcome"] != "SATISFIED"]
        if open_items:
            lines += ["", "Not passed:", ""]
        lines += [
            f"- {plain(item['name'])}: "
            f"{REASON_MEANINGS[PreparednessReasonCode(item['outcome'])]}"
            for item in open_items[:MAX_NAMES]
        ]
        if len(open_items) > MAX_NAMES:
            lines += [f"- and {len(open_items) - MAX_NAMES} more"]
        lines += [
            "",
            f"Checks that passed: {len(outcomes) - len(open_items)}. "
            f"Judged commit: `{facts['head_sha']}`",
        ]
    lines += [
        "",
        "`ready` means ready for a person to review. It does not mean safe to merge.",
        "",
        "",
    ]
    return "\n".join(lines)


def plain(text: str) -> str:
    """Make text from others show as itself, never as a link, heading or markup.

    Markdown leaves everything between two backticks alone, so only a backtick or a
    line break could get out.
    """

    shown = "".join(
        "'" if character == "`" else character if character.isprintable() else "\ufffd"
        for character in text[:MAX_NAME_LENGTH]
    )
    if len(text) > MAX_NAME_LENGTH:
        shown += "..."
    return f"`{shown}`" if shown.strip() else "`(no name)`"
