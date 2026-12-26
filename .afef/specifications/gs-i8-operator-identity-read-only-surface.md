---
schema_version: "0.2.0"
specification_id: "SPEC-0009"
title: "GS-I8 Operator Identity, Authorization, and Read-Only Surface"
owner: "Harry5174"
specification_status: active
delivery_status: implemented
dependencies:
  - "SPEC-0001"
  - "SPEC-0002"
  - "SPEC-0003"
  - "SPEC-0004"
  - "SPEC-0005"
  - "SPEC-0006"
  - "SPEC-0007"
  - "SPEC-0008"
supersedes: []
affected_paths:
  - ".afef/specifications/gs-i8-operator-identity-read-only-surface.md"
  - ".afef/work-records/gs-i8.yaml"
  - "migrations/versions/0007_gs_i8_operator_identity_surface.py"
  - "pyproject.toml"
  - "src/github_steward/adapters/github/oauth.py"
  - "src/github_steward/adapters/postgres/github_authorization.py"
  - "src/github_steward/adapters/postgres/metadata.py"
  - "src/github_steward/adapters/postgres/operator_identity.py"
  - "src/github_steward/adapters/postgres/operator_surface.py"
  - "src/github_steward/adapters/postgres/unit_of_work.py"
  - "src/github_steward/adapters/web/__init__.py"
  - "src/github_steward/adapters/web/browser_security.py"
  - "src/github_steward/adapters/web/github_webhook.py"
  - "src/github_steward/adapters/web/operator_auth.py"
  - "src/github_steward/adapters/web/operator_surface.py"
  - "src/github_steward/adapters/web/protected_forms.py"
  - "src/github_steward/adapters/web/templates/base.html"
  - "src/github_steward/adapters/web/templates/pull_request.html"
  - "src/github_steward/adapters/web/templates/repositories.html"
  - "src/github_steward/adapters/web/templates/repository.html"
  - "src/github_steward/application/oauth_login.py"
  - "src/github_steward/application/oauth_security.py"
  - "src/github_steward/application/operator_admin.py"
  - "src/github_steward/application/operator_sessions.py"
  - "src/github_steward/application/operator_surface.py"
  - "src/github_steward/application/protected_posts.py"
  - "src/github_steward/application/session_security.py"
  - "src/github_steward/cli.py"
  - "src/github_steward/domain/operator_identity.py"
  - "src/github_steward/ports/github_oauth.py"
  - "src/github_steward/ports/operator_identity.py"
  - "tests/__init__.py"
  - "tests/architecture/test_boundaries.py"
  - "tests/architecture/test_gs_i5_security_boundaries.py"
  - "tests/architecture/test_gs_i6_webhook_boundaries.py"
  - "tests/architecture/test_gs_i8_identity_boundaries.py"
  - "tests/architecture/test_gs_i8_oauth_boundaries.py"
  - "tests/architecture/test_gs_i8_session_boundaries.py"
  - "tests/contract/test_github_oauth.py"
  - "tests/contract/test_oauth_transport_concurrency.py"
  - "tests/integration/postgres/conftest.py"
  - "tests/integration/postgres/test_migrations.py"
  - "tests/integration/postgres/test_oauth_transactions.py"
  - "tests/integration/postgres/test_operator_identity.py"
  - "tests/integration/postgres/test_operator_sessions.py"
  - "tests/integration/postgres/test_protected_posts.py"
  - "tests/integration/postgres/test_schema_invariants.py"
  - "tests/integration/web/test_github_webhook.py"
  - "tests/integration/web/test_operator_auth.py"
  - "tests/integration/web/test_protected_posts.py"
  - "tests/postgres_safety.py"
  - "tests/unit/application/test_oauth_login.py"
  - "tests/unit/application/test_operator_admin.py"
  - "tests/unit/application/test_operator_sessions.py"
  - "tests/unit/domain/test_operator_identity.py"
  - "tests/unit/oauth_fakes.py"
  - "tests/unit/test_cli.py"
  - "tests/unit/test_postgres_safety.py"
  - "uv.lock"
