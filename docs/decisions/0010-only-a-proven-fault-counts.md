# 10. AI agents find faults, and only a proven one counts

Status: Proposed, 2026-12-28. Adds to [decision 8](0008-llm-explains-never-decides.md), which
stays. The design is a draft in [spec 0004](../specs/0004-check-a-release.md).

## Situation

Steward judges what GitHub reports. It cannot see a fault that no test covers. AI agents can
read the code and find such faults, but they also report faults that are not there, and the
same question can get two answers.

## Decision

Agents may look, test and suggest. Their word never changes an answer. What can change it is a
test that plain code has run itself and that failed for the reason given. Then the fixed rules
say `not ready`. A missing or unfinished search gives `cannot tell`, never `ready`.

## Alternatives

| Option | Why not |
| --- | --- |
| An agent gives the verdict | The same code could get two answers, and nobody could check why |
| Count every suspicion | In one study, asking for a runnable proof removed 82 of 96 and 92 of 96 false reports ([AnyPoC](https://arxiv.org/html/2604.11950)) |
| Show findings, never block | Simple, but a proven fault could reach `main` unnoticed |
| Many agents | On average 2.8 points more faults at 3.7 times the cost in one test ([CRBugBench](https://arxiv.org/pdf/2610.13668)). More agents only if our own numbers ask for it |

## What it costs

In that study a proof roughly doubled the cost, and about a third of the real faults got no
valid proof. Those are shown and do not block, so a real fault can still pass. A search also
uses far more than Steward's own rules, which use no AI: the first one took about 640,000
tokens.
