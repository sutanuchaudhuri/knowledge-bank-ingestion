# 72. Authoring plane on DynamoDB — design (removes PostgreSQL and Neon)

**Status: design for review (2026-12-01).** Companion to [requirement 70](70_DYNAMODB_AND_S3_VECTORS_ADOPTION_PLAN.md)
(data plane, which kept authoring in PostgreSQL: C7) and [requirement 71](71_REST_DYNAMODB_INTEGRATION_PLAN.md)
(REST work packages; this document replaces **WP10**, and re-defines **WP11**). Decision 4 of requirement 71:
everything moves to DynamoDB, including authoring, and Neon is removed.

Related: [database README](../database/README.md) · [migration toolkit](../../mathbank-db/aws/README.md).

## 0. Summary

| Question | Decision |
|---|---|
| Source of truth during the migration | The **final `pg_dump`** of the Neon database (`neondb.dump`, taken 2026-12-01 before the Neon project was deleted; copy kept in S3 `mathbank-data-<env>-<account>/archive/neon-final/`). It is restored into a scratch PostgreSQL 18 only as the **read-only source** of the migration tools. Nothing runs against it at request time. Neon cannot be used as a source after deletion. |
| What is moved | 126 authoring tables (48 `PG`, 78 `PG+RM` in the placement register) in 14 schemas, about 2.5 M rows; 1.3 M of them (compiled routes) go to S3 and 0.3 M (similarity) are rebuilt, leaving about 0.9 M items (§1). |
| Where it lands | Three new tables plus S3: `mb-author` (authority), `mb-pipeline` (ETL, queues, runs, staging), `mb-review` (append-only review and approval history). `mb-content` and the S3 snapshots stay the **derived** read model that learners read. `mb-audit` (C5) takes `audit.action_log`. |
| Bulk data | Compiled route output (1.2 M rows, about 0.9 GB) is stored as one **immutable S3 object per route release**, with a header item in `mb-author`. Similarity tables (0.4 M rows) are **derived** and rebuilt from S3 Vectors; they are not migrated. |
| What replaces FKs, triggers, `forbid_hard_delete`, transactions | A store-level **unit of work** over `TransactWriteItems` (conditions, uniqueness sentinels, same-transaction audit), explicit state-machine transitions, soft delete only, and a Streams-driven **integrity checker** (§4). |
| What replaces SQL joins and ad hoc queries | Access-pattern GSIs (§3), materialised `STATS#` items from Streams, and Athena over scheduled DynamoDB exports for reports (§6). |
| What replaces the outbox | DynamoDB Streams on `mb-author` feed the publisher (`mb-content`, snapshots, S3 Vectors, Neo4j projector). `pipeline.outbox_event`, `outbox_consumption`, and `outbox_worker.py` are deleted. |
| Effort | About **22 engineer-weeks** (8 work packages, §8), replacing the 8 EW estimate for WP10 plus 1 EW for WP11 (which was "drop tables"). The extra effort is the cost of removing SQL from 13.7 k lines (868 SQL sites in 28 modules) that the earlier plan kept. |

## 1. What is being moved (from requirement 70 Appendix A, live snapshot)

| Schema | Tables | Rows | Notes |
|---|---:|---:|---|
| `core` | 7 | 36.5 k (12.5 k problems, 18.7 k solutions, 2.8 k editions, 1.4 k papers) | Corpus root, about 30 inbound FKs, edited by ETL by natural key. |
| `ingest` | 8 | 820 (staging 37 k) | Import staging and four-eyes drafts. |
| `knowledge` | 27 | about 0.9 M: 70 k misconceptions, 22 k skills and relations, 150 k problem links, 160 k taxonomy and route-asset links, 208 k approval events, 300 k similarity | Concept, technique, skill, misconception, links, enrichment queues, 207 k approval events, 300 k similarity rows. |
| `pedagogy` | 57 | 1.4 M: 1.3 M route rows (incl. compiler tasks and jobs), 22 k learning items and anchors, about 0.2 k micro-course rows | Micro-courses, learning items, solution steps, routes, hints, assets, compiler tasks. |
| `search` | 6 | about 0.16 M | Chunk, representation and embedding-job lineage. Vectors are already in S3 Vectors. |
| `pipeline` | 7 | 2.3 k | Outbox, projection queue, runs, work items, PDF sources. |
| `visual`, `activity`, `audit` | 13 | about 0.2 k | Template library, activity definitions, action log. |

