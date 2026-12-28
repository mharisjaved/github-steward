# 0004: Check a release with three agents

Status: Agreed, 2026-12-28. Step A is being built in `release_check/`: the known
faults, the proof check and a first score. No agent of the design exists yet. It was tried once
by hand ([findings 0001](../findings/0001-first-self-check.md)).

## Why

"The agents should find the bugs, not a person. I approve everything before it reaches
`main`, and that should take very little time."

Today Steward asks what GitHub says about a change: did the tests run and pass? It never
reads the code. A fault that no test covers passes straight through.

## What the user sees

One answer for everything on `dev` that is not on `main`. The faults are those of the first
self-check, the layout is made up:

> **Release `cbe13fa`: not ready**
> - 3 proven faults are open
>
> Also seen, not counted: 2 without a written rule.

And one card for each repair:

> **Steward says `ready` when a check never started**
>
> | | |
> | --- | --- |
> | Example | All checks passed, but the main test workflow waits for approval |
> | Before | `ready` |
> | After | `not ready` |
> | Should do | "Blockers are: [...] a check or status that is missing, running or failed" (spec 0001) |
> | Proof | New test: fails before, passes after. All other tests pass |
> | Touches | 8 files of the program. Changes how Steward judges: read slowly |
> | Not checked | Pull requests from a fork |
>
> Approve, or refuse with a reason.

## Rules

**Before any agent starts**

1. One exact commit of `dev` is judged against one exact commit of `main`, through an open pull
   request that a person asked for. If `main` moves, or `dev` moves by anything but an approved
   repair, the check starts again.
2. Steward's own answer for that pull request comes first. If it is not `ready`, it is the
   answer. Then the existing tests run in a fresh copy, with the database. If they do not pass
   there, the answer is `cannot tell`.

**The agents**

3. The **reviewer** reads the change and the code that uses it. It returns the changed files it
   read, at most ten suspicions, and whether it had more. A suspicion has a place, what goes
   wrong, and the written rule it breaks.
4. The **prover** gets one suspicion at a time. It writes a test that fails because of the
   fault, and a control test that passes. If the fault is a crash, the test catches it and
   compares.
5. A fault is **proven** when plain code has run both tests twice in a fresh copy and each time
   the first failed at its comparison and the control passed. It must name a sentence that
   stands in a spec, a decision or the README.
6. "Could not be shown" and "no written rule" are listed and never counted. In the second case
   the owner decides what is right.
7. The **fixer** makes the smallest change for one proven fault, on its own branch. Plain code
   refuses it if it changes or removes an existing test case, the prover's two tests, a spec, a
   decision, a workflow file or the release check. A change to how Steward judges, or to
   sign-in, is marked "read slowly".

**The answer**, given by plain code. Proven faults are listed under every answer.

8. `cannot tell`: a step did not finish, also after a second try. That includes a changed file
   nobody read, more than ten suspicions, a control that does not pass, an agent that stopped
   early, and findings that are missing, damaged or about other commits.
9. `not ready`: every step finished, and a proven fault is open.
10. `ready`: every step finished, and none is open. It says how many suspicions were studied,
    and that no proven fault does not mean no fault.
11. A fault is open until both its tests pass twice on `dev`, or the owner sets it aside with a
    reason, which stays visible. It makes no difference whether the fault is new or already on
    `main` (owner, 2026-12-28): the first self-check found a wrong `ready` that was on both. Proofs and reasons are kept in a folder that Git ignores. They
    survive a new start, and the reviewer gets the list so that it does not report them again.

**The owner decides**

12. Plain code fills in Before, After, Proof and Touches. The example is the prover's test. The
    agent writes only the title, "Should do" and "Not checked". At most three cards at a time.
13. The owner approves each repair before `dev`, and the release before `main`. After a repair,
    rule 2 and all proofs run again, and a new reviewer reads only the repair. After two such
    rounds no new search starts: the owner sets aside what is left, or the release waits.
14. Agents work on copies of this repository only and change nothing on GitHub. A fault that
    touches security is told to the owner and not published before it is fixed.

## Not included

Starting by itself, writing to GitHub, ideas for design or research, learning from refused
cards, and other projects. The first two need a login of the agents' own.

## In what order

Each step is useful alone, so work can stop after any of them. The first version is started
by hand on the owner's computer.

| Step | What | Done when |
| --- | --- | --- |
| A | Known faults, rule 5 as code, and a score | One plain prompt, which also has to deliver both tests, has a score |
| B | Reviewer, prover and the answer. Reports only | It does better than the plain prompt |
| C | Fixer and cards | The owner can decide on a small repair in about a minute |

## How we know it works

The known faults are this project's own past fixes. The agents get the version before a fix,
without history, and the broken rule if no document had it yet. A fault counts as found when the
prover's test fails before the fix and passes after it, and a person confirms once that it is
the same fault.

The set has 22 known faults in 8 versions (`release_check/known/faults.toml`). Each version is
the state after a feature and before its fixes. On 2026-12-28 the project's own test of every
fault failed before its fix and passed after it. `python -m release_check check` repeats this.

First score, one run of the plain prompt on the version `web-pages`, which has 6 known faults:

| | Number |
| --- | --- |
| Reported, the most that was allowed | 10 |
| Test fails as claimed | 10 |
| Also names a written rule, so it counts | 8 |
| Of these, gone after the fix of a known fault | 4 of 6 known |
| Not found | 2: logins hold up webhooks, the audit table can be emptied |

The owner has not confirmed the 4 matches yet. One run says little, because the next one can
differ. The other 6 findings match no known fix. All 6 were real: nobody had noticed them, and
they are repaired. A database outside UTC made pull requests "not found", a database outage looked
like a sign-out, company accounts could not sign in, a failed refresh was not shown, damaged data
was "not found", and the operator command did not name a missing setting.

| Rules | Check | Pass mark |
| --- | --- | --- |
| 1, 2, 5 to 13 | Tests without any agent, with made-up findings | All pass |
| 3 to 5 | Known faults found, three runs each, against the plain prompt | Proposed: at least 3 more. Decided after [card 6](../cards/0006-a-fair-score-to-beat.md) |
| 5 | "Proven" faults that the owner rejects | Proposed: at most 1 in 5 |
| All together | One real release of this project | Written down here, also what was missed |

If step B does not beat the plain prompt, the prompt stays and the agents go.

## Known limits

- The set is small, and 9 of the 22 faults come from the first self-check. Only a large difference
  can be seen. Faults that nobody has found yet are not in it.
- A test can prove the agent's own guess. Plain code checks that the named sentence exists, not
  that it fits. That is the owner's part on the card.
- On the owner's computer rule 14 is an instruction, not a lock: the owner's own GitHub login is
  there too.
- Steward's output does not name the `main` commit yet. Rule 1 needs it.
