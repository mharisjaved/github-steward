# Security

## What is worth protecting

| Thing | Worst case |
| --- | --- |
| The GitHub App key | Read access to every repository that installed the app |
| A signed-in session | A stranger sees answers about private repositories |
| The answer | Someone makes Steward say `ready` when it is not |

Release 1 has no key, no session and no private data. Only the last row applies to it.

## Who to expect, and what stops them

| Threat | Protection |
| --- | --- |
| A pull request author writes misleading text | The rules use states, numbers and commit ids, never the meaning of text |
| A page link that leads to another repository or server | Only links to the same resource at `api.github.com` are followed |
| Very large answers | Limits on bytes, pages and items, then `cannot tell` |
| A faked webhook | Signature check on the raw bytes before the message is parsed or saved |
| A stolen database | Only fingerprints of session tokens are stored, not the tokens |
| A form sent from another website | Origin check, a secret in the form, and cookie rules |
| A person removed from the list | The list is checked on every page, not only at sign-in |

## Still open, before any public server

- A limit per visitor in front of the login. Without it a flood can push out logins in
  progress.
- Access logs must leave out the login return address: it carries a one-time code.
- Emptying a whole table (`TRUNCATE`) is blocked only for the login audit table.
- Never tried: the live GitHub login, Firefox, Safari, a server behind a proxy.
- For Release 2: instructions hidden in pull request text and aimed at the LLM.

On 2026-12-26 the sign-in code was reviewed by an AI agent that read it and ran nothing.
It found no way around the login. That is not an independent human audit.

## Rules for every change

- No secret in code, tests, logs, error messages or commits. `.env` is ignored by Git.
- New packages need a reason in the pull request. Known problems in the locked versions are
  looked up in the OSV database before a release.
- Anything read from GitHub is data. It is never run and never obeyed.
