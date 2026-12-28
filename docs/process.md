# Process

How a change goes from an idea to `main`. It is meant for one person working with AI
agents: the agents write most of the code, the person decides and must be able to explain
the result.

```mermaid
flowchart LR
    card[Card] --> yes1{Understood and agreed?}
    yes1 -->|no| card
    yes1 -->|yes| build[Build and fresh review]
    build --> check[Second check]
    check --> yes2{Accepted?}
    yes2 -->|no| build
    yes2 -->|yes| dev[dev]
    dev --> yes3{Go for main?}
    yes3 -->|yes| main[main]
```

The three questions are the owner's. Everything between them can be done by agents.

## One card, one piece of work

Every implementation has a [card](cards/README.md). It says what the work is for before it
starts. What really happened goes into the [implementation log](implementation-log.md) when it
reaches `dev`. A small fix without a choice in it needs no card, only a line in the log.

| Step | Who | Done when |
| --- | --- | --- |
| **Card** | Supervisor | One page: a picture and an example first, then what is built and how we will know. A large feature also has a [spec](specs/README.md), which its cards point to. |
| **Understood and agreed** | Owner | The owner says in a few sentences what changes and why, by answering the card's one question. If that does not work yet, the card waits and is explained in another way. Then a yes, which covers only what the card lists. |
| **Build** | Card session | One branch from `dev`. Every rule has a test. A bug gets a test that fails first. |
| **Fresh review** | An agent that did not write it | It tries to break the change and compares it with the card. Real problems are fixed. |
| **Second check** | Supervisor | The commands in `CLAUDE.md` pass again, and each "done when" is looked at. This comes before anything is pushed. |
| **Accepted** | Owner | The owner has seen one before and after, and says yes. |
| **`dev`** | Supervisor | Merged with a merge commit on the same day, GitHub's checks read, log and documentation page updated. |
| **Tried for real** | Supervisor | Used once the way a user would, and the result is in the log. |
| **`main`** | Owner | Only on an explicit go, one go for one merge. `main` is always a version that works. |

**When the answer is no.** A card goes back to Draft, or a result back to Building, with the
reason. Work that is given up gets the state Dropped and a line in the log that says why.

**When it cannot wait.** A fault that harms users or touches security comes before any card. The
owner is told at once and says yes to the repair alone. A security fault is not described in
this public repository, also not on `dev`, before it is repaired.

If a choice would be expensive to change later, it gets a page in [decisions](decisions/README.md).

## Who does what

| Role | Does | Never |
| --- | --- | --- |
| **Owner** | Decides, accepts, asks | Has to read code to say yes |
| **Supervisor**, one long session | Keeps goal, cards and log, starts one card session at a time, checks its work | Starts code before the yes, or takes another session's word for the owner's |
| **Card session**, one for each card | Builds the card and reports | Pushes, merges, or widens the card |
| **Documentation session**, one long session | Keeps one HTML page that explains the system in pictures | Describes plans as if they existed |

Only one session writes in this folder at a time.

## States of a card

Draft, Agreed, Building, Built (waits for the owner), Accepted, On `dev`, On `main`, or Dropped.
"Built", "on `dev`" and "on `main`" are three different things.

## For anything with an LLM

The test set comes before the prompt. Start with 20 to 50 cases, most of them from real
failures. Run it on every change to the prompt or model, and write down score, cost and
time. Read some outputs yourself: a score alone hides strange answers.

## Where this comes from

The cards, the three questions and the second check come from another project of the owner. What
did not work there was changed: the explanation comes before the build and not after it, there is
one log and not two, and accepted work is merged at once.

From what Anthropic publishes: a short `CLAUDE.md`, a spec before the code, checks the agent
can run itself, and a review with a clean context
([best practices](https://code.claude.com/docs/en/best-practices)), and small test sets made
from real failures
([evals](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)).

If a step stops catching anything, remove it.
