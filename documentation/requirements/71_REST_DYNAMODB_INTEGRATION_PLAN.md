# 71. REST integration with the DynamoDB / S3 / S3 Vectors data plane — plan

**Status (2026-12-01): WP0, WP1 done; WP2–WP6 partly delivered (see the findings ledger: 102 of 760 IDs `DONE`); WP7–WP11 not started.** Every store flag still defaults to `postgres`. Decision 4 (2026-12-01) removes Neon entirely, including the authoring plane; see the Neon removal tracker at the end.
Branch: `feature/dynamo-integration-test`. Companion to
[requirement 70](70_DYNAMODB_AND_S3_VECTORS_ADOPTION_PLAN.md), which designed the data plane and copied the
Neon data into it (`dev`). This document plans the **`mathbank-rest` changes** that make the service use
those stores, and makes sure **every REST change suggested in the
[per-schema documents](../database/schemas/)** is carried out. Those documents were written against
PostgreSQL; their findings (§4 of each) and endpoints-to-build (§5.3) are re-targeted here to the new
stores.

Related: [database README](../database/README.md) · [REST CRUD design guide](../database/REST_CRUD_DESIGN_GUIDE.md) ·
[findings register (CSV)](../database/findings_register.csv) ·
[migration toolkit](../../mathbank-db/aws/README.md) · [executed runs](../../mathbank-db/aws/runs/README.md).

## 0. Summary

| Question | Decision |
|---|---|
| How does REST reach the new stores? | A **store layer**: one `Protocol` per bounded context with a `postgres` and a `dynamodb` implementation, chosen per context by a flag. Routers and domain modules stop containing SQL and never import boto3 (guide §2). |
| One service or two? | **One codebase, two apps.** `app_runtime` (no PostgreSQL credentials) serves learners, agents and live traffic. `app_admin` (PostgreSQL) serves authoring, import and review. A combined `main.py` stays for local dev. |
| What changes first? | **WP1**: the security and contract findings that are wrong today (answer-key exposure, GET with side effects, client-supplied grading, no account status check). They are fixed on the PostgreSQL stores so the content copied to DynamoDB is correct. |
| How is "all findings addressed" enforced? | [findings_register.csv](../database/findings_register.csv): 760 IDs, each routed to a work package with a status. A CI check fails a PR that closes a work package while any of its IDs is not `DONE` or `DECLINED` with a test or reason. |
| How is it tested? | Three levels: moto unit tests, dual-backend contract parity (same test, both stores), and integration tests against a real **`test`** environment of the data plane. Never against the migrated `dev` data. |
| Effort | About **36 engineer-weeks** on the REST side, in 12 work packages (§3). Some overlap the phases M0–M10 of requirement 70. |

## 1. What the REST service looks like today

Measured on this branch from `mathbank-rest/src/mathbank_rest/` and the generated static route trace
(`documentation/database/generated/endpoints.json`).

| Fact | Value |
|---|---|
| Size | 35,700 lines of Python; 28 routers registered in `main.py`; **401 routes** in the static trace |
| Database access | One SQLAlchemy engine in `db/postgres.py` (`settings.postgres_dsn`). 66 modules name a registered table. The 90 modules listed in Appendix B contain about **1,900 SQL call sites** (`text(` or `conn.execute(`); `text(` alone appears 1,070 times across the package. |
| Of those modules | Of the 66, 25 touch tables that move to DynamoDB. 19 of those also touch tables that stay in PostgreSQL or the read model, so they must be split |
| Tests | 87 test files. Many are "live" tests that run only when an env flag points at a real database (`MATHBANK_LIVE_STEP_RUNTIME_TEST`, `SOCRATIC_DB_TESTS`, `ROUTE_DB_TESTS`) and roll back |
| Auth | `security.py`: bcrypt + 7-day JWT with no account-status check; one shared `X-Admin-Api-Key`; Socratic staff cookie in `socratic_auth.py` |
| Deployment | `lambda_handler.py` (Mangum) for the API, `socratic_lambda.py` for Socratic, `outbox_worker.py` as a CLI |

### 1.1 Route classification against the placement register

