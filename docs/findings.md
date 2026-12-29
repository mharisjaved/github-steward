# Findings: the first self-check

2026-12-26, on `dev` at `cbe13fa`. The most serious result: Steward could answer `ready` for
a pull request whose tests had never run.

## How it was done

Steward has no agents of its own yet. This was a trial of the planned ones, started by hand
in Claude Code on separate copies of the code. Nobody told the agents where to look for
faults or that there were any.

| Step | Who | Result |
| --- | --- | --- |
| Look for faults | Agent 1 | 5 suspicions |
| Look for better design | Agent 2 | 5 suggestions, not part of this page |
| Try to disprove each suspicion by running code | Agent 3 | 12 failing tests, 8 passing control tests |
| Look at real pull requests | Main agent, through GitHub's API | The worst one happens in practice |
| Fix, with the tests kept | Main agent | See below |
| Go for the work | The owner | |

The three agents used about 640,000 tokens and three to four minutes each.

## The main fault

GitHub shows a check only after a workflow has started a job. A workflow that waits for
approval, or fails before its first job, shows none. Steward looked at the checks that were
there, saw that all had passed, and said `ready`. It had even received the missing fact: it
read the list of workflows only to count them.

The same eight open pull requests, judged by the version before and the final version:

| Pull request | Before | After | What GitHub shows |
| --- | --- | --- | --- |
| `sveltejs/svelte` 20060 | `ready` | `not ready` | The main test workflow waits for approval and never ran |
| `vitejs/vite` 24625 | `ready` | `not ready` | The same, with three more workflows |
| `cli/cli` 15252 | `ready` | `not ready` | Tests passed. A helper workflow that sorts pull requests fails to start |
| `pydantic/pydantic` 14566 | `ready` | `cannot tell` | Tests passed. One run of a small helper workflow was cancelled |
| `fastapi/fastapi` 16348 | `not ready` | `not ready` | One more reason is now shown |
| `numpy/numpy` 33848 | `not ready` | `not ready` | One more reason is now shown |
| `django/django` 22548 | `not ready` | `not ready` | No such workflow |
| `pandas-dev/pandas` 73244 | `ready` | `ready` | No such workflow |

The first two were plainly wrong before. The next two are a matter of strictness: a person
may not care about a helper workflow. On the command line, naming the checks that matter with
`--require-check` leaves such workflows out. The run on GitHub cannot do that yet.

How common it is: of 248 merged pull requests in 24 projects, 14 had such a workflow. This
counts the pattern only; Steward was not run on them.

One trap on the way: other apps leave empty entries that wait forever. Blocking on those
would have stopped `ready` in many projects, so only GitHub's own workflows count.

## What the review of the fix found

A fourth agent, which had not written the fix, reviewed it. It found that a pull request
judged by the old version would have been stuck on `cannot tell` after the update, and that
two more kinds of workflow could still look fine: one between two of its jobs, and one that
did not pass while a check shown with it did. Now the state of every workflow on GitHub is
saved, and all three have a test. Neither kind was seen among 940 real workflows with checks.

## The other four

| Fault | Now |
| --- | --- |
| A commit pushed while Steward reads could give `cannot tell` instead of "newer commit". Only when the second try failed too | Fixed |
| With GitHub's short limit, the time to try again was missing or up to an hour too late | Fixed |
| The same requirement given twice ended in an error after 17 requests; `--pull 0` gave the wrong exit code; missing tables were noticed only after all requests | Fixed |
| Steward may count its own running job when the pull request comes *from* the default branch | Not fixed. A known gap in [spec 0003](specs/0003-run-by-itself.md), because how GitHub behaves here was not checked |

## Check it yourself

`tests/unit/test_first_self_check.py` goes through the real command, with only the network
and the database replaced. More tests are in `tests/unit/test_action_files.py` and
`tests/integration/postgres/test_check_public_pr.py`.

The tables, the 248 pull requests and the token count were written down on the day. Pull
requests move on, so running it again will give other answers.

## What this does not show

- How many faults the agents missed. That needs a test set of known faults. It was built
  afterwards ([spec 0004](specs/0004-check-a-release.md)).
- That the rest is free of faults. Sign-in, webhooks, the worker and the database code were
  not studied.
- That it works without a person. A person started it, and an agent of the same kind wrote
  part of the code it studied.
