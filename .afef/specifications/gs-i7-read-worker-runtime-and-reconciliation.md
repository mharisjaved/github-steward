---
schema_version: "0.2.0"
specification_id: "SPEC-0008"
title: "GS-I7 Read Worker Runtime and Scheduled Reconciliation"
owner: "Harry5174"
specification_status: active
delivery_status: in_progress
dependencies:
  - "SPEC-0001"
  - "SPEC-0002"
  - "SPEC-0003"
  - "SPEC-0004"
  - "SPEC-0005"
  - "SPEC-0006"
  - "SPEC-0007"
supersedes: []
affected_paths:
  - ".afef/specifications/gs-i7-read-worker-runtime-and-reconciliation.md"
  - ".afef/work-records/gs-i7.yaml"
  - "migrations/versions/0006_gs_i7_runtime_reconciliation.py"
  - "src/github_steward/domain/runtime.py"
  - "src/github_steward/application/runtime.py"
  - "src/github_steward/application/refresh_execution.py"
  - "src/github_steward/application/authorization_refresh.py"
  - "src/github_steward/application/webhook_ingress.py"
  - "src/github_steward/application/preparedness.py"
  - "src/github_steward/ports/runtime.py"
  - "src/github_steward/ports/github.py"
  - "src/github_steward/ports/github_authorization.py"
  - "src/github_steward/adapters/postgres/runtime.py"
  - "src/github_steward/adapters/postgres/metadata.py"
  - "src/github_steward/adapters/postgres/unit_of_work.py"
  - "src/github_steward/adapters/postgres/github_authorization.py"
  - "src/github_steward/adapters/github/authenticated_rest.py"
  - "src/github_steward/infrastructure/broker/credential_broker.py"
  - "src/github_steward/infrastructure/broker/unix_socket.py"
  - "src/github_steward/runtime/__init__.py"
  - "src/github_steward/runtime/roles.py"
  - "tests/integration/postgres/test_runtime_scheduler.py"
  - "tests/integration/runtime/test_gs_i7_convergence.py"
  - "tests/integration/github/test_repository_refresh.py"
  - "tests/unit/application/test_runtime_shutdown.py"
  - "tests/unit/application/test_refresh_execution.py"
  - "tests/architecture/test_gs_i7_runtime_boundaries.py"
acceptance_criteria:
  - id: "AC-0001"
    description: "Exactly typed pull-request, repository, and authorization work identities reject absent, surplus, malformed, and zero-sentinel subjects, while historical GS-I6 delivery subjects remain readable without row rewriting."
  - id: "AC-0002"
    description: "PostgreSQL ScheduledRefreshV1 rows uniquely represent semantic targets and enforce settled_generation <= materialized_generation <= requested_generation."
  - id: "AC-0003"
    description: "Delivery and scheduler work origins are mutually exclusive and collectively exhaustive at the database boundary; scheduler work never creates synthetic delivery provenance."
  - id: "AC-0004"
    description: "Webhook and periodic demand call the same transactional request_refresh path, with serialized target generations, one idle materialization, pre-claim generation catch-up, dirty-during-run follow-up, and no lost committed demand."
  - id: "AC-0005"
    description: "Read-worker ownership is committed before GitHub I/O; claims, renewal, retry, recovery, and completion are attempt/lease/version guarded, and accepted local effects settle and complete atomically."
  - id: "AC-0006"
    description: "Repository refresh performs an exact bounded complete open-PR scan and produces no partial fan-out after any identity, route, pagination, response, local-set, or fan-out ceiling failure."
  - id: "AC-0007"
    description: "Pull-request refresh reuses unchanged GS-I4 coherent A/pass1/B/pass2/C acquisition and atomically persists evidence, assessment, pointer, audit outcome, scheduler settlement, and work completion."
  - id: "AC-0008"
    description: "MintReadToken is eligible only for pull-request and repository refresh work; ObserveAuthorization is eligible only for authorization refresh work and derives all identity and scope from trusted work state."
  - id: "AC-0009"
    description: "Verified authorization facts are secret-free, the application writer performs no network access, CAS remains authoritative, and newly discovered repositories never gain AUTHORIZED_READ automatically."
  - id: "AC-0010"
    description: "The reconciler makes no GitHub request, uses bounded PostgreSQL batches, requests due repository and authorization targets, materializes idle demand, and recovers expired leases safely under concurrency."
  - id: "AC-0011"
    description: "Rate limits impose deterministic not-before floors, one bounded credential invalidation/remint is allowed after 401/forbidden acquisition, and no partial coherent evidence survives an invalid acquisition."
  - id: "AC-0012"
    description: "The read-worker and reconciler roles provide injected time, wait, shutdown, and dependency-free health/metric abstractions with bounded graceful shutdown behavior."
  - id: "AC-0013"
    description: "The 100-before/50-during check_run proof retains 150 deliveries, performs no parallel same-target scan, and needs at most two repository scans, closing GS-I6-LIM-001."
  - id: "AC-0014"
    description: "Offline scheduler-only convergence after a missed webhook produces an assessment equivalent to webhook-driven convergence for the same fake GitHub state."
  - id: "AC-0015"
    description: "Revision gs_i7_0006 is the sole child of gs_i6_0005; migrations 0001-0005 remain byte-identical; upgrade, downgrade, and re-upgrade preserve historical delivery-bound work."
  - id: "AC-0016"
    description: "GS-I7 adds no direct dependency, live GitHub access, product GitHub mutation, scope expansion, external scheduler, deployment, or GS-I8 behavior."