Each route's tables (from the static trace) were classified with the placement in
[requirement 70 Appendix A](70_DYNAMODB_AND_S3_VECTORS_ADOPTION_PLAN.md#appendix-a--placement-register-all-229-tables).
The full per-router table is in [Appendix A](#appendix-a--route-classification-by-router).

| Class | Routes | Meaning for REST |
|---|---:|---|
| **RUNTIME** | 144 | Learner/staff runtime on DynamoDB tables. Moves to `app_runtime` behind a store. |
| **AUTHORING** | 112 | Reads or writes authoring tables that stay in PostgreSQL. Stay in `app_admin`. |
| **CONTENT-READ** | 63 | Public or learner reads of authored content. Served from the `mb-content` read model. |
| **MIXED** | 46 | Touch both planes. Analysed below. |
| **VECTOR** | 8 | Search and similarity. Move to the S3 Vectors adapter. |
| **NO-TABLE** | 28 | The static trace found no table (geometry, notifications, health, some tutor routes). **They need a manual check**, not an assumption of "no database". |

**The 46 MIXED routes are not 46 problems:**

| Why mixed | Routes | Resolution |
|---|---:|---|
| Only write `pipeline.outbox_event` or `audit.action_log` besides DynamoDB tables | 21 | The outbox producers become DynamoDB Streams consumers; audit rows go to `mb-audit` in the same transaction (§2.6). Not mixed after WP5–WP9. |
| Read a table labelled "PG only" in the register that the C6 design already projects into the read model (`pedagogy.solution_step_technique`, `problem_enrichment`, `taxonomy_edge`, `search.embedding_model`, `search.representation`) | 9 | Register correction (Appendix C), then served from `mb-content`. |
| Live-session routes that INSERT into `activity.definition` for inline activities | 16 | The C3 design keeps inline definitions as `ACTDEF` items in `mb-live`. A real change in `live_runtime`, not a split. |

## 2. Target architecture in REST

### 2.1 Two apps, one codebase

```mermaid
flowchart LR
  subgraph code[mathbank_rest package]
    routers[routers/*] --> services[domain modules<br/>pure transitions]
    services --> stores[stores/&lt;context&gt;/ Protocol]
    stores --> pgimpl[postgres.py]
    stores --> ddbimpl[dynamodb.py]
  end
  rt[app_runtime Lambda<br/>no DSN] --> routers
  adm[app_admin Lambda<br/>DSN, read-only DynamoDB] --> routers
  dev[main.py combined<br/>local dev] --> routers
  ddbimpl --> ddb[(DynamoDB mb-*)]
  ddbimpl --> s3[(S3)]
  stores --> vec[vector_store<br/>pgvector or S3 Vectors]
  pgimpl --> pg[(Neon PostgreSQL)]
```

- `mathbank_rest/profiles.py` declares which routers each profile mounts. `main.py` keeps working and
  mounts everything. `app_runtime.py` and `app_admin.py` mount their own sets. The runtime profile
  **fails to start if a PostgreSQL DSN is configured**, which is how WP11 proves the runtime does not use it.
- Routers that mix planes are split by route, not by file: the learner-facing half moves to the runtime
  profile and the staff half to admin (counts in Appendix A).
- `lambda_handler.py` selects the profile from `MB_APP_PROFILE`; `socratic_lambda.py` stays separate.

### 2.2 Store layer

Layout (from the C1–C6 designs, one package per context):

```
mathbank_rest/stores/
  __init__.py        get_store(ctx) -> picks postgres|dynamodb|frozen from settings / SSM
  ddb.py             shared DynamoDB toolkit (§2.3)
  content/ learner/ exam/ live/ media/ artifacts/ geometry/ jobs/ notify/ socratic/ agent_sessions/ audit/
     protocol.py     typing.Protocol per aggregate + dataclasses for inputs/outputs
     postgres.py     today's SQL moved here verbatim from routers/services
     dynamodb.py     item mappers + transactions from the context design
     uow.py          unit of work where a request commits several items atomically
```

- **Domain modules become "load → pure transition → commit".** `step_runtime`, `quiz_runtime`,
  `live_runtime`, etc. keep their business rules and lose their SQL. This is also what makes the 19
  mixed modules tractable.
- **Flags**: `<CONTEXT>_STORE=postgres|dynamodb|frozen` read at cold start and refreshed every 60 s from SSM
  (`/mathbank/<env>/stores/<ctx>`). `frozen` rejects writes with `503 Retry-After` for the cutover window
  (requirement 70 §7). `readonly` (learner design) serves reads from DynamoDB while writes still go to PostgreSQL
  during a rehearsal.
- **No dual writes.** A store instance writes to exactly one backend. Parity is checked by tests and
  reconciliation jobs, not by writing twice.

### 2.3 Shared DynamoDB toolkit (`stores/ddb.py`)

| Helper | Purpose |
|---|---|
| `table(ctx)` / key builders | Table names `mb-<ctx>-<env>`; `student_pk()`, `unique_key()`, GSI key helpers; one place for key prefixes |
| `cas_update()` | `UpdateItem` with `version = :expected`, bumps `version` and `updated_at`; maps `ConditionalCheckFailed` to `409 {"detail":"revision_conflict","current_revision":n}` |
| `transact()` | `TransactWriteItems` with cancellation-reason mapping: sentinel clash → 409 with the field name, condition on a version → 409, validation → 422. No `IntegrityError`-style 500s. |
| `sentinel_put()` | `UNIQUE#<field>#<value>` item with `attribute_not_exists` for UNIQUE constraints |
| `idempotent()` | Standard `Idempotency-Key` handling: receipt item written **in the same transaction** as the effect, bound to the caller, replaying the stored response |
| `sign_token()` / `verify_token()` | HMAC-signed opaque `next_token` for pagination (never raw `LastEvaluatedKey`) |
| `s3_ref` | Resolves `<attr>_ref = {bucket,key,sha256,bytes}`: fetch with size and SHA-256 check, or presign. Student-owned writes use `offload/<table>/students/<sid>/…` exactly as the migration does. |
| Retries and metrics | Adaptive retry config, jitter on throttling, structured logs per call (`ctx`, operation, consumed capacity) |
| Guards | A lint test fails on `scan(` in `stores/**` request paths; runtime IAM denies `Scan` and `BatchWriteItem` (requirement 70 §13 C1) |

### 2.4 Content read model

`stores/content` reads the `mb-content` items and S3 snapshots that the migration populated and that the
publisher will keep current. Learner-safe and server-only halves are separate items, so a learner
serializer cannot reach an answer key by accident. Frequently read items (catalogue, competition lists) are
cached in Lambda memory with the item `revision` as the cache key.

### 2.5 Vector store adapter

`mathbank_rest/vector_store.py` defines one protocol (`query(index, vector, k, filter)`, `get(keys)`,
`put(batch)`, `delete(keys)`), with `pgvector` and `s3vectors` implementations (flag `VECTOR_STORE`).
`db/vector_search.py`, `db/step_search.py`, `db/hybrid_search.py` call it instead of SQL. Step search keeps
exact scoring for small eligible sets and uses filtered ANN with oversampling otherwise (C6 design).
Index names come from [aws/s3/vector_indexes.py](../../mathbank-db/aws/s3/vector_indexes.py), the same
catalog the migration used.

### 2.6 Events: stream consumers replace outbox producers

Runtime routes stop writing `pipeline.outbox_event`. The consumers move to `mathbank_rest/workers/`
(DynamoDB Streams → Lambda, idempotent by event id): `learner_analytics`, `notifications`, `usage_counters`,
`mastery_cohort`, `mastery_repair`, `audit_export`, `abandon_stale`, `learner_erasure`. The authoring side
keeps `pipeline.outbox_event`; `outbox_worker.py` becomes the **relay** that feeds the publisher (C6/C7).

### 2.7 Cross-cutting security and contract changes

| Change | Where | Source finding groups |
|---|---|---|
| Account status and `token_version` checked on every learner request (cached 30 s); Cognito email-link requires a verified email | `security.py`, `IdentityStore` | LRN (account takeover, no disable) |
| Staff login as the admin identity: legacy `/v1/admin/*` routes accept the staff session (cookie + CSRF + capability) and record the real actor; the shared admin key becomes a service credential audited as `service:admin-key` | `security.py`, `socratic_auth.py` | AUD, LIV, ORC (audit identity), C7 |
| **Separate learner and admin response models.** Answer keys, solutions, teacher evidence and confidence never appear in a learner model. A snapshot test fails if a forbidden field appears before entitlement. | every learner-facing router | QUZ, ACT, PMC, PSF, LRN, VIS |
| GET is side-effect free. Enrichment moves behind an authenticated `POST` or a queue. | `routers/pedagogy.py`, `tutor.py`, hints | KNP, PSF |
| Server-side grading: clients cannot send `is_correct`, `hint_count`, `source` | `routers/learner.py` | LRN |
| Standard `Idempotency-Key` on learner and staff writes, bound to the actor | `stores/ddb.idempotent`, `routers/*` | LRN, LIV, QUZ |
| Paid calls (embeddings, hints) require auth and a per-learner rate limit | `vector_store`, `step_tutor` | SRC, ART, PSF |
| Uniform pagination `{items, limit, next_token}`; `total` only where a counter item exists | list endpoints | all E items |
| `GET /v1/problems*` stops returning `official_answer` to anonymous callers (flag `CONTENT_PUBLIC_ANSWERS`, recommended off) | `routers/v1.py` | open decision 7 of requirement 70 |

### 2.8 Configuration

New settings in `config.py` (all with safe defaults that keep today's behaviour):
`APP_PROFILE`, `<CTX>_STORE` for each context, `VECTOR_STORE`, `DDB_ENV`, `DDB_TABLE_<CTX>`,
`DATA_BUCKET`, `CONTENT_BUCKET`, `VECTOR_BUCKET`, `NEXT_TOKEN_KEY_PARAM`, `IDEMPOTENCY_TTL_DAYS=7`,
`AUTH_STATUS_CACHE_SECONDS=30`, `CONTENT_PUBLIC_ANSWERS`, plus the per-context options named in the C1–C6
designs. `postgres_dsn` becomes optional at import time.

### 2.9 Local development (UI + backend, real DynamoDB)

Local runs must use real AWS, not emulators. The `dev` environment holds the migrated data; `test` is empty and used only by the integration suite.

1. `aws login --profile aws-sutanu-admin` (any profile with access to account 848941468793, us-east-2).
2. In `mathbank-rest/.env`: `MB_AWS_PROFILE=<profile>`, `DDB_ENV=dev`, and `<CTX>_STORE=dynamodb` for each context to exercise (e.g. `LEARNER_STORE=dynamodb`); `VECTOR_STORE=s3vectors` once WP2 lands.
3. `make aws-check` (add `WRITE=1` for a write/read/delete round trip, `CTX="learner exam"` to narrow). It verifies credentials, every table ACTIVE, both buckets and the S3 Vectors bucket, and prints the exact `aws login` command if credentials are missing or expired.
4. `make run` (combined app), `make run-runtime` (no Postgres engine) or `make run-admin`; then the web/live apps as usual.

Guard rails: a context set to `dynamodb` makes startup fail fast with an actionable message when AWS is unreachable (`DDB_STARTUP_CHECK=false` disables it); `GET /health/stores?deep=true` re-runs the check (503 on failure); `python -m mathbank_rest.stores.doctor` is the same check as a CLI; the doctor warns when `DDB_ENV=prod`. With every store on `postgres` (today's default) nothing calls AWS. Integration tests always target `test` (`make test-ddb-integration`), never `dev`.

### 2.10 Pydantic models for DynamoDB items and JSON content

Every DynamoDB item and every S3 JSON document the service touches has a pydantic model; stores never pass raw dicts.

| Piece | Where | What it guarantees |
|---|---|---|
| `DdbItem` base, `S3Ref`, `UtcDateTime`, `JsonDoc` | `models/base.py` | `PK`/`SK`/`type`/`version`/`ttl`/`updated_at`/GSI keys; one registry keyed by `(context, type)`; `from_item` (lenient: unknown attributes kept) and `to_item` (strict: undeclared attributes rejected, canonical UTC timestamps, lossless); an attribute is inline **or** `<attr>_ref`, never both; `resolve(attr)` returns the offloaded JSON typed, with size and SHA-256 verified |
| Item models (generated) | `models/ddb/<ctx>.py`: 98 types in 8 contexts | Strict scalars (`StrictStr/Int/Bool/Float`), `UUID`, `UtcDateTime`, nested `JsonDoc` records for structured JSON, PK/SK key-shape regexes, a discriminated union per context |
| Item models (hand-written) | `models/manual/{media,artifacts,jobs,notify}.py`: 22 types | Contexts that were empty in `dev`; written from the migration specs and the doc 70 designs |
| S3 JSON documents (generated) | `models/docs/{content,offload}.py`, `registry.DOC_MODELS` | Release snapshot, six catalogue snapshots, and the JSON of every offloaded attribute |
| Refinements | `models/overrides.py` | Stricter contracts (e.g. status `Literal`s) added by a work package; replace the generated model of the same `(ctx, type)` |
| Typed store layer | `stores/typed.py` | `get/require/batch_get/query/put/put_new/tx_put/update`: reads validate into models (drift raises `ItemSchemaError`, 500), writes are strict, large attributes are offloaded then re-validated, updates validate each changed attribute before the conditional write |

Rules: (1) `stores/<ctx>/dynamodb*.py` use `stores.typed` only (`tests/stores/test_typed_only_lint.py`); (2) request and response bodies stay separate pydantic models from item models, so an item model is never returned to a client (answer keys, `password_hash`); (3) a work package that adds an item type adds or refines its model in the same commit.

Generation and proof: `make ddb-models` profiles the live environment (every item grouped by `type`, S3 documents by family, PK/SK shapes) and regenerates the modules. `make ddb-models-validate` reads **every** item and a sample of every S3 document and requires `from_item` to succeed and `to_item()` to reproduce the stored item exactly. The migration can gate its own writes with `MB_VALIDATE_MODELS=1|warn` (`mathbank-db/aws/dynamo/models_gate.py`).

**Result on `dev`:** 394,574 items (98 types) and the 17 S3 document families validate with 0 failures and a lossless round trip (content 391,545; learner 1,079; exam 1,055; live 344; socratic 93; agent-sessions 445; geometry 9; audit 4; 300 release snapshots sampled). Validation found and fixed four generator gaps before it passed: nested nulls inside lists, depth-capped maps losing `null`, list types inferred from too small a sample, and lax coercion (`"yes"` became `True`; scalars are now strict). It also found that `LearnerProfile` never declared `updated_at`, which `cas_update` always writes, so `updated_at` is a base attribute.

Limits: generated models are the contract of the **migrated** data, so a required attribute the migration always wrote (e.g. `legacy_source` on `OUTCOME`) may not exist on items new code creates; the store that writes the type refines the model in `overrides.py`. Enumerations are `str` with an `# observed:` comment, not `Literal`, until a refinement adds the CHECK-backed set.

## 3. Work packages

Sizes are from the module inventory in [Appendix B](#appendix-b--module-inventory-per-work-package).
"Phase" is the matching phase of requirement 70 §6. Each work package is one or more PRs; all flags default
to today's behaviour until the cutover step of that work package.

| WP | Scope | Modules / lines / SQL sites | Findings (primary) | Depends on | Phase | Effort |
|---|---|---|---:|---|---|---:|
| **WP0** Foundations | Store layer skeleton, `ddb.py`, flags, app profiles, config, test harness, `make` targets, findings check | new | — | — | M0 | 3 EW |
| **WP1** Pre-copy fixes | Security/contract findings on the PostgreSQL stores | 8 / 1,614 / 8 | 20 | WP0 | M1 | 2 EW |
| **WP2** Vectors | `vector_store` adapter; vector/step/hybrid search; similarity rebuild; embedding sync | 4 / 830 / 22 | 24 | WP0, WP1 | M2 | 2 EW |
| **WP3** Jobs, notifications | Studio queue client, notification store and consumer | 2 / 226 / 2 (+ manim-studio) | 27 | WP0 | M3 | 1.5 EW |
| **WP4** Content read model | `stores/content`, public/content reads, publisher client, caches | 12 / 2,576 / 129 | secondary on 200+ | WP1, WP2 | M4 | 4 EW |
| **WP5** Learner runtime | Identity, attempts, mastery, step runtime, diagnosis, recovery, micro-course runtime | 9 / 3,774 / 274 | 71 | WP4 | M5 | 5 EW |
| **WP6** Exams | Quizzes, mock exams, exam-agent routes, question pool | 4 / 2,239 / 147 | 32 | WP4, WP5 | M6 | 2.5 EW |
| **WP7** Live and lessons | Live sessions, activities, widgets, presentation plans, gateway cursor | 6 / 2,928 / 208 | 74 | WP4, WP5 | M7 | 3 EW |
| **WP8** Media, artifacts, geometry | Attempt media, artifacts, geometry scenes, presigned URLs | 11 / 4,243 / 178 | 78 | WP4, WP5 | M8 | 3 EW |
| **WP9** Socratic, ADK, audit | Socratic Studio store, DynamoDB ADK session service, `mb-audit` | 8 / 2,032 / 86 | 29 | WP5 | M9 | 2.5 EW |
| **WP10** Authoring plane | Admin app split, publish-path outbox+audit, C7 findings and endpoints | 28 / 13,666 / 868 | 405 | WP0 (starts early), feeds WP4 | M1, M4 | 8 EW |
| **WP11** Decommission | Remove runtime PostgreSQL code and DSN, drop moved tables, regenerate docs | — | — | all | M10 | 1 EW |

WP6–WP9 run in parallel after WP5. WP10 starts with WP1 because the admin split and publish-path fixes are
prerequisites of the publisher.

### WP0 Foundations

- Create `stores/` with `get_store()`, the `Protocol` skeletons and `ddb.py` (§2.3), with moto tests.
- Add `profiles.py`, `app_runtime.py`, `app_admin.py`; teach `lambda_handler.py` the profile switch; the
  runtime profile refuses a DSN.
- Settings (§2.8) and `Makefile` targets: `test-ddb`, `test-ddb-integration`, `findings-check`.
- Parity harness (§5) and the findings CSV check.
- **Gate:** existing tests unchanged and green; runtime app starts with stub stores and no DSN.

**WP0 delivered (all under `mathbank-rest/`):**

| Deliverable | Files |
|---|---|
| Store registry, per-context flags (`<CTX>_STORE`, optional SSM override), `frozen[:backend]` proxy that serves reads and returns 503 `Retry-After` for writes, `override_store()` for tests, `/health/stores` | `stores/__init__.py` |
| Domain errors and their HTTP mapping (404, 409 `revision_conflict` / `unique_violation` / `condition_failed`, 422 `idempotency_key_reused`, 400 `invalid_next_token`, 501, 503) | `stores/errors.py` |
| DynamoDB toolkit: `cas_update`, `transact` with cancellation-reason mapping, `sentinel_put`, `query_page` with signed pagination tokens, `batch_get`, `run_idempotent`, S3 `offload` / `load_attr` / `resolve_ref` / `presign`, `uuid7`. No scan helper. | `stores/ddb.py` |
| App profiles: router partition (every router in exactly one group), `app_runtime.py`, `app_admin.py`, Lambda profile switch, runtime guard that makes `db.postgres.engine` raise, shared `OPENAPI_TAGS`; `main.py` still mounts everything | `profiles.py`, `app_runtime.py`, `app_admin.py`, `openapi_tags.py`, `db/postgres.py`, `lambda_handler.py`, `main.py` |
| Settings (§2.8) | `config.py` |
| Dual-backend parity harness | `tests/parity/` |
| Findings ledger check | `scripts/findings_check.py` |
| Make targets `test-ddb`, `test-ddb-integration`, `findings-check`, `findings-gate`; `moto` dev dependency; `ddb_integration` marker | `Makefile`, `pyproject.toml` |

**WP0 gate results.** The full existing suite: 965 passed, 0 failed (158 live-database tests skipped as before).
`make test-ddb`: 97 passed (toolkit on moto including concurrent-writer and idempotency races, flags, error mapping, profiles,
parity harness, findings check, no-scan lint). `make test-ddb-integration` against the real `test` environment: 6 passed
(the environment was provisioned with `make aws-provision AWS_ENV=test`, 12 tables, 2 buckets, 12 vector indexes, no data;
tests clean up after themselves and left 0 items and 0 objects).

The integration run found a defect that moto did not: botocore presigns S3 URLs against the global host
`bucket.s3.amazonaws.com`, which answers `307` for a bucket outside us-east-1. The S3 client now uses SigV4 with virtual-hosted
addressing, giving the regional host; a moto test now asserts it.

### WP1 Pre-copy fixes (on PostgreSQL)

Must land first, because the read model and `mb-exam`/`mb-learner` should not inherit these defects.
- Learner serializers without answer keys for micro-course pages, runtime and activities; hints leak-checked
  (level 4); learner event feed filtered; widget-spec reads owner-scoped.
- `GET /v1/tutor/learning-context` and coach no longer enrich or call paid models; enrichment is
  `POST`-only and authenticated.
- `POST /v1/learner/attempts` ignores client-sent grading fields (deprecated, then 410).
- `get_current_student_id` checks account `status`; Cognito linking requires a verified email.
- **WP1a Staff login for admin routes (decision 2).** A `require_admin` dependency accepts either the staff
  session (cookie + CSRF + capability, from `socratic_auth`) or the legacy `X-Admin-Api-Key`. It returns an
  `Actor(kind="staff"|"service", id)`; routers pass the actor to the store, and audit rows carry it. The
  Socratic capabilities map to admin scopes (`manage_users` → user/students admin, `publish` → release
  publish, `author` → authoring writes). Routes that mutate content require a staff actor once WP10 lands;
  the shared key keeps read-only and service use.
- `CONTENT_PUBLIC_ANSWERS` flag introduced (default as decided).
- **Gate:** the WP1 IDs `DONE`; serializer snapshot tests pass.

**Delivered (commit `914fdc2`, 16 IDs DONE, `make findings-check WP=WP1` passes):**
- Answer keys: anonymous micro-course reader/runtime no longer select keys or per-option explanations (explanation only after answering); theorem assets are `VALID`-only with no raw `uri`; the web course player grades through the server.
- Side effects/paid calls: learning-context GET never enriches (`POST .../enrich` is authenticated and rate limited); anonymous search is lexical-only (`semantic_requires_sign_in`); per-caller search bucket; cohort floor `cohort_min_students=10`; REJECTED concept/technique tags excluded from public reads and mastery.
- Identity: `student_profile.status` enforced on every learner request (migration `055_student_status.sql`, admin disable/enable with audit); Cognito onboarding no longer links by email unless `email_verified`.
- Actor attribution: template/scene/artifact/widget/pedagogy-governance mutations record `staff:<id>` or `service:admin-key` and write audit rows; widget specs are owner-scoped.
- Behaviour changes needing sign-off: `weak-concepts` returns `{results, suppressed, cohort_min_students}`; learners no longer see the correct option after a wrong (non-give-up) answer; learner `GET /v1/widgets/specs/{id}` is 403 outside the learner's sessions; default-semantic anonymous search downgrades to lexical rather than 401; status cache is per process (up to 30 s stale after a disable).
- Follow-ups: clients must send `email_verified=true` after real verification (`mathbank-exam-agent` sign-up, `cognitoBridge.js` in web/live) and handle 409 `EMAIL_ALREADY_REGISTERED`; `micro_course_assist` still passes the key to the LLM prompt; `topic_pedagogy.resolve_feedback` has no actor/audit; PMC-F21 remainder (unrouted writer, release detail) moved to WP10.

### WP2 Vectors

- `vector_store.py` plus `pgvector` and `s3vectors` implementations; `VECTOR_STORE` flag.
- `db/vector_search.py`, `db/step_search.py`, `db/hybrid_search.py` use the adapter; problem search is
  semantic with a `canonical_code` key lookup first; step search exact-or-ANN per C6.
- `scripts/generate_similarity_embeddings.py` rebuilds from S3 Vectors and writes the PG similarity tables.
- Embedding sync worker (publisher events → `PutVectors` ≤ 500, `DeleteVectors` on withdraw).
- **Gate:** the migration's recall gates (≥ 0.95, tie-aware) re-run through the adapter; zero ineligible results.

**Delivered (commits `9361e60`, `f8c85fe`, `5e45a9b`, `02a05d8`):**
- `vector_catalog.py` (12 families, pydantic metadata models, drift test against the migration catalogue), `vector_store.py` (protocol, `S3VectorsStore`, exact `MemoryVectorStore`, `vf` filters; limits verified live: topK <= 100, GetVectors <= 100 keys, list metadata matches any element, non-filterable keys rejected), `embeddings.py` (LRU, then shared `QEMB` item in `mb-content`, then OpenAI; rate-limit gate unchanged), `content_lookup.py` (typed eligibility re-check: published and the hit's vector is one of the item's current `vector_state` keys; consistent for all sampled vectors in `dev`).
- Callers behind `VECTOR_STORE=s3vectors`, Postgres paths untouched when off (the flag is the rollback): problem and hybrid search (canonical-code lookup first), step / learning-item / taxonomy search with FACET-based exact-or-ANN (`EXACT_MAX` 300), `search_concepts`, artifact index/search/similar plus `POST /v1/admin/artifacts/bundles/reindex`.
- `vector_sync.py` (stream-record to idempotent upsert/withdraw, `batchItemFailures` handler), `vector_bulk.py` (optional Bodo engine; `pip install 'mathbank-rest[bulk]'`), `scripts/generate_similarity_embeddings.py --source s3vectors`, `scripts/vector_gate.py` (`make vector-gate`).
- Decisions: embeddings stay OpenAI `text-embedding-3-small` 1536 (existing vectors reused; Bedrock Knowledge Bases cannot adopt an external index or embedding model, so they are not used for retrieval); search is vector-only with S3 Vectors (lexical lived in Postgres and is reported as not applied); `generate_embedding=true` is staff-only; artifact reindex is synchronous; `index_bundle` dual-writes Postgres until WP8.
- Findings closed here: ART-F05, ART-F16, ART-S06, ART-E07, ART-E08. The Postgres-side search findings (SRC-F02..F11, S01..S07, E02..E07) are not closed: most are superseded by removing pgvector and need an explicit DONE/DECLINED decision at WP11.
- **Gate PASSED on `dev`** (2026-11-03, sample 150 queries per scenario, k = 8, tie-aware, through the adapter, Bodo engine; record `mathbank-db/aws/runs/20261103T171521Z/vector-gate.json`): 0 invalid metadata and 0 ineligible hits in every family.

  | family | vectors | recall@8 | worst scenario | ineligible |
  |---|---|---|---|---|
  | problem | 7,000 | 0.9878 | 0.9792 (year >= median) | 0 / 4,050 |
  | solution | 14,856 | 0.9879 | 0.9850 | n/a |
  | step | 7,814 | 0.9746 | 0.9658 (unfiltered) | 0 / 2,700 |
  | learning-item | 22,372 | 0.9862 | 0.9800 | 0 / 2,700 |
  | taxonomy-search | 501 | 0.9992 | 0.9983 | 0 / 2,700 |
  | misconception | 70,018 | 0.9904 | 0.9858 | n/a |
  | taxonomy-node | 6,968 | 0.9667 | 0.9642 | n/a |

  The first attempt failed midway with `security token ... expired`: `aws login` credentials are short-lived and `vector_bulk` exported one frozen copy to Bodo's workers. It now re-exports before every chunk (200 queries / 2,000 rows), with a unit test and a real-`test` check.

### WP3 Jobs and notifications

- `stores/jobs` client for Studio (SQS + DynamoDB, conditional claims) used by `mathbank-manim-studio`; the
  EventBridge poll is removed there.
- `stores/notify` replaces `notifications.py`; `routers/notifications.py` rewritten; admin list and ack routes.
- **Gate:** owner-scoping tests (another student's id → 404); idempotent redelivery; Neon can suspend while idle.

**Delivered (moto-tested; nothing run against real AWS yet):**
- `stores/notify` (Postgres delegate + DynamoDB: DEDUPE sentinel, atomic INBOX_COUNTER, owner-scoped list/read, signed `next_token`), `routers/notifications.py` rewritten onto the store with `read-all` and admin `GET /v1/admin/notifications` / `POST .../{id}/ack` (actor recorded on the item). The Postgres list/mark-read SQL were stubs (501) and are now real SQL, untested against a live database.
- `stores/jobs` (DynamoDB: version-CAS claims, 330 s lease, 3 attempts, heartbeat, retry, DLQ sweep, GSI1 listings; Postgres side is an HTTP client of Studio) and `jobs_queue.py` (SQS, pydantic messages, partial-batch failures). `mathbank-db/aws/sqs` + `make aws-sqs` provision `mb-studio-research|render-<env>` and `mb-geometry-interpret-<env>` with DLQs.
- `mathbank-manim-studio`: `STUDIO_JOBS_BACKEND=dynamodb` (default `postgres`) makes workers wait on SQS and claim through the store; `worker_handler` accepts SQS events, `dlq_handler` added.
- Verified on real AWS `test` (2026-11-03): `make aws-sqs AWS_ENV=test` created the queues and DLQs; all 12 `ddb_integration` tests pass (threaded claim race, notification races, toolkit atomicity, Bodo vectors) including an enqueue -> SQS receive -> claim -> complete -> duplicate-delivery round trip (`test_wp3_jobs_sqs_integration.py`). Still to do: `aws-sqs` for `dev`; CDK wiring (SQS triggers, IAM) and removal of the EventBridge schedule; the Studio Lambda image needs mathbank-rest and boto3. Decisions: the API sends the SQS message after the item write (`republish_pending` recovers a lost send; the design had a stream consumer do it); admin notification routes live in `notifications.admin_router`; the DynamoDB list rejects `offset>0` (use `next_token`).

### WP4 Content read model

- `stores/content` and the public/content reads: `routers/v1.py`, `pedagogy.py`, `tutor.py`, student
  micro-course and theorem reads, `route_runtime.load_program`, interaction catalogue, activity definitions.
- Publisher client contract and reconciliation endpoint for admin.
- Register corrections (Appendix C) applied to doc 70.
- **Gate:** a runtime route set with **zero PostgreSQL queries** (the runtime profile has no DSN); reconciliation shows 0 diffs.

**Delivered (moto-tested):**
- `stores/content` composed from `catalog`, `learning`, `pedagogy` (`CONTENT_STORE=postgres|dynamodb|frozen`); the Postgres side delegates to today's SQL at call time (behaviour unchanged), the DynamoDB side uses typed models and `stores/content/snapshots.py` (SHA-verified, byte-bounded LRU). Callers rewired: v1 catalogue/problem/concept/technique/coverage routes, problem images and diagrams, micro-course list/reader/assets and grading lookups, theorem reads, interaction catalogue, route runtime (`load_program`, plan, coaching, assist), step reads, topic pedagogy, step-hint cache.
- Publisher contract `content_publisher.py` (conditional on `src_rev`, idempotent by hash, withdraw) and reconciliation (`stores/content/reconcile.py`, `POST /v1/admin/content/reconcile`, `scripts/content_parity.py`) using the migration's canonical hash. Appendix C corrections applied to doc 70.
- **Gate, part 1 (passes):** `tests/stores/test_wp4_gate_zero_postgres.py` serves 18 content routes and problem search from the runtime app with every SQLAlchemy engine replaced by the runtime guard; a negative control proves the guard catches SQL. The routers still contain non-content routes that use Postgres, so they stay in `RUNTIME_PENDING` until WP5.
- **Gate, part 2 PASSED on `dev`** (2026-11-03): `scripts/content_parity.py --env dev` (migration mappings read from Neon read-only vs `mb-content`, 5% sampled canonical-hash rebuild, about 40 min, mostly Neon's `solution_route_release` aggregation) reports **0 diffs across all 29 item types / 391,545 items** (PROBLEM 12,542; STEP 7,814; LI 11,186; PTAG 132,782; MISCONCEPTION 70,018; FACET 64,394; ROUTEPTR/ROUTEREL 18,589 each; ...). The three smoke scripts also pass on real data (`content_smoke_catalog` 0 failures; `_learning` all checks; `_pedagogy --competition PRASOLOV_PGV1` all checks; only reads were issued, no scans). Observations: `list_taxonomy_nodes` over the 6,967 nodes takes 9-12 s (a listing, not a request-path call: cache or paginate before exposing it), the theorem catalogue is empty in `dev` (theorem reads are only moto-tested), and no `dev` problem has diagrams (A13 image bytes only moto-tested).
- Known divergences from Postgres (documented in the area modules): ordering by code point not collation; withdrawn problems absent; `list_problems(concept=)` is an exact-slug match (closure only on concept problems); topic candidates come from STEP facets (no PENDING/REJECTED problem-tag or learner-feedback exclusion); taxonomy prerequisites return `[]`; reconciliation orphan detection needs a listing partition (none for STEP/LI/ACT outside FACET partitions) and rebuilds payload hashes only for COMPETITION and ACT at the endpoint (the parity script covers the rest). Not rewired: `mastery.py`, `tutor.py` problem reads, `pedagogy.problem_statement` images, `step_diagnosis`, media analyse, `micro_course_assist` item-help, enrollment runtime (WP5).

### WP5 Learner runtime

Per the C1 design: `IdentityStore`, `OutcomeStore`, `SolveRuntimeStore`, `DiagnosisStore`, `RecoveryStore`,
`MicroCourseRuntimeStore`, `RouteAttemptStore`, `FeedbackStore`, `AgentLinkStore`.
- `db/learner.py`, `step_runtime.py`, `step_diagnosis.py`, `step_recovery.py`, `step_tutor.py`, `mastery.py`
  lose their SQL (about 274 sites) and use a `LearnerUnitOfWork` (one `TransactWriteItems`).
- New routes of the C1 design (admin learner list/detail/events, erasure, account disable, token version).
- **Gate:** parity on every learner-runtime route (RUNTIME class in Appendix A for `learner`, `step_runtime`, `micro_courses`, `tutoring_routes`, `agent_sessions`); mastery equals the PostgreSQL computation on replayed
  fixtures (the 28-row tag dedupe documented in the run records is an accepted, listed difference).

**Delivered (commits `dfacc8b`, `08bbfd9`, `5786e3c`, `aa80a27`):**
- `LEARNER_STORE=postgres|dynamodb|frozen`: `stores/learner` is composed from eight area mixins (identity, outcomes, solve, diagnosis, recovery, micro-course, routes/feedback/agent-links, admin) on one `LearnerUnitOfWork` (atomic <= 100-item transaction; ownership; append-only types only `put_new`; typed validated updates; idempotency receipt in the same transaction; retries for server-derived conflicts). `tests/stores/test_wp5_composition.py` enforces one owner per method name and one public interface for both backends (it caught two helper-name collisions that silently shadowed each other through the MRO).
- Operations: register/login/Cognito link/status/token version/profile/password; outcome + mastery in one transaction (mastery equals the PostgreSQL formula on replayed fixtures: 7 real `dev` tags compared, 0 differ besides the accepted 28-row tag dedupe); solve runtime (start/resume, response, hints, step outcome, completion, early submit, stale abandon, event feed); diagnosis and gaps (auto-diagnosis joins the outcome transaction through `stores/learner/hooks.py` within the 100-item budget); recovery plans; micro-course enrollments, responses, interaction events, misconception state; route attempts, feedback (actor + audit), agent links; admin directory, account control, erasure (durable resumable job), mastery/daily-activity rebuild; Lambda-style stream consumers (`learner_consumers.py`: integrity, mastery-repair, mastery-cohort, abandon-stale, erasure, rebuild).
- **Gate passes (moto):** `tests/stores/test_wp5_gate_zero_postgres.py` runs a real student journey (register, login, profile, solve to completion with idempotent replay, history/mastery/activity/events/solve-attempts/practice-progress, micro-course enrollment, isolation between two students, admin disable) on the **runtime profile alone** with learner, content and vector stores on AWS and every SQLAlchemy engine replaced by the runtime guard; a negative control proves the guard bites. Per-area parity tests compare both backends through the routes with `assert_parity`. `RUNTIME_ROUTERS` now holds `v1`, `learner`, `step_runtime`, `micro_course_student`, `theorems_student`, `tutoring_routes_student` (new split of the learner route-attempt routes from the admin authoring router) and `notifications`.
- **Verified on real AWS (2026-11-03):** the six `learner_smoke_*.py` scripts pass read-only on `dev` (296 migrated SOLVE/STEPSTATE/EVENT/PROBLEM items parse into the refined models; all 1,079 learner items validate), and 33 `ddb_integration` tests pass on `test`, including the threaded races (concurrent registration, Cognito link, completions, claim, open-route, duplicate submit). Real-table finding: the production `GSI2` has an `INCLUDE` projection (19 attributes), so a typed query through it returns partial items; moto now mirrors that projection (`tests/stores/conftest.py`) and solve's listing reads keys then batch-gets.
- **Findings:** 52 of the 71 WP5 ledger IDs DONE (resolved on the DynamoDB path; the PostgreSQL learner path retires at WP11), 16 IN_PROGRESS, 4 PLANNED. Open: Postgres-schema findings that need an explicit DONE/DECLINED at WP11 (LRN-F07/F08/F10/F12, LRN-S04/S05/S06/S07/S09/S11), plus LRN-F03 (self-graded attempts still accepted; the 410 is a product decision), LRN-F20 (misconception evidence flag; rules not in `mb-content`), LRN-E03 (per-service credential), LRN-E17 / ANL-E03 / ANL-S04 / LRN-S08 (bulk rebuild routes and the `learner-analytics` consumer), TUT-S03 (needs the daily abandon schedule).
- **Behaviour changes needing sign-off:** `Idempotency-Key` is honoured on DynamoDB only; tokens carry a `tv` claim (disable / password change revokes older tokens; Postgres has no `token_version`); the learner event feed shows an allow-listed payload (LRN-F01); route start resumes the open attempt with 200; diagnoses have no CONCEPT-level hypotheses (concept prerequisites are not in `mb-content`); `topic candidates` and recovery candidates come from FACET partitions; the admin gap overview aggregates in memory (up to 5,000 per status); `practice-progress` builds a per-theme cache on first call (about 37 s on real data, then 5 minutes).
- **Not done / for the lead:** CDK wiring (stream event-source mappings, daily `abandon_stale_handler` schedule, erasure trigger and role, `learner-analytics` and `learner-event-bus` consumers); erasure fan-out to exam/live/media/agent transcripts/private artifact vectors (`register_erasure_hook`; only notify is hooked); `tutor` and `pedagogy` routers stay in `RUNTIME_PENDING` (enrichment writes); `db/topic_pedagogy.py` still reads `pedagogy.knowledge_gap` from SQL in one place; PostgreSQL DDL for the new Postgres-side columns (reviewer column, open-route partial unique index) was not added.

### WP6 Exams · WP7 Live · WP8 Media · WP9 Socratic

Follow the C2, C3, C4 and C5 designs. Common acceptance: no SQL left in the touched modules, answer-key
non-disclosure snapshot tests, idempotency and owner-scoping tests, the design's new routes, and the
design's behaviour changes behind their flags (requirement 70 §12 items 10–23).
- **WP7** also changes `mathbank-live/server.mjs` from a 700 ms `/events` poll to a cursor read.

**WP7 delivered (moto-tested; nothing run against real AWS; not committed):**
- `LIVE_STORE=postgres|dynamodb|frozen` (default `postgres`, unchanged). `stores/live`: `protocol.py` (one `LiveStore` Protocol), `postgres.py` (today's SQL in `live_runtime` / `authoring`, called at call time), `dynamodb.py` composed from `sessions`, `commands`, `activities`, `widgets`, `recommendations`, `plans` on one commit path (`core.commit`). `routers/live.py` and `routers/fluid.py` have no SQL left and are in `RUNTIME_ROUTERS`; `widgets.py` was already pure, `live_runtime` keeps the PostgreSQL implementation plus the store-neutral helpers (`build_handoff_packet`, `build_tutor_context`), `activity_scoring` gains one grading vocabulary adapter (`canonical_live_policy`, `grade_live_response`). Models: `models/manual/live_runtime.py` (refines the 11 migrated types, adds ACTDEF, REC, TAKEOVER(+ACTIVE), RESPHIST, PLAN, PLANKEY_*, CHAT, MSG, PATCH; `tests/stores/test_wp7_models.py` feeds the migration transforms through them: every migrated shape validates and round-trips).
- Commands: every mutation is one `TransactWriteItems` with the `SEQ` compare-and-set, the events and the command receipt (`CMD#<actor>#<ccid>` with a request hash; another actor cannot reach or replay a receipt, a reused id with another body is 409 `IDEMPOTENCY_KEY_REUSED`, a rejection is a committed receipt that consumes no sequence). A lost race is re-read and re-dispatched (8 attempts, jitter, then 503 `LIVE_CONTENTION`). The `pipeline.outbox_event` write is dropped. New commands `CANCEL`, `SET_PARTICIPANT_GROUP`, `REMOVE_PARTICIPANT`; takeover/release use the `TAKEOVER_ACTIVE` sentinel (groups are real). Recommendations: accept commits with the command, a rejected accept stays `PROPOSED` with `attempt_count` / `last_error` and the next try uses `rec:<rid>:<n>`.
- Gateway cursor: `GET /events?after_sequence=&limit=` is one strongly consistent key-range query; a student page is filled with visible events and `next_after` always advances (`mathbank-live/lib/gateway.mjs` already consumes `next_after`, so it needs no change in phase 1; its system actor `instructor:live-gateway` is a service identity).
- Activities: inline definitions are `ACTDEF` items (provenance server-chosen, STATIC/PRECOMPILED/CORPUS_DERIVED are 422); `ACT` snapshots the definition and the answer key at open; grading is server-side from that snapshot for both policy vocabularies and for published-bank activities read through the content store; the key never reaches an event, the stage projection or a student response (`test_wp7_activities.py` and the gate scan every student-visible output); `closes_at` is enforced, `REVEALED` is terminal, one `OPEN` run per session, changed answers keep `RESPHIST`; new reads: session runs, raw responses (anonymity honoured), learner `live-sessions` / `live-activities`.
- Widgets and plans: WSPEC/WIDGET (authoritative stage state, 500-operation cap, owner-scoped spec reads, review lifecycle through GSI2); plans with `revision` CAS, `PLANKEY_*` sentinels (one published, one editable, `UNIQUE(plan_key, version)`), `approved_by` / `published_by`, patches bound to the revision they were proposed on (`PATCH_STALE`), `PATCH` / `DELETE` of a plan, chats of a plan, messages after an id, sessions of a plan.
- **Gate passes (moto):** `tests/stores/test_wp7_gate_zero_postgres.py` runs a whole class (plan authoring, session, two students, poll graded server-side, widgets, tutor, takeover, groups, cancel, admin audit, owner scoping) on the runtime profile alone with every SQLAlchemy engine replaced by the guard; a negative control proves it bites. `test_wp7_postgres_delegate.py` proves the default flag still runs today's SQL (no database) and that the DynamoDB-only routes answer 501 there.
- **Findings:** 45 of the 76 WP7 ledger IDs DONE (resolved on the DynamoDB path; the PostgreSQL path retires at WP11), 9 IN_PROGRESS, 22 PLANNED (`make findings-check`; the rest of the ledger is other work packages').
- **Behaviour changes needing sign-off (DynamoDB path only):** a named instructor (`X-Actor-Id`) only reaches sessions they staff, the admin key without `X-Actor-Id` and the gateway actor see all (`NOT_SESSION_STAFF` 403; session creators become `OWNER`); a student must have joined a session to read an activity aggregate; `POST /v1/activities/definitions` ignores a caller `source_type` and rejects non-live provenance; a revealed activity cannot be closed again; the instructor participant id is `instructor:<name>` (was doubled); `list` / `create` session results carry no stage widgets (`GET .../state` has them); a session from a plan takes the plan's title when none is given.
- **Not done / for the lead:** library widget specs by id (`SHOW_WIDGET` with a STATIC spec id is 404: `mb-content` has no widget-spec lookup yet) and the PROMOTE publication to the authoring plane / `mb-content` (WP10; review only moves the runtime item); audit rows for widget review and plan approve / publish (`mb-audit`, WP9); a verified instructor credential instead of `X-Actor-Id` (LIV-E01); uniform `{items, limit, next_token}` pagination on the new lists; the stream consumers and TTL pass (`mb-live-archiver`, event notifier, erasure Lambda and `register_erasure_hook` for live data), CDK wiring and `scripts/migrate_live_to_ddb` rehearsal; a dual-backend parity run (needs a PostgreSQL); a read-only smoke against the migrated `dev` live items (the models are only proven on synthetic rows from the migration transforms); the stores/live modules still use raw `ddb.get_item/query_page/batch_get` for sentinels, GSI listings (the production GSIs project only INCLUDE attributes) and partition reads, so they are candidates for `stores.typed` helpers; the status line at the top of this document was not updated.
**WP8 delivered (moto-tested; nothing run against real AWS; not committed):**
- `MEDIA_STORE`, `ARTIFACTS_STORE`, `GEOMETRY_STORE` = `postgres|dynamodb|frozen[:backend]` (default `postgres`, unchanged; today's SQL stays as the `postgres` implementation). `stores/media`, `stores/artifacts` (Protocol + `postgres.py` + `dynamodb.py` each) and `stores/geometry` (the store *is* the `geometry_scene` repository: `PostgresGeometryStore` = `geometry_storage.PostgresGeometryRepository`, `DynamoDBGeometryStore`). `routers/attempt_media.py`, `routers/artifacts.py`, `routers/geometry_scenes.py` and `geometry_interpretation` have no SQL left and are in `RUNTIME_ROUTERS` (the staff half of artifacts stays `artifacts_admin` in the admin profile and is store-backed too). `media_processing.py` was already pure; `scene_spec_promotion.py` stays on PostgreSQL by design (it writes `visual.asset` / `visual.scene_spec`, C7 / WP10). `READ_PREFIXES` gained `lookup_`, `read`, `current`, `frames` because the geometry repository's read names are fixed by the engine's router. Models: `models/manual/geometry_runtime.py` (replaces the generated geometry models so learner owners fit, adds RUNREVIEW and AUDIT), `models/manual/wp8_projections.py` (the real GSIs project only INCLUDE attributes, so listings read projection models).
- Media (`mb-media`): the SUBMISSION head is the compare-and-swap root and every command is one transaction (head `version = :seen`, one gap-free EVTBLOCK, the change); a lost race re-reads and either retries or answers `TRANSCRIPTION_VERSION_CONFLICT`. Immutable TRANSCRIPT (steps, evidence links and cumulative regions, with the evidence rules of `validate_links`), APPROVAL (+ `TXAPPROVED` sentinel: approval is idempotent), ASMTRUN (AI cannot overwrite an instructor decision) and EVTBLOCK items. Approval writes the learner OUTCOME and the LATTEMPTREF pointer in the same transaction (`mb-learner` + `mb-media`). A student's partition key comes from the token, so another student's id is a 404; admin reaches a submission through SUBREF. Purge deletes objects first; new `DELETE /v1/attempt-media/submissions/{sid}` (AMD-E01) deletes objects, items and pointers and keeps the approved attempt. Canonical steps for alignment come from the content store (`get_solution_dag`), not PostgreSQL.
- Artifacts (`mb-artifacts`): ARTREQ in the owner partition (GSI1 lookup by id, GSI2 staff queue), BUNDLE with embedded assets, frozen `source_spec`, lineage and tags, UNIQUE sentinels (one bundle per request and per (root, version): two children of one parent cannot both be version 2), VALIDATION history and AUDIT in the same transaction as the change; generation is one transaction (request status, bundle, sentinels, parent `child_count`, validation, audit) and removes its objects when it does not commit. Learners read only PUBLISHED bundles and their own requests (the spec is private to its owner and staff); object keys and buckets never leave the store. Lifecycle and staff routes: retire / reactivate, reject, delete a draft, `GET /v1/artifacts/requests` (own), `GET /v1/admin/artifacts/requests|bundles|bundles/{id}`. Embeddings only in S3 Vectors through `artifact_vectors` (owned drafts in the private index, moved to the public one on publish, retired bundles keep their vector with `status=RETIRED`); every hit is rechecked against the bundle (status for the viewer, live `search_text_sha256`). `artifact_runtime._semantic_s3` gained a `hydrate` hook so both stores share it.
- Geometry (`mb-geometry`): owner-partitioned keys (`STUDENT#<uuid>` or `STAFF#<principal>`), so a chosen scene id can reveal nothing about another owner; SCENE head, immutable SCENEVER and the RECEIPT commit in one transaction (`current_version` CAS), uploads are removed when it does not commit, a lost same-key race replays the winner, expired receipts are absent; RUN evidence is immutable (same hash is idempotent, a different one is 409) with `ttl` 180 days; review records `reviewed_by`, a RUNREVIEW history item and an AUDIT item. New `GET /v1/geometry-scenes` (own scenes) and store method `list_runs_by_review` (GSI2 triage).
- **Gate passes (moto):** `tests/stores/test_wp8_gate_zero_postgres.py` runs a learner and staff journey through all four routers on the runtime profile (plus `artifacts_admin`) with media, artifacts, geometry, learner and content on DynamoDB, vectors in memory and every SQLAlchemy engine (the Postgres stores included) replaced by the runtime guard; a negative control proves the guard bites. Store tests: `test_wp8_media.py` (13), `test_wp8_artifacts.py` (10), `test_wp8_geometry.py` (13), `test_wp8_composition.py` (8). moto cannot interleave threads, so races are replayed by handing a writer a stale head.
- **Findings:** 44 of the 78 WP8 ledger IDs DONE (resolved on the DynamoDB path; the PostgreSQL path retires at WP11; `pr` is `wp8-working-tree` until the work is committed), 14 IN_PROGRESS, 20 PLANNED.
- **Behaviour changes needing sign-off (DynamoDB path only):** bytes are still streamed through authenticated REST (`Cache-Control: private, no-store`); the design's presigned 302 (TTL 60 s) is not enabled because the parent decision was to keep REST-served bytes; `machine_output` is offloaded by the usual 16 KB rule, not always; lexical `POST /v1/artifacts/search` is a bounded token-overlap ranking over browse results (pgvector full-text is gone); `reindex` answers 409 (there is no pgvector copy to migrate); the admin submission listing merges the 11 status partitions in memory; `approved_attempt_version` stays in event payloads as an alias of `approved_version`.
- **Not done / for the lead:** CDK wiring and the stream consumers (`media-events-publisher`, `media-tamper-guard`, `media-retention-sweeper`, `artifact-bundle-projector`, `geometry-tamper-guard`, `geometry-object-reaper`) and the IAM denies the immutability design relies on; learner erasure fan-out (`register_erasure_hook` for media, artifacts incl. private vectors, geometry owner purge GEO-E02); AMD-E02..E05 (admin filters, retry, machine-output read, retention purge), GEO-E02/E03/E05/E06/E07 (purge, triage route, async interpret, keyset frames, receipt expiry), ART-F06 (frame/similar CPU limits), the FAILED request state, S3 presigned reads, `Idempotency-Key` on `POST /v1/artifacts/requests`, the `RATE` item for learner embeddings (generation is staff-only instead), and a read-only smoke against the migrated `dev` geometry rows (the models are only proven on synthetic items); BUNDLETAG items are a synchronous projection written after the bundle transaction (a crash leaves tags stale until the next status change).
- **WP9** adds `DynamoDBSessionService` in `mathbank-agent` (ADK pinned) and the `mb-audit` writer.

**WP9 delivered (moto-tested; nothing run against real AWS; not committed):**
- Flags `SOCRATIC_STORE`, `AGENT_SESSIONS_STORE`, `AUDIT_STORE` = `postgres|dynamodb|frozen[:backend]`, all default `postgres` (unchanged). Staff authentication (cookie, CSRF, capability, Cognito or loopback `local`) is untouched: the store receives the resolved `StaffActor`.
- **`stores/audit`** (`mb-audit`): `AuditEntry` (actor type/auth, entity type upper-cased and validated, before/after state, request id), `audit_op(entry)` = the `ddb.TxOp` a DynamoDB context appends to its own `TransactWriteItems` (a mutation and its audit row commit or fail together), `record_audit`, `list_audit` by entity / actor (GSI1) / request id (GSI2, keys-only then resolved), `get_audit` (GSI3), 400-day `ttl`, S3 offload of large states. The PostgreSQL store writes `audit.action_log` (`record_audit(entry, conn=conn)` joins the caller's transaction). Wired: Studio access audit (`socratic_users.record` / `access_history`), the learner store's staff audit rows (`stores/learner/{admin,routes}` now call the shared writer) and, new, the account disable/enable of `IdentityDynamoDB` (T4: it wrote no audit row before). New routes `GET /v1/admin/audit/action-logs` and `/{id}` (`routers/admin_audit.py`, in the runtime profile) and `GET /v1/admin/socratic/audit`.
- **`stores/socratic`** (`mb-socratic`): `PostgresSocraticStore` delegates to `socratic_service` / `socratic_preview` (SQL unchanged; the router now goes through `get_store("socratic")`); `DynamoDBSocraticStore` = `drafts` + `previews` + `sources`. Every write is one transaction: receipt (`CMD#...`, replayed by key, 409 on another body), item changes, ConditionChecks on the strategy, domain and the `mb-content` sources it read (problem, solution, route release, activity), and the audit row. Drafts: create, save with `expected_hash` fence and exact source checks, rename (PATCH), archive/reactivate, revision list, owner-scoped (another author's draft is 404); previews: start (pinned to the draft hash), respond/assist/reveal/transition/close with CAS on `state_version`, an `IDEMP#` sentinel, replay of the stored DTO, TTL (`SOCRATIC_PREVIEW_RETENTION_DAYS`, 30), history read through a projection that never touches `response`/`evidence`/`result`; strategy reviews; `/health` through the schema marker. Routing, scoring and the public screen stay in `socratic_preview` (refactored into reusable `*_apply` builders). `models/manual/socratic.py` widens the generated models (unregistered) and enforces the PostgreSQL CHECKs; `STRATEGY_REVIEW` / `REVIEW_HEAD` are new item types. `socratic_app` installs the store error handlers.
- **`stores/agent_sessions`** (`mb-agent-sessions`) and **`mathbank-agent/dynamodb_session_service.py`**: the store is ADK-free (JSON in/out): `create_session`, `get_session` (`num_recent_events`, `after_timestamp`), `list_sessions` (per user or whole app), `get_user_state`, `append_event` (SESSION counters and state under the `update_marker` condition, EVENT, APP/USER state: one transaction; `StaleSession` / `SessionNotFound` / `SessionAlreadyExists`), `delete_session` (SESSION, then events and S3 objects in bounded pages), `link_session_op` (the W-AS5 SESSION stamp, added to the learner link's own transaction). `DynamoDBSessionService(BaseSessionService)` adapts ADK 2.11 `Session`/`Event` to it (ordering by timestamp then id, `app:`/`user:` merge, `temp:` never persisted, partial events not stored, stale marker -> `StaleSessionError`). `session_config.agent_sessions_store()` / `AGENT_SESSIONS_STORE` selects it in `server.py` and `lambda_handler.py`; ADK is pinned `>=2.11,<2.12` (two private helpers). mathbank-rest reads conversations only through `agent_transcripts.adk_sessions`, which now follows the flag (`PostgresAdkSessions` keeps the SQL). `staff_consumers.py`: session purge, Socratic immutability and audit tamper stream handlers.
- **Gate passes (moto):** `tests/stores/test_wp9_gate_zero_postgres.py` serves a Studio journey (local-mode login, CSRF, drafts, previews to completion, archive, reviews, audit trail) from `socratic_app` and the agent-session and audit routes from the runtime profile (`agent_sessions` and `admin_audit` joined `RUNTIME_ROUTERS`) with every SQLAlchemy engine replaced by the runtime guard; negative controls prove the guard bites. Store tests: `test_wp9_{audit,socratic,agent_sessions,consumers}.py`; ADK contract tests: `mathbank-agent/tests/test_dynamodb_session_service.py` (need `moto` and mathbank-rest on the path; skipped otherwise).
- **Findings:** 23 of the 29 WP9 IDs DONE (`AUD-F01/S04/E01-E04`, `ORC-F01-F05`, `ORC-S01-S06`, `ORC-E01-E06`; `pr` is the placeholder `WP9-working-tree` until the commit), 5 IN_PROGRESS (`AUD-S01/S02/S03/S05`, `ORC-S07`), 1 PLANNED (`AUD-S06`, the access-audit default stays off).
- **Behaviour changes needing sign-off:** strategy reviews use `review_mathematics` / `review_pedagogy` instead of a new `review_strategy` capability; `GET .../workflows` gains `archived` and `next_token` (offset still works, capped at 1000 on DynamoDB); the Studio access summary counts at most 1,000 events of the last 30 days; an archived draft cannot be saved but stays readable and previews started before the archive keep working; a renamed draft saves a new revision (the title is part of the hash).
- **Known divergences from PostgreSQL:** an mb-content `ACT` item has no `source_problem_id`, so "activity belongs to another problem" is not checked; resource search is by exact problem code or a catalogue listing (free text needs S3 Vectors, not wired); source hashes reproduce the PostgreSQL recipes so migrated drafts stay fresh, but the first real-`dev` run must confirm it; the unlinked count is "sessions in the app minus linked sessions that still exist".
- **Not done / for the lead:** CDK (stream event-source mappings for the three consumers, IAM `LeadingKeys` / `Attributes` conditions and the audit Update/Delete deny, the agent image needs `mathbank-rest` + boto3 when `AGENT_SESSIONS_STORE=dynamodb`, SSM flags); `scripts/seed_socratic_strategies.py` (W-SO10: `test` has no strategies, `dev` has the migrated ones); the Studio SPA does not use the new routes yet; the daily audit export, Athena views, the Studio publication receipt (W-SO9) and erasure fan-out to `mb-agent-sessions` / `mb-notify` / `mb-audit` (`C5.erase_student`) are not built; the PostgreSQL `audit.action_log` trigger and actor index are not added; `micro_course_service.record_audit_event` and the other authoring writers still insert into `audit.action_log` directly (WP10).

### WP10 Authoring plane (largest)

- Split the admin routers into `app_admin`: 112 AUTHORING routes plus the staff halves of mixed routers.
- Every publish, approve, withdraw and deactivate path writes outbox + audit in one transaction (C7
  migration 056 makes the database reject one that does not).
- Fix the C7-owned findings (405 routed here), each as a constraint, trigger, endpoint or guard. The
  `inline SQL in routers` drift listed in guide §2 is cleaned up as each module is touched.
- **Gate:** C7 §4 "before the publisher" list done; every admin route has auth + audit tests.

### WP11 Decommission

Remove `db/postgres.py` from the runtime path and the DSN from the runtime Lambda; drop moved tables after
the recovery window; regenerate `documentation/database/` and the mathbank-db skill indexes.

## 4. Findings traceability

[`documentation/database/findings_register.csv`](../database/findings_register.csv) lists all 760 IDs from the
schema documents (254 endpoints-to-build, the rest findings and schema improvements). Columns: `id`,
`schema_doc`, `kind` (F finding, S schema improvement, E endpoint), `priority`, `design_owner` (C1–C7),
`primary_wp`, `secondary_wps`, `rest_impact`, `item_abridged`, `status`, `pr`, `tests`, `routing_note`.

| WP | IDs | F | S | E | With REST impact |
|---|---:|---:|---:|---:|---:|
| WP1 | 20 | 20 | 0 | 0 | 17 |
| WP2 | 24 | 10 | 7 | 7 | 17 |
| WP3 | 27 | 3 | 13 | 11 | 20 |
| WP5 | 71 | 23 | 21 | 27 | 42 |
| WP6 | 32 | 10 | 12 | 10 | 18 |
| WP7 | 74 | 22 | 26 | 26 | 53 |
| WP8 | 78 | 32 | 25 | 21 | 43 |
| WP9 | 29 | 6 | 13 | 10 | 19 |
| WP10 | 405 | 165 | 98 | 142 | 237 |
| **Total** | **760** | **301** | **215** | **254** | **466** |

(WP4 has no primary IDs; it is the secondary work package for the content-serving part of the C6/C7-owned items.)

Rules:
1. **Routing is by schema document**, with security findings routed to WP1. `routing_note` records why. A reviewer may move an ID; the change is a CSV edit in the PR.
2. An ID is `DONE` only with a PR and a test reference (`tests` column), or `DECLINED` with the reason and the replacement, as the four declined items in requirement 70 (PSF-E17, KNC-S06, PMC-S08, PMC-F06).
3. `rest_impact = N` items (pure PostgreSQL schema changes, e.g. a CHECK) are done in WP10/migrations and need no REST code, but are still listed so none is lost.
4. [`scripts/findings_check.py`](../../mathbank-rest/scripts/findings_check.py) validates the ledger and gates closure:
   - `make findings-check` reports per-work-package counts and fails on an **invalid row**: unknown status, `DONE` without both `pr` and `tests`, `DECLINED` without a reason, a duplicate ID.
   - `make findings-check WP=WP5` additionally fails (exit 2) while any ID routed to WP5 is not `DONE` or `DECLINED`. Use it as the exit check of a work package.
   - `make findings-gate` (`--strict`) is the **merge gate for `main`**: every one of the 760 IDs must be `DONE` or `DECLINED`. Today it exits 2, as it should.
5. Resolutions for each ID (the DynamoDB equivalent of a PostgreSQL fix) are in requirement 70 Appendix B and the C1–C7 designs; the CSV is the status ledger, requirement 70 is the design.

## 5. Test strategy for this branch

| Level | What | Backend | When |
|---|---|---|---|
| **Unit** | Every conditional write, transaction, sentinel, idempotent replay, TTL/expiry, token tamper | `moto` (DynamoDB, S3, SQS) and an in-memory S3 Vectors stub | Every PR, no AWS |
| **Contract parity** | The same API test runs against `store_backend ∈ {postgres, dynamodb-moto}`; responses compared structurally, volatile fields ignored; allowed differences are an explicit list from the designs | PostgreSQL live opt-in + moto | Every PR touching a context |
| **Integration** | The real stores: DynamoDB tables, S3 buckets and S3 Vectors indexes of environment **`test`** | AWS, profile `aws-sutanu-admin` | Before each cutover and nightly on the branch |
| **Authorization / disclosure** | 401/404 for another owner; serializer snapshots fail on any answer-key field | moto | Every PR |
| **Search quality** | Recall and eligibility through the adapter | real `test` index with a loaded sample | WP2 |
| **Migration rehearsal** | `mathbank-migrate` reverse copy round trip on a Neon branch | Neon branch + `test` tables | Each cutover |

**Environment `test`.** `make aws-provision AWS_ENV=test` in `mathbank-db` creates `mb-*-test`, the `test`
buckets and `mathbank-vectors-test` with the same definitions as `dev` and **no data**. Integration tests
load their own fixtures, use fresh `student_id`s, and clean up by deleting the `STUDENT#<id>` partition and
the `offload/*/students/<id>/` prefix. They are marked `@pytest.mark.ddb_integration` and are skipped unless
`MB_DDB_ENV=test` is set, which matches the repo's opt-in pattern for live tests. **They never run
against `dev`**, which holds the migrated copy of real data.

New commands (WP0):
```bash
make test-ddb                 # unit + parity with moto; no AWS, no database
make test-ddb-integration     # MB_DDB_ENV=test, real AWS; needs `make -C ../mathbank-db aws-provision AWS_ENV=test`
make findings-check           # per-WP report + ledger validation (WP=WP5 also requires that WP closed)
make findings-gate            # merge gate for main: all 760 IDs DONE or DECLINED
```

## 6. Branch and delivery plan

All work happens directly on `feature/dynamo-integration-test` (decision 3): each work package lands as one
or more commits on the branch, with its tests, and the flags still default to `postgres` until that
context's cutover step. **The branch merges to `main` once, when the REST DynamoDB migration is complete**
(all work packages through WP11, `make findings-check` clean, integration tests green on the `test`
environment).

| Order | Commits (work packages) | Notes |
|---|---|---|
| 1 | WP0, WP10 (admin split), WP1 | Foundations and pre-copy fixes. No behaviour change except the fixes. |
| 2 | WP2, WP3 in parallel | Vectors and jobs/notifications are independent of the learner path. |
| 3 | WP4 | Content read model, publisher contract, register corrections. |
| 4 | WP5 | Learner runtime, the largest runtime change. |
| 5 | WP6, WP7, WP8, WP9 in parallel | Four teams or four passes. |
| 6 | WP10 (C7 findings), WP11 | Authoring-plane fixes continue throughout; decommission last. |

Each cutover follows requirement 70 §7: dark deploy with the flag at `postgres`, parity in CI, rehearsal on a
Neon branch, freeze, copy, switch, observe, retire.

## 7. Risks and open decisions

| Risk | Mitigation |
|---|---|
| 19 modules mix planes; a naive split duplicates logic | "Load → pure transition → commit" refactor first (per module), then swap the store |
| Static route trace misses dynamic SQL and leaves 28 routes "no table" | Manual review of those routes in WP0; the runtime-no-DSN profile is the real test |
| About 1,900 SQL call sites is a large diff | Move SQL verbatim to `postgres.py` first (mechanical, parity-tested), implement `dynamodb.py` second |
| Cutover state spans two apps | Flags per context in SSM; `frozen` state; runbook per context |
| Behaviour changes listed in requirement 70 §12 need sign-off before the named work package | Each is behind a flag; WP entry checks the decision is recorded |
| Integration tests cost and flakiness against real AWS | Small fixtures, `test` environment only, nightly rather than per-PR |

### Decisions (2026-11-03, product owner)

| # | Question | Decision | Consequence for this plan |
|---|---|---|---|
| 1 | Keep `main.py` as the combined dev app? | **Yes.** `main.py` stays the combined app that mounts every router. | `app_runtime.py` and `app_admin.py` are additions built from the same router groups (`profiles.py`). `main.py` is never removed and keeps passing the existing tests. |
| 2 | Per-admin API keys or staff login? | **Staff login first.** | Admin identity comes from the existing staff login (Cognito, or the loopback `local` mode for development) used by Socratic Studio, not from a new per-admin key store. Legacy `/v1/admin/*` routes accept the staff session (cookie + CSRF + capability) as their primary credential. The shared `X-Admin-Api-Key` stays only as a **service credential with no actor identity** (ETL, CI, agents) until WP11, and every mutation it performs is audited as `actor = service:admin-key`. See WP1a. |
| 3 | Does the findings check block merges to the branch? | **No.** Work happens directly on `feature/dynamo-integration-test`; it merges to `main` only when the REST DynamoDB migration is complete. | `make findings-check` reports progress on the branch and **gates the merge to `main`**: every ID must be `DONE` or `DECLINED`. No per-work-package branches; each work package lands as commits on this branch. |
| 4 | Authoring plane: stay on PostgreSQL or move too? (2026-12-01, product owner, prompted by the Neon invoice) | **Everything on DynamoDB, including authoring.** Neon is to be removed completely. | WP10 changes from "stays in PostgreSQL" to "re-platformed on DynamoDB". The 112 AUTHORING routes and the ETL/import scripts need a placement design (requirement 70 Appendix A currently keeps the authoring tables in PostgreSQL) before WP10 starts, plus a store per authoring context. WP11 now means deleting PostgreSQL entirely: `db/postgres.py`, `POSTGRES_*`, `NEON_PG_*`, `mathbank-db/sql` and the Neon project. |
| 5 | Neon AI Gateway and Neon S3 storage (2026-12-01) | **Removed now.** AI is OpenAI only; objects are in AWS S3. | Done, see "Neon removal tracker" below. |

## Appendix A — route classification by router

From the static trace; "NO-TABLE" means the trace found no table, which needs a manual check.

| Router | Routes | RUNTIME | AUTHORING | CONTENT-READ | MIXED | VECTOR | NO-TABLE |
|---|---:|---:|---:|---:|---:|---:|---:|
| socratic | 52 | 22 | 20 | 2 | 4 | — | 4 |
| micro_courses | 32 | 6 | 11 | 13 | 2 | — | — |
| step_runtime | 30 | 15 | 4 | 2 | 8 | 1 | — |
| live | 28 | 9 | 1 | — | 18 | — | — |
| exam_integration | 24 | 23 | — | 1 | — | — | — |
| fluid | 22 | 19 | — | 1 | — | — | 2 |
| attempt_media | 20 | 10 | — | — | 10 | — | — |
| artifacts | 20 | 16 | — | — | — | — | 4 |
| theorems | 20 | — | 10 | 10 | — | — | — |
| interaction_templates | 16 | — | 8 | 8 | — | — | — |
| admin_imports | 15 | — | 14 | — | — | 1 | — |
| v1 | 12 | 1 | — | 9 | — | 2 | — |
| admin_activities | 12 | — | 9 | 3 | — | — | — |
| pedagogy_admin | 11 | 3 | 8 | — | — | — | — |
| pedagogy | 10 | — | 2 | 5 | 2 | — | 1 |
| admin_corpus | 9 | — | 7 | 2 | — | — | — |
| tutoring_routes | 9 | 3 | 4 | 2 | — | — | — |
| learner | 8 | 7 | — | — | 1 | — | — |
| admin_taxonomy | 8 | — | 5 | 3 | — | — | — |
| admin | 7 | — | 6 | — | — | 1 | — |
| admin_textbooks | 7 | — | 3 | 1 | — | 3 | — |
| geometry (engine API) | 7 | — | — | — | — | — | 7 |
| agent_sessions | 5 | 5 | — | — | — | — | — |
| quiz_runtime | 5 | 4 | — | — | 1 | — | — |
| geometry_scenes | 3 | — | — | — | — | — | 3 |
| tutor, notifications, geometry_interpretation, main, socratic_app | 9 | 1 | — | 1 | — | — | 7 |
| **Total** | **401** | **144** | **112** | **63** | **46** | **8** | **28** |

## Appendix B — module inventory per work package

Lines and SQL call sites (`text(` or `conn.execute(`) counted on this branch.

| Work package | Modules | Lines | SQL sites |
|---|---:|---:|---:|
| WP1 pre-copy fixes | 8 | 1,614 | 8 |
| WP2 vectors | 4 | 830 | 22 |
| WP3 jobs/notify | 2 | 226 | 2 |
| WP4 content read model | 12 | 2,576 | 129 |
| WP5 learner runtime | 9 | 3,774 | 274 |
| WP6 exams | 4 | 2,239 | 147 |
| WP7 live/lessons | 6 | 2,928 | 208 |
| WP8 media/artifacts/geometry | 11 | 4,243 | 178 |
| WP9 socratic/ADK/audit | 8 | 2,032 | 86 |
| WP10 authoring plane | 28 | 13,666 | 868 |
| **Total** | **90** | **34,128** | **1,922** |

Modules by work package (under `mathbank_rest/`):
- **WP1:** `routers/pedagogy.py`, `routers/tutor.py`, `routers/v1.py`, `routers/learner.py`, `routers/live.py`, `routers/fluid.py`, `routers/theorems.py`, `security.py`.
- **WP2:** `db/vector_search.py`, `db/step_search.py`, `db/hybrid_search.py`, `db/retrieval_audit.py`.
- **WP3:** `notifications.py`, `routers/notifications.py`.
- **WP4:** `db/queries.py`, `db/problem_images.py`, `db/problem_sources.py`, `db/topic_pedagogy.py`, `route_runtime.py`, `interaction_catalog.py`, `interaction_runtime.py`, `pedagogy.py`, `guided_orientation.py`, `guided_visuals.py`, `solution_guidance.py`, `practice_selection.py`.
- **WP5:** `db/learner.py`, `mastery.py`, `step_runtime.py`, `step_diagnosis.py`, `step_recovery.py`, `step_tutor.py`, `routers/step_runtime.py`, `tutor.py`, `micro_course_assist.py`.
- **WP6:** `quiz_runtime.py`, `quiz_service.py`, `routers/quiz_runtime.py`, `routers/exam_integration.py`.
- **WP7:** `live_runtime.py`, `routers/live.py`, `routers/fluid.py`, `widgets.py`, `authoring.py`, `activity_scoring.py`.
- **WP8:** `attempt_media.py`, `media_processing.py`, `routers/attempt_media.py`, `artifact_runtime.py`, `routers/artifacts.py`, `geometry_storage.py`, `geometry_orchestration.py`, `routers/geometry_scenes.py`, `routers/geometry_interpretation.py`, `object_store.py`, `scene_spec_promotion.py`.
- **WP9:** `socratic_service.py`, `socratic_preview.py`, `socratic_auth.py`, `socratic_users.py`, `socratic_app.py`, `routers/socratic.py`, `agent_transcripts.py`, `routers/agent_sessions.py`.
- **WP10:** `micro_course_service.py` (admin and release parts), `routers/micro_courses.py`, `taxonomy_service.py`, `theorem_service.py`, `routers/admin_*.py`, `routers/pedagogy_admin.py`, `routers/interaction_templates.py`, `routers/tutoring_routes.py`, `db/pedagogy_admin.py`, `db/textbook_admin.py`, `db/import_admin.py`, `db/pipeline_jobs.py`, `db/admin.py`, `interaction_template_projection.py`, `interaction_validators.py`, `corpus_authoring.py`, `enrichment.py`, `relationship_enrichment.py`, `route_compiler.py`, `route_batch.py`, `route_projection.py`, `outbox_worker.py`, `publication.py`.
- **Not assigned (no data-plane change):** `main.py` (profiles, WP0), `db/postgres.py` (WP11), `route_resources.py`, `route_critic.py`, `interactions_cli.py`, `math_format.py`.

`micro_course_service.py` (3,055 lines, 359 SQL sites) is shared: its reader and runtime functions move to WP4/WP5
stores, and its authoring and release functions stay in WP10.

## Appendix C — placement register corrections

Found while classifying routes. To be applied to requirement 70 Appendix A when WP4 starts.

| Table | Register says | Correct | Why |
|---|---|---|---|
| `pedagogy.solution_step_technique` | PG | PG + read model | Read by 6 runtime routes; already inside the C6 `SOLDAG` item |
| `pedagogy.problem_enrichment` | PG | PG + read model | Read by recovery and topic practice; embedded in the C6 `PROBLEM` item |
| `pedagogy.taxonomy_edge` | PG | PG + read model | Read by topic practice; embedded in the C6 `TAXNODE` item |
| `search.embedding_model`, `search.representation` | PG | PG + read model | Read by `POST /v1/quiz/generate`; needed by the vector adapter for eligibility |
| `activity.definition` (inline rows written by live routes) | PG + read model | PG + read model **and** `ACTDEF` items in `mb-live` | 16 live routes insert inline definitions (C3) |

## Neon removal tracker (2026-12-01)

Trigger: Neon invoice JGHUNB-00002 (November 2026, 340.8 CU-hours, $37.76). Goal: no Neon dependency anywhere.

| Neon surface | Status | What was done / what is left |
|---|---|---|
| **AI Gateway** | **Removed** | `runtime_ai.py` is OpenAI-only (any other `MATHBANK_RUNTIME_AI_PROVIDER` is rejected); the `gateway` artifact-embedding provider is gone; `NEON_AI_GATEWAY_*` removed from stacks, SSM seed list, Fargate specs, scripts and local `.env` files; `lib/neon.ts`, `neon.ts`, `@neon/config`, `openai` and `@aws-sdk/client-s3` removed from `mathbank-web` (all unused). |
| **S3-compatible storage** | **Removed** | Runtime objects now live in `mathbank-runtime-<env>-<account>` on AWS S3 (`aws.s3.provision`); `object_store.py` (REST) and the manim-studio object store use the execution role / profile, with static keys and a custom endpoint optional. REST and manim Lambdas get an IAM grant (`manim-studio/*` prefix for the latter). 152 existing objects (2.3 MB) copied with `make -C mathbank-db aws-runtime-objects`, size and SHA-256 checked, 0 failed, rerun skips all. `sync-neon-env` removed. |
| **Neon Auth** | Unused in code | `neon_auth.*` tables exist only as documented schema; nothing calls Neon Auth. Goes with the database. |
| **Postgres** (runtime plane) | In progress | WP0–WP6 stores exist; flags still default to `postgres`. Remaining: WP2 finish, WP3 finish, WP5 finish, WP6 remainder, WP7 live and lessons, WP8 media/artifacts/geometry, WP9 Socratic/ADK/audit. Findings ledger is the gate. |
| **Postgres** (authoring plane) | Not started | WP10, now re-targeted to DynamoDB (decision 4). Needs a placement design first. |
| **Decommission** | Not started | WP11: delete runtime and authoring PostgreSQL code, `POSTGRES_*`, `NEON_PG_*` (`sync-env.sh`, `mathbank-graph/remote.env`, `psql-remote`, `access-remote`, the `*-remote` migration targets), `mathbank-db/sql` and `etl`, the `aws/` migration tools' Neon source, then export a final dump and delete the Neon project. Rotate any remaining Neon credentials. |

Operator notes: the old `.env.bak.*` files still contain the retired Neon S3 and Gateway keys; delete them once the Neon project is closed.
