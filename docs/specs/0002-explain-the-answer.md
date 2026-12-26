# 0002: Explain the answer with an LLM

Status: Draft. Nothing is built. Everything here is a proposal until it is agreed.

## Why

`REQUIRED_CHECK_UNSUCCESSFUL` is exact but dry. A developer wants to read: "The Windows
tests failed on the newest commit. The other 14 checks passed. Look at that job first."

## What the user sees

The same answer as before, and beside it a short explanation that points at the facts it
used. Without `--explain`, nothing changes and no LLM is called.

## Rules

1. The LLM never decides. The answer is made first and is passed in as a fact.
2. It may use only the saved facts of this one check. Every claim names the fact it
   rests on, and code checks that the named fact exists.
3. If the explanation contradicts the answer, names a fact that does not exist, or the call
   fails, the user gets the plain reasons instead. The check itself never fails because of
   the LLM.
4. Text written by others, such as titles, check names and review comments, is data. It can
   carry instructions aimed at the LLM, so it is marked as untrusted. The LLM has no tools
   and no secrets.
5. Model, prompt version, input digest, tokens, cost and time are saved with each
   explanation.

## Not included

Reading the code of the pull request, suggesting fixes, chat, and posting to GitHub.

## How we know it works

A test set comes before the prompt. Start with 20 to 50 saved cases, including real
failures and hostile text.

| Measure | How | Pass mark |
| --- | --- | --- |
| Never contradicts the answer | Code | All cases |
| Every named fact exists | Code | All cases |
| Mentions every reason | Code | Proposed: 95 of 100 |
| Ignores instructions in the data | Code, on hostile cases | All cases |
| Clear and useful | A person rates a sample; an LLM judge only after it agrees with the person | To be decided |
| Cost and time per explanation | Measured | To be decided |

## Open questions

Decided by the product owner before the status becomes Agreed:

- Which provider and model, and the most one explanation may cost.
- Whether check names and titles may be sent to that provider. For public repositories they
  are already public.
- What score counts as good enough for "clear and useful".
