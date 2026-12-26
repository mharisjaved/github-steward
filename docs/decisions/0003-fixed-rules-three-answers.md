# 3. Fixed rules and three answers

Status: Accepted

## Situation

People act on the answer. "I found a problem" and "I could not look properly" need
different reactions.

## Decision

Plain code decides, from the facts, the rules and the time. Doubt is asked about first,
then blockers. The answers are `ready`, `not ready` and `cannot tell`.

## Alternatives

| Option | Why not |
| --- | --- |
| Yes or no | Every failed reading would have to be reported as one of them, and either is a guess |
| A score from 0 to 100 | Looks exact, but nobody can say what 73 means or what to do about it |
| Let an LLM decide | The same pull request could get two answers, and text in a pull request could talk it into one |

## What it costs

GitHub's special cases must each be coded and tested. Being strict means `cannot tell`
appears whenever GitHub does something new.
