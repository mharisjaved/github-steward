# 0003: Run by itself on GitHub

Status: Built and tried on GitHub, not released. The owner chose this route on 2026-12-26: free, and
still read-only.

## Why

"I do not want to start it by hand. It should look at every pull request, and running it
should cost as little as possible."

## What the user sees

When the tests of a pull request finish, GitHub starts Steward. The page of that run shows:

> **Pull request 12: not ready**
> - a required check did not pass
>
> Not passed:
> - `tests`: a required check did not pass
>
> Checks that passed: 14. Judged commit: `1a2b3c4d...`

To use it in another public repository, add one file. The [README](../../README.md#run-it-by-itself)
has it.

## Rules

1. It starts when a named workflow finishes on the newest commit of a pull request, or by
   hand from the default branch with a pull request number.
2. The answer comes from the same command and the same rules as in
   [0001](0001-check-public-pr.md).
3. It can only read. The key GitHub hands to the run is limited to reading, ends with the
   run, and is never printed or saved. Steward sends it only to `api.github.com`; the two
   building blocks that fetch Steward and its tools may use it at `github.com`.
4. It runs Steward's own code. Code from the pull request is never downloaded or run.
5. If the pull request gets a newer commit before or during the check, it says so and gives
   no answer: the tests of the newer commit start their own run. When the facts did not hold
   still, it asks GitHub once more whether a newer commit was the reason.
6. Names written by others, such as check and branch names, are shown as plain text. They
   cannot add links, headings or another answer to the report. They are not written to the
   log, because GitHub obeys commands that it finds there.
7. The run is green when an answer was given, also for `not ready` and `cannot tell`. It is
   red only when Steward itself failed.
8. The answer as JSON is kept with the run for 90 days. The database lives only as long as
   the run.
9. A private repository is refused after one request, also with a key that could read it.

## Not included

Comments on the pull request, blocking or doing a merge, private repositories, and a
website. The first two need write access and an own decision.

## How we know it works

| Rules | Check |
| --- | --- |
| 2, 3, 9 | `tests/unit/adapters/test_public_github.py`, `tests/integration/postgres/test_check_public_pr.py` |
| 6 | `tests/unit/application/test_public_report.py` and the next file |
| 1, 3 to 5, 7, 8 | `tests/unit/test_action_files.py` runs the script with a made-up GitHub and compares the two files with what they should say |
| All together | Real pull requests in a separate test repository. Results below |

## Tried for real

On 2026-12-26 in a separate test repository, with the example from the README pointing at
`dev`. A run took about 30 to 45 seconds.

| Situation | Result |
| --- | --- |
| Private repository | Refused, run green |
| A pull request whose test passes, started by GitHub and by hand | `ready` |
| A failing one, with checks named like a log command, a link and an e-mail address | `not ready`. The names were plain text: no link, no message on the page |
| A second commit pushed a few seconds after the first | The first was not judged, the second was `ready` |
| The key of the run | GitHub's log lists read permissions only, and the key is not in the log |

Not tried on GitHub: a pull request from a fork, a commit pushed while Steward is reading,
and this repository's own workflow file, which starts only from `main`.

Before that, the script ran on a developer's computer, without a key, on real pull requests:
`encode/httpx` 4000 (from a fork) and `astral-sh/ruff` 32308 were `ready`, and no check that
GitHub lists for them had failed or was running. For an older commit of the first one it said
that nothing was judged.

## Known gaps

- GitHub does not start the tests of a pull request that has a merge conflict, so Steward does
  not start either.
- It looks once, when the named workflows finish. A slower check from elsewhere shows as
  still running, and a later review does not start a new look. Start it by hand then.

- On a pull request *from* the default branch into another one, Steward's own job should be
  attached to the commit it judges. It would then count as still running, so the answer would
  always be `not ready`. Followed in the code, not tried on GitHub. `dev` into `main` is
  not affected when `main` is the default branch.

- The run on GitHub always uses the rule "everything that reported". In a project where a
  helper workflow always fails to start, every answer is `not ready`. Only the command can
  leave it out, by naming the checks that matter.

## Open questions

- Should the answer also appear on the pull request itself? That needs write access. Owner.
