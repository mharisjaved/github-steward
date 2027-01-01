# Security

## What is worth protecting

| Thing | Worst case |
| --- | --- |
| The answer | Someone makes Steward say `ready` when it is not |
| A GitHub token that you set to get a higher request limit | Someone else uses it |

The command has no login and refuses private repositories. By default it has no token, so only the first
row applies. When GitHub starts Steward, the token is the key of the run: it can only read, and ends with
the run.

## Who to expect, and what stops them

| Threat | Protection |
| --- | --- |
| A pull request author writes misleading text | The rules use states, numbers and commit ids, never the meaning of text |
| A page link that leads to another repository or server | Only links to the same resource at `api.github.com` are followed |
| Code in a pull request tries to use the key of the run | The run starts from the default branch and never downloads that code |
| A branch or check name that carries a command or a link | Names are passed as data, never pasted into a command or written to the log, and shown as plain text |
| A building block of the run is replaced by its owner | The GitHub ones are fixed to a commit id, uv to a version, Python packages to a fingerprint. The database image is not fixed |
| Very large answers | Limits on bytes, pages and items, then `cannot tell` |

## Known limits

- The saved history cannot be changed, deleted or emptied by accident, but the owner of the
  database can switch these guards off.
- The local database has no password. It listens on your own computer only, so every user of that
  computer can open it.
- For Release 2: instructions hidden in pull request text and aimed at the LLM.

Steward has no server, no sign-in and no GitHub App key. The parts for these
[were taken out](decisions/0011-only-what-a-command-starts.md) before anything started them.

## Rules for every change

- No secret in code, tests, logs, error messages or commits. `.env` is ignored by Git.
- New packages need a reason in the pull request. Known problems in the locked versions are
  looked up in the OSV database before a release.
- Anything read from GitHub is data. It is never run and never obeyed.
