# Implementation log

What was really built, newest entry first. The [cards](cards/README.md) say what it is for. An
entry is written when a card reaches `dev` and is not changed later, except for its state.

## Increments

| Card | Content | State | Merged |
| --- | --- | --- | --- |
| 5 | Known faults, proof check, first score, and the repairs that followed | On `main` | `e0f8625`, `e76198b`, `9058900`, then `07b98ce` |
| 4 | First self-check and its repairs | On `main` | `acaed3f`, then `d22f4d0` |
| 3 | Run by itself on GitHub | On `main` | `b97557d`, `cbe13fa`, then `b20a17c` |
| 2 | Sign-in fixes | On `main` | `cb847c6`, then `7773aec` |
| 1 | Check one public pull request | On `main` | `cf1d5a1` and later, then `7773aec` |
| none | Foundation: records, rules, reading GitHub, webhooks, worker, sign-in (July to September 2026) | On `main` | up to `a0d6ec2` |

## Open concerns

| # | Concern | Look at it in |
| --- | --- | --- |
| 1 | The owner has not confirmed the four matches of the first score | Card 6 |
| 2 | Each score comes from one run, and the next can differ | Card 7 |
| 3 | Agents run under the owner's GitHub login, so "change nothing on GitHub" is only an instruction | Before agents start by themselves |
| 4 | Steward's output does not name the `main` commit | Card 8 |
| 5 | The lock on `main` was never tried with a push that should be refused | Card 10 |
| 6 | No version number yet | Card 10 |

## Lessons

- Run the tests exactly as GitHub runs them. Another way of starting them hid a failure until
  after a merge into `dev` (card 5).
- Made-up test data hides faults that real answers show (card 1).
- All tests passing and "no fault" are different things (card 4).
- The fresh reviews of cards 4 and 5 both found real faults. Keep them.

## Card 5: Known faults and proof, 2026-12-28 and 29

- **Built:** 22 known faults in 8 versions, a program that proves a fault by running tests, a
  score, and one plain prompt as the first candidate.
- **Result:** 4 of 6 known faults found on one version, 8 of 10 reports counted, about 269,000
  tokens. The matches are not confirmed by the owner.
- **Different from the plan:** the prompt also found six unknown faults. The owner had them
  repaired at once. Two more faults were found and repaired on the way.
- **Review:** seven faults in the proof check itself, all repaired. The repairs have tests but
  were not reviewed again.
- **Run:** all tests with GitHub's commands, 2,364 passed. GitHub's own checks passed. Steward
  answered `ready` for the merge into `main`.
- **Not checked:** the other seven versions.

## Card 4: The first self-check, 2026-12-26 to 28

- **Built:** three agents, started by hand, looked for faults, looked at the design, and tried to
  disprove each suspicion. Four of five suspicions were real and are repaired.
- **Result:** the wrong `ready` is gone. Four of eight real pull requests got another answer.
- **Review:** it found that one passed check could still hide a workflow that did not pass.
  Repaired.
- **Not checked:** the agents did not study every part of the code. The list, and one suspicion
  written down as a known gap, are in [findings 0001](findings/0001-first-self-check.md).

## Card 3: Run by itself, 2026-12-26

- **Built:** a workflow that starts Steward when tests finish and shows the answer.
- **Run:** tried on GitHub in a separate test repository, which was then made private.
- **Not checked:** a pull request from a fork, and use by anybody outside this project.

## Card 2: Sign-in fixes, 2026-12-26

- **Built:** repairs for six faults that an AI agent found by reading the September code.
- **Not checked:** Firefox, Safari, a real GitHub login, a public server.

## Card 1: Check one public pull request, 2026-12-26

- **Built:** the command `check-public-pr`, a local database, automatic checks and a README.
- **Result:** first correct real answers, `ready` and `not ready`, on two public projects.
- **Different from the plan:** real GitHub data showed five faults, all repaired.
- **Not checked:** use by anybody outside this project.
