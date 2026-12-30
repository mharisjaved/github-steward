# Architecture

One sentence: Steward reads the facts about a pull request twice, lets fixed rules judge
them, and saves the facts together with the answer.

This page is the system in pictures. To read the code itself, take the
[walk through the code](code-walk.md): the words, one check in eight stops, and what to skip.

## 1. The whole picture

**What runs today.** You start a check by hand.

```mermaid
flowchart TD
    dev([Developer]) -->|runs a command| reader[Evidence reader]
    reader -->|reads twice| gh[(GitHub)]
    reader -->|matching facts| rule[Decision rule]
    rule -->|saves facts and answer| db[(PostgreSQL)]
    rule -->|ready, not ready, cannot tell| dev
```

**The same command, started by GitHub.** Tried there in a test repository. Everything in the box
is thrown away after the run, except the answer.

```mermaid
flowchart TD
    pr([Pull request]) -->|tests finish| gh[GitHub starts a run]
    subgraph run [One run on a computer of GitHub]
        cmd[The same command] -->|saves| db[(Throwaway PostgreSQL)]
    end
    gh --> cmd
    cmd -->|reads twice, with the key of the run| api[(GitHub)]
    cmd -->|answer and reasons| page([Page of the run])
```

[Why this way?](decisions/0009-run-on-githubs-computers.md)

**What is written and tested, but not started by anything yet.** GitHub starts a check by
reporting a change. The reader and the rule are the same ones.

```mermaid
flowchart TD
    gh[(GitHub)] -->|webhook: something changed| bell[Webhook receiver]
    bell -->|saves a job| db[(PostgreSQL)]
    db -->|hands out the job| worker[Worker with reader and rule]
    worker -->|saves facts and answer| db
    worker -->|asks for a short-lived read token| broker[Token broker]
    db -->|shows answers| web[Signed-in web page]
    classDef later stroke-dasharray: 5 5
    class bell,worker,broker,web later
```

A timer, the reconciler, also looks for changes that no webhook reported.

## 2. One check, step by step

```mermaid
sequenceDiagram
    actor D as Developer
    participant C as Command
    participant G as GitHub
    participant R as Decision rule
    participant P as PostgreSQL
    D->>C: check-public-pr
    C->>P: can I reach you?
    C->>G: pull request, look 1
    C->>G: seven kinds of facts, pass 1
    C->>G: pull request, look 2
    C->>G: seven kinds of facts, pass 2
    C->>G: pull request, look 3
    alt all looks and both passes match
        C->>P: open a transaction, save rules and facts
        C->>P: are they newer than the saved ones?
        C->>R: facts, rules, time, doubt about the order
        R-->>C: answer and reasons
        C->>P: save the answer, commit
        C-->>D: the answer
    else something differs
        C->>G: start again, once
        C-->>D: still different: cannot tell, nothing saved
    end
```

The seven kinds: files, commits, reviews, requested reviewers, check suites, check
runs and commit statuses. [Why twice?](decisions/0002-read-everything-twice.md)

### How many requests

| Case | Requests |
| --- | --- |
| Ordinary: every list fits on one page | 3 looks + 2 passes × 7 kinds + 2 looks behind the end = 19 |
| A list has another page | 2 more for each page, one in each pass |
| The last page of the reviews or of the statuses is exactly full (100 entries) | 1 more for that list |
| Something changed during the first try | Up to the same again |

The looks behind the end are there because GitHub gives no total for the reviews and the statuses. A page
without a next one can be the end, or it has lost its link. Only asking for the next page tells. Both passes must
agree, so one of the two is enough. A full page is the likelier place for a next one, so there both passes ask.

## 3. How the answer is decided

```mermaid
flowchart TD
    f[Facts, rules, time] --> d{Any doubt?}
    d -->|yes| ct[cannot tell]
    d -->|no| b{Any blocker?}
    b -->|yes| nr[not ready]
    b -->|no| r[ready]
```

