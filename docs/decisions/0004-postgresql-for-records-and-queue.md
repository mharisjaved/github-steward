# 4. PostgreSQL for the records and the queue

Status: Accepted for the records. The queue and its worker were taken out on 2027-01-01
([decision 11](0011-only-what-a-command-starts.md)); the text below is as it was decided.

## Situation

A message from GitHub must not be lost, and its job must not exist without it. A worker can
crash halfway.

## Decision

One PostgreSQL database holds the records and the job queue. A message and its job are
saved in one transaction. A worker claims a job for five minutes; if it disappears, the job
goes back. After three tries the job is marked failed.

## Alternatives

| Option | Why not |
| --- | --- |
| A message broker such as RabbitMQ or SQS | A second system to run, and a gap between "saved" and "queued" that needs its own solution |
| Redis | Fast, but the queue and the records could disagree after a crash |
| SQLite | Simpler for one command, but weak for several workers writing at once |

## What it costs

Release 1 needs a database for a single command. A very high number of jobs would press on
the same database as the records.
