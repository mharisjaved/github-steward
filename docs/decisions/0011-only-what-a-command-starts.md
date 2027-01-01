# 11. Only what a command starts stays

Status: Accepted, 2027-01-01. Ends the queue of [decision 4](0004-postgresql-for-records-and-queue.md) and
the token holder of [decision 6](0006-read-only-separate-token-holder.md).

## Situation

Of about 25,000 lines, a check and the proof program used about 10,000. The rest was a full service, written
and tested in parts that nothing started. It held almost all known faults, and everybody who installed
Steward also got its packages.

## Decision

The program holds only what a command starts. These parts are taken out:

| Part | What it did |
| --- | --- |
| Webhook receiver, worker, job queue, timer | Would have started a check when GitHub reports a change |
| Reader for a GitHub App, token broker | Would have read private repositories |
| Sign-in and web pages | Would have shown saved answers |
| The command `acquire-public-pr` | Saved the facts of a pull request and gave no answer |
| The command `operator` | Kept the list of people who may sign in to the web pages |

The last version with all of them has the Git tag `last-full-service`.

The database keeps all its tables and rows. A check uses seven of the 19 tables; the other twelve are left
from these parts.

## Alternatives

| Option | Why not |
| --- | --- |
| Repair the faults in these parts | Much work for code that nobody runs |
| Leave them, and name the faults at each release | The same question every time, and packages that nobody needs |
| Delete their tables too | Saves nothing, and saved rows would be lost |

## What it costs

Steward cannot start by itself outside GitHub's computers, read private repositories or show a web page.
Bringing a part back gets harder with every later change, and its faults come back with it.