acceptance_criteria:
  - id: "AC-0001"
    description: "GitHub OAuth authenticates the human, the numeric GitHub user ID is the only identity authority, a local OperatorAuthorization row authorizes operator access, the OAuth user token is transient identity-plane input disposed inside one adapter operation, and the repository data plane remains GitHub App/broker based."
  - id: "AC-0002"
    description: "Each login uses a durable server-side OAuthLoginTransaction that stores state and PKCE-verifier SHA-256 digests only, derives an S256 challenge, expires server-side within 600 seconds, is consumed atomically exactly once under a row lock, and is admitted only within a serialized bounded pending capacity."
  - id: "AC-0003"
    description: "The OAuth transport performs exactly one token POST and one GET /user with bounded response bodies, no redirects, strict JSON, refresh-token disposal, and an immediate non-queuing concurrency ceiling; no token handle or arbitrary request surface crosses the port."
  - id: "AC-0004"
    description: "Operator sessions persist session-token and CSRF-token digests only, bind the granting authorization version, enforce idle and absolute expiry, issue fresh credentials per successful login, replace only a valid presented session on reauthentication, and are invalidated by revoke and by regrant."
  - id: "AC-0005"
    description: "Protected browser POSTs use a route-local bounded application/x-www-form-urlencoded parser, same-origin Origin/Referer enforcement, CSRF cookie/form/database binding under locks, duplicate critical-input rejection, and commit nothing before every security validation succeeds."
  - id: "AC-0006"
    description: "Only READ_ONLY_OPERATOR capability exists, repository reads and refreshes require AUTHORIZED_READ with write_enabled false, local authority is revalidated on every request, and unknown or unauthorized repository targets produce an indistinguishable 404."
  - id: "AC-0007"
    description: "The read-only surface exposes exactly the public browser, protected GET, protected POST, and webhook routes listed in this specification, reads only local PostgreSQL truth, and performs no GitHub acquisition from any GET or manual refresh."
  - id: "AC-0008"
    description: "Assessment freshness projects NO_ASSESSMENT, CURRENT_FRESH, CURRENT_STALE, and SUPERSEDED_HEAD, refresh state projects REFRESH_NONE, REFRESH_PENDING, and REFRESH_PROCESSING, and the age rule reuses the GS-I4 domain evaluator rather than duplicating it."
  - id: "AC-0009"
    description: "Manual refresh is scheduler-only: it locks OperatorAuthorization, OperatorSession, and RepositoryAuthorization in that order, calls the GS-I7 scheduler guard, appends a mandatory audit event, and commits all of it in one unit of work."
  - id: "AC-0010"
    description: "LOGIN_SUCCEEDED, LOGIN_DENIED_NOT_AUTHORIZED, LOGOUT, REPOSITORY_REFRESH_REQUESTED, and PR_REFRESH_REQUESTED audit rows are appended atomically with their effects, OPERATOR_GRANTED and OPERATOR_REVOKED accompany administration, and PostgreSQL rejects every UPDATE or DELETE on operator_audit_event."
  - id: "AC-0011"
    description: "Templates render only explicit view models under Jinja2 autoescape and StrictUndefined, and every response produced by an operator route handler carries CSP, Cache-Control no-store, Referrer-Policy, nosniff, DENY framing, and Permissions-Policy headers set route-locally."
  - id: "AC-0012"
    description: "POST /webhooks/github keeps bounded raw body, exact-byte HMAC-SHA256, then parse, and browser cookie, CSRF, origin, session, and template logic never intercepts it."
  - id: "AC-0013"
    description: "Revision gs_i8_0007 is the sole child of gs_i7_0006, migrations 0001 through 0006 remain byte-identical to the accepted baseline, and upgrade, downgrade, and re-upgrade are proven on PostgreSQL 16."
  - id: "AC-0014"
    description: "Domain, ports, and application layers stay free of web, transport, persistence, and template technology; Jinja2 is the only added direct dependency; and the cumulative changed-path count stays within the 60-path ceiling."
  - id: "AC-0015"
    description: "Raw OAuth and browser secrets are redacted, non-serializable values; adapter and harness failures surface typed outcomes without chaining driver or transport exceptions; and no credential, token, code, raw state, verifier, or raw session or CSRF value is persisted, logged, or rendered."
  - id: "AC-0016"
    description: "Deterministic PostgreSQL proofs cover OAuth double-callback single-use, capacity serialization, first-grant serialization, login/revoke in both lock orders, concurrent logout, refresh/revoke, refresh/repository-deauthorization, and zero-mutation rejection."