Five tables hold about 1.3 M of the 2.5 M rows: `pedagogy.route_asset` (321 k, 294 MB), `route_step_hint` (404 k, 109 MB),
`route_asset_link` (240 k), `knowledge.misconception_similarity` (300 k), `knowledge.metadata_approval_event` (208 k).
The rest is small. The whole authoring data set is under 2 GB: DynamoDB capacity is not the issue; the **code and the
integrity model** are.

## 2. Principles

1. **Authority and read model stay separate.** `mb-author` holds drafts, review state and every field. `mb-content` holds
   only what a learner may see (requirement 70 C6, unchanged, parity-tested). The publisher is a Streams consumer of
   `mb-author`; it already exists in shape (it consumed outbox events), only its trigger and its source change.
2. **Every aggregate is one partition with child items.** An edit that touches an aggregate is one conditional write or one
   transaction. Cross-aggregate invariants are explicit (§4), not implied by a schema.
3. **No scans** (the WP0 no-scan lint applies). Every list endpoint has a GSI or a partition query and signed page tokens.
4. **Optimistic concurrency on `rev`** for all authoring writes (`If-Match`/`rev_conflict` → 409). This also fixes the
   lost-update class of findings in C7.
5. **Soft delete only.** `status = RETIRED` plus `retired_at`; rows are never removed (the 18 `forbid_hard_delete` tables).
   Erasure is a separate reviewed path.
6. **No cross-plane dual writes.** One flag per authoring context, as in requirement 71 (`frozen` while cutting over).
7. **Source of the migration is the archive**, never a live database.

## 3. Tables and key schema

All tables are on-demand, PITR on, deletion protection on, Streams `NEW_AND_OLD_IMAGES`, one TTL attribute `ttl`, created
by `aws/dynamo/provision.py` from new spec modules (`aws/dynamo/specs/author.py`, `pipeline.py`, `review.py`).

### 3.1 `mb-author` (authority)

Key attributes `PK`, `SK` (strings); `GSI1`, `GSI2`, `GSI3` (`GSIxPK`, `GSIxSK`); each item carries `type`, `rev`
(int, optimistic lock), `status`, `created_at`, `updated_at`, `actor`, `content_sha256`.

| Aggregate (PK) | Items under it (SK) | Replaces | GSIs (access patterns) |
|---|---|---|---|
| `COMP#<id>` | `META`; `ED#<year>#<id>` (editions) | `core.competition`, `competition_edition` | GSI1 `COMPLIST` → by name; edition by year |
| `PAPER#<id>` | `META`; `PROB#<ord>#<id>` index rows | `core.paper` | GSI1 edition → papers |
| `PROB#<id>` | `META`; `IMG#<n>`; `SOL#<id>` (statement and solution body, large text offloaded); `TAG#CON#<id>`, `TAG#SKL#<id>`, `TAG#TEC#<id>` (problem links, 140 k); `PEDREV#<n>`; `ENR#<job>` (enrichment result) | `core.problem`, `problem_image`, `solution`, `knowledge.problem_*` | GSI1 `CON#<id>` / `SKL#<id>` / `TEC#<id>` → problems (reverse of the link items); GSI2 status+edition |
| `CON#<id>`, `TEC#<id>`, `SKL#<id>` | `META`; `REL#<type>#<other>` (relations out); `ALIAS#<n>` | `knowledge` catalogue, `*_relation`, `skill_concept` | GSI1 `RELIN#<other>` (relations in); GSI2 slug (unique, via sentinel) |
| `MISC#<id>` | `META`; `TAX#<node>` links; `ROUTEASSET#<id>` links | `misconception`, taxonomy and route-asset links | GSI1 taxonomy node → misconceptions |
| `THM#<id>` | `META`; `ALIAS`; `REL` | theorem catalogue (0 rows today) | as concepts |
| `MC#<id>` (micro-course) | `META`; `REL#<n>` (releases, immutable, hash-addressed); `MOD#<n>`; `ST#<state>` (state, targets, transitions, reviews, activities, assets as child items); `LI#<id>` | `pedagogy.micro_course*` (all 20 tables) | GSI1 status → courses; GSI2 learning item by anchor |
| `RTE#<release_id>` | `HDR` only: counts, hashes and the S3 key of the compiled route object | `solution_route_release` (18.7 k) | GSI1 problem → releases |
| `SOLDAG#<problem>` | `META`; `STEP#<n>`; `DEP#<from>#<to>`; `PART#<n>`; `TECH#<step>#<tech>` | `solution_part`, `solution_step`, `_dependency`, `_technique` | GSI1 step → problem |
| `TAXNODE#<id>`, `SRC#<id>`, `DIAG#<id>` | `META`; `EDGE#<to>` | pedagogy taxonomy, sources, diagrams | GSI1 parent |
| `VIS#<kind>#<id>` | `META`; `VER#<n>` (immutable versions) | `visual.*` library | GSI1 status |
| `ACT#<id>` | `META` | `activity.definition` | GSI1 status |
| `CHUNK#<id>` | `META` (text hash, model, profile) | `search.chunk`, `representation`, `embedding_job`, `embedding_model`, profiles | GSI1 pending re-embed |
| `UNIQ#<kind>#<natural key>` | `-` (sentinel) | `UNIQUE` constraints and natural-key upserts (`external_code`, `slug`, `(edition, number)` …) | none |

