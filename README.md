# GitHub Steward

GitHub Steward reads a pull request and answers one question: is it ready for a
person to review?

It saves you from opening a pull request that is still a draft, has a failed check, or waits
for its author. The answer comes with its reasons and is always one of three:

| Answer | Meaning |
| --- | --- |
| `ready` | It is open, not a draft, every check that counts has passed, and nobody is asking for changes on the current commit. |
| `not ready` | Something specific stands in the way. Each reason is listed. |
| `cannot tell` | The facts could not be read reliably, or no check has reported. It never guesses. |

A line "Worth knowing" names what changes no answer but may matter to you: checks that were all skipped or neutral, a
request for changes on an older commit that is still open, or a merge conflict.

Two ways to use it, both for public repositories:

- **[One command](#try-it)** on your computer, for one pull request.
- **[By itself](#run-it-by-itself)** on GitHub, each time your tests finish. No server needed.

It only reads. It never comments, approves, merges or changes anything on GitHub.
`ready` means ready to be looked at. It does not mean correct, safe, or fit to merge.
What was checked, and how many known faults are open: [version 0.1.1](docs/releases/0.1.1.md).

## Try it

You need [uv](https://docs.astral.sh/uv/) and Docker. Docker Desktop needs its host
networking setting on.

Each version has a tag. This gets exactly version 0.1.1:

```bash
git clone --branch v0.1.1 https://github.com/mharisjaved/github-steward.git
cd github-steward
```

Without `--branch v0.1.1` you get the newest state of `main`. Then:

```bash
uv sync --frozen
docker compose up --detach --wait
export GITHUB_STEWARD_DATABASE_URL=postgresql+psycopg://steward@127.0.0.1:55432/steward
uv run alembic upgrade head
uv run github-steward check-public-pr --owner OWNER --repo REPOSITORY --pull NUMBER
```

Run `uv run alembic upgrade head` again after every update of Steward.

In a terminal you get a few lines of text:

```text
Not ready: OWNER/REPOSITORY, pull request 7
- a required check did not pass
Not passed:
- "lint": a required check did not pass
Checks that passed: 14
Judged commit: 1a2b3c4d...
```

A program gets one line of JSON instead, with every check that was counted: whenever the output goes to a
pipe or a file, and in a terminal with `--json`. The answer is also saved in the database. The command
exits with 0 when it reached an answer and saved it, with 2 for wrong arguments, and
with 1 for any other failure. When the signal SIGTERM stops it, the code is 143.

By default, everything that reported on the current commit must have passed. Neutral and
skipped checks count as passed. To
name what counts instead:

```bash
uv run github-steward check-public-pr --owner OWNER --repo REPOSITORY --pull NUMBER \
  --require-check 15368:lint --require-status docs
```

`15368` is the number of the GitHub app that reports the check (GitHub Actions).

## Run it by itself

Steward can look at every pull request of a public repository, for free, without a server.
GitHub starts it when your tests finish, and the answer is on the page of that run, under
"Actions". Add this as `.github/workflows/steward.yml` on your default branch:

```yaml
name: steward
run-name: steward for ${{ inputs.pull-request || github.event.workflow_run.head_branch }}
on:
  workflow_run:
    workflows: [checks] # the name of the workflow that runs your tests
    types: [completed]
  workflow_dispatch: # start it by hand, with a number
    inputs:
      pull-request:
        required: true
permissions:
  contents: read
  pull-requests: read
  checks: read
  statuses: read
jobs:
  steward:
    runs-on: ubuntu-latest
    steps:
      - uses: mharisjaved/github-steward@main
        with:
          pull-request: ${{ inputs.pull-request }}
```

It can only read. It never downloads or runs code from the pull request. To pin it, replace
`main` with a version such as `v0.1.1`, or with a commit id, which nobody can move. What it does exactly, and what it misses, is in
[the spec](docs/specs/0003-run-by-itself.md).

## How it works

1. **Read twice.** Files, commits, reviews, requested reviewers, checks and statuses are
   read two times, with a look at the pull request before, between and after. If the two readings differ, it starts
   again once, then answers `cannot tell`.
2. **Judge.** Fixed rules turn the facts into an answer. The same facts, rules and
   evaluation time always give the same answer.
3. **Save.** The facts, the rules and the answer are stored in PostgreSQL. Stored
   facts cannot be edited. An older reading cannot replace a newer one.

The code keeps these apart: `domain` holds the rules, `application` the steps,
`ports` the interfaces, and `adapters` GitHub, PostgreSQL and the web. An automatic
check (`lint-imports`) stops the inner layers from depending on the outer ones.

To understand it in depth, read in this order: the [architecture](docs/architecture.md) in
pictures, a [walk through the code](docs/code-walk.md) along one check, the
[reasons behind it](docs/decisions/README.md) and the [security position](docs/security.md).

## Limits

- Public repositories only. The command uses no login, and GitHub allows 60
  such requests an hour. An ordinary check takes 19, so about three an hour. If the
  setting `GITHUB_STEWARD_TOKEN` holds a GitHub token, that token's higher limit counts.
  [What a large pull request takes](#what-a-large-pull-request-takes) is below.
- It cannot know about a required check that never reported, because GitHub does not
  show a repository's required checks to anonymous readers. Name it with
  `--require-check`.
- A workflow on GitHub that waits for approval or failed to start shows no check, but it
  counts: the answer is `not ready`, or `cannot tell` if it was cancelled. On the command
  line, `--require-check` leaves a helper workflow out by naming the checks that matter.
- It answers `cannot tell` when nothing at all reported on the current commit, so a
  project without any checks never gets `ready`.
- It answers `cannot tell` when a reviewer's GitHub account was deleted, or when
  saved and new facts cannot be put in order.
- The repository also holds a webhook receiver, a background worker, and a signed-in
  web page. They are tested separately, but nothing starts them as one service yet.
  They have never run against the live GitHub login or on a public server, and need
  a limit per visitor in front of them before they do.

It is not a finished product and has not been used in production.

### What a large pull request takes

GitHub gives a list in pages of 100, and Steward reads every list twice. So:

**requests = 19 + 2 for each further page** of files, commits, reviews, checks, workflows or statuses.
For reviews and for statuses, add 1 if there are some and their number is an exact multiple of 100.
This holds for up to 1,000 checks and 1,000 workflows. With more, the answer is `cannot tell`.

| Pull request, all other lists within one page | Requests |
| --- | --- |
| up to 100 files | 19 |
| 101 to 200 files | 21 |
| 1,176 files (12 pages) | 41 |
| 2,001 to 2,100 files (21 pages) | 59 |
| 2,101 to 3,000 files | 61 to 77: only with a token |
| more than 3,000 files, or more than 250 commits | 1, and the answer is `cannot tell` |

If something changes while Steward reads, it starts again once. That can take up to twice as many.

## Where it is going

The goal is **a trusted gate before `main`**: AI agents look for hidden faults, plain code proves
them, and a person decides.

| Part | State |
| --- | --- |
| Check a public pull request with one command ([spec](docs/specs/0001-check-public-pr.md)) | In version 0.1.0 |
| Let GitHub start that check by itself ([spec](docs/specs/0003-run-by-itself.md)) | In version 0.1.0 |
| Check everything on `dev` before a release ([spec](docs/specs/0004-check-a-release.md)) | Done by hand for each version: one prompt searches, plain code proves, the owner decides. The prompt finds about half: 11 of 22 known faults |
| Prove each repair on a branch, for the tests you name in a Python project with pytest ([spec](docs/specs/0005-prove-repairs.md)) | Built, not released. One command writes one local page: is the fault shown, do the other tests hold, can it be refused alone |
| Explain an answer in plain language with an LLM (Release 2, [spec](docs/specs/0002-explain-the-answer.md)) | Draft, after the goal |

A first trial of the idea found a wrong `ready` in Steward itself. [How that went](docs/findings.md).

[Version 0.1.1](docs/releases/0.1.1.md): what is repaired, what was checked before it, and how many known
faults are open. Before it: [0.1.0](docs/releases/0.1.0.md).

## Development

```bash
export GS_TEST_DATABASE_ADMIN_URL=postgresql+psycopg://steward@127.0.0.1:55432/postgres
uv run pytest --import-mode=importlib --ignore=tests/integration/runtime
uv run pytest --import-mode=importlib tests/integration/runtime
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports
```

The tests make and drop their own databases. They use made-up data and never contact
GitHub. The same checks run on GitHub for `main`, `dev` and every pull request.

Work happens on a branch, is merged into `dev`, and reaches `main` only when the owner says so.
A feature starts with a [spec](docs/specs/README.md).

## Licence

[MIT](LICENSE)
