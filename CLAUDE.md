# GitHub Steward

Checks whether a pull request is ready for a person to review. Reads GitHub, never writes.
Start with `README.md` and `docs/architecture.md`. The feature you are changing has a spec in
`docs/specs`. The work itself has a card, which the owner keeps outside this repository. No code
before the owner has agreed to the card, except for a small fix without a choice in it.

## Commands

```bash
uv sync --frozen
docker compose up --detach --wait
export GS_TEST_DATABASE_ADMIN_URL=postgresql+psycopg://steward@127.0.0.1:55432/postgres
uv run pytest --import-mode=importlib --ignore=tests/integration/runtime
uv run pytest --import-mode=importlib tests/integration/runtime
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports
```

All of them must pass before a merge into `dev`. Show the output, not only "it passes".

## Things that surprise people

- The runtime tests must run apart from the others. Both need PostgreSQL 16 and a role that
  is not a superuser.
- Do not split `tests/integration/postgres/test_protected_posts.py` over several runs: one
  test depends on the order.
- Made-up GitHub data must look like the real thing. `tests/github_wire.py` has the shapes
  seen in real answers. Simpler fakes once hid five faults.
- Saved answers for one pull request are ordered. A test that changes facts in a way GitHub
  never would gets `cannot tell`. Give each test its own repository id.
- `tests/architecture` compares with older commits, so it needs the full Git history. It
  also pins the allowed dependencies: change both on purpose.
- Never edit a migration that is on `main`. Add a new one; there must be exactly one newest.
- The live command has 60 GitHub requests an hour and uses at least 17 per check.
- `GS-I1` to `GS-I8` in names and comments are the first eight build steps. They are only labels.

## Rules

- Doubt gives `cannot tell`. Never turn a failed reading into another answer.
- No code that writes to GitHub. No secrets in code, logs, tests or commits.
- An LLM may explain an answer, never make one.
- Work on a branch in this folder, no extra worktrees. Merge into `dev`. `main` and anything
  else public only on the owner's explicit go.
- Say what was run and what was only read.
- A security fault goes to the owner first. Nothing public names it before it is repaired.
- A bug gets a test that fails first. A document that disagrees with the code is a bug too: fix it
  in the same change.
- Before a merge into `dev`, an agent with a clean context reviews the change, and the owner has
  accepted the result. A session that builds a card does not push or merge.
- For anything with an LLM: run the test set on every change to the prompt or model, and write
  down score, cost and time.
- Keep documents few. In `docs`: architecture, a walk through the code, security, findings,
  decisions, specs and one page for each release. Plans, cards and logs do not belong in this
  repository.