---

# GS-I8 operator identity, authorization, and read-only surface

## Authority and provenance

This repository-owned specification records the GS-I8 implementation that exists
in the candidate promoted from exact accepted baseline
`d04a2f4b0dddf8b0a017f42be96f16713e9c7724` with tree
`6745c33148099d3ab5b40b5efa816077e1583c59`. It was written at Sprint 9
finalization from the implemented code, after Sprints 1 through 8 were accepted
by the Implementation Supervisor, and it describes that code as it is. It does
not claim to have preceded the implementation, and it does not reconstruct a
GS-I5 specification or rewrite GS-D2; AFEF-PROV-001 and AFEF-PROV-002 remain
non-blocking documentation provenance debt.

```yaml
design_authority:
  exact_baseline:
    commit: "d04a2f4b0dddf8b0a017f42be96f16713e9c7724"
    tree: "6745c33148099d3ab5b40b5efa816077e1583c59"
  authored_at: "GS-I8 Sprint 9 finalization, from the implemented tree"
  inherited_debt:
    - AFEF-PROV-001
    - AFEF-PROV-002
  gs_i8_status: "IMPLEMENTATION_COMPLETE_PENDING_INDEPENDENT_SECURITY_REVIEW"
```

## Identity boundary

GitHub OAuth authenticates the human. The only identity authority is the numeric
GitHub user ID returned by `GET /user`; the login is a bounded display snapshot
with no authority. A local `OperatorAuthorization` row, administered only through
the CLI, authorizes that numeric identity for operator access. The OAuth user
token is transient identity-plane input: it is obtained and used inside one
indivisible adapter operation and is never returned, persisted, logged, or reused.
The repository data plane is unchanged: read tokens continue to come from the
GS-I5 GitHub App identity and credential broker, and the operator OAuth client
secret is an `OAuthSecret` owned only by the OAuth adapter, incompatible with
installation tokens and rejected by the repository adapters and broker wire.

## OAuth security

- `OAuthLoginService.start` generates a 256-bit state and a 256-bit PKCE verifier
  with a CSPRNG, derives the RFC 7636 S256 challenge, and inserts a durable
  `OAuthLoginTransaction` row holding only SHA-256 digests of state and verifier.
- The insert runs after a transaction-scoped PostgreSQL advisory capacity guard,
  bounded cleanup of expired pending and retention-aged consumed rows, and a
  pending-count check; at or above `maximum_pending` (default 1024) the oldest
  pending rows are dropped to make room, so abandoned starts cannot block new
  logins. Rows locked by a completing login are kept; only when too few can be
  dropped does the start fail with `CAPACITY_EXHAUSTED` (HTTP 429). A fast flood
  can still push out logins in progress, so a public server also needs a
  per-client limit in front of `/auth/github/start`.
- Lifetime is server-side: `expires_at` is at most 600 seconds after `created_at`
  and PostgreSQL enforces it; the browser cookies carrying the raw state and
  verifier are `__Host-` cookies with the same bounded max-age.
- The callback is parsed strictly: query at most 4096 bytes, exactly one `code`
  and one `state`, each ASCII and at most 1024 characters, no malformed percent
  escapes, exactly one state cookie and one verifier cookie, and constant-time
  equality of query state and cookie state before any database access.
- Consumption locks the row by state digest, requires PENDING, unexpired, and a
  constant-time verifier-digest match, then marks it CONSUMED once; the consuming
  transaction commits before the code exchange, so a replayed or concurrent
  callback never obtains a second exchange eligibility.
