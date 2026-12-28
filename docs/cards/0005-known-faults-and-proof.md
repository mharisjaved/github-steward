# Card 5: Known faults and proof

State: On `main` since 2026-12-29. Written afterwards. [Spec 0004](../specs/0004-check-a-release.md), step A

## In one minute

An exam for fault finders. We took 22 faults that this project really had, and can hand out the
code as it was before each repair. A program marks the answers.

```mermaid
flowchart LR
    old[Old version with known faults] --> finder[Prompt or agents]
    finder -->|a test for each fault| proof[Proof check]
    proof -->|fails before the repair, passes after it| score([Score])
```

| | |
| --- | --- |
| Before | "The AI found a lot of bugs", and nobody can say whether that is good |
| After | "It found 4 of the 6 known ones, and every claim has a test". The owner has not confirmed the 4 yet |

- Easy to get wrong: the 22 faults are repaired. They are the exam, not a list of open work.
- Hard to change later: plain code gives the score, no AI does.

## What it showed

One plain prompt also found six faults nobody knew. All six were real and are repaired.
