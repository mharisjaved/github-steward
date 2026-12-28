# Cards

One card for each implementation. A card explains the work before it starts; the
[log](../implementation-log.md) says what happened.

| Card | What it brings | State |
| --- | --- | --- |
| [1](0001-check-a-pull-request.md) | One command answers: is this pull request ready to review? | On `main` |
| [2](0002-sign-in-fixes.md) | Sign-in and sign-out work in a real browser | On `main` |
| [3](0003-run-by-itself.md) | GitHub starts the check itself, free | On `main` |
| [4](0004-first-self-check.md) | Agents studied this project and found a wrong `ready` | On `main` |
| [5](0005-known-faults-and-proof.md) | 22 known faults, a proof check and a first score | On `main` |
| [6](0006-a-fair-score-to-beat.md) | A fair score that the agents have to beat | Draft |
| 7 | The reviewer and the prover | Not written |
| 8 | One answer for a whole release | Not written |
| 9 | The fixer, and repairs you can judge in a minute | Not written |
| 10 | The first real release goes through the check, with a version number | Not written |

Cards 1 to 5 were written afterwards, on 2026-12-29, so that the story is complete. The
foundation before them (July to September 2026) has no cards, only a line in the log.

Cards 7 to 10 follow [spec 0004](../specs/0004-check-a-release.md). Each is written when the one before it is
accepted, because its result can change the next one.

## Template

```markdown
# Card N: Name

State: Draft

## In one minute
What it is for, in one sentence. One example with before and after. One drawing.

- Easy to get wrong: the picture people wrongly have
- Hard to change later: the choice, and why

## One question
Asked before the build. The owner's answer. Without one the card waits.

## Built here
Numbered.

## Not here
What a reader might expect.

## Done when
Numbered. Each names a test, a command or a number.

## The yes covers
What may be done, and what it may cost.
```
