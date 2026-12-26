# Process

How a change goes from an idea to `main`. It is meant for one person working with AI
agents: the agents write most of the code, the person decides and must be able to explain
the result.

```mermaid
flowchart LR
    idea[Idea] --> spec[Spec] --> ok{Agreed?}
    ok -->|yes| build[Branch: code and tests]
    build --> review[Fresh review]
    review --> dev[dev]
    dev --> try[Tried for real]
    try --> go{Go for main?}
    go -->|yes| main[main]
```

The two questions are the owner's. Everything between them can be done by agents.

| Step | Done when |
| --- | --- |
| **Spec** | A page in `docs/specs` says what the user sees, the rules, and how we will know it works. A small fix needs no spec. |
| **Decision** | If a choice would be expensive to change, it has a page in `docs/decisions`. |
| **Branch** | One purpose, cut from `dev`. Every rule in the spec has a test. A bug gets a test that fails first. |
| **Checks** | The commands in `CLAUDE.md` pass, here and on GitHub. |
| **Fresh review** | Someone who did not write it, or an agent with a clean context, compares the change with the spec. |
| **Understanding** | The owner can explain in a few sentences what changed and why. If not, the change waits. |
| **dev** | Merged with a merge commit. Documents changed in the same branch. |
| **Tried for real** | Used on real pull requests, and the result is written in the spec. |
| **main** | Only on the owner's explicit go. `main` is always a version that works. |

There is no staging, because nothing is hosted yet. That changes with the first server.

## For anything with an LLM

The test set comes before the prompt. Start with 20 to 50 cases, most of them from real
failures. Run it on every change to the prompt or model, and write down score, cost and
time. Read some outputs yourself: a score alone hides strange answers.

## Where this comes from

From what Anthropic publishes: a short `CLAUDE.md`, a spec before the code, checks the agent
can run itself, and a review with a clean context
([best practices](https://code.claude.com/docs/en/best-practices)), and small test sets made
from real failures
([evals](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)). Anthropic
publishes no standard folder layout. The `docs` folder, decision records and branch steps
are common engineering practice.

If a step stops catching anything, remove it.
