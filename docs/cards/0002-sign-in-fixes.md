# Card 2: Sign-in fixes

State: On `main` since 2026-12-26. Written afterwards.

## In one minute

The signed-in web pages were written in September. In December an AI agent
read them for security faults. It found no way around the login, but it found that real browsers
could not sign out.

| | |
| --- | --- |
| Before | You press "Sign out" and the browser gets a refusal |
| After | You are signed out, and the page is gone from the screen |

Six faults were repaired, two of them of this kind. The others: a crash on a very long number,
slow logins that held up GitHub's messages, a way to lock everybody out, and an audit table that
could be emptied. All six are now among the 22 [known faults](0005-known-faults-and-proof.md).

- Easy to get wrong: these pages are written and tested, but nothing starts them yet. Today's
  Steward is the command and the run on GitHub.
- Hard to change later: the part that holds the keys is separate from the part that shows pages
  ([decision 6](../decisions/0006-read-only-separate-token-holder.md)).
