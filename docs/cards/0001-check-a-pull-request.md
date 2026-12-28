# Card 1: Check one pull request

State: On `main` since 2026-12-26. Written afterwards. [Spec 0001](../specs/0001-check-public-pr.md)

## In one minute

One command tells you whether a pull request is worth opening now, and if not, why not.

| | |
| --- | --- |
| Before | You open the pull request and look for failed checks and objections yourself |
| After | `not ready`: a required check did not pass, a reviewer asked for changes |

```mermaid
flowchart LR
    you([You]) -->|one command| read[Read the facts twice]
    read -->|both readings match| rule[Fixed rules]
    rule --> answer([ready, not ready, cannot tell])
```

- Easy to get wrong: `ready` means ready to be looked at. It does not mean the code is good.
- Hard to change later: doubt always gives `cannot tell`, also when a check has failed.

## What it showed

Real answers from GitHub had five shapes that the made-up test data did not have. Before that
was repaired, no real pull request that changed a file could be judged.
