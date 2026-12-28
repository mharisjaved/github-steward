# Specs

A spec says what a feature must do and how we will know it works. It comes before the
code, fits on about one page, and is changed in the same pull request when the
behaviour changes.

| Number | Feature | Status |
| --- | --- | --- |
| [0001](0001-check-public-pr.md) | Check a public pull request | Built, not released |
| [0002](0002-explain-the-answer.md) | Explain the answer with an LLM | Draft |
| [0003](0003-run-by-itself.md) | Run by itself on GitHub | Built and tried on GitHub |
| [0004](0004-check-a-release.md) | Check a release with three agents | Agreed |

Status is one of: Draft, Agreed, Built, Released, Dropped. Code starts at Agreed.

## Template

```markdown
# NNNN: Name

Status: Draft

## Why
The problem, in the user's words.

## What the user sees
One real example of input and output.

## Rules
Numbered, so that tests can point at them.

## Not included
What a reader might expect and will not get.

## How we know it works
Each check names a test, a command, or a measurement with a pass mark.

## Open questions
Each with who decides.
```