Large attributes use the existing engine offload (`<attr>_ref`, `MB_OFFLOAD_THRESHOLD`).

### 3.2 `mb-review`

Append-only history, written in the same transaction as the state change it records (§4): `PK = <aggregate PK>`,
`SK = EV#<ulid>`. Holds `metadata_approval_event` (208 k), `pedagogy_review_event`, `pedagogy_publication`,
`admin_review_action`, `package_status_event`, `micro_course_review` history. GSI1: `actor` + time, GSI2: `kind` + time (review queues).

### 3.3 `mb-pipeline`

ETL and queue state with short retention: `RUN#<id>` (`run`, 363) and `WI#<n>` (`work_item`, 844); `PKG#<id>` with
`FILE#<n>`, `STG#<n>` (`staging_row`, 37 k, TTL 90 days, bulk in S3), `RECON#<n>`, `CONFLICT#<n>`; `PDF#<sha>` (`pdf_source`);
`JOB#<kind>#<id>` for `enrichment_job` (10.8 k), `relationship_enrichment_job` (3.9 k), `route_compile_task` (37 k) and
`route_compiler_job` (75 k) with lease, heartbeat and retry attributes (the same claim protocol as `mb-jobs`); `PROJ#<n>`
(Neo4j projection queue). GSI1 `status+available_at` is the claim index. SQS wakes workers (as for studio jobs).

### 3.4 S3

| Object | Key | Replaces |
|---|---|---|
| Compiled route (steps, hints, instructions, requirements, assets, links), canonical JSON, gzip, SHA-256 addressed | `routes/<release_id>/<sha256>.json.gz` in the content bucket | `route_step`, `route_step_hint`, `solution_step_instruction`, `solution_step_requirement`, `route_asset`, `route_asset_link` (1.2 M rows) |
| Import staging payloads | `staging/<package>/<n>.jsonl.gz` in the data bucket | `ingest.staging_row` bodies |
| Similarity (derived) | not stored; rebuilt by `generate_similarity_embeddings.py` from S3 Vectors, top-k written as `SIM#` items in `mb-content` | `misconception_similarity`, `theorem_similarity` |

The learner-facing route reader already serves from `mb-content`/S3 snapshots (WP4); only the **compiler and importer** write the new route objects.

## 4. Integrity without PostgreSQL

| PostgreSQL mechanism | Replacement |
|---|---|
| `UNIQUE` / natural-key `ON CONFLICT` | `UNIQ#` sentinel item in the same transaction; `ConditionCheck attribute_not_exists`. |
| Foreign key to a parent | `ConditionCheck` on the parent item (`attribute_exists(PK) AND status <> RETIRED`) in the writing transaction (up to 100 actions). Child collections are items in the parent partition, so most FKs disappear by construction. |
| Cross-aggregate references (problem → concept, release → course) | Checked at write time as above; the **integrity checker** (Streams consumer + nightly Athena query over the export) reports dangling references into `mb-review` (`kind=INTEGRITY`) and a metric. |
| `forbid_hard_delete`, retire guards | No `Delete` action exists in the author store; IAM for the runtime role denies `dynamodb:DeleteItem` on `mb-author` and `mb-review`. Retire guards become a `ConditionCheck` on dependants listed through the GSI. |
| Triggers (`apply_automatic_approval`, publish/approve gates, `updated_at`) | Explicit `transition(aggregate, from, to, actor)` functions: a conditional update `status = :from AND rev = :rev`, the history item in `mb-review`, and the audit item in `mb-audit`, in one transaction. The legal-transition table is data in `stores/author/states.py`, unit-tested exhaustively. |
| Cycle checks (`concept_relation`, `skill_relation`) | Application check before the write: read the closure through `REL#`/`RELIN#` and refuse a cycle; the write carries the `rev` of both endpoints so a racing edit fails. |
| Multi-table transaction with `audit.action_log` | Same: `mb-audit` item in the same `TransactWriteItems` (cross-table transactions are allowed in one account/region). |
| Four-eyes review | `transition` rejects `actor == created_by` for gated states; tested. |

