# 0001: Check a public pull request

Status: Released in 0.1.0, repaired in 0.1.1. Written on 2026-12-26, together with the code and not before
it. Later specs come first.

## Why

"Tell me whether this pull request is worth opening now, and if not, why not."

## What the user sees

```bash
uv run github-steward check-public-pr --owner OWNER --repo REPOSITORY --pull NUMBER
```

In a terminal, a few lines of text: the answer, the reasons with a plain meaning, up to four checks that
did not pass, the commit that was judged, and what to do next where that is clear.

In a pipe or a file, and with `--json` also in a terminal, one line of JSON: the same, with all the checks
that counted, and whether the answer was saved.

## Rules

1. The answer is `ready`, `not ready` or `cannot tell`.
2. All facts are read twice. If the readings differ, everything is read once more from the
   start. If they still differ, the answer is `cannot tell`. A pull request with more than
   3,000 files or 250 commits gets `cannot tell` after one request: GitHub lists no more.
   A list that does not surely end within 100 pages is too large as well: `cannot tell`,
   with that reason.
   A list counts only when all of it was read. If GitHub names a later page that was not
   read, or lists one entry twice, a part may be missing: `cannot tell`.
   Files, commits, checks and workflows have a total that must fit. Reviews and statuses
   have none. So the page after their last one is asked for as well: in each reading when the
   last page is full (100 entries), otherwise in one of the two, which must agree. A page of theirs that is not full although another one
   follows, or that GitHub named but is empty, misses an entry: `cannot tell`. On
   2026-12-30, 33 real pages with a next one were all full.
   A time before 1970 is no real time, and neither is one with digits of another script:
   `cannot tell`. The same goes for a name with the character NUL, which cannot be saved.
3. Doubt wins over a blocker: if any fact is doubtful, the answer is `cannot tell`, even
   when a check has failed. So a draft without any checks also gets `cannot tell`.
   If the doubt is only about checks, workflows, statuses or reviews, it is still certain that the pull
   request is closed or a draft. The text in a terminal and the report then say so beside the doubt. The
   answer, its reasons and the JSON stay the same.
   The same two texts call a closed pull request merged when it was. The JSON says closed.
4. Blockers are: closed, draft, changes requested on the current commit, or a check or
   status that is missing, running or failed.
5. Without named requirements, everything that reported on the current commit must have
   passed; `neutral` and `skipped` count as passed. With `--require-check` or
   `--require-status`, only the named ones count.
   If several checks from the same GitHub app share one name, all of them must have
   passed. If the newest passed and an older one did not, the answer is `cannot tell`:
   GitHub does not say whether the newer one replaces it. In 70 real pull requests, 18 had
   shared names and none was in this situation.
   GitHub ignores the case of a status name, but how it does so is only known for A to Z.
   So names that differ in anything else are different statuses, and none hides another.
   If a status similar to a named one (`PRÜFUNG` beside `prüfung`) has another state, or is
   the only one of the two that reported, the answer is `cannot tell`. If both are named,
   each of them must have passed, as when nothing is named.
   A workflow on GitHub that never started a job shows no check, so the state of each
   workflow counts too. Not finished, waiting for approval, and failed before its first
   check are `not ready`. Cancelled or not passed, while no check shows it, is `cannot tell`,
   because GitHub does not say whether another run replaced it. Empty entries of other apps do not count:
   many stay on every commit forever.
   If nothing is named and nothing reported, the answer is `cannot tell`: no failure is
   not the same as a pass.
6. A review that is only a comment never counts, also when GitHub does not name its
   commit, its time or its writer, as for a deleted account. Any other sent review without
   a commit gives `cannot tell`, and so does any other review without a writer.
   A dismissed review no longer counts for its reviewer. When a reviewer's last review was
   dismissed, that reviewer no longer counts at all, also when an older request for changes
   was never dismissed. GitHub does the same: in 12 public pull requests looked at on
   2026-12-29 it left such a reviewer out every time.
   GitHub's times show whole seconds. If the last thing a reviewer sent is an objection and
   an approval or a dismissed review in the same second, their order is not known:
   `cannot tell`.
