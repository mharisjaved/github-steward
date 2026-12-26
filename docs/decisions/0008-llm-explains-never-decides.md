# 8. The LLM explains and never decides

Status: Accepted as direction, 2026-12-26. The design is a draft in
[spec 0002](../specs/0002-explain-the-answer.md).

## Situation

Release 2 adds an LLM. LLM output can vary, can be wrong, and can be steered by text that
strangers write in a pull request.

## Decision

The fixed rules decide first. The LLM gets the finished answer and its facts and puts them
into words. The answer is always shown beside the words. If the LLM fails, the plain reasons
are shown.

## Alternatives

| Option | Why not |
| --- | --- |
| LLM decides | Breaks "same facts, same answer" and invites attacks through the text |
| LLM as an agent with tools | More power and more risk than turning known facts into sentences needs |
| Fixed sentences only | Already there as the fallback; it cannot connect several reasons into one next step |

## What it costs

A test set and measurements must exist before the prompt. Each explanation costs money and
time.
