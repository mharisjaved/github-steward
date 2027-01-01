# 0004: Check a release

Status: Done by hand on 2026-12-30 for versions [0.1.0](../releases/0.1.0.md) and
[0.1.1](../releases/0.1.1.md) ([the results](#the-first-real-release)).
`release_check/` holds the prompt, the known faults, the proof
check and the score. Everything else is done by a person and an AI session that follow the order below.
No program gives the answer for a release yet, and no agent repairs by itself. The plan was three
agents. Two were tried and taken out, because one plain prompt did as well
([the comparison](#the-reviewer-and-the-prover)). The idea was first tried by hand
([the findings](../findings.md)).

## Why

"The agents should find the bugs, not a person. I approve everything before it reaches
`main`, and that should take very little time."

Today Steward asks what GitHub says about a change: did the tests run and pass? It never
reads the code. A fault that no test covers passes straight through.

## What the user sees

Today: one page for each version, such as [0.1.0](../releases/0.1.0.md).

Planned, not built: one answer for everything on `dev` that is not on `main`. The faults are those of the
first self-check, the layout is made up:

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

## The order

1. One prompt searches the change from `main` to one exact commit.
2. Plain code proves or refuses each finding.
3. New proven faults in the command in use are repaired, each with a test that fails first. An agent that
   did not write the repairs reviews them.
4. The owner decides about every open fault, in groups: repair, or set aside with a reason.
5. All tests run, and the page for the version is written.
6. The pull request to `main` is opened. Steward's own answer for it must be `ready`.
7. The owner gives the go for `main` and the version.

The pull request comes last, because it also carries the repairs and the page.

## Rules

Rules 7, 10 and 12 describe the planned program, and so does the word "program" in the others. By hand,
the owner decides where the program would answer.

**Before the search starts**

1. One exact commit is judged against one exact commit of `main`. If `main` moves, or the change moves by
   anything but an approved repair or a document, the check starts again.
2. The existing tests run with the database. If they do not pass, the answer is `cannot tell`. The same
   holds if Steward's own answer for the pull request is not `ready`.

**The search**

3. The **prompt** reads the change and the code that uses it. It returns the changed files it read, at
   most ten findings, and whether it had more. A finding has a place, what goes wrong, and the written
   rule it breaks.
4. For each finding it writes a test that fails because of the fault, and a control test that passes. If
   the fault is a crash, the test catches it and compares.
5. A fault is **proven** when plain code has run both tests twice in a fresh copy and each time
   the first failed at its comparison and the control passed. It must name a sentence that
   stands in a spec, a decision, the README or the common list `release_check/known/RULES.md`.
6. "Could not be shown" and "no written rule" are listed and never counted. In the second case
   the owner decides what is right.
7. The **fixer** makes the smallest change for one proven fault, on its own branch. Plain code
   refuses it if it changes or removes an existing test case, the two tests of the finding, a spec, a
   decision, a workflow file or the release check. A change to how Steward judges, or to
   sign-in, is marked "read slowly".

**The answer**. Proven faults are listed under every answer.

8. `cannot tell`: a step did not finish, also after a second try. That includes a changed file
   nobody read, more than ten findings, a control that does not pass, an agent that stopped
   early, and findings that are missing, damaged or about other commits.
9. `not ready`: every step finished, and a proven fault is open.
10. `ready`: every step finished, and none is open. It says how many findings were studied,
    and that no proven fault does not mean no fault.
11. A fault is open until both its tests pass twice on `dev`, or the owner sets it aside with a
    reason. The public page gives the number and the reason, and says what the fault is only once it is
    repaired. It makes no difference whether the fault is new or already on
    `main` (owner, 2026-12-28): the first self-check found a wrong `ready` that was on both. Proofs and reasons are kept in a folder that Git ignores. They
    survive a new start. The prompt does not get the list; plain comparison afterwards sorts out what was
    already known.

**The owner decides**

12. Plain code fills in Before, After, Proof and Touches. The example is the test of the finding. The
    agent writes only the title, "Should do" and "Not checked". At most three cards at a time.
13. The owner approves each repair before `dev`, and the release before `main`. After a repair,
    rule 2 and all proofs run again, and a new reviewer reads only the repair. After two such
    rounds no new search starts: the owner sets aside what is left, or the release waits.
14. Agents work on copies of this repository only and change nothing on GitHub. A fault that
    touches security is told to the owner and not published before it is fixed.

## Not included

Starting by itself, writing to GitHub, ideas for design or research, learning from refused
cards, and other projects. The first two need a login of the agents' own.

## How it was built

Each step is useful alone, so work can stop after any of them. The first version is started
by hand on the owner's computer.

| Step | What | Done when |
| --- | --- | --- |
| A | Known faults, rule 5 as code, and a score | One plain prompt, which also has to deliver both tests, has a score |
| B | Reviewer, prover and the answer. Reports only | It does better than the plain prompt. It did not, so it was taken out |
| C | Fixer and cards | Not started. The owner can decide on a small repair in about a minute |

## How we know it works

The known faults are this project's own past fixes. The agents get the version before a fix,
without history, and the common list of rules, because not every document had them yet. A fault counts as found when the
test of the finding fails before the fix and passes after it, and a person confirms once that it is
the same fault.

The set has 22 known faults in 8 versions (`release_check/known/faults.toml`). Each version is
the state after a feature and before its fixes. On 2026-12-28 the project's own test of every
fault failed before its fix and passed after it. `python -m release_check check --work FOLDER` repeats this.
The tests of a version run with the packages that this version names, because some of the faults are in parts
that were [taken out](../decisions/0011-only-what-a-command-starts.md) later.

The score to beat is **11 of 22**: one plain prompt (`release_check/prompts/plain.md`), one run
for each version, on 2026-12-28 and 29, with the model Claude Opus 5.6 at high effort.

| Version | Known faults | Found | Reported | Tokens | Tokens for each fault found | Minutes |
| --- | --- | --- | --- | --- | --- | --- |
| `foundation` | 2 | 1 | 7 | 138,144 | 138,144 | 2.4 |
| `local-processing` | 1 | 0 | 6 | 186,821 | none found | 3.5 |
| `public-reading` | 2 | 0 | 10 | 155,518 | none found | 4.3 |
| `token-broker` | 1 | 0 | 10 | 239,506 | none found | 4.8 |
| `worker` | 1 | 0 | 10 | 290,792 | none found | 6.2 |
| `web-pages` | 6 | 4 | 10 | 269,414 | 67,354 | 14.1 |
| `public-check` | 6 | 5 | 10 | 302,545 | 60,509 | 7.0 |
| `first-repair` | 3 | 1 | 5 | 220,942 | 220,942 | 3.1 |
| **All** | **22** | **11** | **68** | **1,803,682** | **163,971** | **45.4** |

- The owner confirmed these 11 and refused five more that the program proposed. They are other
  faults, repaired in the same change as a known one.
- In `first-repair` the prompt also described a second known fault. Its test was too narrow and
  still failed after the repair, so by the rule above it does not count.
- It is one run for each version, and the next run can find others. All faults come from this
  project only, so the number says nothing about other projects.
- The run on `web-pages` came first and also had old work notes in its folder, among them a
  specification. The other seven did not. The 4 faults it found break rules that all runs had.
- For five reports, on `foundation` and `public-reading`, the program could not try the repair,
  because their control tests do not run on the repaired version. By what they describe, none is a
  known fault.
- Ten reports were the most allowed. Five versions reached that and had more to say.
- Tokens are the number Claude Code gives for a run: the length of the conversation at its end.

The tests of all 68 reports failed as claimed, and 66 also name a written rule. 57 reports are not
a counted match. Tried on `dev` on 2026-12-29, 38 of them are still there, 17 are gone and 2 are not
faults. One of these 2 is a decision. In the other, about dismissed reviews, Steward does what
GitHub does: in 12 real pull requests GitHub ignored the older request for changes too. The 17 include
the one with the test that is too narrow. For 7 of the 38 the set-up of the test was first adapted to
today's code. Some of the 38 describe the same weakness in two places. They are not described here
before they are repaired.

The 6 on `web-pages` were real, and are repaired: nobody had noticed them. A database outside UTC
made pull requests "not found", a database outage looked like a sign-out, company accounts could not
sign in, a failed refresh was not shown, damaged data was "not found", and the operator command did
not name a missing setting.

### The reviewer and the prover

One run for each version on 2026-12-29, with the same model and effort as the prompt. The instructions
were written before their author opened the known faults, and were not changed after that. "Shown" are
the suspicions whose test failed as claimed. The prompt's column "Reported" is the nearest to it.

| Version | Known faults | Found | Suspicions | Shown | Tokens | Tokens for each fault found | Minutes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `foundation` | 2 | 1 | 9 | 6 | 935,930 | 935,930 | 6.9 |
| `local-processing` | 1 | 0 | 10 | 8 | 1,170,923 | none found | 12.9 |
| `public-reading` | 2 | 0 | 10 | 9 | 1,111,284 | none found | 12.4 |
| `token-broker` | 1 | 0 | 10 | 10 | 1,399,198 | none found | 19.1 |
| `worker` | 1 | 0 | 10 | 10 | 1,706,345 | none found | 43.7 |
| `web-pages` | 6 | 3 | 10 | 10 | 1,370,280 | 456,760 | 14.6 |
| `public-check` | 6 | 5 | 10 | 10 | 1,366,484 | 273,297 | 16.0 |
| `first-repair` | 3 | 1 | 8 | 8 | 1,096,303 | 1,096,303 | 12.5 |
| **All** | **22** | **10** | **77** | **71** | **10,156,747** | **1,015,675** | **138.1** |

- **10 of 22, one fewer than the prompt.** Below 14 the owner had agreed to stop, because an average
  of 16 was then very unlikely. So there were no more runs, and the agents go (owner, 2026-12-29).
- Tokens and minutes add up the reviewer and all its provers. The provers of a version worked side by
  side: from the start of the reviewer to the last prover it took 2.4 to 16.0 minutes for a version.
- The owner decided on each match. A report that describes a known fault, but whose test does not pass
  after the repair, does not count, as with the prompt. A report on `worker` that the prompt also had
  was judged the same way for both: another fault, repaired in the same change.
- One known fault was suspected and then lost, because the prover could not show it.
- By rule 8 all eight versions would get `cannot tell`: each had a changed file that nobody read or
  more than ten suspicions.
- For 11 of the 71 the program could not try the repair, because their control tests do not pass on the
  repaired version.
- Of the 71 shown, 65 also name a written rule. On `dev` 36 of the 71 still fail and 35 no longer do.
  Eleven of the 36 were not on our list before. For 5 of the 36 and 4 of the 35 that comes from the
  earlier try of the same fault, not from the new test. They are not described here before they are
  repaired.

What this run cannot say: whether the agents are better or worse than the prompt. It is one run of
each side, and the next can find others. It also says nothing about other instructions, another
model, or other projects.

The code and the two instructions are in the Git history, in `ca311d0` and `b8e397b`.

### The first real release

Version 0.1.0, from `main` at `07b98ce` to `342f235`, on 2026-12-30. The same prompt, model and effort as in
the exam, one run, about six minutes.

| | Number |
| --- | --- |
| Reported | 10 |
| Proven by plain code, with a written rule | 10 |
| Already on our list | 3 |
| New, in the command in use | 5, all repaired |
| New, in parts that no command reaches | 2, set aside |

- **By rule 8 the answer of a program would be `cannot tell`.** The prompt had more than ten to report, and
  it saw two changed files only as a change, not whole. The owner knew this and decided by hand. In the
  exam too, most versions reached ten.
- What it missed: the review of the repairs found three more faults in the command in use. They are older
  than the repairs, and the search had not reported them.
- The review also found a mistake in one of the repairs, which is repaired.
- 45 proven faults are open and were set aside by the owner, in four groups with a reason for each
  ([the page](../releases/0.1.0.md)).

### The second release

Version 0.1.1, from `main` at `5062ac0` to `3aa6403`, on 2026-12-30. The same prompt, model and effort, one run,
about eleven minutes.

| | Number |
| --- | --- |
| Reported | 2, and it had no more |
| Proven by plain code, with a written rule | 2, both new |
| Can give a wrong `ready` | 0 |

It read every changed program file whole, and seven changed test files only as a change.

### Pass marks

| Rules | Check | Pass mark |
| --- | --- | --- |
| 1, 2, 5 to 13 | Tests without any agent, with made-up findings | All pass |
| 3 to 5 | Known faults found, three runs of each side, against the plain prompt | On average at least 5 more of the 22 (owner, 2026-12-29). Not reached: stopped after one run |
| 5 | "Proven" faults that the owner rejects | Proposed: at most 1 in 5 |
| All together | One real release of this project | Written down above, also what was missed |

If step B does not beat the plain prompt, the prompt stays and the agents go. That is what happened.

## Known limits

- The set is small, and 9 of the 22 faults come from the first self-check. Only a large difference
  can be seen. Faults that nobody has found yet are not in it.
- A test can prove the agent's own guess. Plain code checks that the named sentence exists, not
  that it fits. That is the owner's part on the card.
- On the owner's computer rule 14 is an instruction, not a lock: the owner's own GitHub login is
  there too.
- Steward's output does not name the `main` commit yet. Rule 1 needs it.
