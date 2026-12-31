"""Anonymous evidence reader for one public pull request."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import NoReturn, cast

from github_steward.adapters.github.wire_format import (
    file_items,
    status_items,
    workflow_runs,
)
from github_steward.domain.acquisition import (
    PER_PAGE,
    AcquisitionError,
    AcquisitionOutcome,
    RepositoryTarget,
)
from github_steward.ports.github import (
    EvidenceFacet,
    GitHubReadPort,
    GitHubResponse,
    RecordedFacet,
    RecordedGitHubResponse,
)

# The path of each list, and what tells its entries apart.
_PULL_LISTS = {
    EvidenceFacet.FILES: ("files", ("filename", "status", "sha")),
    EvidenceFacet.COMMITS: ("commits", ("sha",)),
    EvidenceFacet.REVIEWS: ("reviews", ("id",)),
}


class PublicGitHubEvidenceAdapter:
    """Supply every evidence facet of a public pull request."""

    def __init__(self, client: GitHubReadPort) -> None:
        self._client = client
        self._end_asked: set[str] = set()

    def read_anchor(self, target: RepositoryTarget) -> RecordedGitHubResponse:
        response = self._client.get(_pull(target))
        body = _object(response.value, "pull request")
        base = _object(body.get("base"), "pull request base")
        repository = _object(base.get("repo"), "base repository")
        if repository.get("private") is True:
            # Only a token can get this far. Private data must not be saved or shown.
            raise AcquisitionError(
                AcquisitionOutcome.NOT_FOUND, "private repositories are not supported"
            )
        observed = repository.get("full_name")
        if (
            isinstance(observed, str)
            and observed != target.full_name
            and observed.casefold() == target.full_name.casefold()
        ):
            _reject(f"repository name must be written exactly as {observed}")
        return _recorded(response)

    def read_facet(
        self,
        target: RepositoryTarget,
        *,
        head_sha: str,
        facet: EvidenceFacet,
    ) -> RecordedFacet:
        commit = f"/repos/{target.full_name}/commits/{head_sha}"
        if facet in _PULL_LISTS:
            name, keys = _PULL_LISTS[facet]
            values, raw = self._pages(
                f"{_pull(target)}/{name}?per_page=100",
                lambda value: _array(value, facet.value),
                # The pull request itself says how many files and commits it has.
                has_total=facet is not EvidenceFacet.REVIEWS,
            )
            # The same entry on two pages would hide that another one is missing.
            entries = [
                repr([item.get(key) for key in keys])
                for item in values
                if isinstance(item, Mapping)
            ]
            if len(set(entries)) != len(entries):
                raise AcquisitionError(
                    AcquisitionOutcome.CONCURRENT_CHANGE,
                    f"an entry of {name} was listed twice",
                )
            if facet is EvidenceFacet.FILES:
                values = file_items(values)
            return RecordedFacet(values, raw)
        if facet is EvidenceFacet.COMMIT_STATUSES:
            values, raw = self._pages(
                f"{commit}/statuses?per_page=100",
                lambda value: _array(value, facet.value),
                has_total=False,
            )
            # This list has no total: only a repeated entry shows that it moved.
            if len(_different(values, "commit status")) != len(values):
                raise AcquisitionError(
                    AcquisitionOutcome.CONCURRENT_CHANGE,
                    "a commit status was listed twice",
                )
            return RecordedFacet(status_items(values, head_sha=head_sha), raw)
        if facet is EvidenceFacet.CHECK_RUNS:
            return RecordedFacet(
                *self._counted(
                    f"{commit}/check-runs?filter=latest&per_page=100", "check_runs"
                )
            )
        if facet is EvidenceFacet.CHECK_SUITE_COUNT:
            suites, raw, total = self._counted(
                f"{commit}/check-suites?per_page=100", "check_suites"
            )
            # The same entry on two pages would hide that another one is missing.
            different = _different(suites, "check suite")
            if not len(suites) == len(different) == total:
                raise AcquisitionError(
                    AcquisitionOutcome.CONCURRENT_CHANGE,
                    "check-suite total_count did not match its items",
                )
            return RecordedFacet(
                {
                    "total_count": total,
                    "workflows": workflow_runs(suites, head_sha=head_sha),
                },
                raw,
                total,
            )
        if facet is EvidenceFacet.REQUESTED_REVIEWERS:
            response = self._client.get(f"{_pull(target)}/requested_reviewers")
            body = _object(response.value, "requested reviewers")
            return RecordedFacet(
                {
                    "users": _array(body.get("users"), "requested users"),
                    "teams": _array(body.get("teams"), "requested teams"),
                },
                (_recorded(response),),
            )
        raise RuntimeError("evidence facet inventory was incomplete")

    def _counted(
        self, path: str, name: str
    ) -> tuple[list[object], tuple[RecordedGitHubResponse, ...], int]:
        """Read a list that states its own length on every page."""

        totals: set[int] = set()

        def items(value: object) -> list[object]:
            body = _object(value, name)
            totals.add(_count(body.get("total_count"), f"{name} total_count"))
            return _array(body.get(name), name)

        values, raw = self._pages(path, items, has_total=True)
        if len(totals) != 1:
            raise AcquisitionError(
                AcquisitionOutcome.CONCURRENT_CHANGE,
                f"{name} total_count changed between pages",
            )
        return values, raw, totals.pop()

    def _pages(
        self,
        path: str,
        items: Callable[[object], list[object]],
        *,
        has_total: bool,
    ) -> tuple[list[object], tuple[RecordedGitHubResponse, ...]]:
        values: list[object] = []
        raw: list[RecordedGitHubResponse] = []
        last_page = 0
        named = False
        # Every list is read twice, and both readings must agree. So of two readings in a
        # row only one asks for the page after a short last one.
        ask_after_short = path not in self._end_asked
        self._end_asked ^= {path}
        current: str | None = path
        while current is not None:
            response = self._client.get(current)
            page = items(response.value)
            if page and raw and raw[-1].raw_sha256 == response.raw_sha256:
                raise AcquisitionError(
                    AcquisitionOutcome.CONCURRENT_CHANGE, "a page came twice"
                )
            if not has_total and (
                (response.next_url and len(page) < PER_PAGE)
                or (page and len(values) < len(raw) * PER_PAGE)
            ):
                # GitHub fills every page before the last one.
                raise AcquisitionError(
                    AcquisitionOutcome.CONCURRENT_CHANGE,
                    "a page before the last one was not full",
                )
            if named and not page and not has_total:
                # Only a page that nobody named may be empty.
                raise AcquisitionError(
                    AcquisitionOutcome.CONCURRENT_CHANGE,
                    "a page that GitHub named was empty",
                )
            values.extend(page)
            raw.append(_recorded(response))
            last_page = max(last_page, response.last_page)
            current = response.next_url
            named = current is not None
            if (
                current is None
                and last_page <= len(raw)
                and not has_total
                and (
                    len(page) == PER_PAGE
                    or (ask_after_short and (page or len(raw) == 1))
                )
            ):
                # A page that names no next one is the last page, or it lost its links.
                # Without a total only the next page itself can tell.
                current = f"{path}&page={len(raw) + 1}"
        if last_page > len(raw):
            # The list got shorter meanwhile, or a page is missing.
            raise AcquisitionError(
                AcquisitionOutcome.CONCURRENT_CHANGE,
                "a page that GitHub named was not read",
            )
        return values, tuple(raw)


def _pull(target: RepositoryTarget) -> str:
    return f"/repos/{target.full_name}/pulls/{target.pull_number}"


def _recorded(response: GitHubResponse) -> RecordedGitHubResponse:
    return RecordedGitHubResponse(
        response.value, response.raw_sha256, response.response_bytes
    )


def _object(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        _reject(f"{label} was not a JSON object")
    return cast(Mapping[str, object], value)


def _array(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        _reject(f"{label} was not a JSON array")
    return cast(list[object], value)


def _count(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        _reject(f"{label} was not a nonnegative integer")
    return value


def _different(items: list[object], label: str) -> set[int]:
    return {_count(_object(item, label).get("id"), f"{label} id") for item in items}


def _reject(message: str) -> NoReturn:
    raise AcquisitionError(AcquisitionOutcome.MALFORMED_RESPONSE, message)