- The transport performs exactly `POST https://github.com/login/oauth/access_token`
  and `GET https://api.github.com/user`, each on a fresh client with no redirects,
  identity encoding, 10-second timeouts, response bodies bounded at 65536 and
  262144 bytes, strict duplicate-rejecting JSON, a final-request policy allowlist,
  refresh-token disposal, and `type == "User"` plus integer `id` validation.
- Admission is a `BoundedSemaphore(8)` acquired non-blocking: excess operations
  fail immediately with `TRANSPORT_BUSY` (HTTP 503) rather than queueing.

## Sessions

- Successful login creates an `OperatorSession` with fresh 256-bit session and
  CSRF secrets; PostgreSQL stores only their SHA-256 digests, plus the granting
  `authorization_version`, timestamps, expiry columns, and a row version.
- Absolute lifetime is 28800 seconds and idle lifetime is 1800 seconds; validity
  requires no revocation, both expiries in the future, an ACTIVE
  READ_ONLY_OPERATOR authorization, and `authorization_version` equal to the
  current authorization version, so revoke and regrant both invalidate sessions.
- `OperatorSessionAuthenticator` is read-only. Bounded idle maintenance is a
  separate service that touches a locked row at most every 300 seconds using the
  expected row version, and cleanup deletes only retention-aged invalid rows.
  Cleanup runs after each successful login, in its own bounded transaction.
- Reauthentication with a valid presented session revokes that session and
  creates the new one in the same transaction; an unauthorized verified identity
  is audited and denied without touching an existing session.
- Revocation of an operator revokes all unrevoked sessions in UUID order inside
  the revoke transaction. Logout revokes exactly the presented session.

## Browser POST security

- Protected forms accept only `application/x-www-form-urlencoded` (optional
  UTF-8 charset), stream at most 4096 bytes, decode strictly with at most 8
  fields, reject malformed percent escapes and control characters, and require
  every critical field, including `csrf_token`, exactly once.
- Duplicate session or CSRF cookies are rejected; then a single `Origin` header
  must equal the configured public origin, and only when no `Origin` is present
  may a single `Referer` prove the same origin.
- CSRF binds three values: the raw cookie and form values compare in constant
  time, and the resulting digests compare in constant time against the locked
  session row inside the transaction that performs the mutation.
- The transaction locks `OperatorAuthorization` first, then the session row,
  revalidates authority and validity under both locks, and only then runs the
  mutation and audit; any rejection raises before commit so nothing is written.

## Authorization

- `OperatorCapability` has exactly one member, `READ_ONLY_OPERATOR`, enforced by
  PostgreSQL check constraint; `OperatorAuthorizationStatus` is ACTIVE or
  REVOKED with a monotonically increasing version.
- `github-steward operator grant|revoke|list --github-user-id N` uses the local
  `OperatorAdminService` and `GITHUB_STEWARD_DATABASE_URL`, never GitHub;
  first grants are serialized by an identity-scoped advisory lock.
- Repository authority is the existing GS-I5 `repository_authorization` row and
  every operator read requires `capability == AUTHORIZED_READ` and
  `write_enabled IS FALSE`; manual refresh locks that row with `FOR UPDATE`.
- Nonexistent, unauthorized, and deauthorized repositories or pull requests share
  one generic 404 response on GET and POST, so enumeration is not possible.

## Read-only surface

