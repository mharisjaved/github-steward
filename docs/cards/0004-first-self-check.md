# Card 4: The first self-check

State: On `main` since 2026-12-28. Written afterwards. [Findings 0001](../findings/0001-first-self-check.md)

## In one minute

Before building agents that look for faults, we tried the idea by hand on Steward itself. It
paid off: Steward could say `ready` for a pull request whose tests had never run.

| | |
| --- | --- |
| Example | The main test workflow waits for approval, a small helper check has passed |
| Before | `ready` |
| After | `not ready` |

- Easy to get wrong: all tests of Steward passed the whole time. Tests only find what somebody
  thought of.
- Hard to change later: a suspicion counts only when a test shows it
  ([decision 10](../decisions/0010-only-a-proven-fault-counts.md)).
