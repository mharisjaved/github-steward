# 5. Saved facts are never edited

Status: Accepted

## Situation

"Why did it say ready last Tuesday?" can only be answered if last Tuesday's facts are still
there, unchanged.

## Decision

Facts, rules and answers are only added. Each carries a fingerprint (SHA-256 over JSON
written in one fixed form, RFC 8785), and an answer stores the fingerprints of its facts and
rules. A separate pointer shows the newest facts. It moves only when the new facts are
provably newer.

## Alternatives

| Option | Why not |
| --- | --- |
| Overwrite the current row | Small, but the past is gone |
| Trust the local clock for "newer" | A slow reading could replace a newer one |

## What it costs

The stored facts only grow, and there is no clean-up rule for them yet. If the order cannot be proven,
the answer is `cannot tell`. The guards stop accidents; the database owner can still remove
them.