| Route | Class | Behaviour |
|---|---|---|
| `GET /` | public browser | 303 to `/repositories` for a valid session, otherwise `/login`; renders no data |
| `GET /login` | public browser | static sign-in link only |
| `GET /auth/github/start` | public browser | starts a durable OAuth transaction, sets `__Host-` state and PKCE cookies, 303 to GitHub |
| `GET /auth/github/callback` | public browser | strict parse, consume, exchange, login; 400/403/503 on failure, 303 with fresh session cookies on success |
| `GET /repositories` | protected GET | authorized repositories with refresh overlay |
| `GET /repositories/{repository_id}` | protected GET | repository detail and refresh form |
| `GET /repositories/{repository_id}/pulls` | protected GET | bounded pull-request page (`page` 1..10001, `page_size` 1..100, default 50) |
| `GET /repositories/{repository_id}/pulls/{pull_number}` | protected GET | pull detail, latest persisted assessment, freshness, refresh form |
| `POST /logout` | protected POST | revoke presented session plus LOGOUT audit; 303 to `/login` and cookie clearing |
| `POST /repositories/{repository_id}/refresh` | protected POST | scheduler-only repository refresh plus audit; 303 |
| `POST /repositories/{repository_id}/pulls/{pull_number}/refresh` | protected POST | scheduler-only pull-request refresh plus audit; 303 |
| `POST /webhooks/github` | webhook ingress | unchanged GS-I6/GS-I7 boundary composed beside browser routes |

Protected GETs require a single valid session cookie (otherwise 303 to
`/login`), a CSRF cookie whose digest matches the stored session digest
(otherwise 403), optional bounded maintenance (failure 401), and read only the
local PostgreSQL projection: `repository_authorization`,
`current_observation_pointer`, `canonical_observation`,
`preparedness_assessment`, `analysis_view`, `scheduled_refresh`, and
`work_record`. A persisted pull request whose anchor repository differs from the
requested authority is treated as not found. No GET or manual refresh invokes the
OAuth transport, GitHub repository adapters, or credential broker.

## Freshness

`AssessmentFreshness` is `NO_ASSESSMENT` without a persisted assessment,
`SUPERSEDED_HEAD` when the latest assessment head differs from the current
locally tracked head, and otherwise `CURRENT_FRESH` when the GS-I4 domain
evaluator `evaluate_freshness(evidence_sealed_at, now)` returns FRESH and
`CURRENT_STALE` for every other evaluator result. The 600-second inclusive age
rule lives only in `github_steward.domain.preparedness`; GS-I8 calls it and does
not duplicate it. `RefreshState` is `REFRESH_PROCESSING` when a PROCESSING work
record exists above the settled generation, `REFRESH_PENDING` when the requested
generation exceeds the settled generation, and otherwise `REFRESH_NONE`. A
superseded assessment is labelled a previous assessment; it is never presented
as current truth, and READY_FOR_HUMAN_REVIEW is explained as not meaning
approved, merge ready, correct, secure, or deployable.

## Manual refresh

Manual refresh is scheduler-only: it creates durable GS-I7 scheduler demand and
never acquires from GitHub inline. `ManualRefreshService` runs inside the shared
protected-POST transaction on one `PostgresUnitOfWork` connection, in the
canonical lock order:

```text
OperatorAuthorization (advisory lock + FOR UPDATE)
→ OperatorSession (FOR UPDATE, revalidated)
→ RepositoryAuthorization (FOR UPDATE, AUTHORIZED_READ and write_enabled false)
→ scheduler guard (existing request_refresh serialization)
```

A pull-request refresh additionally requires a locally known current pointer.
Then `request_refresh(target, now=now, next_due_at=now)` records demand and the
mandatory `REPOSITORY_REFRESH_REQUESTED` or `PR_REFRESH_REQUESTED` audit row is
appended in the same unit of work before commit. Audit failure rolls back the
scheduler demand and any materialized work. No session maintenance runs on this
path, and a rejected request leaves every table unchanged.

## Audit

`OperatorAuditEventV1` is a closed metadata inventory: kind, time, result, and
optional numeric user, session, repository, pull number, and authorization
version. Mandatory atomic events are `LOGIN_SUCCEEDED`,
`LOGIN_DENIED_NOT_AUTHORIZED`, `LOGOUT`, `REPOSITORY_REFRESH_REQUESTED`, and
`PR_REFRESH_REQUESTED`; administration writes `OPERATOR_GRANTED` and
`OPERATOR_REVOKED`. Each is appended in the root transaction of the effect it
records, and `trg_operator_audit_event_reject_mutation` makes PostgreSQL reject
every UPDATE or DELETE on `operator_audit_event`, including statements that
match no row. `gs_r1_0008` adds the same rejection for TRUNCATE. The table owner
can still disable triggers, so this prevents accidents, not a hostile owner.

