"""Translate GitHub's real response shapes into the project's strict ones.

GitHub differs from the recorded fixtures in three ways that matter:

* page links name the repository by number (``/repositories/1/...``), and commit
  statuses use a second path (``/repositories/1/statuses/<sha>``);
* changed files carry extra fields such as the patch text;
* commit statuses name their commit only inside ``url``.

Nothing here follows an address supplied by GitHub. A page link is accepted only
when it names the expected repository number and the exact resource already being
read, and it is then rewritten to the project's own named route.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final, cast

import httpx

from github_steward.domain.acquisition import AcquisitionError, AcquisitionOutcome
from github_steward.domain.runtime import RateLimitHeaders

_ORIGIN: Final = "https://api.github.com"
_NUMERIC_PREFIX: Final = f"{_ORIGIN}/repositories/"
_STATUS_SUFFIX: Final = re.compile(r"/commits/([0-9a-f]{40})/statuses\Z")
_DIGITS: Final = re.compile(r"[0-9]+\Z")
_FILE_FIELDS: Final = (
    "sha",
    "filename",
    "status",
    "additions",
    "deletions",
    "changes",
)


def named_page_target(
    target: str,
    *,
    origin_path: str,
    owner: str,
    repository: str,
    repository_id: int | None,
) -> str:
    """Rewrite a numeric-repository page link, or return it unchanged.

    An unchanged link still has to pass the caller's strict parser, which rejects
    every ``/repositories/`` address, so a mismatch fails closed.
    """

    if repository_id is None or not target.startswith(_NUMERIC_PREFIX):
        return target
    path, separator, query = target.removeprefix(_ORIGIN).partition("?")
    suffix = origin_path.removeprefix(f"/repos/{owner}/{repository}")
    accepted = {f"/repositories/{repository_id}{suffix}"}
    status = _STATUS_SUFFIX.fullmatch(suffix)
    if status is not None:
        accepted.add(f"/repositories/{repository_id}/statuses/{status.group(1)}")
    if path not in accepted:
        return target
    return f"{_ORIGIN}{origin_path}{separator}{query}"


def file_items(values: list[object]) -> list[object]:
    """Keep only the fields that count as file evidence."""

    return [
        {field: item.get(field) for field in _FILE_FIELDS}
        if isinstance(item, Mapping)
        else item
        for item in values
    ]


def status_items(values: list[object], *, head_sha: str) -> list[object]:
    """Give each commit status the commit named by its own ``url``."""

    return [
        _status_item(cast(Mapping[str, object], item), head_sha)
        if isinstance(item, Mapping)
        else item
        for item in values
    ]


def _status_item(item: Mapping[str, object], head_sha: str) -> Mapping[str, object]:
    if "sha" in item or "head_sha" in item:
        return item
    url = item.get("url")
    if not isinstance(url, str) or not url.endswith(f"/statuses/{head_sha}"):
        raise AcquisitionError(
            AcquisitionOutcome.MALFORMED_RESPONSE,
            "commit status did not name the requested commit",
        )
    return {**item, "sha": head_sha}


def rate_limit_headers(response: httpx.Response) -> RateLimitHeaders:
    """Read GitHub's rate-limit headers, ignoring malformed values."""

    def integer(name: str) -> int | None:
        value = response.headers.get(name)
        if value is None or _DIGITS.fullmatch(value) is None:
            return None
        return int(value)

    return RateLimitHeaders(
        limit=integer("x-ratelimit-limit"),
        remaining=integer("x-ratelimit-remaining"),
        reset_epoch=integer("x-ratelimit-reset"),
        resource=response.headers.get("x-ratelimit-resource"),
        retry_after_seconds=integer("retry-after"),
    )
