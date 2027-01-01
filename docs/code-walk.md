# A walk through the code

For reading the code with this page beside your editor. It follows one check from the command to the
saved answer. The [architecture](architecture.md) has the same system as pictures.

Paths start in `src/github_steward/`. Search for the function name: line numbers move.

## The map

The numbers are the eight stops below. An arrow means "calls".

```mermaid
flowchart TD
    cli["1 and 8: cli.py<br/>start, and show the answer"] --> steps["2 and 5: public_assessment.py<br/>the steps, and the rules to use"]
    steps --> work["3 and 6: application/preparedness.py<br/>read twice, then save"]
    work --> github["4: public_evidence.py<br/>ask GitHub"]
    work --> newer["6: domain/acquisition.py<br/>is this newer?"]
    work --> judge["7: domain/preparedness.py<br/>judge"]
```

**If you read only three functions**, read `assess` (stop 2), `_attempt` (stop 3) and
`assess_preparedness` (stop 7).

**Two files are called `preparedness.py`.** The one in `application` does the steps. The one in `domain`
holds the rule.

## The words

"Fact" here means something GitHub reports. "Check" alone means one run of Steward; what GitHub calls a
check is a "check run".

| Word | Meaning | In the code |
| --- | --- | --- |
| Look | One reading of the pull request itself: open or closed, draft, newest commit, how many files and commits | `read_anchor`, `PullRequestAnchor` |
| Facet | One of the seven kinds of facts around it, such as reviews or check runs | `EvidenceFacet` |
| Workflow | One run of GitHub Actions. GitHub reports it as a "check suite", so it comes with the facet `CHECK_SUITE_COUNT` | `workflow_runs`, `WorkflowEvidence` |
| Pass | One reading of all seven facets | `_read_pass` |
| Attempt | Look, pass, look, pass, look. There are at most two attempts | `_attempt`, `COHERENT_ATTEMPTS` |
| Coherent view | The facts of one attempt in which all looks and both passes were equal, with the time | `CoherentAnalysisView` |
| Fingerprint | A SHA-256 number for a piece of data. Equal fingerprints mean equal data | `Digest`, `envelope_payload` |
| Observation | One piece of a view as a saved row: the look, each facet, and the whole view. Never edited | `CanonicalObservationRecord` |
| Profile | The rules for one check: which check runs and statuses must have passed | `PreparednessProfile` |
| Newer | Whether these facts come after the saved ones, shown by GitHub's own data and never by our clock | `compare_source_order`, `SourceOrderRelation` |
| Reason | One named cause for an answer. It is either a doubt or a blocker | `PreparednessReasonCode` |
| Assessment | The judged answer, with its reasons and the fingerprints of its facts and rules | `PreparednessAssessment` |

The code has other words for some of these: `anchor` is a look, `evidence` is the facts, `verdict` is the
answer, `sealed` means read and compared, and a `pointer` names the newest saved facts.

## One check in eight stops

From the command down to GitHub, the calls are: `_main_check`, `_check`, `assess`,
`acquire_for_completion`, `acquire`, `_attempt`, `_read_pass`, `read_facet`.

### 1. Start: [`cli.py`](../src/github_steward/cli.py), `_main_check` and `_check`

`_main_check` opens the report file. `_check` tries the database. Both come before the first request, so a
wrong setting costs nothing.

**Read closely** `_check`. It hands the real GitHub reader, database and clock to the inner code, which knows
them only as interfaces (`ports`). That is why the tests can replace them.

### 2. The steps: [`application/public_assessment.py`](../src/github_steward/application/public_assessment.py), `assess`

This is the table of contents of a check. It calls three things in this order:

1. `acquire_for_completion` reads from GitHub and saves nothing.
2. `_save_rules` makes the profile. It stands inside the call of `persist_acquired`, so it runs first.
3. `persist_acquired` saves, compares and judges.

**Read closely** the first `except`. A reading that failed ends here: `cannot tell`, and nothing is saved.

### 3. Read twice: [`application/preparedness.py`](../src/github_steward/application/preparedness.py), `_attempt`

`acquire_for_completion`, far down in this file, only calls `acquire`, and `acquire` calls `_attempt`.

Look A, pass 1, look B, pass 2, look C. Then two comparisons of fingerprints: the three looks, and each
facet of pass 1 with the same facet of pass 2. If something differs, `_attempt` returns `None`.

**Read closely** `acquire`, just above it. It starts a second attempt only when something changed: `_attempt`
returned `None`, or a list moved or had the wrong length while it was read. A refused request or a reached
limit ends the reading at once.

### 4. Ask GitHub for one facet: [`adapters/github/public_evidence.py`](../src/github_steward/adapters/github/public_evidence.py), `read_facet` and `_pages`

`_read_pass` calls `read_facet` once for each facet. `read_facet` picks the address for a facet. `_pages` reads that list to its end.

