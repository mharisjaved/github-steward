# 0001: Check a public pull request

Status: Built, not released. Written on 2026-12-26, together with the code and not before
it. Later specs come first.

## Why

"Tell me whether this pull request is worth opening now, and if not, why not."

## What the user sees

```bash
uv run github-steward check-public-pr --owner OWNER --repo REPOSITORY --pull NUMBER
```

One line of JSON: the answer, the reasons with a plain meaning, the checks that counted,
the commit that was judged, and whether it was saved.

## Rules

1. The answer is `ready`, `not ready` or `cannot tell`.
2. All facts are read twice. If the readings differ, everything is read once more from the
   start. If they still differ, the answer is `cannot tell`. (Known gap below.)
3. Doubt wins over a blocker: if any fact is doubtful, the answer is `cannot tell`, even
   when a check has failed. So a draft without any checks also gets `cannot tell`.
4. Blockers are: closed, draft, changes requested on the current commit, or a check or
   status that is missing, running or failed.
5. Without named requirements, everything that reported on the current commit must have
   passed; `neutral` and `skipped` count as passed. With `--require-check` or
   `--require-status`, only the named ones count.
   If nothing is named and nothing reported, the answer is `cannot tell`: no failure is
   not the same as a pass.
6. A dismissed review no longer counts for its reviewer.
7. An answer is saved together with the facts and rules it came from. A failed reading is
   not saved.
8. Exit code 0 means an answer was reached and saved, 2 means wrong arguments, and 1 is any
   other failure.
9. When GitHub's request limit is used up, the output says when to try again.
10. The database is reached before the first GitHub request, so a wrong setting does not
    use up requests.

## Not included

Private repositories, signing in to GitHub, watching for changes, and knowing which
checks a repository requires. GitHub does not show that to anonymous readers.

## How we know it works

| Rules | Check |
| --- | --- |
| 1, 3 to 10 (7 also in `tests/contract/test_preparedness_properties.py`) | `tests/integration/postgres/test_check_public_pr.py`, `tests/unit/domain/test_preparedness.py` |
| 2 | `tests/contract/test_preparedness_properties.py`, and "a change during reading" in the first file |
| Real data shapes | `tests/unit/adapters/test_public_evidence.py` |
| Real use | Three public pull requests with a known state. Results below |

## Tried for real

On 2026-12-26, compared by hand with what GitHub shows for the same pull requests.

| How | Pull requests | Result |
| --- | --- | --- |
| The command as a user runs it | `encode/httpx` 3991 | `ready`, correct |
| The same | `astral-sh/ruff` 32308, `python/cpython` 156861 | `cannot tell`, wrongly: skipped checks that end one second before they start were refused. Fixed; the command itself then gave `not ready` for `python/cpython`, correct |
| After the fix, requests sent through a signed-in tool to avoid the hourly limit | the same two | `ready` and `not ready`, correct |
| The same way | 12 more, each from another project | 5 `ready`, 5 `not ready`, all matching GitHub; 2 `cannot tell` because the repository had been renamed. The message now says so |
| The same way, after rule 5 was changed | `cli/cli` 15453, where nothing had reported | `cannot tell`; it was `ready` before |

## Known gaps

**Two checks with one name.** Some projects have several checks with the same name on one
commit. For one name from one GitHub app, only the check that started last counts, so an
earlier failure under that name would not be seen. If their results differ and a time is
impossible, the answer is `cannot tell`.
In 22 real pull requests, 5 had shared names and none hid a failure.

**An early stop.** If the number of checks changes while they are read, or a new commit
arrives during a pass and changes the number of files or commits, the second try of rule 2
is skipped and the answer is `cannot tell` at once. Safe, but asked again it would often
have worked. The reason shown is also misleading: "GitHub's totals did not match its items".

Outside this command, for the later full service: rules that name no check at all ignore a
check that failed. The command avoids this by requiring everything that reported.

## Open questions

Which of the two gaps are fixed before the release?
