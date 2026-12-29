# Security

## What is worth protecting

| Thing | Worst case |
| --- | --- |
| The GitHub App key | Read access to every repository that installed the app |
| A signed-in session | A stranger sees answers about private repositories |
| The answer | Someone makes Steward say `ready` when it is not |

The command has no session and refuses private repositories. By default it has no key, so
only the last row applies to it. A key can be set to get a higher request limit. When GitHub
starts Steward, that is the key of the run: it can only read, and ends with the run.

## Who to expect, and what stops them

| Threat | Protection |
| --- | --- |
| A pull request author writes misleading text | The rules use states, numbers and commit ids, never the meaning of text |
| A page link that leads to another repository or server | Only links to the same resource at `api.github.com` are followed |
| Code in a pull request tries to use the key of the run | The run starts from the default branch and never downloads that code |
| A branch or check name that carries a command or a link | Names are passed as data, never pasted into a command or written to the log, and shown as plain text |
| A building block of the run is replaced by its owner | The GitHub ones are fixed to a commit id, uv to a version, Python packages to a fingerprint. The database image is not fixed |
| Very large answers | Limits on bytes, pages and items, then `cannot tell` |
| A faked webhook | Signature check on the raw bytes before the message is parsed or saved |
| A stolen database | Only fingerprints of session tokens are stored, not the tokens |
| A form sent from another website | Origin check, a secret in the form, and cookie rules |
| A person removed from the list | The list is checked on every page, not only at sign-in |

## Still open, before any public server

- A limit per visitor in front of the login. Without it a flood can push out logins in
  progress.
- Access logs must leave out the login return address: it carries a one-time code.
- The saved history cannot be changed, deleted or emptied by accident, but the owner of the
  database can switch these guards off.
- Never tried: the live GitHub login, Firefox, Safari, a server behind a proxy.
- For Release 2: instructions hidden in pull request text and aimed at the LLM.

On 2026-12-26 the sign-in code was reviewed by an AI agent that read it and ran nothing.
It found no way around the login. That is not an independent human audit.

## Rules for every change

- No secret in code, tests, logs, error messages or commits. `.env` is ignored by Git.
- New packages need a reason in the pull request. Known problems in the locked versions are
  looked up in the OSV database before a release.
- Anything read from GitHub is data. It is never run and never obeyed.
