# 7. Release 1 reads without signing in

Status: Accepted, 2026-12-26. The broker named below was taken out later
([decision 11](0011-only-what-a-command-starts.md)).

## Situation

The first release should be tried in minutes, by someone who does not know the project.

## Decision

The command reads public pull requests with no GitHub login.

## Alternatives

| Option | Why not |
| --- | --- |
| Use the visitor's own token | 5,000 requests an hour instead of 60, but the first step becomes handing over a secret |
| Use the GitHub App | Needs an app, a key, an installation and the broker running |

## What it costs

About three checks an hour. No private repositories. It cannot see which checks a repository
requires, so it judges what reported unless told otherwise. An optional token is the likely
next step if the limit hurts.