---

# GS-I7 read worker runtime and scheduled reconciliation

## Authority and provenance

This repository-owned specification is the complete implementation authority for
the separately Product Owner-authorized GS-I7 IDE pass from exact commit
`14f95d6e378836c81309fb99d8feae32916057c2` and tree
`2a947a440aa4ed68f5c93b6e202928903e2de283`. It does not reconstruct a GS-I5
specification or rewrite GS-D2. The repository-owned GS-D2 document is an
incomplete condensation of the formally accepted full GS-D2 architecture
package; AFEF-PROV-001 and AFEF-PROV-002 remain non-blocking documentation
provenance debt.

```yaml
design_authority:
  exact_baseline:
    commit: "14f95d6e378836c81309fb99d8feae32916057c2"
    tree: "2a947a440aa4ed68f5c93b6e202928903e2de283"

  inherited_architecture:
    source:
      "formally accepted full GS-D2 architecture package"

    repository_owned_gs_d2:
      classification: "INCOMPLETE_CONDENSATION"

    debt:
      - AFEF-PROV-002

  gs_i7_package_contract:
    status: "THIS_SPECIFICATION_IS_COMPLETE_IMPLEMENTATION_AUTHORITY"
```

## Convergent architecture

Verified webhook delivery and periodic reconciliation both create durable demand
through the same PostgreSQL target/generation scheduler. The scheduler
materializes work; the read-worker claims that work using the accepted GS-I2
lease model; broker-owned authority enables authenticated GET-only GitHub reads;
and GS-I4 coherent evidence feeds deterministic assessment. A missed webhook may
delay refresh but cannot prevent the due reconciler from reaching the same path.

The only executable work types are `REFRESH_GITHUB_PULL_REQUEST`,
`REFRESH_GITHUB_REPOSITORY`, and `REFRESH_GITHUB_AUTHORIZATION`. The named roles
are `read-worker` and `reconciler`. The default GitHub concurrency is one active
repository-read operation per read-worker process, and GS-I4 facets are acquired
sequentially.

## Typed work and origins

Trusted work identity contains its UUID, provider, exact work type, nullable
positive repository/pull/installation identifiers, origin, and nullable
nonnegative refresh generation. Pull-request work requires repository and pull;
repository work requires only repository; authorization work requires only
installation. Null means not applicable and zero is always invalid.

Historical delivery work derives its subject from
`work_record -> delivery_inbox.canonical_payload`, accepting
`github_pull_request`, `github_repository`, and `github_authorization` without
rewriting history. New scheduler work derives its subject from the joined
`scheduled_refresh` row. The database requires exactly one origin:

```text
delivery:  delivery_id non-null; scheduled_refresh_id and generation null
scheduler: delivery_id null; scheduled_refresh_id and generation non-null
```

It also uniquely binds `(scheduled_refresh_id, refresh_generation)`. Internal
scheduling never fabricates `delivery_inbox` rows.

## Durable generations and transactions

One scheduler row exists per semantic GitHub target, enforced by target-kind
shape checks and partial unique indexes. Its invariant is:

```text
settled_generation <= materialized_generation <= requested_generation
```

Every committed `request_refresh(target)` serializes on a transaction-scoped
PostgreSQL advisory target lock and row lock, increments requested generation,
and materializes only if the target is idle, dirty, and not rate-delayed. A new
target begins at requested generation one. An unclaimed pending work record
catches up atomically to the newest requested generation when claimed, so an
arbitrary burst before execution remains one remote operation. Demand arriving
after claim remains dirty and completion materializes exactly one newest follow-up
generation. Generations are demand watermarks and may leap.

The webhook transaction persists external delivery provenance and scheduler
demand together. The completion transaction applies the accepted local effect,
settles the exact generation, completes its attempt/work, and materializes any
dirty follow-up together. Rollback cannot falsely materialize, settle, assess, or
complete.

## Claims, renewal, recovery, and shutdown

Claims use `FOR UPDATE SKIP LOCKED`, create an attempt, establish a random lease
token, and commit before external work. Renewal and completion require exact
work ID, processing state, owner, lease token, version, and unexpired lease.
Failed renewal marks ownership lost and prohibits final completion. Expiry marks
the attempt abandoned and returns the same work and same logical generation to
retry; it does not request new demand. Retryable failures retain the generation
and set a durable availability/not-before floor. Successful and terminal
fail-closed outcomes settle the generation; later demand advances it.