## 5. Code structure

`mathbank_rest/stores/author/` (one module per aggregate family, each with a `Protocol` and the DynamoDB implementation; no
PostgreSQL implementation is written): `corpus.py` (core), `catalogue.py` (concept, technique, skill, misconception, theorem,
taxonomy), `links.py` (problem and route links, enrichment results), `microcourse.py`, `routes.py`, `visual.py`,
`pipeline.py` (runs, jobs, claims), `review.py`, `states.py`, `integrity.py`, `publisher.py`. They reuse `stores/ddb.py`
(`cas_update`, `transact`, `sentinel_put`, `query_page`, `batch_get`, `run_idempotent`, offload).

Mapping of the 28 modules of requirement 71 WP10 to stores:

| Module(s) | Store |
|---|---|
| `routers/admin_*.py`, `db/admin.py`, `db/import_admin.py`, `db/textbook_admin.py`, `corpus_authoring.py` | `corpus`, `pipeline`, `review` |
| `taxonomy_service.py`, `theorem_service.py`, `routers/pedagogy_admin.py`, `db/pedagogy_admin.py` | `catalogue`, `review` |
| `micro_course_service.py` (admin, release), `routers/micro_courses.py` | `microcourse` |
| `routers/tutoring_routes.py`, `route_compiler.py`, `route_batch.py`, `route_projection.py` | `routes`, `pipeline` |
| `routers/interaction_templates.py`, `interaction_template_projection.py`, `interaction_validators.py` | `visual` |
| `enrichment.py`, `relationship_enrichment.py`, `db/pipeline_jobs.py` | `links`, `pipeline` |
| `publication.py`, `outbox_worker.py` | `publisher` (Streams) ; the outbox is deleted |

ETL under `mathbank-db/etl/` (`load_corpus.py`, `pdf_pipeline.py`, `import_pedagogy.py`, `import_textbook_package.py`,
`derive_step_techniques.py`, `embed_corpus.py`) are rewritten to call the author stores through a bulk API
(`put_many` with sentinel upsert, batches of 25 / 100). `mathbank-graph` projectors read `mb-author` through the export or
the stream instead of PostgreSQL.

## 6. Reads, reports and search

| Need today | Replacement |
|---|---|
| Admin lists, filters, counts | GSIs with signed page tokens; counts from `STATS#` items maintained by a Streams rollup (as `analytics.learner_daily_activity` in C1). |
| Ad hoc SQL, dashboards, review reports | Daily PITR export of `mb-author`, `mb-review`, `mb-pipeline` to S3 (Parquet via Glue); Athena views reproduce the report SQL (`documentation/database/query_examples`). Reports are at most one day old and say so. |
| Admin text search | Search by key and prefix over GSIs; semantic search through S3 Vectors (already built). No full-text engine is added. |
| Neo4j projection source | `mathbank-graph` reads the nightly export (full) and the stream (incremental). AuraDB stays. |

Trade-off accepted by decision 4: authoring loses joins and live aggregation. Anything that needs them is a report or a
pre-computed item.

## 7. Migration

1. **Archive (done first, 2026-12-01).** Parallel `pg_dump -Fd` of `neondb` with the PostgreSQL 18 client (231 MB), stored in
   `/Volumes/External/Developer/neon-final-dump/neondb.dir` and `s3://mathbank-data-dev-<account>/archive/neon-final/neondb.dir/`.
   Restored into a scratch PostgreSQL 18 (port 5433): all 228 tables, **225 with exactly equal row counts**; the other 3
   (`knowledge.misconception_embedding` 70,018, `pedagogy.taxonomy_node_embedding` 6,968, `search.embedding` 52,543) had their
   data excluded on purpose: the first two are archived and verified as S3 Parquet (`vectors-archive/`) and in S3 Vectors, the
   third is dropped by design.
