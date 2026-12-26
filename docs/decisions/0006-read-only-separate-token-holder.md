# 6. Read only, with one part that holds the keys

Status: Accepted. Not used by Release 1.

## Situation

A GitHub App key can create access to every repository that installed the app. The web part
faces the internet and is the likeliest to be attacked.

## Decision

Steward has no code that writes to GitHub. Only a separate process, the token broker, holds
the app key. Other parts ask it for a short-lived, read-only token for one repository that
the database says is allowed. They never see the key.

## Alternatives

| Option | Why not |
| --- | --- |
| Key in the settings of every part | One leak anywhere gives everything |
| A personal access token | Belongs to a person, often too powerful, and lives long |

## What it costs

One more process to start and watch. Nothing starts it yet.
