# 9. Run on GitHub's computers, with the key of the run

Status: Accepted, 2026-12-26. Adds to [decision 7](0007-release-1-reads-anonymously.md).
The webhook, worker and web page named below were taken out later
([decision 11](0011-only-what-a-command-starts.md)).

## Situation

Steward should run by itself, at the lowest cost. A run on GitHub shares its internet address
with strangers, so the 60 requests an hour without sign-in cannot be relied on.

## Decision

GitHub Actions starts Steward after the tests of a pull request. Each run makes its own
database and throws it away. The command may use a key from the setting
`GITHUB_STEWARD_TOKEN`; the run gives it the short-lived, read-only one that GitHub makes for
that run. Without the setting nothing changes.

## Alternatives

| Option | Why not |
| --- | --- |
| A small rented server with webhook, worker and web page | About 6 euros a month, plus security updates and a public login. Those parts have never run together |
| Start on the event "pull request" | Steward's own run would then be an unfinished check on the commit it judges, so it would always say `not ready` |
| Judge from inside the test workflow | The same problem, and it would run next to code from the pull request |

## What it costs

Nothing for public repositories: standard runners are
[free there](https://docs.github.com/en/billing/concepts/product-billing/github-actions).
GitHub allows the key 1,000 requests an hour for each repository, about 58 checks. There is no
lasting history, no page of our own, and Steward depends on GitHub Actions working.
