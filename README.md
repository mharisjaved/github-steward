# GitHub Steward

GitHub Steward reads a pull request and answers one question: is it ready for a
person to review? The answer is always one of three:

| Answer | Meaning |
| --- | --- |
| `ready` | It is open, not a draft, every check that counts has passed, and nobody is asking for changes. |
| `not ready` | Something specific stands in the way. Each reason is listed. |
| `cannot tell` | The facts could not be read reliably. It never guesses. |

It only reads. It never comments, approves, merges or changes anything on GitHub.

## Try it

You need [uv](https://docs.astral.sh/uv/) and Docker. Docker Desktop needs its host
networking setting on.

```bash
uv sync --frozen
docker compose up --detach --wait
export GITHUB_STEWARD_DATABASE_URL=postgresql+psycopg://steward@127.0.0.1:55432/steward
uv run alembic upgrade head
uv run github-steward check-public-pr --owner OWNER --repo REPOSITORY --pull NUMBER
```

The answer is one line of JSON with the reasons, the checks that were counted and
the exact commit that was judged. It is also saved in the database. The command
exits with 0 when it reached an answer and saved it, and with 1 otherwise.

By default, everything that reported on the current commit must have passed. To
name what counts instead:

```bash
uv run github-steward check-public-pr --owner OWNER --repo REPOSITORY --pull NUMBER \
  --require-check 15368:lint --require-status docs
```

`15368` is the number of the GitHub app that reports the check (GitHub Actions).

## How it works

1. **Read twice.** The pull request, files, commits, reviews, requested reviewers,
   checks and statuses are read two times. If the two readings differ, it starts
   again once, then answers `cannot tell`.
2. **Judge.** Fixed rules turn the facts into an answer. The same facts and rules
   always give the same answer.
3. **Save.** The facts, the rules and the answer are stored in PostgreSQL. Stored
   facts cannot be edited. An older reading cannot replace a newer one.

The code keeps these apart: `domain` holds the rules, `application` the steps,
`ports` the interfaces, and `adapters` GitHub, PostgreSQL and the web. An automatic
check (`lint-imports`) stops the inner layers from depending on the outer ones.

## Limits

- Public repositories only. The command uses no login, and GitHub allows 60
  such requests an hour. One check takes at least 17, so about three an hour.
- It cannot know about a required check that never reported, because GitHub does not
  show a repository's required checks to anonymous readers. Name it with
  `--require-check`.
- It answers `cannot tell` when a reviewer's GitHub account was deleted, or when
  saved and new facts cannot be put in order.
- The repository also holds a webhook receiver, a background worker, and a signed-in
  web page. They are tested separately, but nothing starts them as one service yet.
  They have never run against the live GitHub login or on a public server, and need
  a limit per visitor in front of them before they do.

It is not a finished product and has not been used in production.

## Development

```bash
export GS_TEST_DATABASE_ADMIN_URL=postgresql+psycopg://steward@127.0.0.1:55432/postgres
uv run pytest --import-mode=importlib --ignore=tests/integration/runtime
uv run pytest --import-mode=importlib tests/integration/runtime
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports
```

The tests make and drop their own databases. They use made-up data and never contact
GitHub. The same checks run on GitHub for `main`, `dev` and every pull request.

Work happens on a branch, is merged into `dev`, and reaches `main` as a release.

The `.afef` folder holds the design records of the first eight steps. They are kept as
history and may describe earlier states.
