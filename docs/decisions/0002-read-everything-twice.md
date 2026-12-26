# 2. Read everything twice

Status: Accepted

## Situation

The facts about a pull request come from many requests, each at a slightly different
moment. A new commit can arrive in between. Then the passing checks of the old commit
could be joined to a new commit that nobody has tested.

## Decision

Read the pull request, then all facts, then the pull request, then all facts again, then
the pull request. Keep the result only if all three looks and both passes match. If not,
start again once, then answer `cannot tell`. (One case skips the second try today: see the
known gaps in [spec 0001](../specs/0001-check-public-pr.md).)

## Alternatives

| Option | Why not |
| --- | --- |
| Read once | Cannot notice a mix of two moments |
| Read once, look at the pull request before and after | Misses checks and reviews that change without a new commit |
| One large GraphQL query | Fewer requests, but it needs a signed-in user, long lists still need more pages, and nothing found says that one answer is one moment |

## What it costs

At least 17 requests per check, so about three checks an hour without signing in. A very
busy pull request may get `cannot tell`. Two equal readings make a mix very unlikely; they
do not prove it impossible.
