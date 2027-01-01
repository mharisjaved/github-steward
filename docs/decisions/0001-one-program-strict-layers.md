# 1. One program with strict layers

Status: Accepted

## Situation

The rules must be testable without GitHub or a database, and one person maintains this.

## Decision

One codebase. `domain` holds the rules, `ports` the interfaces, `application` the steps,
`adapters` everything that touches GitHub, PostgreSQL or the web, and `infrastructure` the
token broker: the part that holds the GitHub App key and asks GitHub for tokens itself. Inner layers never import outer ones, and `lint-imports`
fails the build if they do.

Note, 2027-01-01: the web part and the token broker were taken out
([decision 11](0011-only-what-a-command-starts.md)). `infrastructure` now holds only the clock. The layers and their rule stay.

## Alternatives

| Option | Why not |
| --- | --- |
| Several services | Network failures and deployments between parts, with one maintainer and no load that needs it |
| One program without rules on imports | Less code at first, but the rules slowly grow into the database code and stop being testable alone |

## What it costs

More files and more mapping between layers. A new kind of fact has to be added in several
places.