7. An answer is saved together with the facts and rules it came from. A failed reading is
   not saved.
   Only facts that are certainly newer take the place of saved ones; if the order is not
   clear, the answer is `cannot tell`. A waiting check that starts and gets its real start
   time from GitHub is newer. So is a reading that shows one more review, also when that
   review was sent in the same second as a saved one, and a check, a status or a review with
   a real time in place of a time before 1970 that an older version saved.
   Another base branch can change the files and commits while the newest commit stays. GitHub
   gives these lists no time, so they are newer only when the pull request itself has a newer
   `updated_at`. With an equal or an older one the answer is `cannot tell`, also when only
   the commit of the base branch moved on.
   With a token, GitHub also shows the review that its owner has not sent yet. It does not
   count, even without a commit, and starting, changing or deleting it does not change the
   answer. Once sent, it counts like any other. Checks that run at the same moment each
   keep their answer.
   A comment can come, go and return, with or without its time, and changes no answer. Any
   other review that is gone, or that shows up later than a newer one, gives `cannot tell`.
8. Exit code 0 means an answer was reached and saved, 2 means wrong arguments, and 1 is any
   other failure. The signal SIGTERM ends it with 143. The same requirement given twice counts once. `.` and `..` are not names
   of an owner or a repository, so they are wrong arguments.
9. When a request limit of GitHub is reached, the output says when to try again: after the
   wait that GitHub names, or when the hourly limit starts anew. If both are reached, the
   later time counts. If GitHub only says that its short limit is reached, no time is told.
   The wait is also told when the rest of that answer is damaged or cut off.
10. The database, its tables and the report file are tried before the first GitHub request,
    so a wrong setting does not use up requests. If the check stops without an
    answer, by hand or by the signal SIGTERM, the report says so. From the moment an answer is
    saved, such a stop waits until the answer and the whole report are written. A second stop
    ends the command at once, wherever it is, so the answer may be untold and the report cut off.
11. Text from GitHub, such as the name of a check, cannot steer the terminal, and it cannot start a line
    of its own. What a terminal cannot show becomes a replacement character, and a long name is cut.
12. Some facts change no answer, but a person should hear them. If one is certain, the text in a terminal
    and the report say it after "Worth knowing": all checks that counted were skipped or neutral; somebody
    asked for changes on an older commit and has neither approved nor been dismissed since; GitHub reports
    a merge conflict. GitHub often does not know that yet, and then nothing is said. Checks that were
    skipped or neutral are counted apart from those that passed. The JSON has none of this.
13. If a request limit is reached and the files and commits alone need more requests than an hour allows
    without a token, the text and the report advise a token instead of a later time.
14. A time for a new try is shown in the time of the computer and in UTC, rounded up to a minute.

## Not included

Private repositories, signing in to GitHub, watching for changes, and knowing which
checks a repository requires. GitHub does not show that to anonymous readers.

## How we know it works

| Rules | Check |
| --- | --- |
| 1, 3 to 14 (7 also in `tests/contract/test_preparedness_properties.py`) | `tests/integration/postgres/test_check_public_pr.py`, `tests/unit/domain/test_preparedness.py` |
| 2 | `tests/contract/test_preparedness_properties.py`, and "a change during reading" in the first file |
| 5, 8 and 9, the faults of the first self-check | `tests/unit/test_first_self_check.py` |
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
| The same way, after the last fixes | 19, each from another project, the two renamed ones under their new names | 8 `ready`, 10 `not ready`, 1 `cannot tell` (nothing had reported); all agree with GitHub's own summary |
| Found on the way | `Kludex/starlette` 3842 | `cannot tell`, wrongly: a passed check ended one second before it started. In about 70 pull requests, 5 had such a check that was not skipped, always by exactly one second. Now accepted up to one second |
| The version before and after the change for workflows without checks | 8 open ones, each from another project | 4 answers changed, listed in [the finding](../findings.md); the other 4 stayed the same |

## Known gaps

A workflow without checks is not named in the answer. If it waits, failed to start or was
cancelled, it counts even when a newer run of the same workflow passed. Both gaps need one
more kind of request, because the list that Steward reads does not name the workflow.

With a database that is kept, deleting a workflow run on GitHub gives `cannot tell` until a
new commit or run arrives, because the facts then seem to go backwards.

If one check changes its state while a list of more than 100 checks is being read, so that
two pages contradict each other, the answer is `cannot tell` at once, without a second try.

Outside this command, for the later full service: rules that name no check at all ignore a
check that failed. The command avoids this by requiring everything that reported.

## Open questions

None for this release.