**Read closely** the last `if` inside the loop of `_pages`. Reviews and commit statuses have no total. So a
page that names no next page may be the end, or may have lost its link. The next page is asked for to find
out, after a page that is not full only in one of the two passes ([what that costs](architecture.md#how-many-requests)).

Back in `application/preparedness.py`, `_normalize_facets` turns GitHub's data into strict values. Data with
an unexpected shape stops the reading.

### 5. The rules for this check: `public_assessment.py`, `assess` and `_save_rules`

If you named no check run or status, everything that reported becomes required. `_save_rules` makes a
profile from that and saves it if it is new.

**Read closely** `count_workflows=not named`. Workflows count only when nothing was named.

### 6. Save the facts and ask "is this newer?": `application/preparedness.py`, `persist_acquired`

`assess` opened one database transaction for stops 5 to 8. `persist_acquired` adds nine observations and the
view. Then `promote` compares the view with the newest saved one for this pull request. On the first check
there is none.

**Read closely** the end of `compare_source_order` in
[`domain/acquisition.py`](../src/github_steward/domain/acquisition.py). If the newest commit is another one,
GitHub's time of the last change (`updated_at`) decides. For the same commit it makes nine small comparisons
and joins them into one result:

| Result | Meaning | What follows |
| --- | --- | --- |
| `REPLAY` | The same facts | Judge them |
| `PROGRESSION` | Newer facts | They become the newest, then judge them |
| `REGRESSION` | Older facts | A doubt, so `cannot tell` |
| `INCOMPARABLE` | The order is not clear | A doubt, so `cannot tell` |

`_pointer_uncertainty` in `application/preparedness.py` turns the last two into a doubt.

### 7. Judge: [`domain/preparedness.py`](../src/github_steward/domain/preparedness.py), `assess_preparedness`

This function gets facts, rules and a time, and returns the answer. It touches no network, database or
clock. The four `_reduce_...` functions below it judge check runs, statuses, reviews and workflows.

**Read closely** `if uncertainty:`, `elif blockers:`, `else:`. These are the three answers, and their order is the
rule "doubt wins over a blocker".

### 8. Save and show: back up through the same files

`persist_acquired` adds the assessment and `assess` calls `commit`. So facts, rules and answer are saved
together, or not at all. `_main_check` then prints the answer: JSON for a program, and in a terminal the
text that `terminal_text` in
[`application/public_report.py`](../src/github_steward/application/public_report.py) makes. With
`--report FILE` it also writes what `markdown_report` in the same file makes.

**Read closely** `ANSWERS` in `public_assessment.py`. There `READY_FOR_HUMAN_REVIEW`, `NOT_READY` and
`INDETERMINATE` become the words you see.

## Two ways to `cannot tell`

| | The reading failed (stop 3 or 4) | The facts were judged, with a doubt (stop 7) |
| --- | --- | --- |
| Example | The pull request changed during both attempts | A workflow was cancelled and no check shows it |
| Saved | No | Yes |
| Exit code | 1 | 0 |

## Watch it run

This needs no database and no network. It sends made-up GitHub data through the real command:

```bash
uv run pytest --import-mode=importlib tests/unit/test_first_self_check.py
```

Set a breakpoint in `_attempt` or `assess_preparedness` to see the values.

## What to skip

**Only when you need them.** They run in every check, but the walk is clear without them:
`adapters/github/public_rest.py` (one request, with its limits), `adapters/github/wire_format.py` (GitHub's
real shapes), `domain/canonical.py` (fingerprints), `adapters/postgres/unit_of_work.py` and
`repositories.py` (the tables).

**Another command.** `acquire-public-pr` gives no answer. It uses `application/public_acquisition.py` and
`application/local_processing.py`. `operator` keeps the list of people who may sign in, for the web page
that nothing starts yet. It uses `application/operator_admin.py`.

**Written and tested, but nothing starts it:**

| Part | Where it begins |
| --- | --- |
| Receiving webhooks | `application/webhook_ingress.py`, `adapters/web/github_webhook.py` |
| Worker, reconciler and job queue | `application/runtime.py`, `runtime/roles.py`, `adapters/postgres/runtime.py` |
| Token broker | `infrastructure/broker/` |
| Reading with a GitHub App | `application/authenticated_acquisition.py`, `adapters/github/authenticated_rest.py` |
| Sign-in and web pages | `application/operator_sessions.py`, `application/operator_surface.py`, `adapters/web/` |
| Approving and executing | `domain/lifecycles.py`, only states and no user of them |

`application/preparedness.py` has an `assess` too. No command calls it: the one to read is at stop 2.

**Beside the program.** `release_check/` holds the known faults, the proof check and the score for
[checking a release](specs/0004-check-a-release.md). `repairs.py` in it
[proves repairs](specs/0005-prove-repairs.md). `action.yml` and `ops/run-on-github.sh` start the same
command on GitHub.