## Web security

Templates are rendered by a Jinja2 environment with `select_autoescape` enabled
by default and `StrictUndefined`; they receive only explicit frozen view models
and a `CsrfFormView` created after validating the presented CSRF cookie against
the stored digest. No raw row, service, token, or credential crosses the
template boundary. Every response an operator route handler produces is passed
through `secure_response`, which sets the headers below route-locally, without
global middleware. The framework's own plain-text 404, 405, and 500 responses do
not carry them; they contain no operator data.

```text
Content-Security-Policy: default-src 'none'; style-src 'self'; img-src 'self' data:;
  script-src 'none'; connect-src 'self'; form-action 'self'; frame-ancestors 'none';
  base-uri 'none';
Cache-Control: no-store
Referrer-Policy: same-origin
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Permissions-Policy: accelerometer=(), camera=(), geolocation=(), gyroscope=(),
  magnetometer=(), microphone=(), payment=(), usb=()
```

All four cookies use the `__Host-` prefix with Secure, HttpOnly, SameSite=Lax,
and Path=/. `OperatorWebConfiguration` requires an https public origin and a
callback of exactly `/auth/github/callback` on that origin.

## Webhook isolation

`github_webhook_route` returns the unchanged GS-I6 boundary so it can be
composed beside the browser routes. The invariant remains:

```text
bounded raw body → exact-byte HMAC-SHA256 → parse
```

Browser cookies, CSRF, same-origin, session, Jinja2, and operator projection
logic never intercept or wrap the webhook route, and the webhook has no browser
dependency. The only GS-I8 change to the webhook adapter is the route factory.
Webhook work runs on Starlette's thread pool and browser work on the event loop's
default executor, so slow logins cannot hold up webhook deliveries.

## Persistence and migration

`gs_i8_0007` follows `gs_i7_0006` and creates exactly four
tables from a frozen migration-local schema: `oauth_login_transaction`,
`operator_authorization`, `operator_session` (foreign key to the authorization),
and `operator_audit_event`, with digest, lifetime, status, and expiry-ordering
check constraints and the append-only trigger. Downgrade drops them, including
every audit row, so export `operator_audit_event` first if the history matters.
`gs_r1_0008` follows it and adds only the TRUNCATE guard. Migrations
0001 through 0006 are byte-identical to the accepted baseline. `PostgresUnitOfWork`
exposes the four operator repositories on the same connection and root
transaction as the scheduler and repository-authorization repositories, which is
what makes manual refresh and audit atomic.

## Tests and validation

Unit, contract, architecture, web, and PostgreSQL 16 integration tests use fake
OAuth transports, synthetic credentials, deterministic clocks, and disposable
databases. They prove digest-only persistence, single-use consumption,
capacity and transport ceilings, credential redaction, session invalidation,
form and origin bounds, zero-mutation rejection, IDOR-safe 404s, freshness
delegation, superseded-head labelling, template escaping, header policy,
webhook independence, migration cycling, and the concurrency matrix in AC-0016.
The Sprint 3 test-credential disclosure (GS-I8-S3-SEC-001) led to
`tests/postgres_safety.py`, which keeps driver exception chains out of harness
diagnostics; it is regression-tested with synthetic values only. The GS-I7
runtime tests remain order-sensitive when they reuse a shared session database
(GS-I8-OBS-DB-ISOLATION); they pass in fresh isolated database state, and that is
the authoritative runtime validation.

## Explicit non-goals

GS-I8 provides no GitHub repository writes, no browser JWT, no OAuth or session
framework, no Redis or other external store, no SPA or JavaScript application,
no inline GitHub acquisition from any GET or manual refresh, no additional
operator capability beyond READ_ONLY_OPERATOR, no GitHub permission expansion,
and no production deployment, release, tag, push, merge, or integration.