Shutdown stops new claims or reconciliation requests. An already claimed bounded
operation may complete during grace; otherwise it records no false success and
lease recovery remains authoritative. Process supervision, daemonization, and a
production health server are outside GS-I7.

## Read operations

Pull-request execution is claim, broker mint, exact authorization epoch binding,
GS-I4 coherent `A -> pass1 -> B -> pass2 -> C`, assessment preparation, and one
guarded local completion transaction. Any rate, transport, schema, ceiling,
route, or coherence failure invalidating acquisition prevents partial coherent
evidence persistence.

Repository execution mints the same ceiling-bound credential, GETs the exact
repository route, then obtains a bounded complete `state=open` pulls listing.
Every successor page is exact-host, exact-route, GET-only, redirect-disabled,
bounded, strict UTF-8/JSON, duplicate-key rejecting, cycle-free, and identity
validated. The complete remote set is unioned with the bounded locally tracked
set and only then becomes coalesced PR demand. Any incomplete set, duplicate,
route mismatch, or configured ceiling breach yields zero fan-out. Listing
omission is only a direct-PR refresh signal, never evidence that a PR closed.

The four repository bounds are maximum pages, maximum open PRs, maximum locally
tracked PRs, and maximum PR refreshes materialized per pass. They are operational
bounds, not semantic identity.

## Broker authority and authorization refresh

`MintReadToken(work_record_id)` accepts no caller-selected scope and is eligible
only for pull-request and repository work. It derives one trusted repository and
the fixed Stage-1 permission ceiling: metadata, pull requests, checks, and
statuses read. Authorization work and arbitrary work cannot mint.

`ObserveAuthorization(work_record_id)` is eligible only for authorization work.
The AF_UNIX broker derives installation identity, locally known trusted routes,
expected authorization versions, App JWT, and exact allowlisted control-plane
GETs internally. The caller cannot supply installation, repository, route,
permissions, endpoint, or version. Private key, App JWT, installation token, and
Authorization headers never leave the broker. Its returned installation and
repository facts are validated, ordered, digest-bound, and secret-free.

The application-side verified observation writer has no network port. It builds
the immutable installation observation, deterministically derives repository
authorization, and uses CAS. Equivalent newer state is idempotent; materially
different newer state fails closed for bounded reconciliation. Unknown remote
repositories are not auto-authorized. Material capability or route changes
request repository refresh through the same scheduler.

The broker protocol remains AF_UNIX only with peer UID/GID authorization,
bounded length-prefixed frames, strict UTF-8/JSON, duplicate-key and unknown-field
rejection, and explicit `MINT_READ_TOKEN` and `OBSERVE_AUTHORIZATION` operations.

## Reconciliation, limits, health, and metrics

The reconciler performs no GitHub operation. In bounded, concurrency-safe
transactions it bootstraps missing authorized repository/installation targets,
requests due targets, materializes eligible idle generations, and recovers
expired leases. Defaults are 300 seconds for repositories and 900 seconds for
installations. Multiple reconcilers safely skip locked work and serialize target
demand.

Scheduling-relevant rate headers are limit, remaining, reset, resource, and
retry-after. Primary exhaustion waits at least until reset. Secondary limiting
prefers Retry-After, then useful reset, otherwise at least 60 seconds with
bounded exponential backoff. A credential failure permits one invalidation and
remint for the same work/version; a second failure stops and requests
authorization reconciliation where appropriate.

Failure classes distinguish transient transport, upstream 5xx, primary and
secondary limits, authentication, authorization, route, schema, completeness,
ceiling, and coherence failures. Project-owned dependency-free health state and
metric counters/gauges cover loop life, database/claim/success/recovery time,
work age, scheduler lag, work outcomes, lease events, generation events,
repository/PR activity, rate limits, and authorization drift.

## Migration, tests, and prohibited behavior

`gs_i7_0006` is the only migration and directly follows `gs_i6_0005`. It creates
the scheduler, evolves work origins, and adds only due/index support needed by
GS-I7. Downgrade removes scheduler-origin work before removing the new authority
and keeps historical delivery work valid. Accepted migrations 0001-0005 are
immutable.

Deterministic fake clocks, waits, shutdown signals, synthetic credentials, fake
GitHub transports, and disposable PostgreSQL 16 prove races, rollback, recovery,
shutdown, adversarial enumeration, rates, broker containment, GS-I6-LIM-001, and
webhook-versus-missed-webhook equivalence without live GitHub.

GS-I7 authorizes no GitHub POST/PATCH/PUT/DELETE, write permission, PR/check/
status/issue/merge mutation, execution worker, external queue/scheduler, new
dependency family, OAuth/UI, deployment, production, GS-I8, remote branch, PR,
push, merge, or tag.
