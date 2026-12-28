# Card 3: Run by itself

State: On `main` since 2026-12-26. Written afterwards. [Spec 0003](../specs/0003-run-by-itself.md)

## In one minute

When the tests of a pull request finish, GitHub starts Steward and shows the answer on the page
of that run. It costs nothing and needs no server.

| | |
| --- | --- |
| Before | Somebody has to remember to start the command |
| After | The answer is there after every test run |

```mermaid
flowchart LR
    tests[Tests finish] -->|GitHub starts| run[Steward, on GitHub's computer]
    run -->|reads only| facts[(The pull request)]
    run --> page([Answer on the page of the run])
```

- Easy to get wrong: it stops nobody. It reports, and a person still decides.
- Hard to change later: it runs its own code and never the code of the pull request, because
  that could be hostile ([decision 9](../decisions/0009-run-on-githubs-computers.md)).
