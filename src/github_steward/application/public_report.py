"""Show one answer to a person, as Markdown or in a terminal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from textwrap import wrap
from typing import Final, cast

from github_steward.application.public_assessment import (
    REASON_MEANINGS,
    PublicAssessmentResult,
)
from github_steward.domain.preparedness import PreparednessReasonCode

MAX_NAMES: Final = 50
MAX_NAME_LENGTH: Final = 100
MAX_TERMINAL_NAMES: Final = 4
MAX_TERMINAL_NAME_WIDTH: Final = 60
MAX_DETAIL_WIDTH: Final = 300

_R = PreparednessReasonCode
_STILL_RUNNING: Final = {
    _R.REQUIRED_CHECK_PENDING,
    _R.REQUIRED_STATUS_PENDING,
    _R.WORKFLOW_NOT_FINISHED,
}
_MAY_PASS_SOON: Final = {
    _R.EVIDENCE_UNSTABLE,
    _R.EVIDENCE_TOTAL_COUNT_INCONSISTENT,
    _R.EVIDENCE_TRANSPORT_UNCERTAIN,
}
_READY_MEANS: Final = (
    "`ready` means ready for a person to review. It does not mean safe to merge."
)


def markdown_report(result: PublicAssessmentResult) -> str:
    """Only `plain` text from others goes in, so it cannot pose as the answer."""

    facts = result.as_mapping()
    reasons = cast(Sequence[Mapping[str, str]], facts["reasons"])
    lines = [f"## Pull request {result.target.pull_number}: {result.answer}", ""]
    lines += [f"- {_meaning(result, _R(reason['code']))}" for reason in reasons]
    for known in _beside_the_answer(result):
        lines += ["", known]
    if result.too_many_requests is not None:
        lines += ["", _token_advice(result.too_many_requests)]
    elif result.retry_at is not None:
        lines += ["", f"Try again after {_minute(result.retry_at):%Y-%m-%d %H:%M} UTC."]
    if result.assessment is not None:
        open_items, passed = _outcomes(facts)
        if open_items:
            lines += ["", "Not passed:", ""]
        lines += [
            f"- {plain(name)}: {meaning}" for name, meaning in open_items[:MAX_NAMES]
        ]
        if len(open_items) > MAX_NAMES:
            lines += [f"- and {len(open_items) - MAX_NAMES} more"]
        lines += [
            "",
            f"{_passed(result, passed)}. Judged commit: `{facts['head_sha']}`",
        ]
    lines += ["", _READY_MEANS, "", ""]
    return "\n".join(lines)


def terminal_text(result: PublicAssessmentResult, *, width: int = 80) -> str:
    """The same answer in a few short lines without markup.

    Only `_quoted` and `_visible` text from others goes in. A name always fits into its
    row, so the terminal never breaks it and no part of it starts a row of its own.
    """

    width = min(width, 100)
    facts = result.as_mapping()
    reasons = cast(Sequence[Mapping[str, str]], facts["reasons"])
    lines = [
        f"{result.answer.capitalize()}: {facts['repository']}, "
        f"pull request {result.target.pull_number}"
    ]
    lines += [f"- {_meaning(result, _R(reason['code']))}" for reason in reasons]
    lines += _beside_the_answer(result)
    if result.failure_detail is not None:
        lines += [f"Detail: {_visible(result.failure_detail, MAX_DETAIL_WIDTH)}"]
    if result.assessment is not None:
        open_items, passed = _outcomes(facts)
        if open_items:
            lines += ["Not passed:"]
        room = max(0, min(MAX_TERMINAL_NAME_WIDTH, width - 10))
        lines += [
            f"- {_quoted(name, room)}: {meaning}"
            for name, meaning in open_items[:MAX_TERMINAL_NAMES]
        ]
        if len(open_items) > MAX_TERMINAL_NAMES:
            hidden = len(open_items) - MAX_TERMINAL_NAMES
            lines += [f"- and {hidden} more; --json names them all"]
        lines += [
            _passed(result, passed),
            f"Judged commit: {facts['head_sha']}",
        ]
    lines += _next_step(result, {_R(reason["code"]) for reason in reasons})
    return "\n".join(
        row
        for line in lines
        for row in wrap(
            line, max(10, width - 1), subsequent_indent="    ", break_on_hyphens=False
        )
    )


def _meaning(result: PublicAssessmentResult, code: PreparednessReasonCode) -> str:
    """A merged pull request is closed too, but whoever merged it expects that word."""

    if code is _R.PR_CLOSED and result.merged:
        return "the pull request is already merged"
    return REASON_MEANINGS[code]


def _beside_the_answer(result: PublicAssessmentResult) -> list[str]:
    return [
        *(f"Known for certain: {_meaning(result, code)}." for code in result.certain),
        *(f"Worth knowing: {fact}." for fact in result.worth_knowing),
    ]


def _passed(result: PublicAssessmentResult, passed: int) -> str:
    """Tell a skipped or neutral check apart from one that really passed."""

    shown = f"Checks that passed: {passed - result.skipped}"
    return f"{shown}, skipped or neutral: {result.skipped}" if result.skipped else shown


def _token_advice(requests: int) -> str:
    return (
        f"Waiting does not help: this takes at least {requests} requests, more than "
        "GitHub allows in an hour without a token. Put one in GITHUB_STEWARD_TOKEN."
    )


def _next_step(
    result: PublicAssessmentResult, codes: set[PreparednessReasonCode]
) -> list[str]:
    """Say what to do only where the answer itself makes that clear."""

    if result.too_many_requests is not None:
        return [_token_advice(result.too_many_requests)]
    if result.retry_at is not None:
        minute = _minute(result.retry_at)
        return [
            f"Try again after {minute.astimezone():%Y-%m-%d %H:%M} local time "
            f"({minute:%Y-%m-%d %H:%M} UTC)."
        ]
    if not codes:
        return [_READY_MEANS.replace("`", '"')]
    if codes == {_R.EVIDENCE_RATE_LIMITED}:
        return ["GitHub did not say when the limit ends. Try again later."]
    if codes <= _STILL_RUNNING:
        return [
            "Try again when everything has finished, or has the approval that it waits for."
        ]
    if codes <= _MAY_PASS_SOON:
        return ["Try again in a moment."]
    return []


def _minute(moment: datetime) -> datetime:
    """Round up to a whole minute, so nobody comes back too early."""

    minute = moment.replace(second=0, microsecond=0)
    return minute if minute == moment else minute + timedelta(minutes=1)


def _outcomes(facts: Mapping[str, object]) -> tuple[list[tuple[str, str]], int]:
    """Return what did not pass, each with its meaning, and how many passed."""

    outcomes = [
        *cast(Sequence[Mapping[str, str]], facts["checks"]),
        *cast(Sequence[Mapping[str, str]], facts["statuses"]),
    ]
    open_items = [
        (item["name"], REASON_MEANINGS[_R(item["outcome"])])
        for item in outcomes
        if item["outcome"] != "SATISFIED"
    ]
    return open_items, len(outcomes) - len(open_items)


def _quoted(text: str, width: int) -> str:
    shown = _visible(text.replace('"', "'"), width)
    return f'"{shown}"' if shown.strip() else "(no name)"


def _visible(text: str, width: int) -> str:
    """Show a text from others in one row, without anything a terminal obeys.

    Some characters take two columns, so every one outside ASCII counts as two.
    """

    shown = ""
    for character in text:
        width -= 1 if character.isascii() else 2
        if width < 0:
            return shown + "..."
        shown += character if character.isprintable() else "\ufffd"
    return shown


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