2. **Scratch source.** Restore into a local PostgreSQL 18 (`make -C mathbank-db restore-archive`), exposed as `SOURCE_PG_*`.
   `aws/common.py` reads `SOURCE_PG_*` first and `NEON_PG_*` only as a fallback until WP11 removes it.
3. **Specs.** `aws/dynamo/specs/author.py`, `pipeline.py`, `review.py` map each table (one mapping per source table, key-only
   coverage mappings for inlined children), reusing the C6 transforms so authority and read model start identical.
4. **Verify.** `aws.dynamo.verify` counts and order-independent hashes per (table, item type); the C6 `content_parity.py`
   is rerun and must still report 0 diffs, now with `mb-content` derived from `mb-author` items by the publisher.
5. **Cutover per context** with the flag (`AUTHOR_CORPUS_STORE`, `AUTHOR_CATALOGUE_STORE`, `AUTHOR_MICROCOURSE_STORE`,
   `AUTHOR_ROUTES_STORE`, `AUTHOR_VISUAL_STORE`, `PIPELINE_STORE`, `REVIEW_STORE` = `dynamodb`). Because the archive is
   frozen, there is no dual-write period: the first cutover **is** the cutover. Rollback = flag back to `postgres` against
   a restored scratch database, with edits made since lost (accepted: single-operator system).

## 8. Work packages (replace WP10 and WP11)

| WP | Scope | Effort |
|---|---|---:|
| **A0** | Archive, restore tooling, `SOURCE_PG_*`, specs and provisioning for `mb-author`, `mb-review`, `mb-pipeline`; unit-of-work, `states.py`, sentinel upsert, integrity checker skeleton, moto tests | 3 EW |
| **A1** Corpus | `core` + `ingest`: `corpus`, `pipeline` stores; `load_corpus`, `pdf_pipeline`, `import_textbook_package`; admin import and review routes | 3 EW |
| **A2** Catalogue | concepts, techniques, skills, misconceptions, theorems, taxonomy, links, approval events; `taxonomy_service`, `theorem_service`, `routers/pedagogy_admin` | 4 EW |
| **A3** Micro-courses | `micro_course_service` admin and release, state machine, learning items, activities, visual library | 4 EW |
| **A4** Routes | compiler, batch, projection, S3 route objects, tutoring-route admin | 3 EW |
| **A5** Enrichment | enrichment and relationship-enrichment jobs, claim protocol, `derive_step_techniques`, `embed_corpus`, similarity rebuild | 2 EW |
| **A6** Publisher + Neo4j | Streams publisher replaces outbox; export-based and stream-based graph projectors; parity runs | 2 EW |
| **A7** Decommission | Delete `db/postgres.py`, every `text(`/`conn.execute(`, `POSTGRES_*`, `NEON_PG_*`, `mathbank-db/sql` and `etl` PostgreSQL code, `psql-remote`, `*-remote` targets, the Neon source in `aws/`; regenerate the database docs; tag the archive | 1 EW |
| **Total** | | **22 EW** |

Order: A0 → A1 → (A2, A3 in parallel) → A4 → A5 → A6 → A7. WP7–WP9 of requirement 71 are independent of this plan and
run in parallel.

## 9. Risks and open decisions

| Risk / decision | Mitigation or default |
|---|---|
| Large rewrite, no SQL safety net | Move one aggregate family at a time behind its flag; moto tests per store; keep the scratch PostgreSQL restore as the oracle for parity until A7. |
| Lost update or invariant break without FKs and triggers | `rev` on every write, `states.py` table tests, integrity checker with an alarm; nightly Athena orphan query. |
| Admin reporting regressions | Reports become exports plus Athena; list the 20 most used report queries in A0 and port them first. |
| Neo4j projection depends on PostgreSQL today | A6; until then the graph is served as it is (AuraDB data is already built). |
| Single-operator rollback loses edits after cutover | Accepted; PITR on all tables, daily export. |
| Hot partitions | Aggregates are small; the largest, `SOLDAG#`/`PROB#`, are under a few hundred items. Route data is in S3. |
| Open: keep Athena/Glue (about $1–3 a month at this size) or generate reports with a scheduled Lambda only? | Default: Athena. |
| Open: retain `neon_auth.*` data? | It is not used by code; kept only inside the archive. |
