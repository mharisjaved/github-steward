# Product

## Goal

**A trusted gate before `main`.** AI agents look for hidden faults, plain code proves them, and a
person decides.

The goal is reached when all three are true (owner, 2026-12-29):

1. The agents find more of the 22 known faults than one plain prompt does. If they cannot, the
   prompt stays, and the owner decides whether that is enough.
2. One real release of this project has gone through the whole check: find, prove, repair,
   approve.
3. The owner can explain the system in ten minutes, without notes.

Work that brings none of these closer waits.

## Problem

A reviewer opens a pull request, starts reading, and then finds a failing check, a
running build, or an objection nobody answered. The facts were on GitHub, spread over
several places, and they can change while someone looks.

## What Steward does

It reads those facts, applies fixed rules, and answers one question: is this pull
request ready for a person to review? `ready`, `not ready` or `cannot tell`, always with
the reasons.

`ready` means ready to be looked at. It does not mean correct, safe, or fit to merge.

## What it looks like

A made-up example. On GitHub, spread over several places: the tests failed, the style check
passed, and one reviewer asked for changes. You run one command and get:

> **not ready**
> - a required check did not pass
> - a reviewer asked for changes

The real output is the same content as one line of JSON, with the commit it judged. In
Release 2, an explanation in plain language is added below it.

## Who it is for

A developer or maintainer who wants to know where a pull request stands before spending
time on it. This user is an assumption: no one outside the project has used it yet.

## What matters, in order

1. **Never wrong with confidence.** If the facts are doubtful, it says `cannot tell`.
2. **Explainable.** Every answer lists its reasons and the exact commit it judged.
3. **Repeatable.** The same facts, rules and evaluation time give the same answer.
4. **Harmless.** It reads GitHub and never writes to it.

## Releases

| Release | What a user can do | State |
| --- | --- | --- |
| 1 | Check a public pull request with one command ([spec](specs/0001-check-public-pr.md)) | Built, not released |
| 1b | Let GitHub start the check for every pull request ([spec](specs/0003-run-by-itself.md)) | Built and tried on GitHub, not released |
| 3 | Check everything on `dev` before a release, with AI agents that must prove what they find ([spec](specs/0004-check-a-release.md)) | Being built, this is the goal |
| 2 | Get the reasons explained in plain language by an LLM ([spec](specs/0002-explain-the-answer.md)) | Draft, after the goal |

## Not now

A server of our own, a GitHub App for real users, private repositories, and any write to
GitHub. Running by itself costs nothing and needs no server
([why](decisions/0009-run-on-githubs-computers.md)). The code for webhooks, background work and sign-in exists and is tested, but it is not part
of either release.