| Doubt | Blocker |
| --- | --- |
| incomplete or changing facts, facts older than 10 minutes, GitHub refused or failed, a result that can be read two ways, no check reported at all, a workflow that was cancelled while no check shows it, facts that cannot be put in order | closed, draft, changes requested on the current commit, a required check or status that is missing, running or failed, a workflow that waits for approval, has not finished or could not start |

Workflows count only when no check or status is named. The full list is `PreparednessReasonCode` in `domain/preparedness.py`.
[Why three answers?](decisions/0003-fixed-rules-three-answers.md)

## 4. The layers in the code

```mermaid
flowchart TD
    infra["infrastructure<br/>clock<br/>token broker: not started"] --> adapters
    infra --> ports
    adapters["adapters<br/>GitHub, PostgreSQL<br/>web: not started"] --> app
    app["application<br/>the steps"] --> ports["ports<br/>interfaces"]
    app --> domain
    ports --> domain["domain<br/>rules and values"]
```

Arrows show who uses whom; every layer may also use `domain`. `cli.py` sits outside and joins the pieces. The build fails if an
inner layer imports an outer one. [Why?](decisions/0001-one-program-strict-layers.md)
"Not started" means written and tested, but nothing starts it yet. Which file does what is in the
[walk through the code](code-walk.md).

## 5. The life of a job (full service only)

```mermaid
stateDiagram-v2
    [*] --> AVAILABLE
    AVAILABLE --> PROCESSING: a worker claims it for 5 minutes
    PROCESSING --> SUCCEEDED: result and "done" saved together
    PROCESSING --> RETRY_WAIT: passing failure, or the worker disappeared
    RETRY_WAIT --> PROCESSING: claimed again
    PROCESSING --> FAILED: permanent reason, or third try
    SUCCEEDED --> [*]
    FAILED --> [*]
```

## 6. The data

```mermaid
erDiagram
    canonical_observation ||--o{ analysis_view_observation : "is part of"
    analysis_view ||--|{ analysis_view_observation : "is made of"
    canonical_observation ||--o| current_observation_pointer : "newest is"
    preparedness_profile ||--o{ preparedness_assessment : "rules for"
    analysis_view ||--o{ preparedness_assessment : "facts for"
    preparedness_assessment ||--|{ preparedness_assessment_evidence : "rests on"
    delivery_inbox |o--o| work_record : "causes"
    scheduled_refresh |o--o{ work_record : "causes"
    work_record ||--o{ work_attempt : "is tried in"
```

A job has exactly one cause. Today every GitHub webhook goes through `scheduled_refresh`.

- **canonical_observation**: one fact as read, never edited.
- **analysis_view**: all facts of one double reading, sealed with a time.
- **preparedness_profile**: the rules that were applied.
- **preparedness_assessment**: the answer, with fingerprints of its facts and rules.
- **current_observation_pointer**: which facts are the newest.

Sign-in, GitHub App permissions, audit and security history have eight more tables, defined in
`adapters/postgres/metadata.py`. [Why never edited?](decisions/0005-facts-are-never-edited.md)

## 7. Where the LLM will go

```mermaid
flowchart LR
    facts[Saved facts] --> rule[Decision rule] --> answer[Answer]
    facts --> llm[LLM writes an explanation]
    answer --> llm
    llm --> check{Code check: every named fact exists?}
    check -->|yes| both[Answer with explanation]
    check -->|no| plain[Answer with plain reasons]
    classDef later stroke-dasharray: 5 5
    class llm,check,both later
```

Proposed, not built. [Decision](decisions/0008-llm-explains-never-decides.md),
[spec](specs/0002-explain-the-answer.md).

## Limits of this design

- GitHub's 60 anonymous requests an hour are the first limit, not the database.
- One worker handles one job at a time.
- Stored facts are never cleaned up, so they only grow.
- Between two equal readings a change could happen and be undone unseen.
