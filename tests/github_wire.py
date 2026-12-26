"""A fake public GitHub that answers in the shapes the real API uses.

Observed on 2026-12-26 with anonymous reads of public pull requests: page links
name the repository by number, files carry extra fields, and commit statuses name
their commit only inside ``url``. All values here are synthetic.
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx

OWNER = "example"
REPOSITORY = "project"
NUMBER = 7
REPOSITORY_ID = 4242
HEAD = "a" * 40
BASE = "b" * 40
API = "https://api.github.com"
ROUTE = f"/repos/{OWNER}/{REPOSITORY}"


class FakeGitHub:
    def __init__(self, repository_id: int = REPOSITORY_ID) -> None:
        self.token: str | None = None
        self.requests: list[str] = []
        self.pull: dict[str, object] = {
            "id": 70,
            "number": NUMBER,
            "state": "open",
            "draft": False,
            "title": "Synthetic change",
            "updated_at": "2026-12-26T10:00:00Z",
            "commits": 1,
            "changed_files": 1,
            "head": {"sha": HEAD},
            "base": {
                "sha": BASE,
                "ref": "main",
                "repo": {"id": repository_id, "full_name": f"{OWNER}/{REPOSITORY}"},
            },
        }
        self.files: list[object] = [_file(0)]
        self.commits: list[object] = [{"sha": HEAD, "commit": {"message": "x"}}]
        self.reviews: list[object] = []
        self.runs: list[object] = [_run(1, "lint")]
        # Many installed apps leave an empty suite waiting forever on every commit.
        self.suites: list[object] = [
            check_suite(1, "completed", "success", runs=1),
            *(check_suite(100 + index, app_id=254) for index in range(30)),
        ]
        self.statuses: list[object] = [_status(1, "docs", "success")]
        self.link_repository_id = repository_id

    def set_files(self, count: int) -> None:
        self.files = [_file(index) for index in range(count)]
        self.pull["changed_files"] = count

    def set_runs(self, *runs: object) -> None:
        self.runs = list(runs)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        expected = None if self.token is None else f"Bearer {self.token}"
        assert request.headers.get("authorization") == expected
        target = request.url.raw_path.decode("ascii")
        self.requests.append(target)
        path, _, query = target.partition("?")
        pull = f"{ROUTE}/pulls/{NUMBER}"
        commit = f"{ROUTE}/commits/{HEAD}"
        if path == pull:
            return _json(self.pull)
        if path == f"{pull}/requested_reviewers":
            return _json({"users": [{"id": 9, "login": "reviewer"}], "teams": []})
        lists = {
            f"{pull}/files": self.files,
            f"{pull}/commits": self.commits,
            f"{pull}/reviews": self.reviews,
            f"{commit}/check-runs": self.runs,
            f"{commit}/check-suites": self.suites,
            f"{commit}/statuses": self.statuses,
        }
        if path not in lists:
            return httpx.Response(404, json={"message": "Not Found"})
        items = lists[path]
        page = int(parse_qs(query).get("page", ["1"])[0])
        body: object = items[(page - 1) * 100 : page * 100]
        if path.endswith("/check-runs"):
            body = {"total_count": len(items), "check_runs": body}
        if path.endswith("/check-suites"):
            body = {"total_count": len(items), "check_suites": body}
        link = None
        if page * 100 < len(items):
            invariant = query.split("&page=")[0]
            link = f"<{self._numeric(path)}?{invariant}&page={page + 1}>"
        return _json(body, link)

    def _numeric(self, path: str) -> str:
        prefix = f"{API}/repositories/{self.link_repository_id}"
        if path.endswith("/statuses"):
            return f"{prefix}/statuses/{HEAD}"
        return prefix + path.removeprefix(ROUTE)


def _json(value: object, next_link: str | None = None) -> httpx.Response:
    headers = {"Content-Type": "application/json"}
    if next_link is not None:
        headers["Link"] = f'{next_link}; rel="next"'
    return httpx.Response(200, content=json.dumps(value).encode(), headers=headers)


def check_suite(
    suite_id: int,
    status: str = "queued",
    conclusion: str | None = None,
    *,
    app_id: int = 15368,
    runs: int = 0,
    updated_at: str = "2026-12-26T09:59:00Z",
    head_sha: str = HEAD,
) -> dict[str, object]:
    """One suite. For GitHub's own app (15368) it stands for one workflow run."""

    return {
        "id": suite_id,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
        "app": {"id": app_id, "slug": "an-app"},
        "latest_check_runs_count": runs,
        "updated_at": updated_at,
    }


def _file(index: int) -> dict[str, object]:
    return {
        "sha": f"{index:040x}",
        "filename": f"src/file_{index}.py",
        "status": "modified",
        "additions": 1,
        "deletions": 0,
        "changes": 1,
        "patch": "@@ -0,0 +1 @@",
        "raw_url": "https://github.com/example/project/raw/x",
    }


def _run(
    identifier: int,
    name: str,
    *,
    status: str = "completed",
    conclusion: str | None = "success",
) -> dict[str, object]:
    return {
        "id": identifier,
        "name": name,
        "head_sha": HEAD,
        "status": status,
        "conclusion": conclusion,
        "started_at": "2026-12-26T10:00:00Z",
        "completed_at": "2026-12-26T10:01:00Z" if conclusion else None,
        "app": {"id": 15368, "slug": "github-actions"},
        "output": {"title": None},
    }


def _status(identifier: int, context: str, state: str) -> dict[str, object]:
    return {
        "id": identifier,
        "url": f"{API}{ROUTE}/statuses/{HEAD}",
        "context": context,
        "state": state,
        "description": "synthetic",
        "created_at": "2026-12-26T10:00:00Z",
        "updated_at": "2026-12-26T10:00:00Z",
    }


check_run = _run
commit_status = _status


def review(
    identifier: int, reviewer: int, state: str, minute: int = 0
) -> dict[str, object]:
    return {
        "id": identifier,
        "user": {"id": reviewer, "login": f"reviewer-{reviewer}"},
        "body": "synthetic",
        "state": state,
        "commit_id": HEAD,
        "submitted_at": f"2026-12-26T10:{minute:02d}:00Z",
        "pull_request_url": f"{API}{ROUTE}/pulls/{NUMBER}",
        "author_association": "MEMBER",
    }
