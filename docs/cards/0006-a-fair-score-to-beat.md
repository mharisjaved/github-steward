# Card 6: A fair score to beat

State: Draft, waits for the owner. [Spec 0004](../specs/0004-check-a-release.md), step A

## In one minute

Three agents cost more than one prompt. They have to earn it. This card measures how good one
plain prompt already is, on all 22 known faults and not only on 6.

| | |
| --- | --- |
| Before | "4 of 6", from one version of the code. The other seven are not measured |
| After | "N of 22", with the cost of each run. A first measurement of what the agents have to beat |

```mermaid
flowchart LR
    v[8 old versions, 22 known faults] --> p[The same plain prompt on each]
    p --> s([N of 22: the score to beat])
    s -.->|card 7| a[Three agents get the same exam]
    classDef later stroke-dasharray: 5 5
    class a later
```

- Easy to get wrong: one run is not the last word. The next run can find other faults, so card 7
  repeats the exam before it compares.
- Hard to change later: the prompt and the model. If one of them changes after this, old and new
  scores cannot be compared.

## One question

"The plain prompt finds 20 of 22. What would you do with the three agents, and
why?" The card waits for the answer.

## Built here

1. One run of the plain prompt on each of the seven other versions, 16 known faults.
2. A table with the model, score, tokens and time of each run. The score program does not record
   the last two, so they are written down by hand.
3. Each proposed match between a finding and a known fault shown to the owner, also the four
   from the first run. The program only says which repair makes a finding go away, and one repair
   can belong to several known faults.
4. New findings that match nothing: kept in the folder `.steward/`, which Git ignores, and tested
   on today's `dev`. Public pages give only their number until they are repaired. The owner is told
   of a security fault at once.

## Not here

Any agent, any change to the prompt, a second and third run, and repairs.

## Done when

1. `python -m release_check score` has run on the answers for all eight versions.
2. The owner has confirmed or refused every match. N counts different known faults, not findings.
3. Spec 0004 has the table with model, score, tokens and time for each version.
4. Every new finding has a result: still there, already gone, or not a fault.
5. The pass mark for card 7 is agreed with N in view. "At least 3 more" cannot work above 19.

## The yes covers

Seven runs on the owner's Claude plan. The only run so far used about 269,000 tokens, so expect
at most about 1.9 million: that run was on the version with the largest change. The runs go one
at a time and stop at the limit that the owner names with the yes. It is not set yet. Nothing is pushed to `main`.
