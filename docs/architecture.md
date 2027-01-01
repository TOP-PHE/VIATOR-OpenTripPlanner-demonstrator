![TrackOnPath](brand/trackonpath-logo-sm.png)

# VIATOR — Architecture

**Audience:** a developer joining VIATOR who has never seen the code.
**Status:** as-built, 2026-08-28. Describes what *is*, not what was planned.
**Companion documents:** `docs/user-guide.md` (what it does, for users) ·
`VIATOR-technical-spec.md` (the original design-time specification — now partly superseded) ·
`docs/admin-guide.md` (deployment and operations).

> **How to read this.** Chapters 1–2 are the map: read them first, in order. Chapters 3–11 are
> reference — each covers one module cluster and can be read on its own when you need it.
> Every chapter ends with **Invariants & traps**: things that break silently if you change them.
> If you read nothing else, read chapter 2 (flows) and chapter 4 (the canonical trip model).

---

## 1. System overview

VIATOR is an operator-facing web application that asks one question: **is the timetable data European countries publish for free good enough to plan a real train journey?** It answers it by running the same origin-destination query through several routing engines at once and showing the results side by side.

The system has three moving parts a newcomer must hold in their head.

**Sessions.** A "session" is one self-contained timetable world — a slug like `eu19`, `nap-ch-rail`, `sp-rail` — with its own downloaded feeds, its own compiled routing graph, and its own dedicated container answering queries. Sessions exist because timetable data is national: you cannot merge all of Europe into one graph without running out of memory, so you build several and search them in parallel. Each session declares an `engine` (`otp` = OpenTripPlanner, or `motis` = MOTIS); MOTIS is the choice for large multi-country sessions where OTP runs out of heap.

**Fanout and comparison.** A search is broadcast ("fanned out") to every session currently marked `serving` and flagged `include_in_fanout`. Identical journeys returned by different sessions are collapsed by a fingerprint of their train legs, so the operator sees one card per real journey with a badge saying which sessions found it. Optionally the same query is also sent to two *external reference* planners — Swiss OJP and ÖBB's HAFAS backend — and their answers are diffed against VIATOR's. That diff is the product.

**The coverage matrix.** The same comparison run in bulk: pick N hub stations, run every origin→destination pair as a batch job, and colour each cell by how well VIATOR's answer agrees with ÖBB's. This is how gaps in open data get found systematically rather than one search at a time.

Around those three sit the supporting machinery: a FastAPI + Postgres admin app with roles and audit logging, a background worker that downloads feeds and compiles graphs by driving Docker, a runtime-tunable config table so operators change behaviour without redeploying, and a master station registry keyed on UIC codes (the pan-European station numbering that lets one engine's stop IDs be matched against another's).

---

## 2. How it fits together

Start here. The map below is the whole codebase on one page: five layers, two processes, and the
direction the dependencies point. Everything in chapters 3 to 11 is a zoom into one of these boxes.

![Module map — five layers, two processes, dependencies pointing downward, with the single back-edge marked](diagrams/arch-module-map.svg)

The shape to take away: **dependencies point downward only.** `app/models/` and `settings.py` sit at
the bottom and import nothing at all. The two process entry points sit at the top and are imported by
nothing. Between them the features (`api/`, `journey/`, `network_coverage/`) depend on helpers, which
depend on cross-cutting concerns, which depend on the leaves.

Two things are worth fixing in your head now, because both regularly mislead people:

- **The web container and the worker share no Python, except the coverage runner.** Neither imports
  the other. They coordinate through a file on a shared volume and rows in Postgres. Since #392 the
  worker also imports `app/network_coverage` (it executes coverage runs) and web keeps importing it to
  create and read runs; the two still meet only in the database. See 2.1.
- **`network_coverage` and `journey` look mutually dependent but are not.** The forward direction is
  real and heavily used. The reverse is a single line — `hafas_client` reaching into
  `external_verify` — and because `external_verify` imports nothing internal, no import chain ever
  actually closes.

### 2.1 Process boundaries

Two long-running Python processes, plus a fleet of engine containers.

| Process | Container | Entry point | Owns |
|---|---|---|---|
| Web | `web` | `app/main.py` | All HTTP, the APScheduler crons; creates coverage runs (`pending`) |
| Worker | `worker` | `app/worker.py` (`main()` → `tick()` loop, plus the coverage executor thread) | Feed→graph builds, docker/nginx reloads, **network-coverage runs** |

**Trap:** since #392 coverage runs execute in the *worker* container (the coverage executor, `app/network_coverage/executor.py`, a thread with its own event loop), not in web. Restarting `web` touches no run. Restarting the `worker` pauses a run: it is released at SIGTERM (or its heartbeat goes stale after 3 min) and the next worker resumes it, skipping the pairs already done. Before #392 it was the other way round; old notes and incident reports say "web".

![Runtime topology — one host, one Docker project, with only nginx reachable from outside](diagrams/arch-topology.svg)

Three details in that picture are easy to get backwards and expensive to debug:

- **Outbound HTTP leaves from `web` and the `worker`** — web: the reference planners, the NAP feed
  downloads, the OSM extracts, SMTP. The worker: since #392, ÖBB HAFAS (the verify sweep) and the
  engine containers for the coverage runs it executes, and the station module before a MOTIS build.
- **`web` cannot restart containers.** It has no Docker socket. It writes the generated compose and
  nginx fragments plus a `.reload-trigger` sentinel; the worker picks them up on its next tick.
- **`web` (and the worker's coverage executor) reach the engine containers directly by DNS**, not through nginx. The nginx
  `/otp/<sid>/` and `/motis/<sid>/` routes exist for the operator's browser, and are served to signed-in
  sessions only: the engines have no authentication of their own, so each generated `location` carries an
  `auth_request` on `/api/auth/proxy-validate`, which every signed-in role passes (`sessions_orchestrator.render_nginx`),
  and forwards neither the cookie nor a bearer token.

### 2.2 Layers

**L1 — Web / HTTP.** `app/api/` throughout. `api/pages.py` serves the Jinja HTML shells (`/journey`, `/admin/*`); the JSON APIs sit alongside: `api/journey.py` (search), `api/geocode.py` (typeahead), `api/reports.py`, `api/credentials.py`, `api/auth/routes.py`, `api/master/` (stations, aliases), `api/admin/` (config, users, sessions, nap_catalogues, network_coverage, replay). Templates in `app/templates/`, assets in `app/static/` + `branding/`.

**L1.5 — Request plumbing** (cross-cutting, wired in `main.py`): `security.py` (JWT + role gates), `middleware/request_id.py`, `rate_limit.py` (slowapi), `concurrency.py`, `metrics.py`, `tracing.py`, `logging_config.py`, `templating.py`.

**L2 — Domain services.** `app/journey/` (`recorder.py`, `signature.py`, `trip_normalize.py`, `planner_dispatch.py`, `federated_planner.py`), `app/network_coverage/` (`runner.py`, `alignment.py`, `hubs.py`, `hub_derive.py`), `app/master/` (`trainline.py`, `nap_importer.py`), `app/auth/` (`passwords.py`, `tokens.py`, `email.py`, `grafana_role_map.py`), plus top-level `ingestion.py`, `detect.py`, `inbox_sweep.py`, `graph_snapshots.py`, `staleness.py`, `retention.py`, `audit.py`, `config_service.py`, `config_schema.py`, `credentials.py`.

**L3 — Engine adapters.** Every module that speaks someone else's protocol: `journey/otp_client.py` (OTP GraphQL `planConnection`), `journey/motis_client.py` (`/api/v6/plan`), `journey/ojp_client.py` (Swiss OJP 2.0), `journey/hafas_client.py` + `network_coverage/external_verify.py` (ÖBB HAFAS `mgate.exe`). All four normalise into the same trip dict, which is what makes cross-engine comparison possible at all.

**L4 — Build / infra control plane.** `sessions_orchestrator.py` generates `docker-compose.sessions.yml` + `nginx-sessions.conf`; `worker.py`'s `run_build` / `run_build_motis` drive `docker compose` over a mounted socket; `router_config.py`, `osm_filter.py`, `osm_geo.py`, `otp_heap.py`, `otp_timezone.py`, `otp_api_timeout.py`, `otp_start_period.py`, `gtfs_cross_border_filter.py` compute the per-session build parameters.

**L5 — Persistence.** `app/models/` (14 modules), `app/db.py`, `alembic/versions/`.

**External systems.** Postgres; per-session `otp-<sid>` / `motis-<sid>` containers (reachable by DNS at `http://otp-<sid>:8080`, `http://motis-<sid>:8080`); nginx; the observability stack (Prometheus, Grafana, Loki, Promtail, Tempo, cAdvisor); and upstream HTTP: ÖBB HAFAS, Swiss OJP, NAP catalogues (transport.data.gouv.fr et al.), Trainline station CSV, Geofabrik OSM extracts.

### 2.3 System-wide invariants

- **Sessions must be `state='serving'` AND `include_in_fanout=true`** to participate in a search (partial index `ix_sessions_fanout`). A session that built fine but wasn't promoted is invisible.
- **`planner_dispatch` raises on an unknown engine** rather than defaulting to OTP — a typo should be loud.
- **`graphs/<sid>/current` must be a *relative* symlink.** The volume mounts at different paths in the worker (`/data/graphs`) and the OTP container (`/var/otp/graph`); an absolute target resolves in one namespace only.
- **`platform_config` is read once per coverage run and frozen.** Changing a `COVERAGE_*` knob mid-run does nothing.
- **UIC code is the canonical stop identity.** Every adapter normalises to `UIC:8503000`; lose that and cross-engine matching silently degrades to nothing.

---

### 2.4 Principal end-to-end flows

#### (a) Operator runs a journey search with comparison

![The journey fanout — one search broadcast to every serving session and to the reference planners at the same time](diagrams/arch-journey-fanout.svg)

1. Browser loads `/journey` — `app/api/pages.py` renders `templates/journey.html`. The station typeahead calls `POST /api/stations/suggest` (`api/station_suggest.py`: the station module, or VIATOR's own Trainline list when the module is not used or does not answer) and `GET /api/geocode` (`api/geocode.py`, which proxies the `/api/v1/geocode` of every serving MOTIS session of the fanout, so urban stops missing from Trainline, addresses and places resolve; returns `[]` rather than 5xx if no MOTIS is up). The page aborts a geocoder call that a newer keystroke, a pick or a blur supersedes; the server then cancels its MOTIS call and logs `reason=superseded` at INFO, while a timeout, a refused connection or another transport error is a WARNING with a reason word and the exception's type, never the typed text (#338).
2. Form POSTs `/api/journey/fanout` → `api/journey.py::fanout`, gated by `Depends(require_logged_in)`.
3. `config_service.get_all(db)` loads `platform_config` (30 s in-process cache). `_validate_engine_filter(body.engine)` 400s on a bad engine; `_select_fanout_sessions(db, engine)` selects sessions where `state='serving' AND include_in_fanout`. Empty → 409 with a message distinguishing "no sessions at all" from "none with that engine".
4. `concurrency.semaphores.journey.acquire_or_fail()` — `MAX_CONCURRENT_JOURNEYS` (default 20). **Rejects rather than queues**; caller gets 503 + `Retry-After`. `recorder.begin_search()` writes the `journey_searches` row.
5. Reference engines fire first, as concurrent tasks: `asyncio.create_task(_query_ojp_reference)` → `ojp_client.fetch_reference_paginated` (up to 4 time-anchored pages, deduped by `transit_fingerprint`, because OJP caps by alternative-count while OTP caps by time window); `asyncio.create_task(_query_hafas_reference)` → `hafas_client.fetch_plan`. Neither ever raises — both convert failure into a `status` field, so a dead reference can't break the search.
6. `asyncio.gather` of `_query_session(...)` per session. Each calls `planner_dispatch.get_planner(session).fetch_journeys(...)` → `otp_client.fetch_journeys` or `motis_client.fetch_journeys` (the raw answer and its canonical journeys). When the form supplied a UIC, `_stop_id_for()` builds `<feedId>:<uic>` and routes by stop rather than coordinate — this bypasses the lat/lon→walk-graph snap that fails at border stations whose footpaths were stripped by rail-focused OSM filtering.
7. Per session: `_current_snapshot()`, then `recorder.record_execution()` writes `journey_search_executions` + `journey_trips` (each trip row stores the canonical journey in `journey`, #303 PR 4a). Trips are merged into `by_signature` keyed on `signature.trip_signature`, and `_origin_flag()` labels each merged trip `ALL` / `<SESSION>_ONLY` / `SUBSET`.
8. If **nothing** merged and both endpoints carried UICs, `federated_planner.plan_federated()` attempts a hub-stitch: find a UIC both sessions serve, route origin→hub in one and hub→dest in the other. Fallback only — wrapped in try/except, never 500s the search.
9. `_compare_journeys(...)` (#304) compares VIATOR's journeys (each slot's `best`) with each reference that answered by the matching engine (`compare(viator, reference, journey_reference)`, the `JOURNEY_MATCH_*` settings, in a thread) and, when both engines answered, OTP's journeys with MOTIS's (`_engine_sides`: one per slot and engine from the slot's `_journeys`, never sent; `journey_engines`, 60 s), stations placed by the station module for the comparison only; `_tag_ojp_comparison` then **mutates the trip dicts** to attach OJP's per-card `comparison` tag (`common` / `otp_only` / `uncomparable`).
10. `recorder.finish_search()`, `db.commit()`, response: `{search_id, status, trips, executions, ojp_reference?, hafas_reference?, comparison_summary?, comparisons?, federated_trips?}` (`comparisons.hafas` / `.ojp` / `.engines`: the engine's pairs, one-side journeys and reasons as sentences; ÖBB's paired grid and the OTP-vs-MOTIS grid are built from it).

#### (b) A network-coverage run executes

![A coverage run in three phases — routing completes for every pair before any reference planner is asked](diagrams/arch-coverage-run.svg)

1. `/admin/network-coverage` (`api/pages.py`) renders the matrix. Hubs come from `GET /api/admin/network-coverage/hubs` → `list_hubs` reading `network_coverage_hubs`; `network_coverage/hubs.py::HUBS` is the static fallback/seed.
2. `POST /api/admin/network-coverage/runs` → `api/admin/network_coverage.py::create_run` (`require_platform_admin`). `_validate_run_create_mode` branches to `_validate_single_session_mode` or `_validate_fanout_mode`.
3. `runner.create_run(...)`: `_load_active_hubs(db, countries)` → `_hub_pairs(hubs, direction)` → `_hub_set_signature(hubs)`; inserts a `network_coverage_runs` row at `status='pending'`. **The country filter is stored on the run**, because `execute_run` re-derives the pair list independently (PR-187 fixed a regression where the filter was applied at creation but dropped at execution).
4. The route returns; nothing runs in web (#392). The worker's coverage executor (`executor.CoverageExecutor.poll_once`, every 10 s) claims the row atomically (`claim_next_run`: `SELECT … FOR UPDATE SKIP LOCKED`, then `status='running'`, `claimed_by`, `heartbeat_at`) and calls `runner.execute_run(run_id, executor_id=…)`, beating the heartbeat every 30 s meanwhile.
5. `execute_run` calls `register_cancel(run_id)` (an in-memory `asyncio.Event`), then `_phase1_snapshot_and_start`: loads `CoverageConfig` from `platform_config` and the active hubs, and **freezes both on the row** (`execution_snapshot`) at the first execution, resolves the session engine, resolves the day window via `_resolve_run_window` + `_slot_boundaries`. On a resumed run it reads the snapshot instead and leaves out the pairs that already have a result row (and recounts the counters from those rows).
6. Phase 2 — `asyncio.gather` over `_process_pair_with_cancel`, bounded by `asyncio.Semaphore(cfg.pair_parallelism)` (default 5). Each pair checks cancellation **twice**: the in-memory `Event` and `_is_cancelled_in_db` (TTL-cached SELECT) — the in-memory event alone doesn't survive an operator's `UPDATE ... SET status='cancelled'` issued from psql or another worker.
7. Each pair runs `_execute_pair` (single-session) or `_execute_pair_fanout`. Both go through `_fetch_journeys_sliced`, which splits the day window into K slots (default 6 × 4 h), issues one `planner_dispatch.planner_for_engine(engine).fetch_journeys` per slot with `COVERAGE_WITHIN_PAIR_PARALLELISM`, then `_trip_belongs_to_window` (first boarding in the window) / `_coverage_dedup_key` (the fingerprint's `strict_key`) / `_merge_slot_results`, all on canonical journeys (#303 PR 4a). Slicing exists to avoid per-pair timeout cliffs and to make engines comparable on identical windows. Results land in `journey_searches`/`_executions`/`_trips` via `recorder` (so cell-click drilldown reuses the journey trip-card UI) plus one `network_coverage_results` row via `_persist_pair_coverage_result`, in **one transaction** (`_record_then_persist`, the recorder in a savepoint; a transient DB error is retried, #392).
8. Phase 3 — `_finalise_completed_run` → `_maybe_run_external_verify_sweep`. When the run set `verify_externally`, it sweeps **every non-`skipped` row** (PR-196a removed the old failures-only filter — the graduated heatmap needs a score on `ok` cells too, and the old filter was what produced the all-white matrix). Each cell: `external_verify.fetch_oebb_two_step` (the two-step ÖBB call), its answer made canonical journeys by `oebb_journeys.journeys_from_answer` (the HAFAS adapter), then `alignment.compute_alignment` → `_persist_alignment_on_row` writing `external_journeys` / `external_alignment_score` / `external_alignment_tier`.
9. UI polls `GET .../runs/{id}` (`get_run` → `_run_to_summary` + `_stats_from_results`; `display_status` queued / resuming / stopping). Cell click → `get_cell_trips`. Stop → `stop_run` stamps `cancel_requested_at` (a queued run, or a running one no live executor holds, is cancelled at once: `executor.cancel_unheld_run`); the runner's DB check reads it and raises the in-process Stop; `_persist_cancelled_run` keeps the partial results. A failed run's `failure_reason` is shown next to its pill.
10. Crash recovery (#392): a worker restart leaves the run `running`. A graceful stop releases it (`release_claims`); otherwise its heartbeat is stale after 180 s. Either way the next executor claims it again (`resume_count` + 1, `summary.resumes` with the kind, release or crash) and resumes it; past `COVERAGE_MAX_RESUMES` (5) crash resumes it is marked failed with `summary.resume_limit_reached` (releases at deploys do not count). A transient DB error at the start, or pairs left without a result row at the completion, end the execution with `RunNeedsResume`: the run waits for a crash resume instead of failing. Web's startup no longer touches runs.

#### (c) A data feed is ingested and a routing graph is built and promoted

![Session state machine and the path a compiled graph takes before it can answer a search](diagrams/arch-session-lifecycle.svg)

1. Operator configures the session: `POST /api/sessions` / `PATCH /api/sessions/{sid}` (`api/admin/sessions.py`) writing the `sessions.config` JSONB — `sources.providers[]`, `osm_scope`, `osm_countries`, `otp_timezone`, `otp_build_heap`, `otp_api_timeout`. Bulk provider fill via `POST /{sid}/import-from-nap` → `master/nap_importer.py` (`fetch_datasets` → `select_resource` → `classify_modes` → `make_provider_from_dataset`), which exists because hand-pasting ~50 NAP URLs that churn constantly is unworkable.
2. `POST /api/sessions/{sid}/sources/refresh` → `refresh_sources` → `_build_refresh_tasks(config, include_osm=False)` → `_refresh_one_task` httpx-downloads into `inbox/<sid>/_staging/`. **OSM is deliberately excluded** and has its own `POST /{sid}/sources/osm/refresh`, so a GTFS tweak doesn't invalidate the streetGraph cache and add 30 min to the next build.
3. `detect.detect(path)` sniffs the real format (GTFS / NeTEx variants / CSV) and refuses a mismatch against what the operator declared. `ingestion.dispatch(...)` rotates the prior file to `.old` (per-feed only when `staged_filename` is given — otherwise every feed in a multi-feed session gets rotated), copies into `inbox/<sid>/gtfs/<feed>.zip`, and calls `_enqueue_rebuild`, which **coalesces**: it silently skips if a pending job for that session already exists.
4. Session state advances to `populated`. `staleness.mark_refresh_completed`. `_cascade_derived_refresh` re-derives any `cross_border_filter` provider in *other* sessions built from this one (via `gtfs_cross_border_filter.py`, which keeps only routes whose stops span 2+ UIC country prefixes). `inbox_sweep.sweep_orphaned_provider_files` renames to `*.zip.orphaned` the files of providers the operator removed, and a provider's file in the folder of a format it no longer uses (#381) — otherwise the build's `gtfs/*.zip` / `netex/*.zip` globs keep consuming a feed that's no longer in the config.
5. `worker.py::tick()` (every `WORKER_TICK_SECONDS`, default 15) picks the oldest `rebuild_jobs` row at `status='pending'` whose session has no refresh running (`refresh_progress.running_for`), waits out `REBUILD_DEBOUNCE_SECONDS` (default 1800 — so a burst of feed refreshes produces one build), flips it to `running`.
6. `tick` re-reads `sessions.engine` in its own short transaction and dispatches to `run_build` or `run_build_motis`. `run_build` resolves every per-session knob (`osm_filter.validate_scope`, `osm_geo.validate_countries`, `otp_timezone.validate_timezone`, `otp_heap.validate_heap`, `otp_api_timeout.validate_timeout`, `ingestion.normalize_providers`), decrypts GTFS-RT credentials via `app/credentials.py`, and renders `router-config.json` with `router_config.render_router_config`.
7. It shells out: `docker compose -p viator run --rm -e OTP_HEAP=… -e OTP_OSM_SCOPE=… otp-build`, cwd `/srv/docker`, via the mounted docker socket (`_DOCKER = "/usr/local/bin/docker"` — a single constant so every subprocess call is auditable). With `max_memory` set it first stops the observability stack and the serving session containers, and restores them in a `finally`.
8. On success: move `graph.obj` to `graphs/<sid>/<timestamp>/`, repoint `graphs/<sid>/current` as a **relative** symlink, `_prune_old_graphs(keep=GRAPH_BUILDS_KEPT)`.
9. Back in `tick`: job → `done`; session auto-advances `populated|configured` → `graph_built`; `graph_snapshots.enumerate_session_inputs` walks the inbox computing sha256 from disk (not just the `Upload` table, which misses refresh-from-URL feeds) and `record_snapshot` writes the `graph_snapshots` row. Snapshot failure never flips a successful build to failed.
10. Operator clicks Promote → `POST /api/sessions/{sid}/promote`: state → `serving`, `sessions_orchestrator.regenerate(db)` rewrites `docker-compose.sessions.yml` + `nginx-sessions.conf`, and touches `/data/generated/.reload-trigger`.
11. The worker's next tick runs `handle_reload_trigger()`: `docker compose -p viator up -d` (starts `otp-<sid>` / `motis-<sid>`) and `nginx -s reload`, then deletes the trigger. **Eventually consistent** — there is a ≤15 s window where the DB says `serving` but the container isn't routable yet. `main.py::_startup` also calls `sessions_orchestrator.regenerate` at boot to close the drift window after a deploy.
12. The session is now matched by `_select_fanout_sessions` in flow (a).

#### (d) A user authenticates

1. `GET /login` → `api/pages.py` renders `templates/login.html`.
2. `POST /api/auth/login` → `api/auth/routes.py::login`, rate-limited `20/15minute` by slowapi. Looks up `User` by email, `auth/passwords.py::verify_password`, rejects inactive accounts with 403. Every outcome is written to `audit_events` (`login.success` / `login.failed` / `login.inactive`) via `audit.record`, with `security.client_ip(request)` — which returns `None` for non-IP values rather than crashing the audit insert on the `inet` column.
3. `auth/tokens.py::issue_jwt(user.id, user.email, user.role)`, then `_set_jwt_cookie(response, jwt)`.
4. Every subsequent protected call: `security.py::_extract_jwt` (cookie first, then `Authorization: Bearer`) → `tokens.decode_jwt` → `_decode_to_user` → `CurrentUser(id, username, role)`. `_require_role(...)` builds the three gates used across the API: `require_logged_in`, `require_content_manager`, `require_platform_admin`.
5. First-ever admin: `POST /api/auth/bootstrap-platform-user` (3/hour). Compares `settings.bootstrap_token` with `secrets.compare_digest`, and **403s permanently once any platform_admin exists** — so leaving `BOOTSTRAP_TOKEN` in `.env` is only a defence-in-depth issue, not an open door.
6. Self-registration: `POST /api/auth/register-request` **always returns 204** (no email enumeration); creates a `VerificationToken` storing only the *hash* while the raw token goes out in the magic link via `auth/email.py::send_verification_email` → `/confirm/<raw>` → `GET /api/auth/check-token` → `POST /api/auth/register-confirm` (10/hour), which creates the `User` at `REGISTRATION_DEFAULT_ROLE` and issues a JWT. Gated by the `REGISTRATION_OPEN` config key.
7. Password reset mirrors that exactly: `password-reset-request` (5/hour, always 204) → `PasswordResetToken` with 2 h TTL → `/reset/<raw>` → `password-reset-confirm`.
8. Observability SSO, for platform administrators only: nginx `auth_request` on `/grafana/` and `/prometheus/` hits `GET /api/auth/proxy-validate-admin` (`require_platform_admin`), which returns 200 plus `X-Forwarded-User` / `X-Forwarded-Role` headers, 403 for any other role (nginx serves it as it is) and 401 without a session (nginx sends the browser to `/login`). Its twin `GET /api/auth/proxy-validate` answers the same headers to every signed-in role, for the locations that only need a session: the per-session engine routes ask it, and so does the station mapping module's nginx include, which reads `X-Viator-Role` from the answer. The role is translated by `auth/grafana_role_map.py::viator_role_to_grafana` into Grafana's Admin/Editor/Viewer vocabulary, unknown roles falling back to Viewer. Both are deliberately separate from `/me` because they are hit on every proxied request and must not be rate-limited.
9. **Legacy surface still live:** `security.py::authed` (HTTP basic against `ADMIN_USER`/`ADMIN_PASSWORD`) still guards `/` and `/upload` in `main.py`. When `ADMIN_USER` is empty, `authed_or_none` returns `None` and `/` redirects to `/login` — this exists purely to avoid the browser's native basic-auth popup on a bare-hostname visit to a Phase-2 deployment. The credential exists only when both settings are non-empty: with either one empty, `authed` answers 401 to every request, so `/upload` is closed in Phase-2 mode.

---

### 2.5 Module map

| Ch. | Cluster | Directory |
|---|---|---|
| 3 | API layer | `app/api/` |
| 4 | Journey planning & engine adapters | `app/journey/` |
| 5 | Network coverage & alignment | `app/network_coverage/` |
| 6 | Data ingestion & graph building | `app/ingestion.py`, `detect.py`, `gtfs_cross_border_filter.py`, `osm_*` |
| 7 | Session orchestration & worker | `app/worker.py`, `sessions_orchestrator.py` |
| 8 | Master data | `app/master/` |
| 9 | Platform: auth, config, observability | `app/main.py`, `security.py`, `config_*` |
| 10 | Persistent data model | `app/models/` |
| 11 | User interface | `app/templates/`, `app/static/` |

Chapter 12 is not a module. It is the agreed plan for the next capability — a served OJP 2.0 API —
and is written as a proposal, not as-built.

---
## 3. API layer (app/api/)

### Purpose

Everything a browser talks to. `app/api/` is the only HTTP surface VIATOR has: fourteen modules,
~7,750 lines, split into **page routes** (Jinja HTML shells for the operator UI) and **JSON routes**
(everything the pages fetch). There is no separate frontend build — the templates fetch these
endpoints directly.

The split matters because the two halves fail differently. `pages.py` says so explicitly: page
routes use *redirect-on-auth-failure* — an unauthenticated browser hitting `/admin/users` lands on
`/login?next=/admin/users` rather than "seeing a 401 modal". JSON routes 401/403 through the
`security.py` role dependencies. Mixing the two produces either redirect loops in `fetch()` or raw
JSON in the address bar.

### Key modules

| Module | Lines | What it owns |
|---|---|---|
| `api/journey.py` | 838 | `/fanout` (the product), `/plan`, search retrieval |
| `api/admin/sessions.py` | 2,537 | Session CRUD + uploads + source refresh + rebuild + promote |
| `api/admin/network_coverage.py` | 1,528 | Hubs, runs, cells, external verify, HTML export |
| `api/auth/routes.py` | 450 | register / login / reset / bootstrap / nginx `auth_request` |
| `api/reports.py` | 378 | Search analytics, O&D pairs, version-diff, CSV |
| `api/master/stations.py` | 99 | The Stations page's search (the typeahead's, shared) + Trainline refresh |
| `api/station_suggest.py` | 240 | Journey typeahead: the station module, else VIATOR's Trainline list |
| `api/pages.py` | 310 | Jinja shells; redirect-on-auth-failure |
| `api/credentials.py` | 307 | Per-user credential library (secrets never returned) |
| `api/admin/nap_catalogues.py` | 308 | NAP catalogue CRUD feeding the Import-from-NAP picker |
| `api/admin/replay.py` | 229 | Re-run historical searches against a target graph snapshot |
| `api/geocode.py` | 165 | MOTIS geocoder proxy for the typeahead |
| `api/admin/users.py` | 167 | User admin |
| `api/master/aliases.py` | 108 | Route-name aliases |
| `api/admin/config.py` | 101 | `platform_config` read/patch + SMTP test |

**Auth vocabulary** (`security.py`): `require_logged_in` = platform_admin ∪ content_manager ∪
end_user; `require_content_manager` = admin ∪ CM; `require_platform_admin` = admin only.
Legacy HTTP-basic (`ADMIN_USER`/`ADMIN_PASSWORD`) still guards `/` and `/upload` in `main.py`,
and is off unless both are set.

### Route inventory

| Method | Path | Purpose | Auth |
|---|---|---|---|
| POST | `/api/journey/fanout` | Broadcast one OD query to every serving session + optional references | logged-in |
| POST | `/api/journey/plan` | Same query against one named session | logged-in |
| GET | `/api/journey/searches/{id}` | Recorded search + executions + trips | owner or admin |
| GET | `/api/geocode?q=&size=` | MOTIS stop typeahead proxy | logged-in |
| POST | `/api/stations/suggest` | Typeahead stations, body `{"q"}`: ≤10 from the station module, else VIATOR's Trainline list; no slowapi limit (the module's per-person limits). A text the module would refuse is a 422 with no call: 3–100 characters, and still 3 once folded as the module folds it (`station_suggest.module_fold`: its hyphens, apostrophes and 32 marks of punctuation, `MODULE_SEPARATORS`, made spaces; a pinned mirror of MSMM `station_search`, decision 64); a module 422 is answered the same way, never with the Trainline list, and logged at WARNING as `station_module.refused reason=status_422` (the copied rules have drifted) | logged-in |
| GET/POST | `/api/credentials` | List / create own credentials | logged-in |
| PATCH/DELETE | `/api/credentials/{id}` | Update / drop own credential | logged-in (own only) |
| POST | `/api/master/stations/search` | The Stations page's search, body `{"q"}`: the typeahead's checks, module call and fallback; answers `{"origin": "msmm"\|"trainline", "stations": [≤10]}`, each station the typeahead's five fields (`uic` null for a station the module serves by its VIATOR id alone) plus the module's referential (contract phase 2): `viator_id`, `uic_origin` + `uic_origin_text`, `licence` (null on a Trainline row); no list, no paging, no total, no edit | content_manager |
| POST | `/api/master/stations/refresh-trainline` | Re-pull the Trainline CSV (VIATOR's fallback list) | content_manager |
| GET/POST | `/api/master/route-aliases` | List / create alias | content_manager |
| DELETE | `/api/master/route-aliases/{id}` | Drop alias | content_manager |
| GET/POST | `/api/sessions` | List / create session (slug, category, engine validated) | platform_admin |
| PATCH/DELETE | `/api/sessions/{sid}` | Edit config JSONB / delete | platform_admin |
| POST | `/api/sessions/{sid}/archive` | Soft-archive | platform_admin |
| POST | `/api/sessions/{sid}/uploads` | Multipart feed upload → `ingestion.dispatch` | content_manager |
| POST | `/api/sessions/{sid}/sources/refresh` | Download every non-OSM provider URL | content_manager |
| POST | `/api/sessions/{sid}/sources/osm/refresh` | OSM **only** — kept separate on purpose | content_manager |
| GET | `/api/sessions/{sid}/sources/progress` | The progress records of the latest provider refresh and OSM refresh (issue #359); both POSTs above answer 409 `refresh_already_running` while one of their kind runs | content_manager |
| POST | `/api/sessions/{sid}/providers/import-from-nap` | Preview/commit bulk provider import | platform_admin |
| POST | `/api/sessions/{sid}/providers/{pid}/refresh` | Refresh one provider | content_manager |
| GET | `/api/sessions/{sid}/providers/status` | Per-provider file/staleness state; `station_extract`, the last time its stop extract went to the station module (sent / already held / refused <reason> / skipped / module unavailable) | content_manager |
| GET | `/api/sessions/{sid}/osm-countries` | Valid OSM country choices | content_manager |
| GET/POST | `/api/sessions/{sid}/rebuilds` | List / enqueue a build job | content_manager |
| POST | `/api/sessions/{sid}/promote` | state→`serving`, regenerate compose+nginx, touch reload trigger | platform_admin |
| GET/POST | `/api/admin/network-coverage/hubs` | List / create hub | platform_admin |
| PATCH/DELETE | `.../hubs/{id}` | Edit / soft-delete hub | platform_admin |
| POST | `.../hubs/derive` | Derive slug/short/country from name+coords (powers "+ Hub") | platform_admin |
| POST | `.../hubs/resolve` | Station codes proposed by the station module for ≤10 unresolved hubs a click: one near call each at the hub's position (`POST /internal/v1/stations/near`, 300 m, ≤5 stations, nearest first); only when it gives no usable candidate (no station, or only codes the lookup would refuse; or the hub's stored position cannot be sent: `no_position`, no near call) one name search with the hub's name (`station_module.admin_search_outcome`, never pauses), VIATOR-side unrounded haversine distance (300 m and 50 km compared exactly, shown rounded up), ≤5 shown nearest first, never `proposed` (always to pick), beyond 300 m (or unknown distance) each with a `warning`, beyond 50 km dropped and counted (`far_dropped`); each candidate carries `found_by` (`position`/`name`); when the full name keeps no candidate (or is over 100 characters) and the hub has a usable position, the name shortened word by word (split at white space and the module's own hyphens, apostrophes and punctuation, `MODULE_SEPARATORS` in `station_suggest`, a pinned mirror of MSMM `station_search._HYPHENS`/`_APOSTROPHES`/`FOLDED_PUNCTUATION`; ≤3 more searches, `NAME_SHORTEN_MAX`; a form is the name up to a word end before the last, so never a repeat; when the cap leaves out the form ending at the first punctuation boundary (`_boundary_form`: a mark whose form would be sent and holds a word of ≥4 letters/digits; a full stop after a word of ≤3 letters, an abbreviation, is none), it takes the third place (no extra call); forms with <3 letters/digits (no module separator counts, U+02BC included) or a one-letter last word skipped; the full name also needs 3 letters/digits) until a form keeps a candidate within 50 km, same rules, each such candidate with `shortened_name` and a "looser match" warning beyond 300 m, `far_dropped` counting each far code once over every search, `shortened_searches` how many forms were tried; a module 422 on a search text counts as "found nothing" (next form), other failures stop the click; a click looks at the next hub only while its calls plus that hub's own worst case (`_hub_worst_calls`: near + full name + forms, ≤5; 1 without position) fit `RESOLVE_CALL_BUDGET` = 15 (worst 3 hubs, 4 such clicks a minute against the module's 60/min a person; 25 with its confirm), `call_budget_reached: true` when it stopped before 10 hubs; a near failure or 429 never leads to a name search; a 429 of a near window gives `near_limited: true` (the page then holds only Propose, not Save/Check); writes nothing | platform_admin |
| POST | `.../hubs/confirm` | Store ≤10 accepted pairs (`uic`, `station_id`, or both) after one module lookup of codes and VIATOR ids (≤20 keys; `uic_origin='msmm'`, `station_id` = the module's current id, `replaced_by` or `viator_id`); a pair with an id alone stores no code; a module that refuses `ids` (422, before phase 1) is asked the codes alone | platform_admin |
| POST | `.../hubs/pick` | The hub picker of Add/Edit hub (#398): body `{"q", "country"}` (extra forbidden, the typeahead's text rules, else 422 in plain words without a call); a country outside the module's `countries()` (without that list: outside the assigned ISO codes and XK, `station_module.SEARCH_COUNTRIES`) is `refused` without a call; one admin search with `country` (`station_module.admin_search_outcome`, never pauses); a 422 (a module without `country`, MSMM #69) is asked again without it and only the country's rows kept (`incomplete`); ≤10 rows a hub can take, each with a proposed `short` (≤12, `hub_derive.latin_short`) and `slug` (`hub_derive.slugify`, runs of hyphens made one, unique among every hub id and within the answer), both from the name in Latin letters (#411: `translit.to_latin`, Cyrillic by the station's country, BG/RU/UA/RS/MK, Greek ELOT 743; `latin_name` when the name is not Latin, `slug_placeholder` when nothing is left and the slug is the bare `hub`, `latin_incomplete` when non-Latin letters remain) and `station_id` = `current_id(row)`; `refused`/`limited`/`unavailable` as plain sentences; writes nothing (the page saves the hub, then the station through `.../hubs/confirm`) | platform_admin |
| GET | `.../hubs/countries` | The picker's countries: `station_module.countries()` (`source: module`), else `osm_geo.COUNTRY_NAMES` (`source: viator`); names from `osm_geo.BUNDLED_COUNTRY_NAMES` (every bundled country, #411; also the hubs list's country headers) | platform_admin |
| POST | `.../hubs/check` | Re-read ≤20 hubs a click with one lookup, by `station_id` when set, else by code (an unanswered id with a code: the code in a second lookup, `id_not_answered`; that lookup failing gives `no_answer` with `retry_after`, never `not_served`); shows every hub with the code origin and licence read live (D-R11 A), unserved stations and differing names; writes only `station_id` (an alias moved to its survivor, a missing id filled), guarded (`changed_meanwhile`), never a code | platform_admin |
| GET/POST | `.../runs` | List runs / start a run (creates it `pending`; the worker's coverage executor runs it, #392) | platform_admin |
| GET | `.../runs/{id}` | Run summary + every cell's summary columns — the matrix poll (5 s); no cell's JSON (ÖBB's journeys, why it scored so: the drilldown reads them) | platform_admin |
| POST | `.../runs/{id}/stop` | Cooperative cancel; 409 if not `running` | platform_admin |
| GET | `.../runs/{id}/export.html` | Self-contained offline HTML report; up to `_EXPORT_LEG_DETAIL_MAX_PAIRS` (500) cells it embeds legs and ÖBB's journeys, above it neither (and reads no ÖBB journey) | platform_admin |
| GET | `.../runs/{id}/cells/{o}/{d}/trips` | Cell drilldown (outbound + `return`) | platform_admin |
| GET | `.../runs/{id}/cells/{o}/{d}/verify-external` | Live ÖBB check, **not persisted** | platform_admin |
| GET/PATCH | `/api/admin/config` | Read (masked) / patch `platform_config` | platform_admin |
| POST | `/api/admin/config/smtp/test` | Send test mail; always 200, `{ok, error?}` | platform_admin |
| GET/POST/PATCH/DELETE | `/api/admin/nap-catalogues[/{id}]` | Catalogue CRUD | platform_admin |
| POST | `/api/admin/replay` | Re-run historical searches vs a snapshot (`dry_run` supported) | platform_admin |
| GET/POST/PATCH | `/api/users[/{id}]` | User admin | platform_admin |
| GET | `/api/reports/searches`, `/od-pairs`, `/volume-per-user`, `/volume-per-session`, `/trip-source-distribution`, `/unmatched-trips`, `/version-diff`, `/searches.csv` | Analytics + CSV export | platform_admin |
| POST | `/api/auth/register-request` | Always 204 (no email enumeration); 5/hour | anon |
| GET | `/api/auth/check-token?t=` | Validate magic-link token before the password form | anon |
| POST | `/api/auth/register-confirm` | Create user, issue JWT; 10/hour | anon |
| POST | `/api/auth/login` | JWT + httpOnly cookie; 10/15min per client address and account, 20/15min per client address | anon |
| POST | `/api/auth/logout` | Clears cookie (on a *fresh* Response — see trap) | anon |
| GET | `/api/auth/me` | Current identity | logged-in |
| GET | `/api/auth/proxy-validate` | nginx `auth_request` for the per-session engine routes and the station mapping module's include; identity in headers | logged-in |
| POST | `/api/auth/password-reset-request` / `-confirm` | Always 204 / 2 h TTL token; 5 and 10 per hour | anon |
| POST | `/api/auth/bootstrap-platform-user` | First admin only; 403 forever once one exists; 3/hour | token |
| GET | `/api/auth/proxy-validate-admin` | nginx `auth_request` for Grafana/Prometheus; identity in headers; 403 for any other role | platform_admin |
| GET | `/login`, `/register`, `/confirm/{t}`, `/reset[/{t}]` | Auth page shells | anon |
| GET | `/journey`, `/credentials` | Operator pages | redirect if anon |
| GET | `/admin/users`, `/admin/config`, `/admin/sessions`, `/admin/reports`, `/admin/network-coverage`, `/admin/nap-catalogues` | Admin page shells | redirect if anon, 403 HTML if not admin |
| GET | `/admin/master/stations` | Stations search page (read only) | admin or content_manager |
| GET | `/`, POST `/upload` | Legacy Phase-1 upload UI (`main.py`) | HTTP basic — off unless `ADMIN_USER` and `ADMIN_PASSWORD` are both set |
| GET | `/healthz`, `/healthz/version` | Liveness + deployed image version | anon |

### How the fanout endpoint works

`POST /api/journey/fanout` is the product. It is one linear async function; the reasoning behind
each step is worth reading in the source, but the shape is:

1. **Config + validation.** `config_service.get_all(db)` (30 s cache) supplies `FANOUT_TIMEOUT_MS`,
   `OTP_NUM_ITINERARIES`, `OTP_SEARCH_WINDOW_SECONDS`. `_validate_engine_filter` raises a 400 —
   deliberately *not* a Pydantic constraint, "so unknown values surface as a 400 with a
   human-readable message rather than as a 422 with Pydantic's validator-noise envelope."
2. **Session selection.** `_select_fanout_sessions` = `state='serving' AND include_in_fanout`,
   optionally `AND engine=…`. Empty → 409, with `_no_serving_sessions_message` distinguishing
   "none at all" from "none with that engine".
3. **Admission control.** `concurrency.semaphores.journey.acquire_or_fail()` **rejects rather than
   queues** (503 + `Retry-After: 5`). `recorder.begin_search()` writes the audit row before any
   engine is touched, so even a failed search is recorded.
4. **References fire first, concurrently.** `_query_ojp_reference` and `_query_hafas_reference` are
   `asyncio.create_task`'d before the session gather so they overlap. Both **never raise** — every
   failure becomes a `status` field (`timeout` / `rate_limited` / `error`). That discipline is the
   reason a dead ÖBB endpoint cannot break a VIATOR search. OJP is paginated (up to 4 anchored
   pages) because "OJP's TripRequest caps by alternative count (~6), not by time window" while OTP
   covers a 6 h `searchWindow` — without it the comparison strip shows spurious `otp_only` trips.
5. **Sessions in parallel.** `asyncio.gather` of `_query_session`, each dispatching through
   `planner_dispatch.get_planner(session)`. When the form supplied a UIC, `_stop_id_for` builds
   `<feedId>:<uic>` and routes by stop — bypassing the lat/lon→walk-graph snap "which fails for
   small/border stations whose walking neighbourhood was stripped by rail-focused OSM filtering."
   `_primary_feed_id` takes the *first* provider; SBB-style feeds (stop_id == UIC) resolve, SNCF-style
   ones don't and fall back to coordinates. A session whose engine refuses the date because its
   loaded timetable does not cover it (#338, `journey/timetable_window.py`) keeps the database
   status (`error` for MOTIS's HTTP 400, `no_route` for OTP's `OUTSIDE_SERVICE_PERIOD`) and gets
   `reason: "outside_timetable"`, a fixed `detail` sentence (also stored as the execution's
   `error_message`) and, when MOTIS named it, the loaded `timetable_window`; the page shows `detail`
   instead of the bare status.
6. **Merge.** Trips are keyed by `signature.trip_signature`; each slot keeps `best` (shortest
   duration), `found_in_sessions`, and per-session timings. `_origin_flag` labels the slot `ALL`,
   `<SESSION>_ONLY`, or `SUBSET`.
7. **Federated fallback.** Only when *nothing* merged and both ends carried UICs:
   `federated_planner.plan_federated` stitches origin→hub→dest across two sessions. Wrapped in
   try/except — "a failure here never 500s the whole search."
8. **Structured diff.** Since #304 the matching engine pairs VIATOR's journeys with each
   reference's one to one, and OTP's with MOTIS's (`_compare_journeys`); `_tag_ojp_comparison` returns OJP's
   `{common, otp_only, ojp_only}` counts *of journeys paired*, while **mutating** the trip dicts to
   carry a per-card `comparison` tag. A journey without a ride (walk-only) → `uncomparable`, so the
   UI greys it rather than mis-classifying it. Until #304 `_build_comparison` bucketed distinct
   `transit_fingerprint`s.

### Data shapes

`FanoutBody` (request):

| Field | Type | Note |
|---|---|---|
| `from` / `to` | `Coord{lat, lon, label?, uic?}` | `from` is aliased (`from_` in Python) |
| `depart_at` / `arrive_by` | datetime? | `arrive_by` wins; else `depart_at` or now |
| `modes` | `list[str]` | default `["TRANSIT","WALK"]` |
| `compare_ojp` / `compare_hafas` | bool | per-search opt-in, both default false |
| `engine` | `"otp"` \| `"motis"` \| null | null = no filter |

Fanout response — every journey in it is a **CanonicalJourney** as JSON (#303;
`docs/schemas/canonical-journey-v1.schema.json`, times in UTC `…Z`). The page turns them into its
display model in one place, `app/static/js/canonical_view.js`; no engine payload is sent
(`_raw_itinerary` is gone, the `{}` button shows the canonical journey):

| Key | Present when | Shape |
|---|---|---|
| `search_id`, `status` | always | `ok` \| `partial` \| `no_route` \| `error` |
| `trips[]` | always | `{signature, found_in_sessions[], by_session{}, best, origin_flag, outclassed, comparison?}`; `best` is the slot's shortest canonical journey; `outclassed` = every session that found it also has a much faster one inside its times (`app/journey/outclassed.py`), which the page folds away |
| `executions[]` | always | `{session_id, engine, graph_snapshot_id?, status, num_itineraries, response_ms, reason?, detail?, timetable_window?}`; the last three only when the engine refused the date (#338): `reason` = `outside_timetable`, `timetable_window` = `{from, until}` (UTC, end excluded) when MOTIS named it |
| `ojp_reference` / `hafas_reference` | opt-in + configured | `{status, trips[], response_ms, error?, pages?}`; `trips[]` canonical journeys, ids unique across pages; OJP also `comparison{journey id: tag}` |
| `comparison_summary` | OJP returned `ok` | `{common, otp_only, ojp_only}` |
| `federated_trips[]` | nothing merged + both UICs | hub-stitched canonical journeys (`source.via_hubs`, `source.stitched_from_sessions`), rendered separately |

### Invariants & traps

- **No public machine API — a known gap.** VIATOR speaks OJP and HAFAS only as a *client*. There is
  no OJP/SIRI server, no versioned REST (`/api/v1/...` in the code is MOTIS's *upstream* URL), no
  API keys, no OpenAPI contract intended for third parties. Every JSON route is cookie-JWT-gated and
  shaped for VIATOR's own templates, and route shapes change without deprecation. Anyone wanting
  machine access today must drive the operator API with a session cookie.
- **`state='serving' AND include_in_fanout=true`** is the only door into a search. A session that
  built perfectly but wasn't promoted, or was promoted with the flag off, is invisible — and the 409
  message is the only clue.
- **Reference clients must never raise.** If you add a third reference engine, mirror the
  `{status, trips, response_ms, error?}` contract; an exception escaping there takes the whole search
  down with it.
- **`_tag_ojp_comparison` mutates its arguments.** It attaches `comparison` in place to each
  slot of `merged_trips` and to `ojp_reference` (journey id → tag). Copying them defensively
  silently drops the badges.
- **Station ids are for the comparison only.** `_with_stations` places the station module's
  stations on copies of the journeys; the journeys sent keep none (MSMM decision 68). Never send
  the placed copies, and never run its `db_step` under the time limit (a cancelled step leaves
  its thread on the request's session).
- **A missing `graph_snapshots` row is not an error.** An earlier version forced `status="error"`
  when no snapshot existed, making every search render "(error)" with perfect itineraries. Also gone:
  `_placeholder_snapshot_id()` returning the all-zero UUID — an FK-violation footgun that crashed
  every fanout against a freshly-built session. Leave `graph_snapshot_id` NULL.
- **Coverage runs execute in the `worker` container** (the coverage executor, #392), not in web.
  `docker kill web` touches no run; `docker kill worker` pauses it until the next worker resumes it.
- **No blocking call in an `async def` handler (#397).** Every async route shares web's one event
  loop with `/healthz` (the HEALTHCHECK). A handler that awaits nothing is a plain `def` (FastAPI
  runs it in its thread pool: login, register-confirm, password-reset-confirm, check-token,
  bootstrap); one that awaits an engine or the station module runs each database step with
  `db_steps.db_step` on the request's session, one at a time (never two threads on one session),
  and reads the values it needs later before a commit expires the rows (`fanout`, `plan`, `replay`,
  the hub routes, the refreshes, the uploads). `tests/integration/test_web_loop_health.py` drives
  those routes on a slow database and fails on one SQL statement on the loop thread;
  `tests/integration/test_web_loop_steps.py` does the same for the steps it does not drive; the gauge
  `viator_web_event_loop_lag_seconds` and the alert `WebEventLoopLagHigh` watch it in production.
  **Three thread pools.** anyio's (40 tokens, shared with the sync handlers and `get_db`) runs the
  steps whose session holds no connection yet; a limiter of 16 (`db_steps.DB_STEP_TOKENS`, one more
  than the pool's 5 + 10 connections) runs the steps whose session already holds one, so a commit
  that would give a connection back never queues behind sync handlers waiting for the pool (with
  the pool exhausted it did: they timed out after 30 s); asyncio's default executor
  (`asyncio.to_thread`) runs work with no database (CSV parse, GTFS reads, file copies). Never send
  a step that opens its own session through `db_step`, and never wait for the pool on the limiter.
  The pool itself (5 + 10) is unchanged and a request holds its connection as before.
- **`/api/auth/logout` builds its own `Response`.** The auto-injected `response: Response` parameter
  is a trap — cookies set on it are discarded when you return a fresh object.
- **Generic-204 is deliberate.** `register-request` and `password-reset-request` always return 204 to
  prevent email enumeration; failures are still audit-logged, only the HTTP shape is uniform.
- **`/api/auth/proxy-validate` and `/api/auth/proxy-validate-admin` are intentionally un-rate-limited** and
  separate from `/me`: nginx hits one of them on every request it proxies behind an `auth_request`.
  Rate-limiting them breaks observability SSO.
- **Two validation endpoints, two rules: do not narrow the first.** `/api/auth/proxy-validate` answers every
  signed-in role and is asked from outside `nginx.conf` (the generated per-session engine routes; the station
  mapping module's include, which reads `X-Forwarded-User` and `X-Viator-Role` from it);
  `/api/auth/proxy-validate-admin` answers platform administrators only and gates `/grafana/` and
  `/prometheus/`. A new location meant for administrators asks the second; restricting the first would close
  the planners' paths and the module's screens to the roles they serve.
- **OSM refresh is a separate endpoint on purpose** — bundling it into `/sources/refresh` invalidates
  the streetGraph cache and adds ~30 min to the next build for a GTFS-only change.
- **Credential and station secrets never round-trip.** `GET /api/credentials` returns `"********"`;
  there is no "show current value". Listing is always scoped to the calling user.
- **`verify-external` on a cell does not persist.** It is a live click-to-check overlay; only the
  run-completion sweep writes `external_alignment_*` columns.

---

## 4. Journey planning & engine adapters (app/journey/)

### Purpose

This package is where VIATOR's whole premise lives. Four different journey planners speak four
incompatible protocols — GraphQL, REST/JSON, SIRI XML, and HAFAS `mgate.exe` — and this package
flattens all four into **one identical Python dict shape**. Everything downstream (the search UI,
the coverage matrix, the alignment scorer, the database) only ever sees that shape. Cross-engine
comparison is possible *only* because normalisation happens here and nowhere else.

Two words a newcomer must not mix up:

| Term | Meaning | Modules |
|---|---|---|
| **Engine** | A planner **VIATOR itself runs**, one container per session, fed by open NAP data. Its results are the thing under test. | `otp_client.py` (OpenTripPlanner, GraphQL `planConnection`), `motis_client.py` (MOTIS, `GET /api/v6/plan`) |
| **Reference / oracle** | A **third party's production planner**, queried over the public internet. Never a session, never persisted, never allowed to break a search. It is the yardstick VIATOR is measured against. | `ojp_client.py` (Swiss OJP 2.0 at opentransportdata.swiss), `hafas_client.py` (ÖBB, `fahrplan.oebb.at/bin/mgate.exe`) |

Engines are dispatched by session and their output is written to the database. References are
fired as side tasks, displayed live, and thrown away — `ojp_client`'s docstring gives the reason:
"`journey_search_executions.session_id` is FK'd to `sessions.id` and OJP isn't a session."

### Key modules

| Module | Role |
|---|---|
| `planner_dispatch.py` | The engine seam. `get_planner(session)` / `planner_for_engine(str)` return the *module* to call. |
| `otp_client.py` | OTP adapter. Stop-id-or-coordinate routing, epoch-ms → ISO, `LOCATION_NOT_FOUND` retry. |
| `motis_client.py` | MOTIS adapter. Same signature; everything already ISO/float. |
| `ojp_client.py` | Swiss OJP reference. Builds SIRI XML, parses it with `defusedxml`, paginates by anchor time. |
| `hafas_client.py` | ÖBB reference. Thin normaliser over `network_coverage/external_verify.fetch_oebb_two_step`. |
| `signature.py` | Two hashes: `trip_signature` (DB-backed, within-feed) and `transit_fingerprint` (DB-free, cross-engine). |
| `trip_normalize.py` | `first_transit_leg_departure_utc` — the canonical "this trip departs" instant. |
| `recorder.py` | Writes `journey_searches` / `_executions` / `journey_trips`. |
| `federated_planner.py` | Last-resort hub-stitch when no single session routes the pair end to end. |

### How it works — the engine seam

`planner_dispatch` declares two `Protocol` classes. `_FetchJourneys` spells out the exact
keyword-only `fetch_journeys` signature both engine modules expose; `_Planner` is "a module with that
`fetch_journeys` on it". The dispatcher `cast`s the module to `_Planner`: without the Protocol the
dispatched call would decay to `Any` (module attributes are untyped) and break `--strict` callers.
So the seam is a **structural contract enforced by mypy, not a base class** — adding a third engine
means writing a module whose `fetch_journeys` matches `_FetchJourneys` (its answer turned into
canonical journeys by a new adapter in `canonical_adapters/`), then one `if` in `planner_for_engine`.

```python
planner = planner_dispatch.get_planner(session)
raw, journeys = await planner.fetch_journeys(session_id=..., from_lat=..., when=..., timeout_ms=...)
```

`planner_for_engine` raises `ValueError` on anything but `"otp"` / `"motis"` — deliberately, so a
typo'd engine string is loud rather than silently routed to OTP. The two reference clients are
**not** behind this seam: they take lat/lon and names, not a session, and are called directly from
`app/api/journey.py`.

### Data shapes — the canonical trip dict

Every one of the four clients returns `(raw, trips)`, where `trips` is a list of these:

| Key | Type | Meaning |
|---|---|---|
| `duration_seconds` | `int` | Whole-itinerary duration, door to door. |
| `num_transfers` | `int` | Changes. OTP/OJP derive it (transit legs − 1); MOTIS and HAFAS report it directly (`transfers`, `chg`). |
| `departure_at` | `str` (UTC ISO, `…+00:00`) | Itinerary **start** — often the walk out of the door, *not* the boarding time. |
| `arrival_at` | `str` (UTC ISO) | Itinerary end. |
| `modes` | `str` | Comma-joined sorted mode set. OTP includes `WALK`; MOTIS and HAFAS deliberately exclude it. |
| `legs` | `list[dict]` | The legs, in order (table below). |
| `first_transit_leg_departure_utc` | `str \| None` | Boarding time of the first non-walk leg. `None` for walk-only itineraries. |
| `fare` | absent | Emitted by no client; the recorder writes the reserved `journey_trips.fare` column as NULL. |

Federated stitches add `via_hubs: list[str]`, `stitched_from_sessions: list[str]`, `federated: True`.
`app/api/journey.py::_tag_ojp_comparison` later *mutates* trips to add `comparison`
(`common` / `otp_only` / `ojp_only` / `uncomparable`), from the matching engine's pairs (#304).

### Data shapes — the canonical leg dict

Same 22 keys from all four clients. Since #303 PR 3a every client builds them the same way: its canonical adapter (`app/journey/canonical_adapters/`) reads the engine's answer into a `CanonicalJourney`, and the bridge `canonical_adapters/trip_dict.py` writes this dict from it. Since PR 4a storage holds the canonical journeys; the bridge remains the definition of these dicts for the rules still written on them (trip signature, `transit_fingerprint`, the coverage scorer's VIATOR side, the coverage modal), until #304's matching engine replaces those rules:

| Key | Type | Notes / per-engine quirks |
|---|---|---|
| `mode` | `str \| None` | Upper-case vocabulary: `WALK`, `RAIL`, `BUS`, `TRAM`, `SUBWAY`, `FERRY`, `TRANSIT`. HAFAS maps its own categories (`ICE`, `RJ`, `S-Bahn`…) via `_map_cat_to_mode`; OJP upper-cases `PtMode`. |
| `departure` / `arrival` | `str \| None` | UTC ISO. OTP converts from epoch-ms; MOTIS passes ISO through; OJP and HAFAS convert from local time. |
| `duration_seconds` | `int` | HAFAS prefers `gis.dur`, else derives from dep/arr. |
| `distance_meters` | `float` | **MOTIS always emits `0.0`** — no leg-distance field in its API. |
| `from_name` / `to_name` | `str \| None` | Station labels. |
| `from_lat`/`from_lon`/`to_lat`/`to_lon` | `float \| None` | OTP gives *platform-precise* coords; OJP gives station centroids. This matters — see fingerprinting. |
| `from_stop_id` / `to_stop_id` | `str \| None` | Engine-native id. OTP `FEED:8503000`; MOTIS `feed_8503000` (underscore!); OJP `ch:1:sloid:…`; HAFAS `A=1@L=…`. |
| `route_short_name` / `route_long_name` | `str \| None` | e.g. `IC5` / `Genève – St. Gallen`. |
| `route_id` | `str \| None` | Namespaced GTFS route id (HAFAS reuses the journey id `jid`). |
| `agency_name` / `agency_id` / `agency_url` | `str \| None` | Operator badge in the UI. |
| `feed_id` | `str \| None` | Which feed the leg came from. OTP derives it from `trip.gtfsId`'s prefix; MOTIS from `stopId.rsplit("_")`; **OJP hardcodes `"OJP"` and HAFAS hardcodes `"fahrplan.oebb.at"`** so reference legs are visually distinct. |
| `trip_id` / `trip_headsign` | `str \| None` | Service identity and destination text. |

### `transit_fingerprint` — the cross-engine identity

`signature.py` carries **two** hashes and confusing them is a live hazard.

- **`trip_signature(db, session_id, legs)`** — 16 hex chars, needs the database. Resolves stop ids
  to UIC via `stations_xref`, canonicalises route names via `route_aliases`, rounds coords to 4 dp
  (~11 m). Written to `journey_trips.trip_signature` by `recorder`. Within-feed identity; the
  fanout merges the sessions' journeys by it (`api/journey._merge_by_signature`).
- **`transit_fingerprint(legs)`** — 16 hex chars, **DB-free by design** so it runs in unit tests and
  in the browser-facing request path alike. Strips every `WALK` / `TRANSFER` leg, then hashes
  `MODE:STOP-STOP@YYYY-MM-DDTHH:MM-YYYY-MM-DDTHH:MM#ROUTE` per remaining leg.

Both keep each time's **date** (since 2026-11-06, `_round_minute`): the same train on another day
is another journey. With HH:MM alone, a search answering over several days (Tallinn-Riga: four
journeys over 8-10 November) had its days merged into one result showing one of them, and a
reference engine's next page dropped a later day's train as a duplicate. Never drop the date again.

The fingerprint is what makes VIATOR's core claim testable. Walks are stripped so an OJP itinerary
with an explicit "walk to Pontarlier" access leg still matches an OTP itinerary that *started at*
the Pontarlier stop. Stops become `UIC:NNNNNNN` wherever a UIC can be parsed — `_uic_from_stop_id`
handles three real-world dialects: SBB/OTP 7-digit, SNCF 8-digit (7-digit UIC + check digit, first
7 kept — added after the federation spike found SNCF and SBB describing the *same* TGV Lyria with
different-length codes), and Swiss OJP SLOIDs where the 4-digit DiDok number gets `850` prepended.
Where no UIC parses, it falls back to lat/lon at **3 dp (~110 m), not 4 dp**, and the docstring
explains exactly why: OTP's platform-precise coordinates mean "Lausanne platform 5" and "platform 4"
differ at 4 dp *within one itinerary*, while OJP returns one centroid; at 110 m platforms collapse
but Zürich HB and Stadelhofen (700 m apart) still don't.

Consumers: `ojp_client._dedup_batch_and_track_latest_dep` (page dedup), `federated_planner.dedup_and_rank`,
and `network_coverage/alignment.py`.

### `first_transit_leg_departure_utc` — why it exists

`departure_at` is when the *itinerary* starts, which on a walk-then-train trip is the walk.
`first_transit_leg_departure_utc` is when the traveller actually **boards**. Two things break
without it. First, day-window slicing: "leaves the door at 23:50, boards the 00:15 train" would be
filed under the previous day. Second, cross-engine alignment: OTP and MOTIS set `startTime` to the
walk, while HAFAS reports the boarding time — comparing `departure_at` across them compares
different events. It lives in its own module purely so all four clients can import it without
circular imports, and it re-normalises to UTC defensively "so a future client that forgets the UTC
conversion doesn't poison the day-window comparison". Walk-only itineraries return `None` by
design: a walk has no boarding event.

### Client-specific mechanics worth knowing

**OTP** uses `planConnection`, not the legacy `plan`, because only `planConnection` accepts a
transit `stopLocation` — which bypasses the lat/lon→walk-graph snap that fails at border stations
whose footpaths rail-focused OSM filtering stripped (Travers, Pontarlier, Les Verrières). If the
stop-id attempt returns empty with `LOCATION_NOT_FOUND`, the client transparently retries once with
coordinates; *other* routing errors do not trigger a retry, because they mean OTP found both
endpoints and simply had no acceptable answer. Endpoint is `/otp/gtfs/v1` — the `/index/graphql`
form 404s.

**A date outside the loaded timetable** (#338) is refused differently by the two engines, and
`timetable_window.py` recognises both: MOTIS (v2.11.2) answers `/api/v6/plan` with HTTP 400 and
`{"error": "query time … is outside of loaded timetable window [from, to["}` (bounds in UTC, end
excluded); OTP answers 200 with no edges and a `routingErrors` code `OUTSIDE_SERVICE_PERIOD`, naming
no window. Only the two instants are re-printed from parsed numbers; the engine's text never reaches
the page or the log. `graph_snapshots.service_period_*` is not used as the window: it comes from the
first GTFS file of a build only (and is the build day when there is none).

**MOTIS** accepts `from_stop_id` / `to_stop_id` **and deliberately ignores them** (`_ = from_stop_id,
to_stop_id`). MOTIS indexes stops as `<feed>_<local>` while VIATOR builds OTP's `<provider>:<UIC>`,
and passing that through 404'd every query on sp-rail-motis. It always routes by coordinate. Every
request sends `Connection: close` (PR-188) — without it, MOTIS keeps computing after a client
timeout and orphan compute pegged it at 1798% CPU.

**OJP** has no search-window parameter; it caps by alternative count (~6). `fetch_reference_paginated`
therefore issues up to 4 sequential requests, each anchored 60 s after the previous batch's latest
departure, until coverage reaches OTP's 6 h window. If a later page fails after page 1 succeeded, it
returns partial data rather than losing the whole comparison.

**HAFAS** never raises. Failures come back as `raw["status"]` = `error` / `no_route` with `raw["error"]`.
It reuses `external_verify.fetch_oebb_two_step` verbatim (the LocGeoPos → TripSearch two-step) and
adds only the trip-dict normaliser.

**`federated_planner`** is a fallback, invoked only when every session failed end to end. It reads
each session's served UIC set straight out of the staged GTFS zips (`stops.txt`, stdlib only,
process-lifetime cached), intersects two sessions' sets to find shared hubs, ranks them
**destination-country-first then by great-circle detour** — because ranking by proximity alone once
stitched Paris→Fribourg via Besançon over 12 regional legs instead of via a Swiss gateway — then
routes origin→hub and hub→dest with a 10-minute minimum connection time and drops the phantom
egress/access walks at the stitch boundary. Endpoint and hub positions come from `master_stations`;
when it has no row or no position for an endpoint code (a station module code, #331), the request's
lat/lon stands in. Each try that reaches a decision is counted by how it ended in
`viator_federated_planner_tries_total` (a try that raises is not counted).

### Invariants & traps

- **The canonical leg dict is a contract, not a convention.** Add a key to one client and you have
  silently created a two-shape system; `canonical_adapters/trip_dict.py` writes it for all four
  clients (#303 PR 3a). What is stored is the canonical journey (`journey_trips.journey`, JSONB,
  #303 PR 4a); the dict is derived from it, never stored.
- **UIC is the cross-engine identity.** If `_uic_from_stop_id` stops parsing a feed's stop-id
  dialect, `transit_fingerprint` silently degrades to a 110 m coordinate match — no error, just a
  comparison that reports everything as `*_only`. Test new feeds against it.
- **Never widen `transit_fingerprint`'s coordinate rounding to 4 dp** "for precision". It was 4 dp
  once; OTP's platform-level coordinates made itineraries fail to match even themselves.
- **Never compare `departure_at` across engines.** Use `first_transit_leg_departure_utc`.
- **An empty fingerprint means "uncomparable", not "matches other empties".** Both
  `transit_fingerprint` callers guard with `if fp` — dropping that guard makes every walk-only
  itinerary match every other one.
- **References must never raise into the search path.** `hafas_client.fetch_plan` (ÖBB, returns
  canonical journeys) swallows
  everything into `raw.status`; the OJP wrappers in `api/journey.py` convert exceptions to a status
  field. Preserve that or a dead third party takes down VIATOR's own results.
- **Reference results are not persisted.** `journey_search_executions.session_id` is FK'd to
  `sessions.id`; writing an OJP/HAFAS "execution" will violate the FK.
- **MOTIS ignores stop ids and always emits `distance_meters: 0.0`.** Code that assumes stop-id
  routing worked, or that leg distance is meaningful, is wrong on MOTIS sessions.
- **`planner_dispatch` raising on an unknown engine is intentional.** Do not add a fallback branch.
- **Doc drift to be aware of:** `recorder.begin_search`'s docstring says the row starts
  `'pending'`; the code writes `status="ok"` and `finish_search` overwrites it.

---

## 5. Network coverage & alignment (app/network_coverage/)

### Purpose

A single journey search answers "can VIATOR route Paris → Marseille?". The coverage
matrix answers the question that actually matters to the project: **where, across a
whole network, does open NAP data fail to reproduce what a traveller gets from a
production planner?** It does that in bulk — pick a set of hub stations, run every
origin→destination pair as one batch job, and colour each cell by how well VIATOR's
answer agrees with an external reference planner (ÖBB's HAFAS backend).

A **hub** is a curated station (slug, display name, short label for the column header,
lat/lon, country). N hubs produce an N×N grid; each **cell** is one directional pair and
carries one status plus, optionally, an alignment score. Gaps that hide in ad-hoc
searching — Bordeaux↔Rennes, Nantes↔Lyon, the direction that works one way but not the
other — are forced into view because all-pairs enumeration leaves nowhere to hide.

### Key modules

| Module | Lines | What it owns |
|---|---|---|
| `runner.py` | 2110 | Run lifecycle, K-slot slicing, cooperative cancel, per-pair execution (single-session + fanout), the external-verify sweep |
| `external_verify.py` | 720 | The ÖBB HAFAS transport: LocGeoPos → TripSearch two-step, the verdict (`VerifyResult`), `oebb_stop_id` |
| `oebb_journeys.py` | 120 | ÖBB's answer as canonical journeys (through the HAFAS adapter) and the legs the scorer reads (`scoring_legs`, today's tokens and mode rule) (#303 PR 4) |
| `verify_progress.py` | 230 | `SweepWriter`: saves the sweep's answers on the result rows as they come and its progress on the run, fenced on the run being running and held |
| `alignment.py` | 320 | Scores one (VIATOR journeys, ÖBB journeys) pair into a `(score, tier)` |
| `hubs.py` | — | Static French preset (26 entries, though its docstring still says 23). **Fallback/seed only** — the DB table wins |
| `hub_derive.py` | — | Pure functions behind "Promote to hub": slug, short label, country from UIC prefix or point-in-polygon |

### How it works

**Run lifecycle.** `create_run()` loads the active hubs (`_load_active_hubs`, filtered by
country), expands them with `_hub_pairs(hubs, direction)` — `both` gives N×(N−1) ordered
pairs, `single` gives the N×(N−1)/2 unordered half — hashes the hub set into a
`live:<count>:<sha256[:8]>` signature so historical runs can be grouped even after hubs
are edited, and inserts a `pending` row. Since #392 the API layer only returns: the worker's
coverage executor claims the row (`executor.claim_next_run`, `FOR UPDATE SKIP LOCKED`) and calls
`execute_run(run_id, executor_id=…)` **in the worker container**, beating `heartbeat_at` every 30 s.

`execute_run` runs three phases:

1. `_phase1_snapshot_and_start` reads every `COVERAGE_*` key from `platform_config` into a
   frozen `CoverageConfig` and the active hubs, both frozen on the row at the first execution
   (`execution_snapshot`, so a resume asks the same pairs on the same grid), resolves the
   session engine (or snapshots the fanout session list), and resolves the day window. On a
   resume it drops the pairs that already have a result row. Everything the pair loop needs
   lives in a frozen `_Phase1Snapshot` — Phase 2 does no further config lookups.
2. `asyncio.gather` over `_process_pair_with_cancel`, bounded by
   `Semaphore(cfg.pair_parallelism)` (default 5; sequential would take ~42 min for 506
   pairs, 5-way ≈ 10 min). Each pair dispatches to `_execute_pair` or `_execute_pair_fanout`.
3. `_finalise_completed_run` recomputes counters, calls
   `_maybe_run_external_verify_sweep`, writes `run.summary` (keeping `resume_count` /
   `resumes`), and flips to `completed` **last**, in one commit and only while its executor
   still holds the run — so a completion that dies leaves the run `running`, and the resume
   runs it again from the start (idempotent: no pair left, the same recount and sweep). The
   sweep's answers are the exception: `verify_progress.SweepWriter` saves them on the result
   rows as they come, with the check's progress on the run (`verify_*` columns), each write
   fenced on the run being `running` and held by this executor; the resumed sweep asks only
   the cells without an answer (`external_verified_at` NULL).

**K-slot time-slicing.** `_fetch_journeys_sliced` splits the run's day window into K equal
slots (default 6 × 4 h) and fires `cfg.within_pair_parallelism` concurrent `fetch_journeys`
calls, one per slot boundary, each asking for `num_itineraries_per_slot` (10) itineraries
inside `slot_seconds`. Two reasons: it avoids per-pair timeout cliffs (RAPTOR's work
scales near-quadratically with `searchWindow` on dense graphs — a 24 h window blew OTP's
60 s `apiProcessingTimeout`), and it makes engines comparable on *identical* windows.
Returned journeys are filtered by `_trip_belongs_to_window` (first **boarding** inside
`[start, end)`) and deduplicated on `_coverage_dedup_key`, the `JourneyFingerprint`'s `strict_key`
(every ride's modes, stations and minutes; before #303 PR 4a a key that read a stop id's last `:`
part, so `SBB:8507000:0:7` became the platform `7`). A single failed slot is
tolerated; only an all-slots-failed pair re-raises.

**Cooperative cancel is two-channel.** `_CANCEL_EVENTS` is a module-local dict, therefore
process-local — an operator's `UPDATE ... SET status='cancelled'` from psql was invisible
to the runner, which in one incident kept hammering MOTIS for four hours. PR-186/187 added
`_is_cancelled_in_db`, a 3 s TTL-cached `SELECT status` checked alongside the in-memory
event, both before and inside the semaphore.

**The ÖBB two-step and why.** `fetch_oebb_two_step` never sends coordinates to
`TripSearch`. ÖBB rejects coord-only search (`type:"C"`) with H9220 "no stop near coords"
*even for Köln Hbf and Frankfurt (Main) Hbf* — its coord-snap is stricter than DB's was.
So: (1) `LocGeoPos` with a 5 km ring, `getStops=true, getPOIs=false, maxLoc=1`, resolving
both endpoints in one POST, then (2) `TripSearch` with `type:"S"` and the resolved lids,
`numF=5`. The coverage check then asks later pages, one `TripSearch` each between the same
lids from just after ÖBB's last departure (`fetch_oebb_trip_search`,
`oebb_journeys.fetch_cell_answer`), until ÖBB reaches the cell's last VIATOR boarding or
`COVERAGE_VERIFY_MAX_PAGES` (default 3). ÖBB rather than DB because `reiseauskunft.bahn.de/bin/mgate.exe` was retired in
mid-2026; ÖBB's instance is alive and, verified on 43 corridor pairs, covers DACH +
cross-border + Eurostar/TGV/AVE/Iberian/Nordic — the one confirmed hole being Norwegian
domestic. The module identifies itself honestly (`VIATOR-coverage-verify/1.0`) rather than
masquerading as the Scotty app.

**Alignment scoring.** `compute_alignment(viator_trips, oebb_itineraries)` strips WALK and
TRANSFER legs from both sides, then runs two passes. *Exact*: hash each transit-leg spine
with `journey.signature.transit_fingerprint` — the same UIC-normalised hash cross-engine
dedup already uses — and credit 1.0 per match. *Fuzzy fallback*: for VIATOR trips the
exact pass missed, find an unmatched ÖBB itinerary with the same (first UIC, last UIC)
endpoints **and** the same first-leg train number **and** a departure within ±5 min;
credit 0.7. There is deliberately no weaker tier: endpoints + minute without train-number
agreement would auto-credit unrelated TGVs on a 30-minute-headway Paris–Lyon corridor.

```
score = min(sum_credits / max(min(len(viator),3), min(len(oebb),3)), 1.0)
```

The `min(n, 3)` cap exists because the operator's question is "does ÖBB confirm this
service exists?", which 3-of-3 answers as well as 10-of-10; without it a 3-of-10 alignment
would score 0.30 and read as disagreement.

### Data shapes

**Tier vocabulary** (`_classify_score`, persisted to `external_alignment_tier`):

| Tier | Condition | Score |
|---|---|---|
| `no_service` | both sides empty | NULL |
| `one_sided_oebb` | VIATOR empty, ÖBB non-empty | 0.0 |
| `one_sided_viator` | VIATOR non-empty, ÖBB empty | 0.0 |
| `agree` | score ≥ 1.00 | 1.0 |
| `mostly_agree` | 0.70 ≤ score < 1.00 | |
| `partial` | 0.40 ≤ score < 0.70 | |
| `disagree` | 0.00 < score < 0.40 | |
| `no_overlap` | score == 0.0, both non-empty | 0.0 |

(`no_data` appears in the model comment and the UI legend but is never returned by the
scorer — it is how the UI renders a NULL tier.)

**Cell status** (`network_coverage_results.status`, same vocabulary as `journey_searches`):

| Status | Meaning |
|---|---|
| `ok` | ≥1 itinerary returned |
| `no_route` | engine returned 0 itineraries |
| `timeout` | exception class name contained "timeout" |
| `error` | any other exception |
| `skipped` | run cancelled before this pair ran |

**Per-cell external columns:** `external_source`, `external_ok`,
`external_num_connections`, `external_best_duration_seconds`, `external_best_transfers`,
`external_error`, `external_verified_at`, plus `external_journeys` (JSONB list of ÖBB's
canonical journeys, #303 PR 4a; `external_itineraries` before it), `external_alignment_score`
(float, nullable), `external_alignment_tier` (varchar 32).

The cell modal, the downloaded report and the share page read both sides as canonical journey
JSON (#303 PR 4b): the cell-trips API sends each VIATOR trip's `journey` (with its summary
columns) and ÖBB's `external_journeys`, and the pages turn them into their display model with
`app/static/js/canonical_view.js` (the report embeds its text). The share endpoint sends every
journey through `coverage_share.shared_journey`, a projection to what the page draws.

The pages that list every cell of a run load its rows through `runner.get_run_with_results`,
which reads the summary columns only unless asked (`runner.results_query`): the admin run view
(polled every 5 s) reads no JSON column, the share page (`/share/coverage/{run_id}`) adds
`external_alignment_detail`, the download adds it too and `external_journeys` only when the run
has at most `_EXPORT_LEG_DETAIL_MAX_PAIRS` rows (counted first, `runner.count_results`). One cell's
journeys, VIATOR's and ÖBB's, are read by the cell-trips endpoints, admin and share, when the
cell is clicked.

### Invariants & traps

- **Coverage runs execute in the `worker` container, not `web` (#392).** The executor claims a
  run atomically and keeps a heartbeat; a stale heartbeat means resume, never fail. Resume is
  exact because a pair's result row and its counter increments are one transaction and the
  (run, origin, dest) unique constraint refuses a second row: never split that transaction,
  never drop the skip of done pairs in `_phase1_snapshot_and_start`. A run that lost its claim
  (`runner.abandon_run`) writes no terminal state. Web never fails a run at startup.
- **The runner never blocks its event loop (#392).** In the worker that loop also carries the
  executor's heartbeat (a blocked loop makes the run look abandoned and another executor
  takes it); the harness runs it on a loop serving HTTP, the strictest case. So every DB call goes through `runner._off_loop` (a
  2-thread executor; the calls of one pair are awaited in order: recorder, then result row and
  counters) and the completion phase runs on a private loop in its own thread
  (`_run_on_private_loop`), because its verify sweep shares one ORM session. A `SessionLocal()`
  in a coroutine of the runner is a regression: `tests/integration/test_coverage_web_health.py`
  counts SQL statements on the loop thread and fails on one. `/healthz*` are `async def`
  constants and must never touch the DB.
- **`CoverageConfig` is frozen for the run's lifetime**, across resumes (`execution_snapshot`).
  Editing a `COVERAGE_*` knob in `/admin/config` mid-run does nothing (except the executor's own
  `COVERAGE_MAX_CONCURRENT_RUNS` / `COVERAGE_MAX_RESUMES`, read at each poll). This is deliberate — half-the-pairs-used-the-old-
  timeout makes post-mortems impossible.
- **The country filter must be threaded through both `create_run` and `execute_run`.**
  `execute_run` re-derives the pair list from `run.countries` independently; PR-187 fixed a
  regression where the filter was applied at creation and silently dropped at execution.
- **`COVERAGE_SLOT_COUNT=1` is the documented rollback to pre-slicing behaviour and must
  stay bit-identical.** Adding a filter or dedup to that branch breaks the rollback story —
  and note K=1 also skips `_trip_belongs_to_window`, so walk-only trips that K>1 discards
  will count as `ok` at K=1.
- **ÖBB endpoint identity: never call `extract_uic` on a HAFAS lid.** `_UIC_RE =
  (?<!\d)(\d{7,8})(?!\d)` is a `.search()` over the whole string, and a production lid
  orders its fields `A= @ O= @ X= @ Y= @ U= @ L=` — verbatim from the 2026-09-07 probe,
  `A=1@O=Amsterdam Centraal@X=4899427@Y=52379191@U=81@L=8400058@` — so it latches onto the
  **longitude in micro-degrees** (`4899427` → `UIC:4899427`, 4.899427° E) and never reaches
  the station id `8400058`. Three regimes: at |lon| ≥ 10 the 8-digit run is additionally
  truncated by `[:7]` (a Wien longitude, `X=16375526` → `UIC:1637552`); at 1 ≤ |lon| < 10
  the longitude is returned verbatim, as above; at |lon| < 1 the X run is too short to match
  and it falls through to the **latitude**. Fixture lids in the tests are synthetic
  short forms (`A=1@L=8507000@`) that hide all three.
  **Fixed** by `oebb_stop_id()`, which reads HAFAS's `extId` field (present on 7/7 entries
  in a live probe) and falls back to the lid's `L=` parsed **by field name**, never by
  substring search. It emits a three-state token — `UIC:NNNNNNN` when the id normalises into
  the shared cross-engine namespace, `OEBB:<payload>` for a real ÖBB id that does not (Wien
  Hbf's coordinates resolve to a regional *bus* terminal, `904050`, which is not a UIC in
  any scheme), and `None` for no id at all. The middle state is load-bearing: collapsing it
  to `None` would make an ÖBB leg fingerprint as `"?,?"` — identical to a VIATOR leg with
  neither id nor coordinates — and score a false `agree` on zero endpoint evidence.
  *Correction to an earlier version of this note:* the real `L=` values are **not**
  zero-padded to 9 digits (`8400058`, `8898004`, `904050` in the probe are all unpadded);
  `oebb_stop_id` absorbs padding anyway, since the BE/AT MOTIS shapes do carry it.
  **Every alignment score written before this fix was computed from coordinates** and is
  NULLed by migration `20260908_1200_null_pre_extid`; a re-sweep is required.
- **The sweep compares a full day against a single moment.** VIATOR's side is every trip
  found across all K slots of the run window; the ÖBB side was one `TripSearch` anchored at
  `run.depart_at` with `numF=5`. Even with a correct UIC parser, that asymmetry
  systematically depresses scores on wide windows. *Since #304* only VIATOR journeys within
  ÖBB's span are scored (M9); *since the paging change* the check asks ÖBB's later pages
  until its span reaches the cell's last VIATOR boarding, at most `COVERAGE_VERIFY_MAX_PAGES`
  (3 by default: 72 % of the directions that needed more on run 4700065d, 4 pages 83 %).
  Whatever lies after the last page asked is counted, not scored.
- **The tier vocabulary is hardcoded to ÖBB.** `one_sided_oebb` is a literal in
  `_classify_score` and a `String(32)` value in the DB. Adding a second reference planner
  (OJP, SNCF) means either a migration or a per-oracle tier namespace.
- **One oracle per cell.** `_run_external_verify_sweep` calls `fetch_oebb_two_step` and
  nothing else; a cell holds exactly one external verdict. There is no place to store "OJP
  agreed but ÖBB didn't".
- **PR-196a made the sweep score every non-`skipped` row, not just failures.** The old
  failures-only filter left `external_ok` NULL on every `ok` cell, the binary "show only
  disagreements" filter hid every NULL, and the operator saw an all-white matrix. Cost is
  ~3× more HAFAS traffic — throttled by `verify_parallelism` (2) plus a `verify_sleep_ms`
  (500 ms) sleep inside each slot, ≈0.6–1 verify/s observed against ÖBB's ~1 req/s
  courtesy ceiling.
- **`_VERIFY_STATUSES = ("no_route", "timeout", "error")` is dead code** — defined with a
  comment insisting it is not operator-tunable, but no longer read anywhere after PR-196a
  removed the candidate filter. Do not assume it still gates the sweep.
- **The sweep's answers are saved as they come, outside the completion's commit.** The
  completion's ORM session holds the rows for hours (about one cell a second, 12 882 cells
  take 4–7 h), so `verify_progress.SweepWriter` writes each answer, every 25 answers or 5 s,
  in a short transaction of its own that first UPDATEs the run row (`verify_done`,
  `verify_progress_at`) `WHERE status = 'running' AND claimed_by = <executor>`: that UPDATE
  is the fence, and its row lock keeps a cancel or a claim from slipping in before the
  answers. A fence that matches nothing stops the writer and the sweep (a SQL cancel ends the
  check within seconds; before, it ran to its end). This works only because `SessionLocal`
  has `autoflush=False`: the completion's session never flushes its dirty run row during the
  sweep, so it holds no lock the writer would wait on; with autoflush on, every write would
  wait on the completion's own transaction until its `lock_timeout` (5 s) and fail. Only the sweep sets `external_verified_at`
  (the modal's Verify button saves nothing), which is what lets a resume skip a cell. The
  completion's commit still writes every answer (the session's objects are dirty), so a failed
  progress write loses nothing; `SAVED_FIELDS` must list every `external_*` field the sweep
  fills (`test_every_field_the_sweep_fills_is_saved` checks it).
- **`_load_active_hubs` returns `[]` — never the static `HUBS` — when a country filter
  matches nothing.** Falling back would build the matrix against the wrong country set.
  The empty-table fallback to `hubs.py` only fires when *no* filter was supplied, and logs
  a warning.
- **The `"24:00"` window sentinel cannot round-trip through Postgres `TIME`.** `_parse_hhmm`
  translates it to (next day, 00:00) at execute time; the DB column stores the operator's
  bounds and a NULL bound means "use the `platform_config` default".
- **Hub slugs are not FK-constrained** on `network_coverage_results`, so retiring a hub
  does not orphan history — but a soft-deleted hub makes the verify sweep write
  `external_error='hub_missing'` for that cell.
- **A page listing every cell never loads every cell's journeys.** `external_journeys`
  (ÖBB's canonical journeys, about five a cell, each with its stops) is most of a result
  row's bytes: loading it with the rows of a 123-hub run (~7,500 cells) made the share page
  time out (8 Nov 2026: 120 s, then a 502 from the proxy after 459 s), and the admin run view
  loaded the same every 5 s. `runner.get_run_with_results` reads a JSON column only when the
  caller asks for it; one left out is deferred with `raiseload`, so reading it raises instead
  of querying the rows one by one. A new column of `network_coverage_results` fails
  `tests/unit/test_coverage_result_columns.py` until it is sorted into the summary columns or
  left out of those pages' SELECT; `tests/integration/test_coverage_result_columns.py` checks
  that the three pages answer byte for byte what a load of every column gives.
- **A known open bug:** `completed_pairs` is incremented per-pair with a bare `UPDATE ...
  SET completed_pairs = completed_pairs + 1` and *also* recomputed wholesale in
  `_persist_cancelled_run` / `_finalise_completed_run`. A cancelled run has been observed
  reporting 1857/342 — investigate before building on those counters.

---

## 6. Data ingestion & graph building

### Purpose

This cluster turns *files countries publish* into *a routing graph a container can serve*. A "feed"
is a national timetable download (a ZIP of train schedules); a "graph" is the compiled binary
(`graph.obj`) that OpenTripPlanner loads to answer route queries. Between those two things sit six
problems these modules solve: the operator can lie about what a file is; European feeds come in four
mutually incompatible flavours; a national feed is 95% domestic noise when you only want the
international trains; the raw street map (OSM) blows up build memory; nobody remembers which files
went into which build; and stale files silently produce a build the operator thinks is fresh.

### Key modules

| Module | Role |
|---|---|
| `app/detect.py` | Sniffs the real format of an uploaded file. Returns one of `KNOWN_KINDS`, or raises. |
| `app/ingestion.py` | The provider schema (validation) + the dispatcher that files each detected kind into the right per-session inbox slot and coalesces rebuild jobs. |
| `app/gtfs_cross_border_filter.py` | Extracts the cross-border-only subset of a national GTFS feed. Also the home of `UIC_COUNTRY_NAMES`, imported by `osm_geo` and `network_coverage/hub_derive`. |
| `app/osm_filter.py` | *What kinds* of OSM ways to keep — four tag-scope presets, `rail-focused` being the low-RAM one. |
| `app/osm_geo.py` | *Where* to keep them — country list, point-in-polygon lookup, and the crop polygon handed to `osmium extract`. |
| `app/graph_snapshots.py` | One row per successful build: what went in, which calendar period it covers, which build is current. |
| `app/staleness.py` | Two timestamps in `config._meta` answering "are the downloaded files in sync with the configured URLs?" |
| `app/inbox_sweep.py` | Quarantines inbox files belonging to providers the operator has since removed. |
| `app/station_extract.py` (+ `_gtfs`, `_netex`, `_skip`, `_common`) | The **stop extract** of each timetable feed for the station module (MSMM 22.2): one gzip CSV per feed version, the rail stations only, with their codes; the MSMM feed key of a provider; the cache in `inbox/<sid>/_extracts/`. Made at refresh and upload time; nothing in the graph build reads it. |
| `app/refresh_progress.py` | The **progress record** of a session's provider refresh and OSM refresh (issue #359; table `source_refresh_progress`): claim (one refresh of a kind at a time, 409 otherwise), a 30 s heartbeat with a 5-minute lease, counts, the bytes of the download under way (fed by `feed_fetch.download_progress`) and the step of the current task after it (`feed_fetch.task_step`: verifying, checking structure with its bytes, storing), the station-module follow-up; read by `GET /api/sessions/{sid}/sources/progress` and the Sessions page's progress block. |

### How it works

**Formats and detection.** `detect.detect(path)` branches on extension first. `.pbf` is verified by
its 4-byte header (`\x00\x00\x00\x0d`) — an extension alone is not trusted. `.zip` goes to
`_detect_zip`: if the five canonical GTFS members (`stops/routes/trips/stop_times/agency.txt`) are
present *by basename* it is `GTFS` (so a feed nested one folder deep still passes); otherwise the
first XML's leading 8 KB must mention `netex`, and `_classify_netex` picks the profile. `.csv`
bundles fall through to the two SNCF shapes.

`_classify_netex` is deliberately marker-based, not substring-based, and the docstring explains why:
an earlier `"ent:" in xml_head` heuristic matched element names ending in `ent:` (`Component`,
`Document`…) — i.e. essentially every NeTEx file — so AT/BE/DE/LU feeds were all false-flagged as
`NeTEx-Nordic`. Now: an `xmlns:fr=` declaration, a `codespace="fr"`, a `participantref="fr`, or the
literal `fr-netex` in a version string ⇒ French profile, split into `NeTEx-FR-Arrets` when a member
filename contains `arrets`/`stops`, else `NeTEx-FR-Horaires`. `xmlns:nsr=` or `codespace="nsr"` ⇒
`NeTEx-Nordic`. The word `epip` anywhere in the head ⇒ `NeTEx-EPIP`. **Everything else also becomes
EPIP**, on purpose: unrecognised national profiles (CH `ch:1:`, AT `at:obb:`, DE `DE::`) are mostly
EPIP-derived, and if one genuinely deviates, "OTP's build surfaces a clearer downstream error than
the previous 'profile could not be identified' rejection at detection time."

**Dispatch.** `ingestion.dispatch()` routes by kind into `/data/inbox/<session_id>/`:

| Kind | Destination | Triggers rebuild? |
|---|---|---|
| `GTFS` | `gtfs/<feed_id_lower>.zip` (default `gtfs.zip`) | yes |
| `NeTEx-Nordic`, `NeTEx-EPIP` | `netex/<feed_id_lower>.zip` | yes |
| `OSM-PBF` | `osm/osm.pbf` | yes |
| `NeTEx-FR-Horaires`, `NeTEx-FR-Arrets` | `archive/<kind>/` | **no** — OTP can't read NeTEx-FR |
| `SNCF-MCT`, `SNCF-Stations` | `runtime/<kind>/latest.<ext>` (tmp + atomic replace) | no |

Feed IDs (`/^[A-Z][A-Z0-9_-]{1,15}$/`) become OTP `feedId` namespaces on every stop id
(`SNCF:OCETrain-…`); filenames are the lowercased form so case-insensitive filesystems don't
collide, and the build entrypoint re-uppercases the stem. `_enqueue_rebuild` coalesces: if a
`pending` job already exists for that session it silently does nothing, so a burst of feed refreshes
yields one build.

**Cross-border filter.** A "corridors" session wants only international services (TGV Lyria,
Eurostar, ICE International, Delle↔Delémont, the Centovalli Brig→Domodossola→Locarno). Those already
live inside national feeds bundled with thousands of domestic routes; loading a whole national feed
would "bloat the OTP graph with 95% irrelevant data". The rule needs no hand-maintained list of
famous quirks: **every European rail station carries a UIC code whose first two digits encode the
country (87=FR, 85=CH, 80=DE…), and a route is cross-border iff its stops span 2+ distinct
recognised country prefixes.** Endpoint crossings, mid-journey crossings and brief in-and-out dips
all score identically.

Three refinements matter:

- **The whitelist.** `UIC_COUNTRY_NAMES` doubles as a validity gate. SBB assigns *internal* 7-digit
  codes to some foreign stops (Evian = `1400001`, leading "14"); the naive matcher counted "14" as a
  country and produced **322 bogus cross-border routes**. Unrecognised prefixes now resolve to
  "unknown" and don't contribute to the 2+ test. (Historic bug also fixed here: 73 is Greece;
  Denmark is 86.)
- **`modes` (default `["rail"]`).** The mode groups of `app/modes.py` whose routes are candidates
  (`rail`, `urban`, `bus`, `ferry`, `lift`, `air`, `other`). `rail` keeps `route_type` 2 or 100–117
  only. Without it, Lake Geneva boats, border buses, trams and funiculars in SBB's multimodal feed
  masquerade as cross-border rail. The older yes/no `rail_only` is still read when `modes` is absent
  (`true` = rail alone, `false` = every group) and is still written beside `modes`.
- **`home_country` origin-ownership.** When federating several national feeds, the same physical
  train appears in both. Setting `home_country` keeps only trips whose *lowest `stop_sequence`* stop
  is in that country. Run SNCF with `"FR"` and SBB with `"CH"`: Paris→Genève comes from one feed,
  Genève→Paris from the other, no duplicates.

Country resolution is two-method. Primary is the UIC prefix in the `stop_id`. The point-in-polygon
fallback (`osm_geo.country_for_point`) fires **only when the stop_id carries no UIC-shaped code at
all** — Renfe's 5-digit codes (`17000`, `37606`) would otherwise leave every stop country-unknown
and no route cross-border. A code that *has* a UIC-shaped prefix which merely isn't whitelisted stays
unknown; the fallback never overrides the whitelist guard.

Mechanically it is stdlib-only and streams `stop_times.txt` twice (pass 1 classifies routes and
records each trip's origin country; pass 2 writes kept rows and collects stops), so memory stays
bounded on million-row national feeds. Everything downstream is cascade-filtered — `trips`,
`calendar`, `calendar_dates`, `shapes`, `frequencies`, `agency`, `stops` (plus parent stations, so
OTP's station hierarchy doesn't orphan), with unlisted members copied verbatim. `transfers.txt` rows
referencing a dropped `from_trip_id`/`to_trip_id` are deleted even when both stops survived,
otherwise OTP's strict reader aborts the whole build with `EntityReferenceNotFoundException`.

The filter is invoked as a *derived provider* (`timetable.source = "cross_border_filter"`, with
`derived_from = {session_id, provider_id}`). It runs in the **web** container via
`asyncio.to_thread`, reads the linked session's national slot, and dispatches the output into this
session's slot. `_cascade_derived_refresh` re-runs every derived provider in *other* sessions when
its source feed refreshes — one source of truth, no drift.

**OSM filtering.** Two orthogonal knobs. `osm_filter` picks *which tags* survive; the actual filtering
runs at build time in `docker/otp/entrypoint.sh` via `osmium-tool`, with the scope plumbed through as
`OTP_OSM_SCOPE`. `transit-focused` (default) drops driveways and agricultural tracks, ~40% smaller.
`multi-modal` adds `highway=service` back. `comprehensive` has `tags: None` — a sentinel telling the
entrypoint to skip osmium entirely. `rail-focused` drops **all** driving infrastructure, keeping only
`railway`, `public_transport`, walking-only highway types and `amenity=parking_entrance`: ~80%
smaller, and "the only scope that lets a 10-country European merge fit in ~24-28 GB build heap on a
47 GB box." The stated trade-off is honest — OTP can no longer walk from arbitrary addresses, so
free-text address search loses precision, but station-to-station rail flows are unaffected.

`osm_geo` picks *where*. `crop_geojson(countries)` merges the selected countries' polygons (bundled
Natural Earth 50m boundaries, public domain) into a single Feature/MultiPolygon — the form `osmium
extract --polygon` accepts most reliably. The worker writes it to `inbox/<sid>/osm-crop.geojson`
**only when countries are set**, and `unlink`s a stale one otherwise so a previous build's crop can't
keep silently cropping. The same module powers auto-detection: `detect_from_stops` counts stops per
country (UIC prefix primary, coordinates as fallback, `(0,0)` "null island" skipped) and pre-ticks
countries with ≥ `SUGGEST_MIN_STOPS` (5).

**Snapshots and promotion.** After a successful build the worker does three separate "promotions".
(1) *On disk*: `graph.obj` moves to `graphs/<sid>/<timestamp>/`, and `graphs/<sid>/current` is
repointed as a **relative** symlink (`current -> 20260429-042955`) before `_prune_old_graphs(keep=GRAPH_BUILDS_KEPT)`.
(2) *In the snapshot table*: `enumerate_session_inputs` walks `gtfs/`, `netex/`, `osm/`, streams a
SHA-256 per file, dedupes by hash, and cross-references the `Upload` table — files with an `Upload`
row are `source: "uploaded"`, everything else `"refreshed"`. This exists because refresh-from-URL
writes no `Upload` rows, so NAP-imported sessions previously recorded an empty inputs list.
`record_snapshot` then derives `timetable_main_version` from the first GTFS's `calendar.txt` +
`calendar_dates.txt` min/max service date, encoded as `YYYY-Www_YYYY-Www`, with
`timetable_update_version` sequential within `(session_id, main_version)`; `feed_signature` is
sha256 over the sorted input hashes, so identical inputs give an identical signature. The prior
`is_current` row is demoted, guarded by a partial unique index (one current snapshot per session).
Snapshot failure is caught and logged — it never flips a successful build to failed, because the
graph is already on disk and symlinked. (3) *Session state* → `serving`, which is what makes the
session visible to fanout.

**Staleness and orphan sweep.** `staleness` compares two ISO-8601 UTC strings in `config._meta`:
`sources_changed_at` (bumped only when the `sources` subtree actually changed — not on `osm_scope`
edits or renames) versus `last_refresh_completed_at`. Stale ⇒ a UI warning, never a block; the
Rebuild API's own input-presence check is the hard guard. `inbox_sweep` renames `<feed>.zip` files
whose `(subdir, filename)` slot isn't one of the current providers' (`ingestion.provider_slot`: the
subdir `dispatch` places the format with, GTFS for a derived provider; GTFS and NeTEx share the name, #381)
to `<feed>.zip.orphaned` (time-stamped when that name is taken). The refresh sweeps after its row relock,
against the config stored then; a config save plans its renames before the commit
(`plan_save_quarantine`: each current file name in the other subdir) and applies them after it, with a
follow-up `session.format_switch.quarantined` audit row — added after a removed
BrittanyFerries provider left its file behind and the build's `gtfs/*.zip` glob baked it in anyway
(2026-05-11), failing on that feed's malformed `stop_desc`.

### Data shapes

Provider entry (`sessions.config.sources.providers[]`, after `normalize_providers`):

| Field | Type | Notes |
|---|---|---|
| `id` | str | `/^[A-Z][A-Z0-9_-]{1,15}$/` — becomes the OTP feedId namespace |
| `label`, `country_iso` | str, str\|None | ISO-2 uppercase |
| `timetable.format` | `gtfs` \| `netex_nordic` \| `netex_epip` \| `netex_fr` | `netex_fr` (French profile) on MOTIS sessions only, by download only: OTP cannot read it |
| `backup_for` | str (another provider's id) | MOTIS sessions only: this provider's file is read only when MOTIS cannot use that provider's (`timetable_backup`); dropped at normalisation when that provider is gone or is itself a backup |
| `timetable.source` | `url` \| `upload` \| `cross_border_filter` | inferred for legacy configs: URL present ⇒ `url` |
| `timetable.derived_from` | `{session_id, provider_id}` | cross-border providers only |
| `timetable.home_country` | ISO-2 | cross-border providers only |
| `timetable.modes` | list of mode groups (default `["rail"]`) | cross-border providers only; `rail_only` (bool) is the older form, read when `modes` is absent |
| `gtfs_rt` | `{alerts_url?, trip_updates_url?, vehicle_positions_url?}` | one shared `gtfs_rt_credential_id` |
| `mct_url`, `stations_csv_url` | str\|None | each with an optional `*_credential_id` UUID |

`graph_snapshots.source_uploads` (JSONB list, one entry per input file):

| Key | Meaning |
|---|---|
| `upload_id` | UUID when a matching `Upload` row exists, else `null` |
| `filename`, `stored_path`, `size_bytes` | as found on disk |
| `sha256` | streamed hash — also the dedupe key and the `feed_signature` input |
| `kind` | `GTFS` / `NeTEx` / `OSM-PBF` (Nordic vs EPIP not distinguished here) |
| `source` | `uploaded` or `refreshed` |

`CrossBorderStats`: `routes_total / routes_rail / routes_kept`, `trips_*`, `stop_times_*`, `stops_*`,
`country_combos` (`{"CH+IT": 12, …}`, labelled by ISO name so it sorts alphabetically), `home_country`,
`groups` (the candidate mode groups; `routes_rail` counts the candidate routes, whatever their mode).

**The stop extract for the station module (MSMM 22.2, VIATOR pull request 4 of the referential).**
The station module builds its VIATOR station referential from the stops of the timetables VIATOR
already downloads; VIATOR never sends an archive, only a small extract per feed version.
**Every caller goes through `station_extract.ensure_extract(provider_cfg, archive_path,
archive_sha256, *, extracted_at, session_id, cache_dir=None, wait_seconds=None, cache_only=False) ->
ExtractResult(path_gz,
feed_key, feed_version, extractor_version, rows, bytes, body_sha256, dropped)`**: a valid cached
extract comes back at once; otherwise the extraction runs in a *spawned* child process with 2 GiB of
address space (`RLIMIT_AS`), 3 hours of processor time (`RLIMIT_CPU`; 40 minutes before 25 November
2026), 4 hours of wall-clock time, `nice 10` and `PR_SET_PDEATHSIG`, one at a time on the machine (a thread lock plus an `flock` on
`inbox/.station-extract.lock`, which `web` and `worker` share; `busy` past the wait). A hostile or
huge archive can only end the child, with the word of the limit it passed (`memory_limit`,
`cpu_limit`, `wall_clock_limit`; `stopped` for SIGKILL, SIGTERM, SIGINT or SIGHUP from outside,
`crashed` for any other signal, named; no core file, `oom_score_adj` 1000); `ensure_extract` raises
`ExtractError` only.
With `cache_only=True` it returns a valid cached extract or raises `not_cached`, never starting or
waiting for an extraction (the worker before a graph build). A failure the same archive would meet
again (`REMEMBERED_REASONS`: `bad_archive`, `input_too_large`, `no_stop_place`, `no_rail_stop`, the
four MSMM limits, `memory_limit`, `cpu_limit`, and `wall_clock_limit` the
second time in a row, a child killed or failing otherwise in between starting the count again) is remembered in `<cache name>.failed` beside the cache, with the format it was
read as and the signature of every bound and of the extraction's code (`_code_signature`: this module
and the readers' files): the next caller (cache-only too) gets that reason at once, `"remembered"` as
its detail (with the summary of what the reader saw, for `no_rail_stop` and `no_stop_place`: a
`station_extract_common.Census` of counts and one-word mode values, ≤100 characters, shown on the
Sessions page; the whole census is logged once when the file is read), until the archive, the
provider's format or columns, the extractor version, a bound or the readers' code changes.
`build_extract` is the extraction in the calling process, for the child and the tests; `feed_key_for(provider_cfg, *, upload_sha256=None)` gives the feed
key (`nap:tdg:<resource id>`, `nap:<udata|permalink|dated|json_api>:<16 hex>` of the resolver's own
fields, `url:<16 hex>` of host, path and sorted query, `upload:<sha256>`, nothing for a
`cross_border_filter` provider), derived from the configuration only, exactly as MSMM's
`feed_intake.resolver_identity` / `url_identity`; `EXTRACTOR_VERSION` names the rules. The readers
stream and **bound what they read**, not only what they write: the bytes a member unpacks to (at
most 200 times its packed size, 64 MiB at least, 160 GiB at most), the members read together (200
times the packed bytes of the whole archive, never counted past the central directory's offset, 64
MiB at least) and one reading pass (160 GiB), only
stored or deflated members (bzip2 and lzma: `bad_archive`), checked on the sizes the zip's central
directory declares before anything is read (zipfile never gives more than a member's declared size),
then counted as read; members a reader never opens are never checked; GTFS records of at most 1 MiB and 200 fields (counted
before the csv module builds them, a quoted field may span lines), ids of at most 255 characters,
1,000,000 called stops; NeTEx read with expat in three passes, building elements only inside the ones
a pass reads (and not their passing times, links or equipment), refusing nesting past 64, a text run
or attribute over 1 MiB, a token over 2 MiB, 200,000 elements in one read element, 1,000,000 journey
groups, 4,000,000 assignments and called points, 2,000,000 Quays and StopPlaces, any entity declaration (expat's amplification guard set when
available); 200,000 stations and 1,000 raw codes a station everywhere. Past a bound:
`ExtractError` `input_too_large` or `too_many_rows`. Rail is GTFS `route_type` 2 and 100–117, with 109/300/400/403/404 as
suburban (`_is_rail_route_type` of the cross-border filter is deliberately *not* reused: it drops
the S-Bahn types), and NeTEx `TransportMode` rail on the journey or its Line, a journey with no mode
at all counting at a StopPlace whose mode is rail, or that gives no other mode and is a
`railStation` (a value that gives no information on the mode, `unknown`, `all`, `anyMode`,
`urbanRail`, is none; the deprecated `intercityRail` is rail, unlike MSMM's chain, where it maps to nothing and the stop place decides; `other` stays not rail); a rail journey without a submode takes its Line's. **Rail by default** (a provider's `timetable.default_mode: "rail"`): a journey without a mode also counts at a StopPlace that gives neither a mode nor a type nor a submode of another mode (`_Places.modeless`, kept only then), main rail or, for a suburban submode, suburban (`_UNKNOWN_SUBURBAN`), never for a submode of another mode (`_UNKNOWN_NOT_RAIL`; `_submode` keeps such a value as `BusSubmode:localBus`); the railStation fallback reads every unknown marker as main rail, so rows are unchanged for every other feed; the counts reach `ExtractResult.summary` (kept beside the cached file); a NeTEx `StopPlaceRef` that names no StopPlace of the archive but a Quay (an export that puts Quay ids there) is read through that Quay's StopPlace, as a `QuayRef` is (`_ref_place`, after pass 2, so in any order of frames and members), counted, called places only, in the census (`places_via_quay`, before the lines and journeys in its summary) and in `ExtractResult.summary` ("places read through a quay: N"; `EXTRACTOR_VERSION` not raised, see its comment); a GTFS route without a `route_type` is main rail; the extract's `extractor_version` gets `+rail-default` (`extractor_version_for`), so cache file, remembered failure, MSMM version and the upload's `HEAD` are its own. One row per station: the GTFS
`parent_station` (the stop itself when it has none or names an undefined one), the NeTEx root
StopPlace through `ParentSiteRef` (a dangling or cyclic parent is no parent); an assignment that names
a Quay and a StopPlace places the call at the Quay's StopPlace when the Quay is known, else at the
named StopPlace; the children's codes are rolled up (NeTEx child StopPlaces as `StopPlace/…`, Quays
as `Quay/…`; GTFS entrances and nodes left out), and a station without a position takes a child's.
A NeTEx archive whose rail journeys call but that defines no StopPlace, or assigns no point to one,
is `no_stop_place`. Everything MSMM would refuse is cleaned or dropped first and counted by reason
(`ExtractResult.dropped`); past one of MSMM's limits (200,000 rows, 256 MiB unpacked, 32 MiB gzip, a
1 MiB line, a 131,072-character cell) nothing is written and `ExtractError.reason` says why. The
refresh routes and the upload route call `queue_warm` after the answer: one dedicated thread of the
web process runs `warm_session_extracts` from a bounded, merging queue (never the request thread pool,
where a warm waiting minutes for the lock would starve every plain-def endpoint), so
the extracts sit in `inbox/<sid>/_extracts/<provider>.<archive sha256>.<16 hex>.csv.gz` before
`station_extract_upload` sends them (below). It pairs each slot file with its sha256 through
`provider_archive_snapshot` (the slot opened first, the fetch state read, the slot hard-linked to a
`.snap` the extraction reads, the link checked to be the file opened first, then the snapshot checked
to be the file the state describes: size, then streamed sha256, against the state's `slot_size_bytes`
and `slot_sha256`, which `feed_fetch` records for the downloaded or re-wrapped file; a refresh
dispatches the new file *before* it saves its state, and a snapshot taken in between is refused as
`archive_changed`, the next warm takes it; when a cached extract of the state's sha256 exists the slot
is neither snapshotted nor hashed), drops a (session, provider, sha256)
already in progress, sweeps left-over `.tmp`/`.snap` files whose inode changed more than an hour ago
(`st_ctime`: a snapshot's `st_mtime` is the slot's download time), and logs one line per provider with
`sid=`, `provider=`, a reason word, and for a ready extract its rows, bytes and dropped counts (the
child's own log lines go nowhere). The warm takes the providers from the smallest timetable file to
the largest.

**Stop extract: large archives** (production, 14 October: a national NeTEx of 1.95 GB zipped was
`input_too_large` under the former caps of 4 GiB a member and 8 GiB a pass, and small feeds of the
same session waited behind it). Nothing is ever written unpacked, so the bytes an archive unpacks to
cost processor time, not disk or memory: the bounds stop a zip bomb early (a member may unpack to
200 times its packed size, where timetable XML and CSV pack 5 to 30 times and only a crafted member
nears deflate's 1,000, and the members read together at 200 times the whole archive; refused from
the central directory before a byte is read) and accept a national feed (160 GiB a member and a pass:
DB's 2 GB NeTEx packs 39 times, 77.9 GB, and at SBB's pace (under 16.5 MB/s) the child's 3 hours end
near 170 GB, at the synthetic 60 MB/s near 650 GB);
the child's processor time is the last stop. The filter's searches inside a dropped element are each
made once over a stretch of a chunk, so hostile markup there (many comments, processing instructions,
nested self-closing tags) costs a few MB/s, as much as expat's own parsing of dense markup, never
quadratic time; it takes over at a token boundary, reading first (`prime`) what expat parsed after
the root's start tag. To read less, the NeTEx reader puts `station_extract_skip.SkipFilter` in front of
expat once a document's root has begun: it drops from the raw bytes, with C searches, every element
no pass reads (`_SKIPPED`: passing times, calendars, day types, links, scheduled stop points, notices,
…), the elements only the other passes read (pass 2 never sees a ServiceJourney; passes 1 and 2 never
see names, positions, key lists or codes; pass 1 never sees a Route's points), keeping a few bytes
between chunks and exact on comments, CDATA, processing instructions, quoted `>` and nesting; what
it drops of `_ALL` is still noted as held by the member. The GTFS reader reads `stop_times.txt` by
column position (no dictionary per row, the other columns of a non-rail row never looked at) and
splits text blocks in C (`str.splitlines` on a block with none of its extra line breaks, else the
`readline` rule), handing csv whole quote-free blocks; the records, values, bounds and refusals stay
those of the former reader (a test re-states it). Measured (`scripts/bench_station_extract.py`, one
core, synthetic national shapes): NeTEx of 4 GB unpacked with 200,000 StopPlaces 67 s (60 MB/s,
before 304 s), peak RSS 198 MiB; GTFS of 40 million stop times 57 s (0.7 million rows a second,
before 127 s), peak RSS 100 MiB. Real national NeTEx exports read slower than the synthetic shapes: on
25 November 2026 SBB's (39.7 GB unpacked) and DB's (77.9 GB) each used the then 40 minutes of
processor time, each child alone on a core of an idle server, so under 16.5 and 32.5 MB/s (the same
exports unpacked to 23.6 and 58.8 GB in June; in late November they carry the next timetable year).
Hence the child's 3 hours of processor time (DB down to 7 MB/s, SBB down to 4 MB/s) and an hour more
of wall clock for a niced child on a server busy with a graph build; a refresh's pass, which waits
for every feed under its 12-hour ceiling (`station_extract_upload.REFRESH_BUDGET_SECONDS`), still
holds two national exports at their wall clock (tests in `test_station_extract_bounds.py`).

**Stop extract: memory of the NeTEx reader** (production, 15 October: two national NeTEx archives
stopped at the child's limit while a larger one passed: the shape, not the size). An export may give every journey its own pattern and its own scheduled stop points,
each assigned: then points and assignments are as many as the calls, and the reader kept some 1.2 KB
for each (a `_Use` with a `Counter` and a dict of sets per point, a list of tuples per assignment)
and some 500 bytes per pattern, so the 2 GiB were spent long before the 2 million assignments cap of the time
(a 1 GB synthetic export of that shape, 1.4 million assignments: 1,758 MiB). Now journeys are
grouped once by number (`_Groups`), patterns, points and places hold a *tally* (one int,
`count << 32 | group`, or a small dict once a second group comes), an assignment the number of its
(Quay, StopPlace) pair, a direct-`calls` journey adds to its points at once, and the operators and
modes are resolved per group only when the stations are made: about 250 bytes a point, 130 a
pattern; the same export peaks at 372 MiB. With these measures the owner decided on 16 October to
raise `ASSIGNMENTS_MAX` and `POINTS_MAX` from 2 to 4 million (one point per assignment in such an
export): 2.85 GB of it, about 4 million assignments, peaks at 951 MiB under the unchanged 2 GiB. `GROUPS_MAX` now bounds the distinct groups as well
as the (pattern, group) pairs (a group without a Line that takes its pattern's in pass 2 is a new
group). Every table has a cap (`GROUPS_MAX`, `POINTS_MAX`,
`ASSIGNMENTS_MAX`, `QUAYS_MAX`, `STOP_PLACES_MAX`); a crafted file reaching all of them at once
(every assignment to a distinct place) would still take about 4.6 GB and end `memory_limit`, the
child's limit being the last stop, as for processor time. The extracts
are byte-identical to the former reader's (compared on every synthetic shape). The reason of a
stopped child now says which limit (`memory_limit`, `cpu_limit`, `wall_clock_limit`, `stopped`,
`crashed`),
and expat's own "out of memory" is a `memory_limit`, no longer a `bad_archive`.

### Invariants & traps

- **The extract's `feed_version` is the sha256 of the bytes VIATOR downloaded**, from the fetch
  state (`FetchResult.sha256`, kept on a 304 too), never the sha256 of the slot file: a NeTEx
  `.xml.gz` re-wrapped as a zip has another one. An upload into the slot forgets the fetch state, and
  `provider_archive_snapshot` uses the pair only while the open file is the slot's.
- **Never call `build_extract` from the web process or the worker**: it has no memory, time or
  concurrency limit of its own; `ensure_extract` is the entry point. A damaged cached file (cut by a
  crash) is removed and made again; the temporary file is `fsync`ed before its rename.
- **`_SKIPPED` must never name an element a pass reads, nor one that may hold such an element.**
  Adding one is only safe for a frame or list that holds no element of `_ALL`; the
  `tests/unit/test_station_extract_large.py` extracts with and without the filter must stay
  byte-identical. Every new bound of a reader or of the child goes into
  `station_extract._limits_signature`, or a failure remembered under the old bound keeps counting.
- **Never keep a container (`Counter`, dict, set, list, tuple) per journey, call or point in the
  NeTEx reader.** Keep numbers (groups, place pairs) and int tallies; a new table gets a cap, which
  goes into the signature.
- **The feed key must stay byte-for-byte MSMM's rule.** `tests/unit/test_station_extract.py` holds a
  copy of MSMM's `resolver_identity`/`url_identity` and pins literal keys; a change on one side
  only gives every feed a new key in the module (new `pending` feeds). Raise `EXTRACTOR_VERSION`
  whenever the rows written for the same archive would change: the module keeps one version per
  (feed, archive, extractor).
- **One bad item refuses the whole extract in MSMM.** Never write a value straight through: every
  text goes through `_clean_label`/`_clean_item`/`_code_item`, and a test re-states MSMM's check on
  every extract it makes (`scripts/check_extract_with_msmm.py` runs MSMM's own, by hand).
- **Refresh runs a format check before dispatch.** Since the NAP-resolver work, `_refresh_one_task`
  downloads through `feed_fetch.fetch_validated`, which checks magic bytes and requires
  `detect.detect` to agree with the declared kind before the slot is touched. An HTML stub served
  with HTTP 200 is refused and the previous file stays. This is a format check only: it does not
  validate the feed's content, so UI text must say "format OK", never "validated". An unchanged upstream
  file (304 / same sha256) is reported `unchanged` and queues no rebuild. A body cut part way is
  resumed (range under a strong If-Range, at most 8 resumes, 2 in a row without progress end it,
  429/5xx answers to a resume waited out on their own budget) rather
  than downloaded again from byte 0 (`feed_fetch._download`); the sha256 runs over the whole
  file and its size must equal the announced one. Downloads ask for `Accept-Encoding: identity`;
  a server that refuses it (406) is asked again once in gzip from byte 0, never resumed, unpacked
  by VIATOR in 1 MiB steps and stopped at `CODED_MAX_BYTES` (160 GiB), and remembered in the
  fetch state (`content_coding`); any other compression is refused unread. Feed downloads follow
  redirects themselves (`feed_fetch._open`, at most 10 hops, each redirect closed unread), since
  httpx reads and decodes a redirect's whole body before following it. OSM refresh is the
  exception to "the previous file stays": it rotates `osm.pbf` before downloading. See
  [nap-feed-resolvers.md](nap-feed-resolvers.md).
- **`dispatch(staged_filename=None)` rotates every file in the subdir.** That is correct for a
  legacy single-feed session and destructive in a multi-feed one. Always pass a per-feed filename
  when refreshing one of N feeds. The OSM path passes `"osm.pbf"` explicitly so the generational
  `.old.1…N` rotation isn't re-rotated into `osm.pbf.old.1.old`.
- **`graphs/<sid>/current` must be a relative symlink.** The volume mounts at `/data/graphs` in the
  worker and `/var/otp/graph` in the serving container; an absolute target resolves in one namespace
  only and the OTP container dies with "graph.obj: No such file or directory".
- **A 2-digit prefix that isn't in `UIC_COUNTRY_NAMES` is "unknown", not a country.** Adding a bogus
  key to that dict resurrects the 322-false-positive class of bug. The coordinate fallback must not
  be widened to override it.
- **Every mode group (`rail_only=False`) on a multimodal national feed will pull in boats, buses and
  funiculars.** Only use it on feeds you already know are rail-only, or name the groups you want.
- **`home_country` can empty a route entirely** — a route survives only if at least one of its trips
  did. When federating, exactly one feed should own each direction; two feeds with the same
  `home_country` still duplicate.
- **Cross-border filtering runs in the web container**, not the worker, and reads another session's
  inbox slot directly. If the source session hasn't been refreshed, the derived provider is
  `skipped` with "refresh that session first" — not an error you'll see in the build log.
- **OSM refresh is a separate endpoint on purpose.** The `streetGraph.obj` cache key is
  `sha256(osm.pbf):scope` (and `OTP_OSM_COUNTRIES` participates too), and Geofabrik rolls the PBF
  nightly — so refreshing OSM alongside a GTFS tweak silently adds a ~25-minute full OSM parse to the
  next build.
- **`osm_filter` is the single source of truth for the presets**, but the shell entrypoint reads them
  by env var at runtime. Changing a preset's tag list changes what the next build ingests without any
  Python-side signal.
- **Staleness is advisory.** A per-provider refresh bumps the session-wide
  `last_refresh_completed_at` — refreshing only IDFM clears the warning even if the SNCF URL is still
  stale. Documented as an accepted trade-off.
- **`inbox_sweep` returns an empty expected-set on a malformed provider list**, which means it sweeps
  *nothing* rather than quarantining everything. Silent no-op, by design.
- **`record_snapshot` accepts `source_uploads` OR `source_inputs`, never both** (raises). The worker
  uses `source_inputs`.
- **The refresh progress lives in the database, never in a process** (`app/refresh_progress.py`).
  `web` runs one uvicorn process today, but a second one (or a second container) must see the same
  record and the same refusal: the claim is one transaction (`INSERT … ON CONFLICT DO UPDATE …
  WHERE state <> 'running'`, the row locked), the clock is PostgreSQL's `now()`, and every write
  names the refresh's `run_id` and requires `running`. A refresh whose heartbeat stopped for
  `LEASE_SECONDS` is `interrupted` and loses the row; if it was only blocked, its later writes change
  nothing (one WARNING `refresh_progress.lease_lost`). Never block the event loop of a refresh for
  minutes: the heartbeat is a task of that loop. The POST stays synchronous (the request still holds
  the refresh, nginx's 600 s timeout and the page's gateway-error path unchanged); the page polls the
  GET beside it. Bytes are written at most every 2 s or 5 % of a feed: never add a write per chunk.
  Each current task carries its step (`downloading` → `verifying` → `checking_structure` →
  `storing`, `feed_fetch.task_step`); a new long step after a download gets a step word of its own
  and runs in a worker thread (`asyncio.to_thread`; the slot copy through
  `sessions._dispatch_off_loop`, which queues the rebuild in the thread pool with the request's
  session, never on the event loop).
  The record holds labels and counts only: a skip reason can quote a URL, so reasons stay in the
  feed-status store and never enter `detail`. A refresh that finds its lease lost (`run.lost`) starts no
  further download. Inside `async with run` the progress writes go to one writer thread in order (the
  loop never waits on the database); the end waits for them. The station-module follow-up is written
  by the sender thread into the record of the refresh that queued it (`run_id` carried in the queue;
  fenced by that `run_id` and `state = 'finished'`); a silent follow-up (queued 35 min, or running
  5 min without its 30 s beat) reads `interrupted`. A per-provider Refresh writes a record of its
  own whose `scope` is the feed id (`refresh_progress.provider_scope`; fits `String(16)`, no
  migration), with its follow-up fenced by that scope and its `run_id`. Claims of one session are
  serialised by `pg_advisory_xact_lock`, so the cross-record rules hold: same provider twice, a card
  during the whole-session refresh, and the whole-session refresh during a card are refused (409;
  the last `provider_refresh_running`); two different providers may run together.
  Both provider refreshes write the session's config at their end only after
  `sessions._relock_session` (SELECT … FOR UPDATE): the row loaded at request start may be stale
  after a long download (another card, a Save config). Never write `s.config` after a download
  without it, and never hold that lock over the cascade or a download.

---

## 7. Session orchestration & background worker

### Purpose

**A *session* is the single most important idea in VIATOR.** One session = one isolated
timetable world: its own downloaded feeds, its own compiled routing graph, its own routing
engine, and its own dedicated container answering queries. Sessions have slug ids
(`eu19`, `nap-ch-rail`, `sp-rail`) and the model docstring calls them exactly what they are —
*"first-class isolated OTP instances"*.

Sessions exist because European timetable data is *national*. Each country's National Access
Point (NAP — the government-mandated portal where a country publishes its open transport data)
publishes its own feeds, and merging all of Europe into a single routing graph exhausts memory
long before it finishes. So VIATOR builds several smaller worlds and searches them all in
parallel — the "fanout" described in the journey-search cluster. A session is the unit of
isolation, the unit of rebuild, the unit of promotion, and the unit of failure.

This cluster is the machinery that turns a row in the `sessions` table into a running container
serving journey queries — and the safety rails that keep a build from taking the whole box down.

### Key modules

| Module | What it does |
|---|---|
| `app/worker.py` (1331 lines) | The whole second process. Polls `rebuild_jobs`, debounces, runs the engine-specific build by shelling out to `docker compose`, promotes the result via a symlink, and watches for the reload-trigger sentinel. |
| `app/station_builds.py` | Before each MOTIS build: asks the station module (MSMM) for a station build (`POST /internal/v1/builds`) and polls its state (`GET /internal/v1/builds/{id}`) until it ends, 30 min at most (MSMM decision 6). Never blocks the graph: every end of the wait but an operator's cancel lets the build go on. |
| `app/station_extract_upload.py` | Sends the stop extracts of a session's feeds to the station module (MSMM 22.3, D-R15 A): per feed with a feed key, `HEAD /internal/v1/feeds/{key}/{sha256}?extractor_version=`, and on 404 `station_extract.ensure_extract` (its cache; after a refresh, else a resource-limited child process; before a build, the cache only) then `PUT /internal/v1/feeds/{key}/extract` (gzip streamed from the file). After every refresh (the web process's sender thread) and before every graph build, OTP and MOTIS (before the MOTIS station build wait). Bounded; never blocks a refresh or a graph; records the last outcome per provider for the feed-status panel. |
| `app/hafas_stop_list.py` | ÖBB's stop list for the station module (MSMM 22.20, decisions 69 to 73): a thread of the worker adds each ended coverage run with the ÖBB check once to the table `hafas_places` (`network_coverage/hafas_places.py`: the HAFAS stations at the ends of ÖBB's train legs, with their `extId`, name, position, stated UIC, calls seen, first and last seen), then sends the list as the 22.2 extract of the feed `hafas:<16 hex>` of ÖBB's planner address (`station_extract.write_listed_extract`, `station_extract_upload.send_listed_feed`: the same `HEAD`/`PUT`) whenever the module does not hold its version. The module only matches it; the owner accepts it on its Timetable feeds screen. The station resolver asks an ÖBB number in that list first, then in `COVERAGE_OEBB_STOP_SERIES`. Never blocks anything; logs counts only. |
| `app/sessions_orchestrator.py` | Renders `docker-compose.sessions.yml` and `nginx-sessions.conf` from the DB — one service block + one nginx `location` per *serving* session. Generator only; it never calls docker itself. |
| `app/router_config.py` | Pure function producing per-session `router-config.json` for OTP: GTFS-RT updaters (with credentials applied), API timeout, routing defaults. No DB, no crypto. |
| `app/otp_heap.py` | Validates `-Xmx` strings; **derives the container's cgroup cap from the heap**; auto-sizes the heap to host RAM for a max-memory rebuild. |
| `app/otp_start_period.py` | Validates the healthcheck grace window (seconds) written into the compose fragment. |
| `app/otp_api_timeout.py` | Validates OTP's `server.apiProcessingTimeout`. |
| `app/otp_timezone.py` | Validates the IANA timezone OTP 2.9 demands when agencies disagree. |
| `app/concurrency.py` | Three in-process, non-queueing gates (journey / upload / rebuild) with hot-swappable limits. |
| `app/retention.py` | Three-tier daily prune of journey history + audit events. |

### How it works

**The session lifecycle.** `sessions.state` walks a fixed ladder:
`created → configured → populated → graph_built → serving`, with `archived` / `deleted` as
terminal states (all seven enforced by a DB `CheckConstraint`). Feed refresh or upload moves a
session to `populated`; a successful build auto-advances `populated|configured → graph_built`
(the worker does this so *"the operator only has to click 'promote' to reach 'serving'"*);
Promote sets `serving`.

**The engine column.** `sessions.engine` is `'otp'` or `'motis'`, NOT NULL with a
`server_default` of `'otp'` so every pre-existing row backfilled harmlessly. It is the *single
source of truth* for which backend a session uses, and it fans out into four places:
`planner_dispatch.get_planner()` (which client module answers a search),
`sessions_orchestrator` (which compose template and which nginx `location` prefix),
`worker._service_name_for()` (`otp-<sid>` vs `motis-<sid>`), and `worker.tick()` (which builder
runs). MOTIS is the choice for large multi-country sessions — OTP runs out of heap where MOTIS
does not. Note the dispatcher's deliberate rudeness: an unknown engine **raises `ValueError`**
rather than falling back, because *"a typo'd engine should be loud, not subtly wrong."*

**Sessions → containers.** `sessions_orchestrator.regenerate(db)` reads every session, skips
anything not `serving`, and writes two files into `/data/generated/`. Each serving session gets
one compose service and one nginx location:

| Engine | Compose service | Data path in container | nginx route |
|---|---|---|---|
| `otp` | `otp-<sid>` | `/var/otp/graph/<sid>/current/graph.obj` | `/otp/<sid>/foo` → `otp-<sid>:8080/otp/foo` |
| `motis` | `motis-<sid>` | `/var/motis-graphs/motis/<sid>/current` | `/motis/<sid>/foo` → `motis-<sid>:8080/foo` |

The nginx blocks use the variable-based `proxy_pass` trick (`set $var "otp-<sid>:8080"`) so
nginx re-resolves the hostname through Docker's embedded DNS on *every* request — a session
container can restart without needing an nginx reload to become routable again. Internally the
clients skip nginx entirely and hit `http://motis-<sid>:8080` by container DNS.

Two hard-won details live in these templates. The OTP healthcheck's `start_period` is rendered
per-session because the old baked-in 120 s *"restart-loops the container on graphs that take
>2 min to do their Raptor mapping"* — each restart kills the in-progress mapping, so the cycle
never terminates. The MOTIS healthcheck probes `GET /` with **wget, not curl**: the upstream
MOTIS image ships no curl, so the previous probe always failed and every MOTIS container
reported unhealthy — which meant Docker never auto-restarted MOTIS when its HTTP server
actually died silently.

**The worker loop.** `main()` → cleanup → start the coverage executor thread (#392, its own event
loop, SIGTERM releases its runs) → `while True: tick(); handle_reload_trigger(); sleep`.
`tick()` takes the *oldest* `pending` row from `rebuild_jobs` whose session has no refresh
running (`_next_pending_job`, `refresh_progress.running_for`: a `running` record of any scope
within its lease; held-back jobs get one `[viator] waiting for the session's refresh to end`
line), checks it is older than `REBUILD_DEBOUNCE_SECONDS`, flips it to `running` (the claim
re-checks the refresh, and sets `max_memory` when the session's `build_max_memory` asks), re-reads `sessions.engine` in its own short
transaction (the operator may have edited it since enqueue), then calls `run_build` or
`run_build_motis` (through `_run_engine_build`). Both return the same `(log, success, path)`
triple so everything past the dispatch point stays engine-agnostic.

**The station build before a MOTIS graph** (MSMM decision 6, the module's design 21.18).
`_run_engine_build` first calls `_wait_for_station_build`, in the job's own flow, before
`run_build_motis` (OTP builds skip it). `station_builds.wait_before_graph` sends
`POST /internal/v1/builds` (`{}`, the internal token, no `X-Viator-User-Id`: a service call);
`done` / `up_to_date` end the wait at once, `queued` / `running` start a `GET` every 10 s, 30 min
at most from the first `POST`. Each call runs on its own event loop under `asyncio.timeout`, cut at
5 s or at what is left of the 30 min (`_Wait._limit`), so a module trickling bytes cannot stretch
it. `failed`, 409 `no_inputs`, 429 `build_interval`, 403,
any other refusal of the `POST` (the 404 of a module older than these calls) and 403/404 on a
`GET` end it early; a transient failure (503, timeout, connection refused or reset) of the
`POST` is tried once more after 10 s, of a `GET` asked again at the next poll. Every end but an
operator's cancel returns to `run_build_motis`: the module keeps serving its last committed
build, and an early end logs one WARNING `station_build.unavailable reason=<word>`. Each step is
appended to `rebuild_jobs.log` at once (`[viator] station-build=<step> …`, in SQL, best-effort),
and `GET /api/sessions/{sid}/rebuilds` reads the last one back as `station_build` /
`station_build_text`, the pill of the Sessions page (`waiting` only while the job is `running`, so an orphaned
job shows none). The cancel is read after every pause (`_cancel_requested`), so it lands within
about 15 s (a 10 s pause and a 5 s call); a cancelled wait builds nothing and its log says no
container was started. An exception escaping the wait is caught in `_run_engine_build`, which
builds the graph anyway; a worker stopped by its container dies in the pause like in a build, and
the job is closed as orphaned at the next start. Without `STATION_MODULE_URL` /
`STATION_MODULE_TOKEN` in the worker's environment nothing waits: one INFO line
`station_build.skipped reason=off`, no pill.

**The stop extracts, before every graph build** (MSMM 22.3, D-R15 A; `app/station_extract_upload.py`).
`_run_engine_build` first calls `_send_station_extracts`, whatever the engine, and only then the
MOTIS wait above or `run_build`: the station build a MOTIS graph waits for then sees the session's
new extracts (the module's intake never queues a build itself, D-R20; the `POST` right after it
does). `station_extract_upload.send_session` reads the session's providers
(`session_feeds`): the feed key from `station_extract.feed_key_for`, the archive in the provider's
slot (`inbox/<sid>/<gtfs|netex>/<id>.zip`), its sha256 from the fetch state (`sha256`, the bytes
downloaded) or, for an `upload` provider, from its latest `uploads` row. Per feed: `HEAD
/internal/v1/feeds/{key}/{sha256}?extractor_version=<EXTRACTOR_VERSION>`; 200 is "already held";
404 asks the extractor's one safe entry point, `station_extract.ensure_extract`. **Before a graph
build (the worker) only an extract already in the cache** (`cache_only=True`: nothing is started, so
no extraction can run into the build; a feed without one is `skipped not_cached` and goes with the
refresh's pass). After a refresh: a cached extract at once, else a resource-limited child process,
one extraction at a time on the machine, on a snapshot of the slot that the extractor checks against
the fetch state (`provider_archive_snapshot`: size and sha256 of the slot file; one it cannot vouch
for is `no_snapshot`, a snapshot of another version than the one asked about `archive_changed`;
both go with the next pass). Then `PUT
/internal/v1/feeds/{key}/extract`, the gzip streamed from its file in 64 KiB pieces with its
`Content-Length` (never chunked, never held whole), checked against the module's 200 (its own
sha256, bytes and rows given back). Both calls carry the token, `Accept-Encoding: identity` and
`X-Viator-Session-Id: <sid>` (sent only when it fits the module's `[A-Za-z0-9._-]{1,64}`), no user
id. **Bounds**: each call under `asyncio.timeout` on its own loop, 10 s for a `HEAD`, 120 s for a
`PUT`, never past the pass's budget, **5 minutes before a graph build** (`BUILD_BUDGET_SECONDS`;
30 minutes for a refresh's pass, which nothing waits on); no new work once the budget is spent (the
feeds left are "skipped", `budget`; no `PUT` starts with less than 30 s left). After a refresh the
extraction runs on a thread of its own and the pass waits for it at most until the budget ends (its
child goes on and leaves the extract in the cache for the next pass), passing what is left as
`ensure_extract`'s `wait_seconds`; every call's deadline ends with the budget too, and a call's end
never waits for a name lookup still running (`_run` closes its loop without joining the resolver thread), so a pass ends within its budget. **The
module down**: once a call got no answer after its retries (`network`, `timeout`) or a `PUT` was
answered 404 (intake off, module older than MSMM #42), the feeds left are "module unavailable" without
a call, so a module that is down costs one feed's retries (at most 40 s for a silent one), not the
budget. Every reason of the extractor
(`memory_limit`, `cpu_limit`, `wall_clock_limit`, `stopped`, `crashed`, `busy`, `too_large`, `no_rail_stop`, …) is a skip, never "module unavailable";
an extract file that goes away before its `PUT` is `extract_gone`. 503 `busy` and 429 `extract_window` are sent again after their
`Retry-After` when it fits in the budget (and is at most 120 s), each pause at least 1 s, at most six
waits for one call; a 429 that cannot be waited ends every `PUT` of the pass; a `HEAD` 403 (no body)
is `token`; an answer too large or compressed (`shape`) is not sent again; a 3xx or a 2xx other than
200 is "module unavailable"; 408, any other 5xx, a call past its deadline or a lost connection are
tried twice more, 5 s apart; every other 4xx is a refusal, never sent again in the pass. One line
`[viator] station-extracts: sent=… held=… refused=… unavailable=… skipped=…` is appended to the
job's log. A cancel is read before each feed and after each pause: a cancelled pass builds nothing
(`_CANCELLED_WHILE_SENDING`). Any failure, or an exception, is logged at WARNING
(`station_extract.<refused|unavailable|skipped> provider=<id> reason=<word>`,
`station_extract.failed type=<class>`) and the graph is built. Without the module configured: one
INFO line `station_extract.skipped reason=off`, nothing noted.

**After every refresh.** `refresh_sources` and `refresh_provider` (url and nap providers) call
`station_extract_upload.after_refresh`, which queues the pass for one daemon sender thread of the
web process and returns at once: the same pass for the session (or that provider), budget 30
minutes, the passes one after the other, a pass already waiting for the same session and provider
not queued twice. Not a FastAPI background task: the request's task list holds the extractor's own
warm-up (`station_extract.warm_session_extracts`, PR 4), which its tests pin as the only task. Both
go through `ensure_extract`, which makes one extraction at a time and reuses the cache, so one
archive is never extracted twice (nor read twice when it fails the same way again: remembered). So an OTP session sends without a rebuild, and a refresh
that found every file unchanged still sends what the module lacks (a first deploy, a new
extractor version). The last outcome of each provider is written to
`inbox/<sid>/_fetch_state/provider[<id>].station_extract.json` (`{"at", "state", "reason"}`), its
own key beside the fetch state, so a refresh writing a fetch state at the same moment loses
nothing; `GET /api/sessions/{sid}/providers/status` gives it back as `station_extract` with a
fixed text and `detail`, the fixed sentence of `REASON_TEXTS` for its reason word (never an
exception's text, a path or an address), the "Station module" column of the feed-status panel
(the state, the reason word beside it, the sentence under them, all escaped). **A pass sends the
feeds that need no extraction first** (no key, no archive, an extract or a remembered failure in
the cache: `station_extract.extract_known`), then the others from the smallest timetable file to
the largest; the outcomes stay in the session's order. **A refresh's pass waits for every feed**
(2026-10-27: `REFRESH_BUDGET_SECONDS` = 12 h, a ceiling only, and `REFRESH_PATIENCE`: `Retry-After`
up to 31 min, 48 waits a call, 12 retries 30 s apart for a module restarting), so one Refresh sends
every extract; the worker's pass keeps `build_patience()` (120 s, 6 waits, 2 retries 5 s apart) and
its 5-minute budget, and a national extraction still running when a budget ends leaves that feed
alone `skipped budget` there. `FeedOutcome.complete` (sent, held, or nothing to send:
`NOTHING_TO_SEND`) tells the progress record which feeds the module still lacks (`problems`, by
provider id and words), for the page's verdict line. No migration. The file is removed
when an upload replaces the provider's slot (`_forget_fetch_state_for_slot`) and when a saved config
no longer names the provider (`patch_session`). The sender queue lives in the web process's memory
(web runs one process): a beater thread keeps each waiting pass's record alive
(`refresh_progress.touch_queued`), and web's startup queues again every pass the previous process left
queued or running (`resume_after_restart` → `refresh_progress.resume_passes`, refreshes ended in the
last 24 h, marked `resumed`).

`run_build` resolves every per-session knob defensively — each validator is wrapped so a bad
value logs a warning and falls back to the default rather than failing the build — writes
`router-config.json` (and, when `osm_countries` is set, `osm-crop.geojson`) into the session
inbox, derives the cgroup cap from the heap, and shells out:

```
docker compose -p viator run --rm \
  -e OTP_HEAP=… -e OTP_INBOX_DIR=/var/otp/inbox/<sid> \
  -e OTP_OSM_SCOPE=… -e OTP_OSM_COUNTRIES=… -e OTP_TIMEZONE=… otp-build
```
cwd `/srv/docker`, via the mounted docker socket. `_DOCKER = "/usr/local/bin/docker"` is a
single constant *"so every subprocess invocation passes through"* one auditable path.

`run_build_motis` is a two-step — `/motis config <pbf> <timetables…>` then
`/motis import --data <dir>` — with a hand-rolled `_strip_tiles_block()` in between, because
MOTIS always emits a `tiles:` section pointing at an in-image asset that isn't in the data dir
and import then aborts with `[VERIFY FAIL]`. Its docker runs mount **named volumes**
(`viator_inbox:/inbox:ro`, `viator_graphs:/graphs`), never the worker's own paths: the host
daemon resolves bind paths against the *host* filesystem, so binding `/data/inbox/<sid>` would
silently create an empty host directory and MOTIS would see no data. `--user` matches the
worker's uid/gid, not root — root-owned `config.yml` made `_strip_tiles_block` crash with
`PermissionError`.

Between the two steps `motis_timezones.set_default_timezones` also writes a `default_timezone`
into the `config.yml` block of every NeTEx dataset whose provider declares a country (`country_iso`
→ `COUNTRY_TIMEZONES`). MOTIS takes a NeTEx file's zone from `FrameDefaults/DefaultLocale/TimeZone`,
else from that key, and with neither **drops the whole file**: ÖBB's NAP file declares none, and
on 2026-10-28 eu19 held no ÖBB stop. **Trap: MOTIS writes its loader errors to
`<build>/logs/tt.txt`, never to its console**, so the import's stdout/stderr never show a dropped
file. `motis_timezones.import_error_lines` adds their count and most frequent messages at the
**end** of the build output (the job log keeps only its last 32 000 characters), with the zone
notes.

The NeTEx copy MOTIS reads (`netex_calendar.convert_zip`, cached per source size + mtime +
`CONVERTER_VERSION` under `graphs/motis/<sid>/_netex/`) rewrites calendars and, in the same pass,
repairs the forms nigiri drops a whole file for, or misreads (`netex_motis_repair`): a course whose
passing times skip points of its pattern gets a derived pattern; a `LineRef` to another file's
Line gets the Line copied in; a dangling `ParentSiteRef` is removed; an AvailabilityCondition
outside the ServiceCalendarFrame is copied into it; a pattern without `RouteView/LineRef` gets its
line (else MOTIS's empty default line, route type 0, shows every train as a tram). In a zip
without base files, the shared files (no `ServiceJourney`) are renamed `_1_1_SCHWEIZ_<name>`
when a line file names a DayType only they define (NMBS: `stops.xml`, `common.xml`), so nigiri
reads them first, as base files. A day type given a `UicOperatingPeriod` *and* single `Date`
assignments is rewritten like the EPIP forms: nigiri keeps a day type's first assignment only
(`days.emplace`). A ServiceCalendarFrame over `_FRAME_IN_MEMORY` (64 MiB) is spooled to a temp
file and read with `iterparse`, each definition freed once used; it applies assignments in file
order, not sorted by `order` (counted when they disagree). A GTFS zip gets a copy too, under
`graphs/motis/<sid>/_gtfs/` (`gtfs_motis_clean.clean_zip`), when one of its files has fields
padded with spaces in its first rows (Renfe Cercanías pads every line): nigiri matches column
names and ids exactly, so a padded `end_date` header or route id makes every trip vanish without
an error. The copy also gets a `transfers.txt` with 4 minutes to change at each stop where the feed
publishes no time (`gtfs_change_times`, never over a published one), so nearly every GTFS zip has
one; when nothing else needs repair only that member is written again. SNCF's stops get SNCF's own
times (`sncf_change_times`) when the session's inbox holds its file (`runtime/SNCF-MCT/`, a
provider's `mct_url`): the smallest of the station's at the stop, the longer direction between two
stops, both under MOTIS's 15-minute limit for a walk. `/fanout` answers the exact times beside the
journeys (`change_minimums`, by journey id then leg boarded; never inside the canonical journey), and
the page marks the changes that have less.
`worker._MOTIS_COPIES` holds the two kinds of copy (cache folder, version, converter).
A Line without `TransportMode` gets
`rail` (or `bus` by its ShortName), else route type 1700 (OTHER); a Line's own `OperatorRef` is
copied into `additionalOperators`, the only place nigiri reads a Line's operator, and an
operator-less Line gets the zip's only Operator, provided nigiri can resolve it (same file or
base file; a line file needing a base file's Operator is held until the end; a base file's own
Lines name only its own Operators, since nigiri reads base files one by one, each seeing only
those before it, in an order their names do not fix: NMBS's one-Line course-less files of
27 Nov 2026 stopped eu19's import, `_ZipPass.finish`). The stay-seated links that close a loop
are removed: nigiri reads every `JourneyMeeting`, and every `ServiceJourneyInterchange` whose
`StaySeated` is not `false`, as a stay-seated link, merged over the whole zip, then chains the
trains with no check for one already in the chain, so on a loop its import never ends and
`logs/tt.txt` grows by about 2 GiB a minute (ÖBB's export of 29 Nov 2026: 67 journeys meeting
themselves, 64 loops; eu19's import stopped twice by the disk guard). Members holding such
links are held until the end, `netex_motis_repair.looping_pairs` picks over the whole zip a
journey's link to itself and, in each other loop, the link a depth-first walk in id order finds
closing it, and `_cut_seated_loops` removes those. **Traps:** nigiri resolves references
only within a file or its base files (`SCHWEIZ` + `_1_1_`), so a zip with base files is never
repaired; a base file that fails to parse aborts the whole import (`failed to parse base`), so
renaming stays tied to a measured dependency; a course whose pattern is not in its own file is
left alone; dropping a course means dropping the journey meetings that name it, or MOTIS aborts
the whole import; a loop through a member too large to read whole, or in a zip with base files,
is not cut.

**Promotion.** On success the graph moves to `graphs/<sid>/<timestamp>/`, `current` is
repointed, and `_prune_old_graphs(keep=GRAPH_BUILDS_KEPT)` runs. Promote (`POST /api/sessions/<sid>/promote`)
sets `serving`, calls `regenerate`, and touches `/data/generated/.reload-trigger`. The worker's
next `handle_reload_trigger()` runs `docker compose up -d --no-deps <serving services>`, removes
orphaned OTP services, warns about non-compose containers running the VIATOR OTP image, runs
`nginx -s reload`, and deletes the trigger. If compose-up fails the trigger is **not** deleted,
so the next tick retries.

**Max-memory rebuild.** A per-job checkbox (`rebuild_jobs.max_memory`), or a session's
`build_max_memory` ("Always for this session": every job of the session, those a refresh or an
upload queues included, `ingestion.wants_max_memory`), for the worst-case
all-Europe build on one VPS: stop the autoheal watchdog (first, so it cannot restart an
unhealthy session container mid-stop), the serving session containers and the observability
stack, then check with `compose ps` that they are down, retry once, and log an error naming any
that are still running. Then auto-size the heap to host RAM (`auto_build_heap`, reserving 8 GB), build, then restart
everything in a `finally`. `/data/generated/.max-mem-stopped` records what was stopped so a
worker killed mid-build revives it at next boot. The restart is `start`, check, retry `start` once, then `up -d` for session services only. The worker runs compose at `/srv/docker`, so `up -d` there would resolve the observability stack's relative bind mounts (`./loki/loki-config.yaml`) against a host path that does not exist and mount an empty directory over the config; anything still down is logged with the host command instead.

**Concurrency.** `ConcurrencyGate.acquire_or_fail()` admits or raises `ConcurrencyExceeded`
(→ HTTP 503) — *"we deliberately do not queue: queue depth itself becomes a failure mode under
load."* Limits hot-swap on config PATCH without touching in-flight work.

| Gate | Config key | Default | Acquired by |
|---|---|---|---|
| `journey` | `MAX_CONCURRENT_JOURNEYS` | 20 | `api/journey.py` (`/plan`, `/fanout`) |
| `upload` | `MAX_CONCURRENT_UPLOADS` | 3 | `main.py` upload route |
| `rebuild` | `MAX_CONCURRENT_REBUILDS` | 1 | **nobody** — see traps |

**Retention** (`prune_once`) prunes heaviest-first — `raw_response` nulled at 30 d, trips and
executions deleted at 180 d, search summaries at 365 d, audit events at 365 d — *"so we keep
year-on-year analytics while shedding the bulky storage early."*

### Data shapes

`sessions` (the row that defines a world):

| Column | Type | Notes |
|---|---|---|
| `id` | `str` PK | slug, regex `^[a-z][a-z0-9-]+$` — validated at the API layer; every path and container name is built from it |
| `state` | `str` | 7-value ladder, CHECK-constrained |
| `engine` | `str` | `otp` \| `motis`, CHECK-constrained, default `otp` |
| `config` | `JSONB` | `sources.providers[]`, `osm_scope`, `osm_countries`, `otp_timezone`, `otp_build_heap`, `otp_heap`, `otp_api_timeout`, `otp_serve_start_period` |
| `include_in_fanout` | `bool` | with `state='serving'`, gates the partial index `ix_sessions_fanout` |

`rebuild_jobs`: `id`, `session_id`, `status` (`pending|running|done|failed|cancelled`), `log`
(last 32 KB of build output appended; before it, for a MOTIS build, the station build lines
`[viator] station-build=<step>`), `graph_path`, `started_at`, `finished_at`, `max_memory`,
`cancel_requested_at`.

On-disk layout (all inside the shared `viator_graphs` / `viator_inbox` named volumes):

| Path (worker's view) | Contents |
|---|---|
| `/data/inbox/<sid>/{gtfs,netex,osm}/` | staged feeds; `router-config.json`, `osm-crop.geojson` written by the worker |
| `/data/graphs/<sid>/<timestamp>/graph.obj` | one OTP build |
| `/data/graphs/<sid>/current` | **relative** symlink → `<timestamp>` |
| `/data/graphs/motis/<sid>/<timestamp>/` | one MOTIS import (`config.yml` + `tt.bin`) |
| `/data/generated/.reload-trigger` | sentinel; worker applies compose + nginx, then unlinks |
| `/data/generated/.max-mem-stopped` | crash-recovery list of stopped services |

Heap → cgroup cap derivation (`mem_limit_for_heap` = `heap_gb + max(4, heap_gb // 6)`):
`8g→12g`, `24g→28g`, `48g→56g`, `72g→84g`.

### Invariants & traps

- **A build must never fill the data disk.** On a full disk postgres and web stop, and the site with
  them (2026-10-01; 2026-11-23, a hung Europe import holding about 240 GB). `app/disk_guard.py`
  refuses a build without `BUILD_MIN_FREE_GB` free beyond the session's current build, and the
  cancel watcher (`_watch_for_cancel`, every 10 s) also asks `disk_guard.stop_reason` and kills
  the build container under that floor or past `BUILD_MAX_HOURS`, like a cancel; `tick()` writes
  the reason into the job's log. The import's own output reaches the job log only when it exits:
  a hung import shows nothing past `/motis import` in the log. A new kind of build container must
  carry `_build_container_name(job_id)`, or the watcher cannot stop it, and
  `disk_guard.DOCKER_RUN_LOG_ARGS`, or its log grows without limit.
- **`graphs/<sid>/current` must be a *relative* symlink.** The volume mounts at different paths
  in the worker (`/data/graphs`) and the serve container (`/var/otp/graph`). An absolute target
  resolves in one namespace only; the serve container dies with "graph.obj: No such file".
- **`MAX_CONCURRENT_REBUILDS` is inert.** `semaphores.rebuild` exists, is configurable in the
  admin UI, and is *never acquired anywhere in `app/`*. Build serialisation is structural: one
  worker process, one job per tick. Do not assume raising it parallelises builds.
- **Every build writes to the same `graphs/graph.obj`** before being moved into the timestamped
  dir. Two concurrent builds would clobber each other — another reason the single-job-per-tick
  rule is load-bearing, not stylistic.
- **A manual "Rebuild graph" click still waits out the debounce** (default 1800 s = 30 min from
  the job's `created_at`). Operators regularly conclude the worker is dead. Lower
  `REBUILD_DEBOUNCE_SECONDS` if you need a fast loop.
- **Enqueue coalesces silently.** `_enqueue_rebuild` returns without doing anything if a pending
  job for that session exists (it only upgrades it to max-memory when the session asks), and the
  debounce clock runs from the *first* enqueue, not the last. `max_memory` only ever upgrades on
  coalesce.
- **A refresh queues its rebuild with its first new file, and the worker waits for the refresh.**
  Never drop the `running_for` condition from `_next_pending_job` or from the claim: with a short
  debounce a build started mid-refresh read half the new files, and the next file queued a second
  job beside it (30 Oct, eu19, admin-guide §6.25). A refresh past its lease holds nothing back.
- **Orphan cleanup is OTP-only, by design.** The `docker ps` filter is `name=^viator-otp-`, and
  the expected-set is filtered to the `otp-` prefix so a MOTIS name can't mask a removed OTP
  session. Consequence: a deleted MOTIS session's `motis-<sid>` container is never torn down.
- **The MOTIS image is pinned once, in `app/engine_versions.py`**, and both the build containers
  (`worker.run_build_motis`) and the serve template read it from there. This trap was previously
  recorded here as a warning and then sprung anyway: the builder said `:latest` and the serve
  template said `${MOTIS_VERSION:-latest}` — an env var nothing ever set. Because Docker fetches
  `:latest` only when the image is absent locally, and the deploy recipe pulls `web`/`worker` only,
  production ran **v2.10.2 from 2026-05-30 until 2026-09-10**, three minor versions behind, with
  nothing recording the fact. Bump `MOTIS_VERSION` to upgrade; `VIATOR_MOTIS_VERSION` (`.env`,
  forwarded to `web` and `worker`) overrides it, and `VIATOR_MOTIS_BUILD_VERSION` overrides the
  build containers alone. **A version change makes every existing MOTIS graph unreadable**
  (`tt: binary version mismatch`, serve container crash-loops) until that session is rebuilt —
  this is what took eu19 down on 2026-10-01, when the #258 pin to 2.11.2 met a graph built by
  2.10.2, and 2.11.2's import of the 34.5 GB Europe PBF then died at "Load OSM / Ways" with
  92 GB free. Rolled back to 2.10.2 with the override. To try a candidate, set only the build
  version: a failed build leaves `current` alone, a successful one repoints it at a graph only the
  new version reads, so set `VIATOR_MOTIS_VERSION` to match straight after. Every MOTIS rebuild log now opens with the resolved image, which is
  informative only because the tag is pinned; the resolved digest is future work.
- **`otp_heap` is the *serve* heap; `otp_build_heap` is the *build* heap.** Confusable names.
  If `otp_heap` is unset the orchestrator derives ~⅓ of the build heap, floored at 4 g — this
  closed the trap where a 64 g build succeeded and the serve container crash-looped at a hidden
  4 g default.
- **The cgroup cap must move with the heap.** Bumping `otp_build_heap` while `OTP_BUILD_MEM_LIMIT`
  stayed stale guaranteed a kernel OOM-kill (signal 9) mid-OSM-parse — the JVM never reached its
  own `-Xmx`. The worker now injects a derived `OTP_BUILD_MEM_LIMIT` into the subprocess env.
- **Promotion is eventually consistent.** Between Promote and the worker's next pass through its
  loop (≤ `WORKER_TICK_SECONDS`, default 15, when the worker is idle; when a rebuild is running,
  the rest of that rebuild, including a MOTIS rebuild's wait of up to 30 min for the station
  build) the DB says `serving` but the container is not routable —
  and even then the JVM is still booting. Trust the `Grizzly server running.` log line, not the
  green badge.
- **A MOTIS rebuild can sit in `running` for up to 30 minutes before its build container
  exists**: it waits for the station module's build (`station_builds`). The worker runs one job
  at a time and `handle_reload_trigger()` runs in the same loop, so that wait delays every later
  rebuild **and the promotion of another session to `serving`** too. The bound is 30 minutes from
  the first `POST`, plus the few milliseconds of the worker's own job-log writes and cancel
  checks. The Sessions page pill says "Waiting for the station module build". The worker needs
  the same `STATION_MODULE_URL` / `STATION_MODULE_TOKEN` as `web`: a worker not recreated after
  a token rotation is refused (403) and builds without waiting, with a warning.
- **Before that wait, and before every OTP build, the worker sends the session's stop extracts**
  (`station_extract_upload`, at most 5 minutes, extracts already in the cache only: no extraction
  ever runs into a build). **A MOTIS rebuild can thus sit in `running` for up to about 35 minutes
  before its build container exists**: 5 minutes of upload, then up to 30 minutes of station-build
  wait.
  A failed upload never stops the graph; a cancel during it builds nothing. A feed key travels in
  the path of the two intake calls (the module's contract), so it shows in the httpx trace's URL;
  it is derived from VIATOR's own provider configuration and is no secret, but it is never written
  to the process log.
- **Anything in `running` at worker startup is orphaned by definition** — subprocess handles do
  not survive a container restart — so `_mark_orphaned_rebuild_jobs()` marks them `failed`.
  Without it, ghost "still building" rows block the session's next rebuild forever.
- **`retention.py`'s docstring says "Worker invocation"; it is wrong.** APScheduler runs
  `prune_once` at 03:00 UTC inside the **web** container (`main.py::_startup`), alongside the
  Trainline refresh. `VIATOR_DISABLE_CRONS` turns both off.
- **Changing `engine` on an existing session does not migrate its data.** OTP data lives at
  `graphs/<sid>/`, MOTIS at `graphs/motis/<sid>/`; each pruner only touches its own tree, and a
  flipped engine will render a serve container pointing at a path that was never built.

---

## 8. Master data (stations, aliases, NAP catalogues)

### Purpose

VIATOR's product is a comparison: the same query answered by several engines, side by side. That only works if two engines' answers can be recognised as describing *the same place*. They never say it the same way — OTP on Swiss data emits `SBB:8507000:0:7`, Swiss OJP `ch:1:sloid:7000:4:7`, SNCF `StopArea:OCE85010082`, ÖBB HAFAS `A=1@L=8503000`. Master data is the identity layer that collapses those into one thing.

Since MSMM step 3 **the station module is the reference for a station** (what a person sees and picks: names, positions, codes), and station edits are made only there. VIATOR's `master_stations` stays as the Trainline list: the fallback when the module does not answer, and the key of VIATOR's internal joins (the federated planner, the country check of sessions, `stations_xref`), which stay on Trainline's codes until code agreement is measured (issue #331).

Two halves. **A UIC-keyed registry of European stations** carrying every operator's private code for that station, plus a table of service-name equivalences (`TGV` ⇄ `TGV INOUI`) doing the same for train names. And **a registry of NAP endpoints** — a *NAP* (National Access Point) is the public catalogue each EU country must run listing where its operators publish timetables. That half is about where feeds come from: saved URLs plus, for NAPs needing an API key, an attached credential.

### Key modules

| Module | Role |
|---|---|
| `app/models/master.py` | `MasterStation` (UIC-keyed registry), `RouteAlias`, `MasterCarrier` (RICS dictionary), two `*_pending_drift` mirrors, `MasterStationEditArchive` (the station edits archived by MSMM step 3; read by nothing) |
| `app/master/trainline.py` | Bootstrap + refresh from the trainline-eu/stations CSV; the drift-protection upsert |
| `app/api/master/stations.py` | The Stations page's search (the typeahead's functions, `station_suggest.py`) and "refresh Trainline"; no list, no edit, no drift queue |
| `app/api/master/aliases.py` | Route-alias CRUD (list / create / delete — no update; delete and recreate) |
| `app/models/nap_catalogues.py` | `NapCatalogue` — one saved NAP endpoint, optionally with a credential |
| `app/master/nap_importer.py` | Fetch a NAP catalogue, filter it, emit provider entries for a session's config |
| `app/api/admin/nap_catalogues.py` | Platform-admin CRUD for saved NAP endpoints |

Consumers sit outside the cluster: `journey/signature.py` (fingerprinting), `api/journey.py` (`_stop_id_for`), `templates/journey.html` (typeahead), `api/admin/sessions.py` (the endpoint that drives the importer).

### How it works — the cross-reference

**UIC** is the pan-European station number maintained by the Union Internationale des Chemins de fer: seven digits, first two = country (85 CH, 87 FR, 80 DE, 81 AT). Every European railway already agrees on it — which is why it is the *primary key* of `master_stations` rather than a synthetic id. Around it hang the private codes:

- `uic8_sncf` — SNCF's 8-digit form (7-digit UIC + check digit). `signature.py` reduces both to the same first 7 digits; that is what lets a SNCF leg and an SBB leg of the *same* TGV Lyria train fingerprint identically.
- `trigramme_sncf` (SNCF's alphabetic code, `FRPNO` = Paris Nord, indexed), plus `db_code`, `trenitalia_code`, `renfe_code`, `atoc_code` — dedicated columns for the operators the admin table renders as fixed columns.
- `other_codes` (JSONB) — everything else: ÖBB, SBB (Trainline calls it `cff_id`), Entur, NTV/Italo, Trenord, Cercanías, Benerail, Westbahn, IATA. The reasoning is explicit: Trainline "tracks 14+ operator-specific IDs and grows over time… If every new operator needed an alembic migration the schema would never stabilise." Adding one is a line in `_OTHER_CODES_COL_MAP` plus a refresh.

**INSEE** (French commune code) and **RICS** (the UIC's *carrier* code — the railway undertaking, not the station) are not on `master_stations`. Both are columns of the per-session bridge table `stations_xref` (`app/models/runtime.py`), mapping one session's feed-specific `stop_id` → `uic`/`trigramme`/`insee`/`rics`. RICS also has its own dictionary, `master_carriers`, with a `legacy_codes` JSONB and a drift mirror.

### How it works — import and matching

Import is `trainline.py`, from the trainline-eu/stations CSV (ODbL, semicolon-delimited). Its docstring names the trap that bites first: the CSV has *two id spaces*. `uic` is official and becomes our PK; `id` is Trainline's own sequential integer; and `parent_station_id` points at the parent's **Trainline `id`, not its UIC**. `parse_csv` builds a `trainline_id → uic` map from the same file and returns parent links separately; `upsert_with_drift_protection` applies them in a **second pass after every row exists**, because inserting a child before its parent trips the self-referential FK.

**Drift protection** is the other half, **dormant since MSMM step 3**. A row with `source='manual'` is *never* overwritten by a refresh — the upstream row goes to `master_stations_pending_drift` with a `fields_differing` list (`_diff_fields` decomposes `other_codes` per key, `other_codes.obb`). The edit route and the drift queue that made and resolved such rows are gone; revision `20261010_1200_edit_archive` copied every `manual` row and every drift row into `master_stations_edit_archive`, *then* set the edited rows back to `source='trainline'` and deleted the drift rows, in one transaction, printing the count to the start log. The next import overwrites only the fields its CSV fills, so some edited values stay (see the trap below). No code can make a row `manual` any more; the branch and the drift table stay until the owner drops them. `docs/admin-guide.md` §11.1 gives the `psql` lines that read the archive. Refresh runs daily at 04:00 from the APScheduler cron in `main.py`, and on demand via `POST /api/master/stations/refresh-trainline`.

**Matching at query time** uses two mechanisms. *Typeahead*: `journey.html` fires `POST /api/stations/suggest` (the station module, else VIATOR's Trainline list, from 3 characters) and `/api/geocode?q=` in parallel; station rows win a lowercased-name collision because they carry a code, and coord-less rows are dropped. Picking one stashes its UIC in a hidden field, and `_stop_id_for(session, uic)` builds `<feedId>:<uic>` so OTP routes by stop rather than coordinate — bypassing the walk-graph snap that fails at border stations whose footpaths were stripped by rail-focused OSM filtering. *Fingerprinting*: `trip_signature` (within-session) resolves `stop_id → UIC` by DB lookup in `stations_xref`, falling back to lat/lon at 4 dp; `transit_fingerprint` (cross-engine) parses the UIC out of the stop-id string with a regex instead, because `stations_xref` has no rows for the synthetic OJP reference feed. `route_short_name` is canonicalised through `route_aliases` before hashing — that is what `RouteAlias` exists for.

### How it works — NAP catalogues and the importer

The catalogue table answers a complaint recorded in its docstring: the import modal was a free-text URL field, so anyone using the German Mobilithek or the Swiss/Italian NAPs had to look the URL up each time, "AND there was no place to attach an authentication credential — most non-public NAPs require an API key." A row names a NAP, holds its URL, pre-fills country/modes in the modal, and optionally references a `user_credentials` row. Catalogues are **platform-wide** (`require_platform_admin`) while the credential stays user-owned; the FK is `ON DELETE SET NULL`, so revoking a key leaves the catalogue standing and degrades the next fetch to anonymous — "surfaced as a clean 401 Unauthorized rather than a foreign-key error".

`nap_importer.py` does the bulk work, because building a France-wide session meant pasting ~50 URLs by hand and "those URLs change as publishers re-organise their open-data sites — the manual list goes stale fast." The pipeline:

1. `fetch_datasets(url, nap_auth=…)` — GET with a 5-minute in-process cache keyed `url#auth_type`, so authenticated and anonymous fetches of one URL never share an entry. Accepts both `[…]` and `{"data": […]}`.
2. Filters per dataset: `exclude_dataset_ids`, `include_dataset_ids` (the picker's checked subset), country, modes, publisher whitelist.
3. `classify_modes` — one compiled regex per mode over title + slug + tags. Short ambiguous keywords carry `\b` anchors after a real bug: substring matching made `"ave"` (Renfe AVE) hit inside `navette`, polluting rail-filtered previews with 36 shuttle datasets.
4. `select_resource` — GTFS first (most recently `updated` when several exist), then NeTEx whose `schema_name` says Nordic or EPIP. Bare NeTEx is assumed French-profile and **skipped**, because OTP 2.9 cannot read NeTEx-FR — but it is reported in `warnings`, so the operator learns the data exists and is archive-only.
5. `slug_to_provider_id` derives a short id (first all-caps token → `SNCF`), after writing the accented letters in ASCII (`ascii_letters`: NFD without its marks — not NFKD, which would also rewrite ™ or ½ — plus `_UNSPLIT_LETTERS` for ł, ø, đ, ß, æ, …; since 17 October, before which they were dropped: "Région Zzéland" gave `RGIONZZLAND`, now `REGIONZZELAND`). Only ids derived from then on change: a saved provider's id keys its stored file, fetch state, extracts and MSMM feed and is never derived again. `_dedupe` appends `-2`, `-3`… on collision, and `import_from_nap` returns `{providers, skipped, warnings}` while **persisting nothing** — the endpoint calls it once with `preview=true` for a confirmation table, then again to commit.

The NAP URL is operator-supplied and reaches network I/O, so `_validate_safe_http_url` runs at the entry point *and on every redirect hop*: non-http(s) schemes rejected, hostname resolved and checked against private/loopback/link-local/multicast/reserved ranges. Redirects are followed manually (cap 5) because httpx's automatic following "would happily chase a public URL into `http://localhost` or `http://169.254.169.254/` via a 302". DNS rebinding is a documented, accepted gap.

### Data shapes

`master_stations` (PK `uic`):

| Column | Notes |
|---|---|
| `uic` | text PK, 7–8 digits (`8503000` = Zürich HB) |
| `uic8_sncf` | SNCF 8-digit form (UIC + check digit) |
| `name` / `slug` / `country_iso` | `country_iso` 2 chars, indexed |
| `latitude` / `longitude` | nullable — coord-less rows are dropped by the typeahead |
| `parent_uic` | FK → self; station ↔ sub-stop hierarchy, set in pass 2 |
| `is_main_station` / `is_suggestable` | default FALSE / TRUE |
| `trigramme_sncf`, `db_code`, `trenitalia_code`, `renfe_code`, `atoc_code` | dedicated operator codes |
| `other_codes` / `name_translations` | JSONB: `{"obb": …, "sbb": …}` / `{"fr": …, "de": …}` |
| `source` | CHECK: `trainline` \| `sncf` \| `manual` \| `merits` \| `other`; no code writes `manual` since MSMM step 3 |

`master_stations_edit_archive` (PK `uic`, written once by revision `20261010_1200_edit_archive`, no FK): `station` JSONB (every column of the row as it stood), `drift_snapshot` JSONB / `drift_fields` text[] / `drift_detected_at` (the pending drift row, when there was one), `archived_at`. The downgrade writes each row back with its own archived `source` (`manual` for every edited row), recreates the drift rows and drops the table.

`nap_catalogues`: `id` UUID PK · `name` ≤80, **unique** (the picker must be unambiguous) · `url` ≤2048 · `default_country` ISO-2 · `default_modes` comma-joined subset of `{rail, urban, bus, bike}` · `credential_id` FK → `user_credentials`, nullable, `ON DELETE SET NULL` · `note` ≤280, never sent to the NAP.

Provider dict emitted by `make_provider_from_dataset`, destined for `session.config.sources.providers[]`:

```python
{"id": "SNCF", "label": "…", "country_iso": "FR",
 "timetable": {"format": "gtfs|netex_nordic|netex_epip", "url": "…"},
 "gtfs_rt": {"alerts_url": …, "trip_updates_url": …, "vehicle_positions_url": …},
 "_nap_dataset_id": "…"}   # bookkeeping — stripped before persisting
```

### Invariants & traps

- **UIC is the identity; everything else is a nickname.** Any new adapter must normalise to `UIC:<7 digits>`. Lose that and cross-engine matching degrades silently to coordinate matching — which reads as "the engines disagree".
- **Stations cannot be edited in VIATOR (MSMM step 3, decisions 53 and 55).** Corrections are made in the station module's reference screen. The edits made before were archived (`master_stations_edit_archive`) and their rows handed back to the import, **which does not reset them fully**: `parse_csv` skips empty cells and the upsert sets only the fields it read (`parent_uic` only when the CSV names a parent), so an edit that filled a field Trainline leaves empty (an operator code, a position, a parent) survives, marked `trainline`; and a row whose code Trainline has since dropped keeps all its edited values, because the import never deletes a row. The revision clears nothing (Trainline's values are unknown to it); the second `psql` line of `docs/admin-guide.md` §11.1 lists such rows with the fields still as edited. Do not reintroduce a write path that sets `manual`: the import would freeze that row again.
- **The Stations page must stay a search, not a list.** `POST /api/master/stations/search` gives at most 10 rows for 3 characters or more, with no paging and no total, through the module's per-person limits (the same counters as the typeahead); an empty module answer is `origin: "msmm"` and is never topped up with Trainline rows. A route that lists `master_stations` would undo decision 54.
- **`parent_station_id` in the CSV is a Trainline integer, not a UIC.** Rows without a UIC are skipped entirely, so a parent link can dangle and is dropped.
- **Pass 2 of the upsert deliberately carries `WHERE source != 'manual'`.** Remove it and a refresh silently rewrites operator-rebuilt parent relationships.
- **`stations_xref` is read but never written.** `trip_signature` looks up `(session_id, stop_id)` in it and `sessions.py` deletes its rows on session delete, but nothing in the repo populates it. In practice the within-session signature always falls back to lat/lon, and real cross-engine matching is done by `transit_fingerprint`'s regex parse. Do not assume the table has rows.
- **A VIATOR id is never a station code** (the station module's contract, phase 2). `station_module._station_row` keeps a module row whose `uic` is null only with a valid `viator_id` (`is_viator_id`: two capitals, a hyphen, five digits) and drops a `uic` of that form; `Coord.uic` (`app/api/journey.py`) reads a VIATOR id as no code, so such a station routes by coordinates and never enters `_stop_id_for`, the federated planner or the signatures (keyed by UIC, `app/journey/signature.py`); `stations_xref.uic` keeps its FK to `master_stations.uic`; the hubs keep the id in `station_id`, never `uic`. Whatever stores an id stores `station_module.current_id(row)` (`replaced_by` or `viator_id`), never `viator_id` alone, and keys the station by it: the row a lookup answers for an id is its anchor's, whose `uic` may differ from the code a search showed beside that id. A licence's texts are a third party's: read part by part in the client (`_licence`: a faulty tag is None, a faulty attribution text left out, unknown fields ignored, `unreadable` when a licence was given but nothing of it reads; Cc/Cs/Cf/Zl/Zp refused, as the module's `has_format_character`), put in pages as text only. Hub writes after a module call are guarded (`_guarded_write`: one UPDATE whose WHERE holds the code and id read before the call; `changed_meanwhile` otherwise). The typeahead (`/api/stations/suggest`) answers the five fields only (`TYPEAHEAD_FIELDS`); search, near and lookup share one 128 KiB cap.
- **The session country gate takes Trainline or the module** (D-R12 B; `app/country_gate.py`), on creation (`create_session`), on a save and on a bulk import, for the countries each adds (`_stored_countries`; the OSM coverage warning still reads every declared country): `_countries_without_stations` (Trainline rows) then `_unserved` with `station_module.countries()` (`GET /internal/v1/countries`, cached 60 s, never pauses), asked only for the gap; `None` (module off, paused, failing) leaves the Trainline gap as it is. The sync save calls `countries_blocking()` (its own loop in the worker thread), the async bulk import awaits `countries()`, `scripts/session_providers.py` does the same. **A country neither knows is accepted with a warning when the module is used** (`_new_countries`, `country_gate.new_country_warning`, in `X-Warnings` or the import's `warnings`): the module serves a country only after accepting a feed VIATOR sends once the provider is saved, so refusing the save was a deadlock (17 October, a first Estonian feed). Without the module it is the 409 as before. **The graph build builds and warns** (review of #369): `worker._note_country_warning` → `country_gate.unserved` after the extracts were sent and the station build waited for (the countries cache forgotten first, `countries_blocking(fresh=True)`), every declared country; an unserved one (or "not checked", the module not answering) writes `country_gate.build_warning` into the job's log at once and logs `rebuild.country_unserved`; the graph is built and the job ends `done`. A failure of the check changes nothing. The Sessions page's notice (`country_gate.page_notices`, from `pages.admin_sessions_page`) is computed at each load; the save's new-country warning is kept in it by `showCountryNotice`.
- **The journey typeahead and the Stations page share one search** (`station_suggest.query_or_422` and `find_stations`): the typeahead under `require_logged_in`, the page under `require_content_manager`. A change to the text rules or the fallback changes both.
- **VIATOR's text rule must never be looser than the module's.** `station_suggest.normalise_query` mirrors the module's (3–100 characters, and 3 once folded by `module_fold`, whose separators and length-changing letters copy MSMM `station_search`); a text it accepts and the module refuses gets a 422 from the module, which `find_stations` answers as VIATOR's own 422 (never the Trainline list). When the module changes its fold (a new revision of `station_fold`), change `MODULE_*` in `station_suggest` with it; `tests/unit/test_hub_uic.py::test_the_separators_mirror_the_modules` compares them with the module's source when `MSMM_STATION_SEARCH` names it. A stricter VIATOR rule is safe with an older module (decision 64 only made the module's fold shorter).
- **`MASTER_STATIONS_REFRESH_DAYS` is in `CONFIG_SCHEMA` and the admin config UI, but nothing reads it.** `main.py` claims the interval is "handled in `trainline.refresh()`"; that function has no such check — the 04:00 cron refreshes every day. Same for `MASTER_CARRIERS_REFRESH_DAYS`: `master_carriers` has no importer, API or UI today, only the model.
- **`trigramme_sncf` is populated from Trainline's `sncf_id`** (`FRPNO`), not `sncf_tvs_id` (the actual 3-letter TVS trigramme, present in the CSV but unmapped). The column name over-promises.
- **`_normalise_country` accepts only a 2-character *alphabetic* value** from `covered_area[].insee`. Numeric INSEE codes (`75`, `75056`) yield `None` and the dataset falls back to the caller's `country`. It is fishing for an ISO-2 code, not parsing INSEE.
- **Mode classification is deliberately permissive** — false positives are untickable by the operator, false negatives are missing data. Tightening the keyword lists trades in the wrong direction. Any *short, ambiguous* keyword you add must also go in `_AMBIGUOUS_SHORT_KEYWORDS`, or it is matched as a bare substring: the exact shape of the `ave`/`navette` bug.
- **`_nap_dataset_id` must be stripped before persisting** (the commit path filters every `_`-prefixed key), or NAP bookkeeping leaks into `session.config`.
- **The redirect loop in the NAP fetch must stay manual.** Setting `follow_redirects=True` silently removes per-hop SSRF re-validation.
- **A catalogue's credential is not ownership-checked** — a platform admin may attach another user's credential, by design.

---

## 9. Platform: auth, config, security, observability

### Purpose

This cluster is everything that is *not* about trains. It answers four questions that any
multi-operator web application has to answer: **who are you** (auth), **what are you allowed to
touch** (roles), **how do I change behaviour without a redeploy** (DB-managed config), and
**what happened on this box last Tuesday** (audit, logs, metrics, traces).

The design constraint that shapes all of it: VIATOR is a *demonstrator running on one VPS*, driven
by a handful of operators, not a public product. So the machinery is deliberately modest —
JWT in a cookie, three roles, a key-value config table, one Postgres audit table — but the
seams are drawn where a real product would draw them, so nothing has to be unpicked later.

### Key modules

| Module | Responsibility |
|---|---|
| `app/main.py` | FastAPI app construction; middleware order; router wiring; the `_startup` hook (concurrency gates, orchestrator regenerate, orphaned-run cleanup, APScheduler crons); legacy `/` + `/upload` |
| `app/security.py` | `CurrentUser`, JWT extraction/decode, the three `require_*` role gates, `client_ip()`, and the legacy HTTP-basic `authed` / `authed_or_none` |
| `app/auth/tokens.py` | Mint/verify session JWTs; mint magic-link tokens (raw emailed, **sha256 hash** stored) |
| `app/auth/passwords.py` | bcrypt 12 rounds; NIST 800-63B policy = minimum length 12, no composition rules |
| `app/auth/email.py` | SMTP delivery via `aiosmtplib`, config read live from `platform_config`; logs the magic link instead of sending when `SMTP_HOST` is empty |
| `app/auth/grafana_role_map.py` | VIATOR role → Grafana `Admin`/`Editor`/`Viewer`; unknown → `Viewer` |
| `app/config_schema.py` | `CONFIG_SCHEMA` — the single source of truth for which runtime keys exist, their types, bounds, and which are secret |
| `app/config_service.py` | Read path (30 s per-process cache), write path (validate → persist → audit → invalidate → hot-swap concurrency gates) |
| `app/credentials.py` | HKDF key derivation from `JWT_SECRET`, AES-256-GCM encrypt/decrypt, and the httpx auth-injection helper — all in one file on purpose |
| `app/audit.py` | 20-line append helper. Deliberately boring; callers shape the metadata and own the commit |
| `app/db.py` | SQLAlchemy engine + `SessionLocal` + the `get_db` FastAPI dependency. Schema is Alembic's, never `create_all()` |
| `app/logging_config.py` | structlog + stdlib unified into one JSON renderer chain, every string through `app/url_redaction.py` |
| `app/middleware/request_id.py` | Binds a `request_id` contextvar per request; echoes `X-Request-ID` |
| `app/metrics.py` | Prometheus HTTP middleware, four DB-derived gauges, the federated planner's tries counter, `/metrics` |
| `app/tracing.py` | OpenTelemetry SDK + OTLP→Tempo exporter (behind `RedactingSpanExporter`) + auto-instrumentation (FastAPI, SQLAlchemy, httpx, logging) |
| `app/url_redaction.py` | The one rule for URLs in logs and spans: query values outside an allow-list and token path segments become `REDACTED` |
| `app/rate_limit.py` | slowapi `Limiter` with **no default limits**, keyed by client address (`client_key`); routes opt in; `count_login_attempt` keeps sign-in's two counters |

### How it works

**Roles.** Three, stored as a string on `users.role` with a CHECK constraint, and baked into the
JWT at login. `security._require_role(*allowed)` builds a FastAPI dependency; three are exported:

| Gate | Accepts | Guards (verified by grep) |
|---|---|---|
| `require_logged_in` | all three roles | `/api/journey/*`, `/api/geocode`, `/api/credentials/*` |
| `require_content_manager` | `platform_admin`, `content_manager` | master stations + aliases; on sessions: source refresh, provider refresh/status, rebuild trigger, osm-countries |
| `require_platform_admin` | `platform_admin` only | all of `/api/admin/*` (config, users, sessions CRUD, NAP catalogues, network-coverage, replay), plus `/api/reports/*`, and on sessions: create, patch, delete, archive, **promote** |

The split inside `app/api/admin/sessions.py` is the interesting one: a content manager may *feed and
rebuild* a session, but only a platform admin may *create, delete, or promote to serving*. Promotion
is the act that changes what every search returns, so it sits at the top gate.

Auth flow itself is covered in the system overview (flow d). What matters here: the token is
self-contained. `_decode_to_user` verifies the signature and reads `sub`/`email`/`role` from the
claims and does **no database lookup**. That makes protected requests cheap and makes
`/api/auth/proxy-validate` viable at nginx `auth_request` frequency — but see the traps.

**DB-managed configuration.** `CONFIG_SCHEMA` is a plain dict of `key → {type, default, min, max,
choices, sensitive}`. `platform_config` is a key/value table (`key`, `value` as text, `updated_at`,
`updated_by`). Nothing is typed in SQL — `config_schema.coerce()` does all validation in Python,
and `_load_from_db` iterates *the schema*, not the table, falling back to `default_for(key)` for
any key with no row. So an empty table is a fully valid, fully defaulted configuration, and a
stale row for a deleted key is silently ignored.

The read path is a per-process dict cache with a 30 s TTL (`_refresh_after_seconds`). The write
path — `apply_patch` — validates every field first and collects *all* errors before raising, so a
bad PATCH returns one 400 listing every problem rather than one at a time. It then persists only
keys whose value actually changed, writes one `config.update` audit row per change, `flush()`es
(the route commits), invalidates the cache, and calls
`concurrency.semaphores.reload_from_config(...)` so `MAX_CONCURRENT_JOURNEYS` and friends take
effect on the next request without a restart.

The reason this table exists is written into the schema comments: sixteen `COVERAGE_*` knobs (two since #392 for the coverage executor), the
OTP query-depth pair, the OJP/HAFAS reference toggles, the worker's debounce and tick, registration
policy, and four retention windows are all things an operator wants to tune *while a demo is
running*. Setting `COVERAGE_PAIR_PARALLELISM` from 5 to 2 because MOTIS is thrashing should not
require a container rebuild. The dividing line against `app/settings.py` is stated there
explicitly: "Anything that needs to change without redeploying belongs in `platform_config`.
Anything that's an infrastructure invariant (DB URL, JWT secret, paths) belongs here."

**Sensitive fields.** `SMTP_PASS` and `OJP_API_TOKEN` are `type: "secret"`. `as_response()`
replaces any non-empty sensitive value with `MASK_SENTINEL = "********"`, and `apply_patch` treats
an incoming `"********"` on a sensitive field as *no change*. That makes the admin form round-trip
safe: read the whole config, edit one number, PATCH it all back, and the secrets you never saw are
left alone. Audit metadata for a sensitive key records `"********"` on both sides — the old and new
values never reach `audit_events`.

**The credential store.** Distinct from platform config, and for a different job: many NAP feeds
(SNCF GTFS-RT, SBB, Italian regionals) need an API key, and VIATOR's refresh path went out
unauthenticated until v0.1.10. `user_credentials` rows are **user-owned, not session-owned** —
a content manager with one SNCF key should not re-enter it per session — and sessions reference
them **by UUID, not by name**, so renaming a credential doesn't break anything.

`app/credentials.py` keeps three concerns in one file deliberately, and says why: "If decryption
fails, the http call must not silently proceed with no auth header (which would leak that the
credential *existed* via the response status)."

| `auth_type` | Plaintext shape | What `apply_to_request` produces |
|---|---|---|
| `bearer` | the token, no prefix | header `Authorization: Bearer <token>` |
| `basic` | `"user:pass"` | header `Authorization: Basic <b64>` |
| `header` | the value | header `<param_name>: <value>` |
| `query` | the value | URL with `?…&<param_name>=<value>` (existing params preserved; a same-named one is replaced) |
| `none` | — | no row is created; call sites skip the helper |

Threat model, quoted from the module because it is unusually honest about its limits. Protects
against: a leaked Postgres backup, a DBA reading rows, read-only replica access. Does **not**
protect against: anyone with shell access to the web container (they can read `JWT_SECRET` from
env), a compromised code path, or a supply-chain attack on `cryptography`. It is at-rest
protection with no in-process isolation — "same as how Django/Rails store encrypted fields".
Plaintext is never returned by any API; rotating a secret means re-typing it.

**Observability.** Three layers, described in `tracing.py` as answering three different questions.
*Logs* (structlog → JSON on stdout → promtail → Loki): stdlib and structlog share one renderer chain,
so uvicorn, SQLAlchemy and APScheduler emit the same shape without per-module migration, and
`merge_contextvars` pulls the `request_id` into every line. *Metrics* (`/metrics`, scraped by
Prometheus): request count + latency histogram labelled by the **route template** (`/api/sessions/{sid}`,
not the rendered URL) so path parameters can't explode label cardinality, plus a custom collector
running four `COUNT(*)` gauges at scrape time (rebuild queue depth, serving sessions, lifetime and
failed rebuilds) with a bare `except` so a DB hiccup can't take the whole endpoint down, plus
`viator_federated_planner_tries_total` (how each federated try that reaches a decision ended, fixed
reason words only).
*Traces* (OTLP gRPC → Tempo): auto-instrumentation only — there is not a single manual
`start_span` in `app/`. Every span leaves through `RedactingSpanExporter`, which redacts URL query
values, token paths and header attributes (see the traps below). `LoggingInstrumentor` injects `otelTraceID` into log records, and Grafana's
Loki datasource turns that into a click-through to the trace. Sampling is 100%, which is only
defensible at demonstrator RPM.

### Data shapes

`CONFIG_SCHEMA` entry (`FieldSpec`, all keys optional):

```python
{"type": "str"|"int"|"bool"|"secret", "default": Any,
 "min": int, "max": int, "choices": list[str], "sensitive": bool}
```

`audit_events` — one row per state-changing call, written by `audit.record(...)`:

| Column | Type | Note |
|---|---|---|
| `ts` | timestamptz | indexed; also `(actor_user_id, ts)` |
| `actor_user_id` | uuid FK users | NULL for anonymous/system events |
| `actor_ip` | `inet` NULL | NULL when `client_ip()` couldn't parse an IP |
| `action` | text | dotted: `login.success`, `config.update`, `concurrency.rejected.upload` |
| `target_kind` / `target_id` | text | e.g. `platform_config` / `COVERAGE_SLOT_COUNT` |
| `metadata` | jsonb | mapped as `metadata_` in Python (`metadata` is reserved by SQLAlchemy) |

Rate limits, each counted per client address (the address nginx saw, `security.client_ip`). On `/api/auth/*`:
`register-request` 5/hour, `register-confirm` 10/hour, `password-reset-request` 5/hour,
`password-reset-confirm` 10/hour, `bootstrap-platform-user` 3/hour, and `login` with two counters kept by
`rate_limit.count_login_attempt` instead of a decorator: 10/15minute per address and account, 20/15minute per
address. On the public share routes (`/share/coverage/…`): 60 and 120 per minute.

### Invariants & traps

- **The JWT is the whole authorization decision. There is no revocation.** No DB lookup happens on
  a protected request. Demoting a user's role, or setting `is_active=false`, blocks the *next login*
  but leaves any already-issued token valid for the rest of its 12 h TTL. Logout deletes the cookie;
  a captured `Authorization: Bearer` token is unaffected. If you need immediate revocation, that is
  new machinery, not a config change.
- **Rotating `JWT_SECRET` destroys two things, not one.** Every session is invalidated *and* every
  stored credential becomes undecryptable — the AES key is HKDF-derived from the same secret, and
  there is no backup key. The documented recovery is: delete the affected credentials and have users
  re-enter them. Never change `_HKDF_SALT` or `_HKDF_INFO` for the same reason.
- **The client's address is nginx's `X-Real-IP`, and nothing else.** `security.client_ip()` (the `actor_ip` of
  audit rows) and `rate_limit.client_key` (every limiter counter) read the header nginx writes from
  `$remote_addr`, and fall back on the connection's own address for a call made inside the Docker network.
  Neither reads `X-Forwarded-For`, a list the client can start with any value; nginx sends
  `X-Forwarded-For $remote_addr` too, not `$proxy_add_x_forwarded_for`. uvicorn's `--proxy-headers` and
  `--forwarded-allow-ips` play no part (`request.client.host` stays nginx's container address). This holds
  because web publishes no port; a container of the Docker network can still call web with any `X-Real-IP`,
  and those are trusted. Three ways to break it: a new nginx `location` that reaches web without
  `proxy_set_header X-Real-IP $remote_addr;` (the client's own header then passes through); a published port
  on web; a proxy or CDN in front of nginx, which gives every client that proxy's address. For the last one,
  use nginx's realip module (`set_real_ip_from <that proxy>;` + `real_ip_header`) so that `$remote_addr` is
  the client again: never read `X-Forwarded-For` in the application.
- **One counter per address is only as good as the address.** People behind one address (an office, a mobile
  operator's gateway) share the counters of the decorated routes. If nginx's access log starts every line with
  an address of the Docker network instead of the client's, every such client is one client again (Docker's
  userland proxy does that to IPv6 connections when the Docker network has no IPv6): check the log after a
  deploy (admin-guide §5.5). An IPv6 client is counted by its full address, not by its /64. The counters live
  in web's memory: a restart of web clears them.
- **Sign-in's limit is not a decorator.** `grep limiter.limit` does not find it: `login` calls
  `rate_limit.count_login_attempt`, which keeps two counters, per address and account (10/15minute) and per
  address (20/15minute). None is per account alone, or attempts made from elsewhere would lock an account's
  owner out; and the address's counter is read first but counted last, so that an account that keeps failing
  does not use up the allowance of the other people behind the same address. Keep that order.
- **The config cache is per-process, so the worker lags the web UI by up to 30 s.** `invalidate_cache()`
  only clears the calling process's dict; the worker container picks up a changed
  `REBUILD_DEBOUNCE_SECONDS` on its own TTL refresh. And `apply_patch` only `flush()`es — the route
  is responsible for the `db.commit()`.
- **Hand-editing `platform_config` in psql bypasses all validation.** `_load_from_db` calls `coerce()`
  on every stored value; an out-of-bounds or malformed row makes `get_all()` raise, which breaks every
  request that reads config. The psql fallback documented in `CLAUDE.md` is real, but insert values you
  know satisfy the schema's `min`/`max`/`choices`.
- **You cannot set a secret to the literal string `********`** — it is the no-change sentinel.
- **Coverage runs freeze their config.** `execute_run` reads `CoverageConfig` once, freezes it on the
  row (`execution_snapshot`) and holds it for the run's lifetime, resumes included; changing a
  `COVERAGE_*` knob mid-run does nothing.
- **Insecure `settings.py` defaults must be overridden in `.env`.** `jwt_cookie_secure=False` (the
  session cookie will be sent over plaintext until this is `True` behind TLS). `admin_user` and
  `admin_password` default to empty, which leaves the legacy surface off. `jwt_secret` is the one
  default web no longer serves with: `_startup` stops on a published placeholder (the default, the line
  of `.env.example`) and on a secret under 32 bytes (`settings.jwt_secret_problem`). The worker does not
  check it; it only derives the credential key from it.
- **A session's id and settings are checked twice, on purpose.** They are written into the compose
  fragment the worker applies and into nginx `location`s. The API checks them when a session is created
  and when it is saved (`session_config.is_session_id`, `validate_settings`), and the orchestrator
  checks again what it renders: a row with an id that is not a slug, or an unknown category, is left
  out and logged; a serve heap that is not a JVM size is replaced by the default. Add a new setting
  that reaches a fragment to `validate_settings`, and render it through a check of its own.
- **The Phase-1 basic-auth surface is still in the code** on `/` and `/upload`, and is live only when
  `ADMIN_USER` and `ADMIN_PASSWORD` are both set. Setting `ADMIN_USER` empty puts the deployment in
  "Phase-2 mode": `authed_or_none` returns `None` and `/` redirects to `/login` instead of firing the
  browser's native basic-auth popup, and `/upload` answers 401 to everything. `ADMIN_USER` set with
  `ADMIN_PASSWORD` empty is a misconfiguration: both routes refuse, and `main.py` logs
  `legacy_basic_auth.locked` at boot.
- **Bootstrap closes itself.** `POST /api/auth/bootstrap-platform-user` 403s permanently once any
  `platform_admin` row exists, so a forgotten `BOOTSTRAP_TOKEN` in `.env` is untidy, not an open door.
- **Middleware ordering: verify before you rely on the comment.** Starlette's `add_middleware` inserts
  at position 0, so *last added is outermost*. `setup_metrics(app)` runs after
  `add_middleware(RequestIdMiddleware)`, which places `PrometheusHttpMiddleware` **outside** the
  request-id contextvar binding — the inverse of what the comment in `main.py` claims. No practical
  impact today (the metrics middleware doesn't log, and its labels come from `request.scope`), but the
  comment will mislead you.
- **Two tracing docstrings are stale.** `setup_tracing` says "call from `app.main._startup`" and
  `instrument_sqlalchemy_engine` says "called from `app.db`"; both are in fact called at
  `app/main.py` module scope, which is the correct place — the instrumentations must wrap the app and
  engine objects before either handles work.
- **`/metrics`, `/healthz*` and `/static/*` are excluded from HTTP metrics and from traces**
  (`_EXCLUDED_HANDLER_PATTERNS`, `excluded_urls`), along with `/api/auth/proxy-validate` (a pattern, so
  `/api/auth/proxy-validate-admin` too; traces only, both are counted in the HTTP metrics). Unmatched
  URLs are bucketed as `<unmatched>` so probe traffic can't create a label per garbage path.
- **Tracing is off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set.** Every tracing entry point
  short-circuits on the empty env var, which is what keeps the test suite from dialling `tempo:4317`.
- **Inbound `X-Request-ID` is only honoured if it matches `[A-Za-z0-9_-]{1,64}`**, otherwise a fresh
  UUID4 is minted — this is log-injection defence, not cosmetics.
- **No query string and no token path in logs or spans (#339 and its follow-up).** One rule,
  `app/url_redaction.py` (`redact_url`, `redact_text`): every query value becomes `REDACTED`; on a
  request target VIATOR *received* (no scheme, no host) the allow-list `SAFE_QUERY_KEYS` (paging,
  dates, ids) keeps its values, on an absolute (outbound) URL nothing does, and
  `credentials.validate_param_name` refuses those names for a query credential. An encoded `%3F`
  starts a query, matrix parameter values are redacted, and the segment after `/confirm/`,
  `/reset/`, `/share/coverage/` (`TOKEN_PATH_PREFIXES`) becomes `REDACTED` unless it is a route
  template (`{token}`). It is applied by the uvicorn access filter (`RedactAccessLogTarget`), by the
  structlog processor `redact_urls` (every string of every web log line, tracebacks included), by
  the worker's `RedactingFormatter`, and by `RedactingSpanExporter`, which exports a redacted copy
  of every span (FastAPI inbound, httpx outbound, SQLAlchemy) — a span whose redaction fails is
  exported stripped, never raw. nginx mirrors it with the `viator_redacted` log format (the path
  the client sent, from `$request_uri` cut at `?`, so session ids survive the fragments' `rewrite`;
  a `?REDACTED` marker; no referer) and keeps its error log at `crit`, because an nginx error line
  quotes the raw request line and the referrer. `httpx`/`httpcore` stay at WARNING (#339). Traps:
  **never add a secret-bearing or typed parameter to `SAFE_QUERY_KEYS`** (tests check the list
  against the OpenAPI schema and a deny-list); a new route with a token in its **path** needs its
  prefix in `TOKEN_PATH_PREFIXES` *and* in the three nginx maps (a test fails otherwise); the
  free-text patterns must keep starting only at a boundary and stay possessive — a pattern that
  can start anywhere is quadratic, and the access line of a hostile 8k path then stalls the event
  loop (tests time 100k-character inputs); `nginx -s reload` does not load an edited
  `nginx.conf` (single-file bind mount: restart the container, as the deploy script does); do not
  lower nginx's `error_log` below `crit` for good, nor httpx to INFO; do not set
  `OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_*` expecting header values in Tempo — the exporter
  replaces them whole.
- **Worker-side metrics do not exist.** `/metrics` is served by the web container only; build-duration
  histograms from the worker are explicitly out of scope (they'd need multiprocess metric storage).

---

## 10. Persistent data model (app/models/)

### Purpose

Everything VIATOR remembers between requests lives in one Postgres database, described by 13
SQLAlchemy modules under `app/models/` that together declare **24 tables**. This is the reference
chapter: it names every table, its columns, and — most importantly — how a *coverage matrix cell*
walks back to the individual train itineraries behind it.

Two design commitments shape the whole schema:

1. **The evidence is kept, not just the verdict.** A journey search stores the raw engine response,
   every itinerary returned, and which compiled graph answered — because the product is a
   *comparison*, and a comparison you can't re-inspect six weeks later is worthless.
2. **History outlives its referents.** Sessions get deleted, hubs get retired, graphs get pruned.
   Almost every backward link is either nullable with `ON DELETE SET NULL` or deliberately *not*
   foreign-keyed, so deleting today's config never erases last month's measurements.

### Key modules

| Module | Tables | What it is for |
|---|---|---|
| `base.py` | — | `Base` (SQLAlchemy 2.0 `DeclarativeBase`) + `TimestampMixin`; the Alembic constraint-naming convention |
| `identity.py` | `users`, `verification_tokens`, `password_reset_tokens` | Accounts, magic-link email confirmation, password reset |
| `sessions.py` | `sessions` | One isolated timetable world per row (slug PK) |
| `ingestion.py` | `uploads`, `rebuild_jobs` | Feed files that arrived; graph builds queued for the worker |
| `graph.py` | `graph_snapshots` | Every successful build, as a citable anchor |
| `search.py` | `journey_searches`, `journey_search_executions`, `journey_trips` | The three-level record of one search |
| `network_coverage.py` | `network_coverage_runs`, `network_coverage_results`, `network_coverage_hubs` | The N×N matrix: run, cell, and the axis stations |
| `master.py` | `master_stations`, `route_aliases`, `master_carriers`, + 2 `*_pending_drift` mirrors | The UIC station registry and its upstream-drift inbox |
| `runtime.py` | `stations_xref`, `mct_overrides`, `source_refresh_progress` | Per-session bridge from a feed's stop IDs to UIC; minimum connection times; the progress of the latest provider and OSM refresh (issue #359) |
| `credentials.py` | `user_credentials` | AES-256-GCM encrypted API keys for authenticated feeds |
| `nap_catalogues.py` | `nap_catalogues` | Saved National Access Point endpoints |
| `config.py` | `platform_config` | Runtime-tunable key/value knobs |
| `audit.py` | `audit_events` | One row per state-changing request |

`models/__init__.py` side-effect-imports every submodule so `Base.metadata` carries the full schema
— Alembic autogenerate depends on that.

### How it works — the three-level search record

This is the part newcomers get wrong. **Trips are not attached to a search.** They hang two levels
down:

```
journey_searches          one row per user request        (id, ts, origin/dest, requested_time)
  └─ journey_search_executions   one row per (search × session)   (session_id, graph_snapshot_id, raw_response)
       └─ journey_trips          one row per itinerary that session returned  (journey JSONB, trip_signature)
```

`app/journey/recorder.py` writes all three: `begin_search()` → `record_execution()` (once per
session, which also inserts that session's `JourneyTrip` rows) → `finish_search()`. Both cascades
are `ON DELETE CASCADE`, so deleting a search takes its executions and trips with it.

The consequence: *the same real journey found by three sessions is three `journey_trips` rows*, one
per execution. They are only collapsed into one card at read time, by equal `trip_signature` — a
`sha256[:16]` hash computed in `app/journey/signature.py` from UIC-normalised stops, alias-canonical
route names, and minute-rounded times.

**How a coverage cell reaches its trips.** `network_coverage_results.journey_search_id` is a
nullable FK to `journey_searches.id`. That single link is why the matrix's click-cell drilldown can
reuse the live journey trip-card UI unchanged — the model docstring puts it plainly: the link
*"reuses the existing journey_searches / journey_trips infrastructure — no duplication."* So the
full path is:

`network_coverage_runs` → `network_coverage_results` (the cell) → `journey_searches` →
`journey_search_executions` → `journey_trips`.

A coverage-run search is written with `endpoint='plan'` (single-session mode) or `'fanout'` (fanout
mode) — **never** `'network-coverage'`. v0.1.27 shipped the latter and it silently violated the
`endpoint_valid` CHECK; every INSERT rolled back, leaving `journey_search_id` NULL on every cell and
the modal permanently reporting "No linked journey-search row". Nothing analytical was lost by
flattening onto the existing vocabulary — the coverage-vs-live distinction is carried by the FK
direction, not by the label.

```mermaid
erDiagram
    users ||--o{ sessions : "created_by"
    users ||--o{ user_credentials : owns
    users ||--o{ journey_searches : "user_id (nullable)"
    users ||--o{ network_coverage_runs : "actor_user_id"
    users ||--o{ audit_events : "actor_user_id"
    user_credentials ||--o{ nap_catalogues : "SET NULL"

    sessions ||--o{ uploads : receives
    sessions ||--o{ rebuild_jobs : queues
    sessions ||--o{ graph_snapshots : produces
    sessions ||--o{ stations_xref : "stop_id to uic"
    sessions ||--o{ mct_overrides : tunes
    sessions ||--o{ journey_search_executions : answers
    sessions |o--o{ network_coverage_runs : "SET NULL"
    rebuild_jobs |o--o{ graph_snapshots : "built by"

    journey_searches ||--o{ journey_search_executions : "CASCADE"
    journey_search_executions ||--o{ journey_trips : "CASCADE"
    journey_searches |o--o{ journey_searches : "replay_of"
    graph_snapshots |o--o{ journey_search_executions : "graph used"

    network_coverage_runs ||--o{ network_coverage_results : "CASCADE"
    network_coverage_results }o--o| journey_searches : "journey_search_id SET NULL"
    network_coverage_hubs }o..o{ network_coverage_results : "slug only, NO FK"

    master_stations |o--o{ master_stations : "parent_uic"
    master_stations ||--o{ master_stations_pending_drift : drifts
    master_stations |o--o{ stations_xref : "uic"
    master_carriers ||--o{ master_carriers_pending_drift : drifts
```

### Data shapes

#### `sessions` — one isolated timetable world

| Column | Type | Meaning |
|---|---|---|
| `id` | `String` PK | Slug, e.g. `eu19`, `nap-ch-rail` |
| `name` | `String` | Human label |
| `category` | `String` | CHECK: `NAP` \| `MERITS` \| `MANUAL` \| `EXPERIMENTAL` |
| `state` | `String` | CHECK: `created` → `configured` → `populated` → `graph_built` → `serving` → `archived` → `deleted` |
| `engine` | `String` | CHECK: `otp` \| `motis`; server_default `'otp'` so legacy rows backfill |
| `config` | `JSONB` | Free-form: `sources.providers[]`, `osm_scope`, `otp_timezone`, `otp_build_heap`… **No DB validation** |
| `include_in_fanout` | `Boolean` | Participates in a broadcast search |
| `created_by` | `UUID` FK→`users.id` | NOT NULL |
| `archived_at`, `created_at` | `timestamptz` | |

Partial index `ix_sessions_fanout` covers `WHERE state='serving' AND include_in_fanout` — the exact
predicate `_select_fanout_sessions` uses.

#### `journey_searches` — the request

| Column | Type | Meaning |
|---|---|---|
| `id` | `UUID` PK | `gen_random_uuid()` |
| `ts` | `timestamptz` | When asked |
| `user_id` | `UUID` FK→`users.id`, nullable | NULL for background/coverage searches |
| `ip` | `INET` | Nullable — `security.client_ip` returns `None` rather than crash the insert |
| `endpoint` | `String` | CHECK: `plan` \| `compare` \| `fanout` |
| `origin_lat/lon`, `dest_lat/lon` | `Float` NOT NULL | |
| `origin_label`, `dest_label` | `String` | |
| `requested_time_kind` | `String` | CHECK: `depart_at` \| `arrive_by` |
| `requested_time` | `timestamptz` | |
| `modes` | `String` | e.g. `TRANSIT,WALK` |
| `total_response_ms`, `total_trips_unique` | `Integer` | Filled by `finish_search()` |
| `status` | `String` | CHECK: `ok` \| `partial` \| `no_route` \| `error` \| `timeout` |
| `replay_of_search_id` | `UUID` self-FK | Set by the replay admin feature |

#### `journey_search_executions` — one (search × session)

| Column | Type | Meaning |
|---|---|---|
| `id` | `UUID` PK | |
| `search_id` | `UUID` FK→`journey_searches.id` **CASCADE** | |
| `session_id` | `String` FK→`sessions.id` | Which timetable world answered |
| `graph_snapshot_id` | `UUID` FK→`graph_snapshots.id`, **nullable** | Exactly which compiled graph replied; NULL when no snapshot row exists (coverage runs always pass `None`) |
| `status` | `String` | CHECK: `ok` \| `no_route` \| `error` \| `timeout` |
| `num_itineraries` | `Integer` | |
| `response_ms` | `Integer` | |
| `raw_response` | `JSONB` | The engine's untouched reply — nulled after `JOURNEY_RAW_RESPONSE_RETENTION_DAYS` (default 30) |
| `error_message` | `String` | Set when the engine refused the date (#338): `date outside the loaded timetable`, plus the window MOTIS named; NULL otherwise |

#### `journey_trips` — one itinerary

| Column | Type | Meaning |
|---|---|---|
| `id` | `UUID` PK | |
| `execution_id` | `UUID` FK→`journey_search_executions.id` **CASCADE** | |
| `trip_signature` | `String(16)` | `sha256[:16]` **within-feed** identity hash (DB-backed, walks included); indexed. Not `transit_fingerprint` — see §4 |
| `rank_in_response` | `Integer` | Position in the engine's own ordering |
| `duration_seconds`, `num_transfers` | `Integer` | |
| `departure_at`, `arrival_at` | `timestamptz` | |
| `modes` | `String` | Upper-case, e.g. `RAIL,WALK` |
| `journey` | `JSONB` NOT NULL | The canonical journey, `CanonicalJourney.model_dump(mode="json")` (#303 PR 4a; `legs`, today's leg dicts, before it) — the actual payload; the columns above are written from it |
| `fare` | `JSONB` | Nullable |

#### `network_coverage_runs` — one "Run" click

| Column | Type | Meaning |
|---|---|---|
| `id` | `UUID` PK | |
| `actor_user_id` | `UUID` FK→`users.id` | Who pressed Run |
| `session_id` | `String` FK→`sessions.id` **SET NULL** | NULL after the session is deleted; history survives |
| `session_label` | `String` NOT NULL | Frozen display name; the literal `"fanout"` for fanout runs |
| `mode` | `String(16)` | CHECK: `single_session` \| `fanout` |
| `depart_at` | `timestamptz` | |
| `hub_set` | `String` | Hub-set identifier, default `'fr-major-23'` |
| `direction` | `String` | `both` (A→B and B→A) \| `single` |
| `started_at`, `finished_at` | `timestamptz` | |
| `status` | `String` | `pending` → `running` → (`completed` \| `failed` \| `cancelled`) |
| `total_pairs`, `completed_pairs`, `ok_pairs`, `no_route_pairs`, `error_pairs` | `Integer` | Denormalised progress counters for the live bar |
| `summary` | `JSONB` | Post-run catch-all |
| `countries` | `JSONB` (list of ISO-3166-1 alpha-2), nullable | Axis filter; NULL = all active hubs |
| `verify_externally` | `Boolean` | Opt-in to the ÖBB sweep in phase 3 |
| `verify_total`, `verify_done`, `verify_done_at_start` | `Integer`, nullable | The ÖBB sweep's progress: cells asked about, cells with a saved answer, those already saved when the current attempt started; NULL until the sweep starts (`verify_progress.SweepWriter`) |
| `verify_started_at`, `verify_progress_at` | `timestamptz`, nullable | The database's clock at the current sweep attempt's start and at its last write; the page's "time left" is the attempt's pace between them |
| `window_start_local`, `window_end_local` | `Time`, nullable | Origin-local day window; `"24:00"` is stored as `00:00` |
| `window_timezone` | `String(64)` | IANA name; NULL → `COVERAGE_DEFAULT_TIMEZONE` |
| `reference_date` | `Date` | Day the K slots anchor on; NULL → tomorrow at create time |

#### `network_coverage_results` — one matrix cell

| Column | Type | Meaning |
|---|---|---|
| `id` | `UUID` PK | |
| `run_id` | `UUID` FK→`network_coverage_runs.id` **CASCADE** | |
| `origin_hub_id`, `dest_hub_id` | `String` | Hub **slugs**, deliberately not FK-constrained |
| `status` | `String` | `ok` \| `no_route` \| `timeout` \| `error` \| `skipped` (cancelled before reached) |
| `response_ms`, `num_itineraries` | `Integer` | |
| `best_duration_seconds`, `best_num_transfers` | `Integer` | Shortest itinerary |
| `best_operators` | `String` | Comma-joined feed ids, e.g. `"SNCF,IDFM"` — saves loading the trip row for a tooltip |
| `session_ids` | `ARRAY(String)` | Fanout mode: which sessions found *something*. NULL on single-session rows |
| `error_message` | `String` | |
| `journey_search_id` | `UUID` FK→`journey_searches.id` **SET NULL** | **The drilldown link** |
| `created_at` | `timestamptz` | |
| `external_verified_at`, `external_ok`, `external_num_connections`, `external_best_duration_seconds`, `external_best_transfers`, `external_source`, `external_error` | mixed | ÖBB HAFAS verdict for this cell |
| `external_journeys` | `JSONB` | ÖBB's answer as canonical journeys (#303 PR 4a), so the side-by-side modal never re-queries HAFAS |
| `external_alignment_score` | `Float` | 0.0–1.0; NULL when not computable |
| `external_alignment_tier` | `String(32)` | `agree` \| `mostly_agree` \| `partial` \| `disagree` \| `no_overlap` \| `one_sided_viator` \| `one_sided_oebb` \| `no_service` \| `no_data` |

Uniqueness: `(run_id, origin_hub_id, dest_hub_id)`.

#### `network_coverage_hubs` — the matrix axis

`id` `String(64)` PK (slug) · `name` · `short` · `country` `String(2)` · `region` (free-form,
drives header colouring) · `tier` CHECK `main`|`regional` · `lat`/`lon` · `is_active` (soft delete)
· `sort_order` (default 100) · `created_at` / `updated_at` · `station_id` `String(8)` (the station
module's VIATOR id, null or `^[A-Z]{2}-[0-9]{5}$`, CHECK `station_id_valid`, revision
`20261015_1200_hub_station_id`; never in `uic`; origin and licence never stored) · `uic` `String(20)` and `uic_origin`
`String(8)`, both null or both set, CHECK `uic_origin_valid`: `uic` 3 to 20 characters and origin
`msmm` (confirmed from the station module) or `manual` (typed); no FK to `master_stations`.

It became a table at v0.1.31 because *"waiting on a code release + Docker build + tag push for every
'I want to add Köln to the matrix' is a velocity tax we don't need."* `app/network_coverage/hubs.py`
survives as the migration seed and legacy fallback.

#### Master data

| Table | Key | Notable columns |
|---|---|---|
| `master_stations` | `uic` (String PK) | `name`, `slug`, `country_iso`, `latitude`/`longitude`, `parent_uic` (self-FK), `is_main_station`, `is_suggestable`, operator codes (`trigramme_sncf`, `db_code`, `trenitalia_code`, `renfe_code`, `atoc_code`, `other_codes` JSONB), `name_translations` JSONB, `source` CHECK `trainline`\|`sncf`\|`manual`\|`merits`\|`other` |
| `route_aliases` | `id` UUID | `canonical_name` ⇄ `alias` (e.g. TGV ⇄ TGV INOUI), optional `applies_from/until`, `scope_country`, `scope_carrier`; unique on the 4-tuple |
| `master_carriers` | `rics_code` PK | `short_name`, `full_name`, `country_iso`, `legacy_codes` JSONB |
| `master_stations_pending_drift` / `master_carriers_pending_drift` | mirrors the parent PK | `*_snapshot` JSONB + `fields_differing` `ARRAY(String)` — upstream values that disagree with local edits; the stations one is empty and dormant since MSMM step 3 (no screen reads it) |
| `master_stations_edit_archive` | `uic` | `station` JSONB, `drift_snapshot` JSONB, `drift_fields`, `drift_detected_at`, `archived_at` — the station edits archived by MSMM step 3; read by nothing in the application |
| `stations_xref` | `(session_id, stop_id)` | `uic` (FK→`master_stations.uic`), `trigramme`, `insee`, `rics` — the per-session bridge `trip_signature` reads |

#### Supporting tables

| Table | Key | Purpose |
|---|---|---|
| `users` | `id` UUID | `email` `CITEXT` unique, `password_hash`, `role` CHECK `platform_admin`\|`content_manager`\|`end_user`, `is_active`, `last_login_at` |
| `verification_tokens` / `password_reset_tokens` | `token_hash` `bytea` PK | Only the sha256 **hash** is stored; the raw token exists solely in the emailed link. Single-use via `consumed_at`, TTL via `expires_at` |
| `uploads` | `id` UUID | `session_id`, `filename`, `declared_kind` vs `detected_kind`, `sha256`, `size_bytes`, `stored_path`, `provider_feed_id`, `triggered_rebuild` |
| `rebuild_jobs` | `id` UUID | `status` CHECK `pending`\|`running`\|`done`\|`failed`\|`cancelled`, `log` TEXT, `graph_path`, `max_memory` (one-off "stop everything and use the whole box" flag) |
| `graph_snapshots` | `id` UUID | `session_id`, `rebuild_job_id`, `built_at`, `graph_path`, `source_uploads` JSONB, `feed_signature`, two-level versioning (`timetable_main_version` like `'2026-W14_2026-W39'` + sequential `timetable_update_version`), `service_period_start/end`, `is_current` |
| `user_credentials` | `id` UUID | `auth_type` CHECK `bearer`\|`basic`\|`query`\|`header`, `param_name`, `ciphertext`+`nonce` (AES-256-GCM, key = HKDF(`JWT_SECRET`)), `last_used_at` |
| `nap_catalogues` | `id` UUID | `name` unique, `url`, `default_country`, `default_modes` (comma text), `credential_id` FK **SET NULL** |
| `platform_config` | `key` PK | `value` `String` (everything stringly typed; coerced by `config_schema.py`), `updated_at`, `updated_by` |
| `audit_events` | `id` UUID | `ts`, `actor_user_id`, `actor_ip` `INET`, `action`, `target_kind`, `target_id`, `metadata_` — mapped to the SQL column **`metadata`**, renamed in Python because `metadata` is reserved on `DeclarativeBase` |
| `mct_overrides` | `(session_id, station_code, carrier_a, carrier_b)` | `min_minutes` — per-session minimum connection time |

### Invariants & traps

- **Trips hang off executions, never off searches.** `journey_trips.execution_id` →
  `journey_search_executions.id` → `journey_searches.id`. Querying "trips for this search" is always
  a two-hop join. The same journey found by three sessions is three rows, deduped only at read time
  by equal `trip_signature`.
- **`network_coverage_results.journey_search_id` is the *only* link from a matrix cell to its
  itineraries** — and it is `ON DELETE SET NULL`. The retention cron deletes trips at
  `JOURNEY_TRIPS_RETENTION_DAYS` (default 180) and searches at `JOURNEY_SEARCH_RETENTION_DAYS`
  (default 365). Coverage runs are kept forever; their drilldowns are not. An old matrix that still
  renders but whose cells all say "no linked journey-search row" is retention working as designed,
  not a bug.
- **Coverage searches must use a CHECK-legal `endpoint` (`plan` single-session, `fanout` fanout) and
  `requested_time_kind='depart_at'`.** Anything else violates a CHECK constraint and the *entire*
  recorder transaction rolls back — silently, because the runner catches and continues. This is the
  exact bug that shipped in v0.1.27 (`endpoint='network-coverage'`, `requested_time_kind='depart'`).
- **Hub slugs in `network_coverage_results` are not foreign keys.** Deliberate: retiring a hub must
  not orphan history. The flip side is that a typo in a slug will never be caught by the database.
- **`stations_xref` is what makes cross-engine matching work.** `signature._stop_token` looks up
  `(session_id, stop_id)`; if there is no row (or `uic` is NULL) it falls back to lat/lon rounded to
  4 decimals. That degrades silently — matching keeps "working" while quietly matching nothing.
  UIC is the canonical stop identity; everything else is a consolation prize.
- **`sessions.config` is schemaless JSONB.** No CHECK, no shape validation in the DB. Every guard
  (`osm_filter.validate_scope`, `otp_heap.validate_heap`, …) lives in Python. Hand-editing this
  column via psql bypasses all of it.
- **At most one `is_current` graph snapshot per session**, enforced by the partial unique index
  `uq_graph_snapshots_one_current_per_session`. Setting a second one fails the insert; clear the old
  flag in the same transaction.
- **`ix_sessions_fanout` is a partial index whose predicate must stay identical to the query.**
  If `_select_fanout_sessions` ever changes its `WHERE`, the index silently stops being used.
- **`journey_search_executions.graph_snapshot_id` is nullable and coverage always passes `None`.**
  Do not assume a coverage execution can tell you which graph answered.
- **`network_coverage_runs.countries` is `JSONB`, but `network_coverage_results.session_ids` is
  `ARRAY(String)`.** Two different list representations in the same module — the operators differ
  (`@>` vs `= ANY`). Don't copy a query from one to the other.
- **`password_reset_tokens.user_id` carries no ORM-level `ForeignKey`** — the constraint is declared
  in the migration only ("to avoid circular import"). `Base.metadata` therefore doesn't know about
  it, so treat any autogenerate diff touching that constraint with suspicion.
- **`SessionEngine` is defined in `sessions.py` but not re-exported from `models/__init__.py`**
  (unlike `SessionCategory` / `SessionState`). Import it from `app.models.sessions` directly.
- **The constraint-naming convention in `base.py` is load-bearing.** Without it every Alembic
  autogenerate emits noise from randomly-differing default constraint names. Don't remove it, and
  don't rename constraints by hand.
- **Every CHECK constraint is duplicated as a Python-side truth** (the `StrEnum`s, `AUTH_TYPES`,
  `CONFIG_SCHEMA`). Adding a value means touching the model *and* writing a migration that alters
  the CHECK. Miss the migration and inserts fail at runtime, not at import.

---

## 11. User interface (app/templates/, app/static/)

### Purpose

Every screen an operator sees. VIATOR has no end-user surface — the UI exists so one person can
fire a comparison query, read the disagreement between engines, and drive the build machinery.
Two of these pages *are* the product (`/journey` and `/admin/network-coverage`); the rest are
operational plumbing.

The whole front end is **server-rendered Jinja2 templates with hand-written vanilla JavaScript**.
There is no React/Vue, no bundler, no `package.json`, no build step, no npm dependency at all.
That is a deliberate constraint, and it has consequences a contributor must internalise:

- **Editing a page is editing one file.** `journey.html` (1 649 lines) and
  `admin/network_coverage.html` (2 149 lines) each carry their own `{% block extra_styles %}`
  CSS and `{% block extra_scripts %}` JS inline. There is no component tree to trace.
- **A syntax error in one `<script>` block kills the whole page's JS.** This has bitten before:
  a `let` used before its declaration line (temporal dead zone) aborted the rest of the script and
  silently unregistered the journey-form submit handler — symptom was "click Search, page reloads
  with empty inputs, no request fired". The `_COMPARE_SIDE_BY_SIDE` declarations are hoisted to the
  top of the script with a comment explaining exactly this.
- **All HTML is built with template literals and injected via `innerHTML`.** Every consumer must
  call its own `escHTML()` on anything that came off the wire. There is no framework escaping it
  for you.
- **A "deploy" of a UI change is a container image rebuild** — the templates are baked in by the
  Dockerfile's `COPY app ./app`.

### Key modules

| Route | Template | Guard | What the operator does |
|---|---|---|---|
| `/journey` | `journey.html` | `require_logged_in` (redirect to `/login`) | **Product surface.** Run one OD query across every fanout session + optional OJP/HAFAS references |
| `/admin/network-coverage` | `admin/network_coverage.html` | platform_admin | **Product surface.** Create/monitor N×N coverage runs, read the alignment heatmap, drill into a cell |
| `/admin/sessions` | `admin/sessions.html` | platform_admin | Configure a session's providers, OSM scope, timezone, heap; refresh feeds; promote to `serving` |
| `/admin/config` | `admin/config.html` | platform_admin | Edit `platform_config` keys (SMTP, concurrency, the 16 `COVERAGE_*` knobs) live |
| `/admin/users` | `admin/users.html` | platform_admin | Create users, change roles, deactivate |
| `/admin/nap-catalogues` | `admin/nap_catalogues.html` | platform_admin | CRUD the National Access Point endpoints that feed the Import-from-NAP picker |
| `/admin/reports` | `admin/reports.html` | platform_admin | Volume/latency per session and per user; CSV download |
| `/admin/master/stations` | `admin/master_stations.html` | platform_admin **or** content_manager | Search stations (≤10 a search, each labelled MSMM or Trainline; "open in the module" for administrators); refresh the Trainline list. Read only |
| `/credentials` | `credentials.html` | any logged-in user | Store AES-256-GCM-encrypted feed credentials (write-only — never displayed back) |
| `/login`, `/register`, `/confirm/{t}`, `/reset`, `/reset/{t}` | `auth/*.html` | public | Auth flows |
| `/` | `index.html` | HTTP-basic (`authed_or_none`) | **Legacy Phase-1 upload dashboard.** Standalone `<!doctype html>` — does *not* extend `_base.html`. Redirects to `/login` when `ADMIN_USER` is empty |
| *(none — generated file)* | `admin/network_coverage_export.html` | — | Rendered server-side into a self-contained, offline-viewable `.html` coverage report with zero external assets |

| Shared asset | Path | Served at |
|---|---|---|
| `_base.html` | `app/templates/_base.html` | layout, brand palette, nav, role badge, version badge, logout |
| `compare_grid.css` | `app/static/css/compare_grid.css` | `/static/app/css/compare_grid.css` |
| `compare_grid.js` | `app/static/js/compare_grid.js` | `/static/app/js/compare_grid.js` |
| brand images | `branding/` (repo root) | `/static/branding/...` |

`app/templating.py` owns the single `Jinja2Templates` instance and registers one global,
`viator_version`, so the header badge renders on every page — including error pages — without each
route remembering to pass it.

### How it works

**`_base.html`** holds the entire design system in one `<style>` block: the brand CSS variables
(`--brand-blue`, `--rail-steel`, `--paper`, `--sleeper`, `--ok`, `--fail`), form/table/button
styling, the `.msg` alert component, and the header. Child pages extend three blocks:
`extra_styles`, `content`, `extra_scripts`. The nav is role-gated in Jinja, and the "Admin
dashboard" dropdown is built on native `<details>/<summary>` — keyboard- and screen-reader-accessible
with **no JavaScript and no ARIA polyfill** (the comment cites Sonar S6819/S6845). Grafana and
Prometheus links open in new tabs and rely on nginx `auth_request` SSO against the same JWT cookie.

**The shared compare-grid primitive** (`compare_grid.js` + `.css`) was extracted in PR-196b from
`journey.html` so the coverage cell modal could reuse it — "one source of truth = no drift between
the two consumers". It exposes exactly three things on `window.CompareGrid`:

```js
CompareGrid.renderGrid(columns, opts)  // columns: [{label, pillClass, body, key?}]
CompareGrid.tierPill(tier, score)      // alignment pill, '' when tier is null
CompareGrid.escHTML(s)
```

`renderGrid` sets `--compare-cols: repeat(N, 1fr)` **inline** so the grid scales to any N without
per-N CSS classes; `@media (max-width: 720px)` collapses it to one column. A column with an empty
body renders a dashed "no itineraries found" placeholder rather than nothing — the operator must be
able to see that a source *was queried and came back empty*, which is a finding, not an absence.
Note `body` is injected raw: **the caller escapes, not the primitive.**

**The journey page.** The form is two typeahead boxes plus hidden `lat`/`lon`/`name`/`uic` fields
per endpoint. The typeahead queries two sources in parallel — `POST /api/stations/suggest` (the station module,
or VIATOR's Trainline list when the module is not used or does not answer) and `/api/geocode`
(proxied MOTIS geocoder, which unlocks urban stops like Basel trams that aren't in the registry) —
and merges them with the stations winning on lowercased-name collision, dropping any row without
coordinates. Both fetches are wrapped in a
tolerant helper (`_postJson`, `_fetchJson`) that returns `[]` on any failure so a 500 from one source can't break the
keystroke handler. The `input` handler **clears the hidden coords whenever the visible text no
longer matches the picked name** — this fixed a real bug where retyping the destination silently
routed to the previous station's coordinates.

Submit POSTs `/api/journey/fanout` and hands the response to `render(payload)`, which forks three
ways: a flat card list; a two-column OTP-vs-MOTIS `renderComparisonGrid` (only when
`payload.executions` proves *both* engine types actually ran without erroring — engine identity
comes from the server, never guessed from session-id naming — and the server sent
`comparisons.engines`, whose pairs are its rows since #304); or, when the localStorage-persisted
"Side-by-side comparison" toggle is on and at least one reference engine has a status entry, an
N-column `CompareGrid` with VIATOR first and OJP/HAFAS as further columns. When side-by-side owns
the layout slot the stacked panels are suppressed so nothing renders twice.

Two client-side toggles re-render from `_LAST_PAYLOAD` **without re-firing the search**:
"Side-by-side comparison" and "Compare excluding walk legs". The latter was renamed in PR-194 from
"trains only" because the filter only ever tested `mode !== 'WALK'` — bus/tram/coach were always
kept. Since #304 it only changes the durations the OTP-vs-MOTIS grid shows: the rows are the
matching engine's pairs, which never count walks (OTP and MOTIS use different OSM walking profiles
and disagree on access/egress walk time even when the train is identical). Before, it switched the
grid's pairing key to a walk-free signature (`_trainOnlySignature`: minutes, coordinates rounded to
~110 m, `_normalizeMode`), gone with the client-side pairing.

Each card carries a `{}` JSON-inspector button exposing the raw itinerary (OJP cards have their own
`show-ojp-json` action so both engines' raw dicts can be pasted side by side to diagnose fingerprint
mismatches). HAFAS cards have no `{}` — the raw mgate payload isn't persisted. Platform admins get a
`+ Hub` affordance on every station name, gated by a `window.IS_PLATFORM_ADMIN` flag baked into the
template, which opens a modal pre-filled by `POST /api/admin/network-coverage/hubs/derive`.

**The network-coverage page.** A three-part layout: a sidebar (run-create form, Manage-hubs panel,
recent-run list), the matrix, and two modals. The create form's country checkboxes are populated at
bootstrap from `/hubs` so a new country appears without a code release, and every toggle recomputes
a live "n×(n−1) directional pairs" hint — this matters because hub count is quadratic (the template
itself warns "100 hubs ≈ 9900 pairs ≈ 33 min"). The Advanced `<details>` pre-fills its four
day-window fields from `platform_config` values the route passed in, so leaving it closed reproduces
the defaults exactly. Window-end is `type="text"` with a regex pattern, **not** `type="time"`,
because `time` inputs clamp to 23:59 and the runner needs the `24:00` end-of-day sentinel.

`loadRun` polls `GET .../runs/{id}` every 5 s and clears the interval once status leaves
`running`/`pending`. `renderRun` builds the whole matrix as one `innerHTML` string with a
`Map("originId|destId" → result)` for lookup, then wires click-to-drill per `<td>`. Three view
modes (min duration / trips-per-day / both) are localStorage-persisted and re-render from data
already in memory — no refetch.

The alignment heatmap is the clever part. Every `<td>` **always** carries `data-alignment-tier` and
`data-alignment-score`, and the four display modes (`off` / `colors` / `disagrees` / `mostly`) are
implemented purely as body classes (`cov-align-mode-*`) whose CSS selects on those attributes. That
makes mode switching instant with no re-render. `ALIGNMENT_MODE` lives at module scope so it
survives the 5 s poll re-render. Tier defaults to `no_data` (light grey) when the row pre-dates the
sweep — so the operator reads "we don't know" rather than an unstyled cell that looks broken. The
dropdown is conditional on `run.verify_externally`, and `renderRun` force-resets the mode to `off`
for runs without a sweep, otherwise a legacy status-colour matrix would render entirely grey.

Cell click opens the detail modal: per direction (Outbound open, Return collapsed) an alignment-tier
pill, a display-only "Show walk legs" toggle, then a two-column `CompareGrid` of VIATOR vs ÖBB HAFAS.
The ÖBB column reads the **persisted** `external_journeys` JSONB from the PR-196a sweep — no
HAFAS call at modal-open time — so the columns show exactly the data the alignment scorer used.
"Show walk legs" off, a card's header is the first ride's departure → the last ride's arrival
(`CanonicalView` `rides_*`, from UTC instants); on, the door-to-door one.

### Data shapes

`CompareGrid.renderGrid` column descriptor:

| Field | Type | Meaning |
|---|---|---|
| `label` | string | Header text, escaped by the primitive |
| `pillClass` | string | `viator` / `motis` / `ojp` / `hafas` / `oebb` — drives the accent colour |
| `body` | HTML string | **Raw** — caller must escape. Empty ⇒ placeholder cell |
| `key` | string | Consumer-side identifier; unused by the primitive |

Alignment tiers (`CompareGrid.TIER_LABELS`, shared by the pill and the matrix tooltip):

| Tier | Label | Matrix colour role |
|---|---|---|
| `agree` / `mostly_agree` / `partial` / `disagree` | Agree … Disagree | viridis dark→bright |
| `no_overlap` | No overlap | warm red |
| `one_sided_viator` / `one_sided_oebb` | VIATOR-only / OEBB-only | greys |
| `no_service` / `no_data` | No service / No data | light greys |

Journey `render(payload)` reads: `executions[]` (`session_id`, `engine`, `status`, `num_itineraries`,
`response_ms`), `trips[]` (`best.legs[]`, `origin_flag`, `found_in_sessions[]`, `comparison`),
`ojp_reference` / `hafas_reference` (`{status, trips, response_ms, error?}`), `federated_trips[]`
(`via_hubs[]`, `stitched_from_sessions[]`), `comparison_summary` (`common` / `otp_only` / `ojp_only`).

### Invariants & traps

- **Escape at the call site.** `renderGrid` and every `innerHTML` template literal inject raw HTML.
  Each page keeps its own inline `escHTML`; `CompareGrid.escHTML` exists so the primitive is
  self-contained. Forget it and you have stored XSS from a feed's stop name.
- **`CompareGrid` must be loaded before the page's inline script uses it.** Both consumers include
  `<link>` + `<script src>` at the top of `{% block extra_scripts %}`. The `/static/app` mount in
  `main.py` is **conditional on the directory existing** — if it's missing, the page 404s the asset
  and the side-by-side layouts silently disappear rather than erroring.
- **Declare module-scope `let`/`const` before any IIFE that reads them.** A TDZ `ReferenceError`
  aborts the remaining `<script>` and unregisters every handler below it. The page still *renders*,
  so the failure looks like "the button does nothing".
- **State that must survive the 5 s coverage poll lives at module scope**, outside `renderRun` —
  `ALIGNMENT_MODE`, `CURRENT_VIEW`, `MODAL_SHOW_WALKS`. Anything declared inside the render function
  is reset every five seconds.
- **Every `localStorage` access is wrapped in try/catch** (private browsing / sandboxed iframes
  throw). Follow the pattern; an unguarded read will break the page for some operators only.
- **The coverage modal's "Show walk legs" toggle is display-only.** It hides rows; it does *not*
  recompute the alignment score, which stays canonical from the sweep.
- **The intro paragraph on `/admin/network-coverage` is hardcoded** ("26 curated French rail hubs…
  650 directional pairs"). Hubs are now DB-driven and multi-country; this text is stale copy, not a
  fact about the system.
- **`?next=` is followed, but only a plain path of this site (#317).** `pages.py::safe_next`
  accepts a value matching `^/(?![/\\])[A-Za-z0-9._~/-]{0,199}$`: a leading `/`, then at most 199
  letters, digits or `._~/-`. The look-ahead refuses `//host` and `/\host` (a browser reads both
  as another site); there is no `:` (no scheme), and no `?`, `#`, `%` or space, so **a value with a
  query string is refused**. `/login` itself is refused too, so a login never leads back to it. An
  invalid value is ignored silently, never shown: the person lands on the role's default page
  (`pages.py::_default_page`: `/admin/users` for `platform_admin`, `/journey` for the others).
  - *Where `next` is produced:* `_redirect_to_login(<fixed path>)` in each protected page route
    (always a literal path, so it always passes); nginx's `@auth_redirect`
    (`return 302 /login?next=$request_uri;`) when `auth_request` answers 401 on `/grafana/` or
    `/prometheus/` - `$request_uri` keeps the query string, so a Grafana deep link such as
    `/grafana/d/<uid>?orgId=1` fails the check and falls back to the default page; and the station
    mapping module, which sends a person without a session to `/login?next=/msmm/`.
  - *Where it is checked:* twice, with the same pattern. `login_page` checks it server-side for a
    person already logged in (303 to `next`, else to the default page); `auth/login.html`'s
    `safeNext()` checks it in script after a successful sign-in. Change the two patterns together or
    not at all; `tests/unit/test_login_next.py` compares them.
- **`_forbidden_html(request, message)` renders `forbidden.html` with status 403** - the message as
  text (autoescaped; never `|safe`, even though every caller passes a literal), the visitor's own
  role, a link to `_default_page(role)`, and "sign out and sign in as another user". That link's
  script POSTs `/api/auth/logout` and, only when it succeeds, opens `/login?next=<this page>`; a
  failed sign-out leaves a line of text on the page instead. Without script the link opens plain
  `/login`, which sends a still-signed-in person to their default page, never back to the 403. Since `next` is followed, a person
  whose session expired on a bookmarked admin page they may not open lands here after logging in,
  so the page must say where they are. It must not reveal more than the person already knows.
- **The "Re-run live in the journey UI" deep-link is half-wired.** The coverage modal emits
  `/journey?from_lat=…&from_name=…`, and `prefillFromQuery` fills the hidden coordinate fields — but
  it looks up the visible box as `getElementById(prefix)` when the actual id is `from-input` /
  `to-input`. The visible inputs stay empty and are `required`, so the browser blocks submit before
  the JS handler ever runs.
- **The two viridis palettes have drifted.** `no_overlap` is `#c4452a` in `compare_grid.css` but
  `#e76f51` in the matrix CSS; `one_sided_oebb` is `#6e6e6e` vs `#8a8a8a`. The comments claim a
  single palette. If you change one, change both.
- **`fmtRunDuration` / `fmtMsToS` in the coverage JS mirror Python helpers** used by the export
  renderer, and are asserted by `test_coverage_banner_run_stats.py`. Change the JS rules and you
  must change the Python.
- **`index.html` is not part of the design system.** It's a standalone Phase-1 document that doesn't
  extend `_base.html`; brand-palette edits in `_base.html` don't reach it.

---

## 12. Next evolution - the VIATOR OJP API

### 12.0 Purpose

Every chapter before this one describes what is built. This one does not: it is the *proposed* plan
for the next capability, put in one place so that the developer who would implement it and the
stakeholder who would fund it read the same document. Chapter 3 closes with the gap in plain words -
*"No public machine API - a known gap. VIATOR speaks OJP and HAFAS only as a client. There is no
OJP/SIRI server, no versioned REST, no API keys, no OpenAPI contract intended for third parties."*
This chapter is how that gap gets closed, in what order, and why the API belongs at the VIATOR layer
rather than on an engine.

**Four terms this chapter leans on.** *OJP* (Open Journey Planner) is the European standard for
asking a journey-planning system for trips and getting an answer back; it is derived from SIRI and
belongs to the same NeTEx/SIRI family the TEL TSI mandates. An *XSD* is the machine-checkable
definition of what a valid OJP message looks like. The *fanout* is VIATOR's core move: asking every
loaded timetable and every reference planner the same question at once and lining the answers up
side by side (chapter 3). An *oracle* is an external production planner VIATOR measures itself
against - the term is defined precisely against its near-twin, *peer*, in 12.5.

**Provenance.** External facts - regulations, other projects' capabilities, endpoint availability -
come from the strategy memo in `Debug working docs/viator-api-strategy.md` and the research behind
it. Internal facts - module paths, line counts, function names - were read off this repository, and
are marked as developer detail where they appear.

Status of everything below: **proposed, not built.** Where a design point is genuinely undecided it
is flagged as an open question rather than written as fact.

---

### 12.1 Business requirement

**Why an API at all.** VIATOR today is operator-facing. A human logs in, types an origin and a
destination, and looks at the comparison. That is enough to *find* an answer and not enough to
*publish* one. Two missions depend on VIATOR being machine-reachable.

| Mission | Question it answers | What the API contributes |
|---|---|---|
| **A - measure** | Is open National Access Point data good enough to reproduce what incumbent *production* planners deliver? | A repeatable, scriptable surface for the benchmark, and a machine-readable comparison payload other people can audit |
| **B - prove** | Can open NAP data + an open engine + an open standard API match closed national planners? | Mission B *is* the API. Without a served standard interface there is nothing to prove |

The synthesis in the strategy document is the one-sentence version: *open NAP data + open engine +
open standard API can match closed national planners - and VIATOR measures the gap where it cannot.*

**The competitive driver.** The NAPCORE demonstrator proves *re-usability*: two countries, urban
modes, no benchmark, and **no published API yet**. VIATOR proposes to prove *sufficiency* - that NAP
data reproduces incumbent production results - across the 19 countries VIATOR ingests, at whatever
strength the oracle map allows (see 12.5), and to serve the answer over the ecosystem's own standard.
Publishing an API therefore closes the biggest gap versus that demonstrator, and Stage 1 below does
it on its own, in days.

Be precise about *which* gap, though, because this moved in March 2026. Having **an** OJP endpoint is
no longer distinctive - two open-source routers now ship one (12.2). That also downgrades the
demonstrator's missing API from a capability gap to a **deployment choice**: it is built on the
Digitransit platform, so OTP's OJP sandbox is one configuration flag away, and the Transitous/MOTIS
peer already serves `/ojp20` unflagged. What remains distinctive is serving OJP **over a
multi-session fanout, with per-oracle comparison and alignment scoring**. No open-source router does
that. The durable claim is about the fanout and the benchmark, not about being first to publish an
endpoint.

**The regulatory driver.** The TEL TSI - Commission Implementing Regulation (EU) 2026/253, adopted
6 February 2026 - mandates NeTEx/SIRI for rail via the National Access Points, with monitoring from
2027. Speaking the NeTEx/SIRI family natively is the direction of travel for the whole sector, not a
VIATOR preference. OJP is the journey-planning member of that family and is SIRI-derived.

**One correction worth keeping**, because the sloppy version of the argument is easy to falsify. It
is *not* true that incumbents cannot be reached through an API:

| Reference planner | API reality |
|---|---|
| **Swiss OJP** (opentransportdata.swiss) | Official, documented **OJP 2.0** API, token-gated. The exception, and the model VIATOR is copying |
| **ÖBB HAFAS** | No official open API. `mgate.exe` is the ÖBB Scotty app backend; HACON sells a paid partner API. Proprietary protocol |
| **DB** | `reiseauskunft.bahn.de/bin/mgate.exe` silently retired mid-2026 |

The accurate claim - *most* national planners expose no official open API, and **Switzerland already
does what VIATOR proposes** - is the stronger one, because it points at a positive reference instead
of asserting a blanket negative.

**Requirements.** Numbered so they can be tested, not admired.

| ID | Requirement | How it is tested |
|---|---|---|
| **BR-1** | A machine client can obtain VIATOR fanout results without a browser session cookie | A script holding only an API key retrieves trips for an OD pair |
| **BR-2** | The machine contract is versioned and published | `GET` of the OpenAPI JSON returns a document describing a stable `/api/v1/plan`; the route shape does not change without a version bump |
| **BR-3** | VIATOR answers an OJP 2.0 `OJPTripRequest` with a conformant `OJPTripDelivery` | **Every build** validates the emitted XML against the official XSDs in CI - not once, by hand. See 12.2 for why this is a requirement and not a nicety |
| **BR-4** | The comparison product is available over a machine surface with per-oracle provenance intact | A comparison response carries VIATOR trips, each oracle's trips labelled by source, and alignment scoring - never a single averaged "agreement" number |
| **BR-5** | The oracle is selectable per run and per country, and overridable per request on the comparison endpoint | A caller can ask for one oracle, several, or the region default, and the response states which answered |
| **BR-6** | Absence of an oracle degrades the claim, it does not block the country | A country with no oracle still returns a coverage result and is reported as a distinct tier, not silently skipped |
| **BR-7** *(target, not yet committed)* | A real-time path exists ahead of the 2027 monitoring horizon | SIRI-SX/ET consumption demonstrable on at least one session |
| **BR-8** | No part of the public contract depends on an engine's roadmap | Re-activating the dormant OTP adapter behind the fanout changes no published route, schema, or XSD conformance result |

BR-2 matters more than it looks. A third party that integrates against an unversioned route breaks
silently the next time the response shape changes - which is exactly what `/api/journey/fanout` does
today. BR-8 is the one that most often gets lost in discussion, and 12.2 is why it is a requirement.

---

### 12.2 Why the API belongs at the VIATOR layer, not on an engine

**The architectural point.** VIATOR's product is not any single engine's answer. It is the fanout
across sessions and engines *plus the comparison* - VIATOR asking several engines and reference
planners the same question at once and lining the answers up side by side. Exposing OTP's GraphQL or
MOTIS's REST would expose exactly one engine - precisely the thing VIATOR is not selling, and
something anyone can self-host. The API must therefore sit at the VIATOR layer, over
`/api/journey/fanout` (chapter 3), where the fanout, the merge by `trip_signature`, the
`transit_fingerprint` diff (chapter 4) and the alignment scoring (chapter 5) already live.

**The premise, corrected twice.** A widely repeated assumption inside this project was that MOTIS is
OJP-compliant and OTP is not. That was wrong in both directions - and the second correction is recent
enough that most published material still has it wrong - including this project's own strategy memo,
and the widely-cited SKI+ market research of 4 November 2025, which stated that the OJP 2.0
specification was not implemented in either open-source router. That was true when written, four
months before both shipped. Do not cite it as current.

Until March 2026, neither engine served OJP at all. **Since then, both do.** Verified 2026-09-04 by
reading both dispatch chains at source and live-probing MOTIS.

| | MOTIS 2.9+ | OTP 2.9+ |
|---|---|---|
| **OJP endpoint** | `POST /ojp20` - registered unconditionally, **no feature flag** | `POST /otp/ojp/v2` - sandbox, **off by default** |
| **Shipped** | v2.9.0, 19 March 2026 | v2.9.0, 18 March 2026 |
| **Licence** | MIT | LGPL-3.0 |
| **Schema-valid?** | **No** - 23 XSD errors in 5 classes; its own golden test files fail identically | **Yes** - its golden trip response validates clean |
| **Services covered** | 4 of OJP's 9 | 2 of 9 (`TripRequest`, `StopEventRequest`) |
| Other APIs served | REST/JSON + OpenAPI | GTFS GraphQL v1 + Transmodel GraphQL v3 |

Neither implements `ExchangePointsRequest`, `MultiPointTripRequest` or `TripRefineRequest` - the
services that make OJP a *federation* protocol rather than an XML skin over a local router. Both are
effectively one-maintainer artefacts with no OJP feature commits since March 2026.

Why one validates and the other does not is worth knowing, because VIATOR faces the same fork in the
road. OTP marshals through JAXB from XSD-generated classes (`org.opentripplanner:ojp-java-model`), so
namespaces and element order are **structurally enforced**. MOTIS hand-writes XML with pugixml and has
**no XSD check in CI** - its tests diff against its own output, which locks the defects in. See 12.3.

**This changes the build-versus-reuse calculus without changing where the API belongs.** What changes
is that Stage 2 is no longer greenfield: OTP's schema-valid mapper is now a readable reference for
the expensive part of it (12.3). What does not change is the placement - an engine's OJP endpoint
serves *one session's graph*. It is not the fanout, not the merge, not the comparison; it is exactly
the commodity part. Three consequences:

1. **Neither engine is on the critical path.** VIATOR does not wait for, switch to, or lobby any
   engine project to get an API. BR-8.
2. **The commodity part stays private.** Third parties talk to VIATOR's fanout and comparison. The
   engine behind it is an implementation detail, selectable per session.
3. **The differentiator moved.** Speaking OJP is no longer the distinctive part. Serving it over a
   multi-session fanout with per-oracle comparison and alignment scoring still is.

**Practical note, worth checking before any of this is built.** The orchestrator pins the MOTIS image via
`engine_versions.MOTIS_IMAGE` (chapter 7), currently `2.11.2`, so any MOTIS session container
rebuilt since March 2026 is **very likely already exposing `/ojp20`**, unflagged. Confirm it by
POSTing a minimal `OJPTripRequest` at the container directly - a `GET` proves little, since a
POST-only route may legitimately answer 404. A positive result is a free local **integration** target
to develop a client against. It is not the product, and its output does not validate.

**Current positioning, stated once so nothing below is ambiguous:** the engine is **MOTIS only**, fed
exclusively from National Access Points. OTP is **decommissioned as a deployment**; `otp_client.py`
is retained as a dormant adapter behind `planner_dispatch._Planner` (chapter 4), which is what makes
BR-8 testable without running two engines in production.

---

### 12.3 Proposed solution architecture

![Proposed API surface - purple is new; everything below the fanout already exists and is reused unchanged](diagrams/arch-ojp-target.svg)

Three stages plus the comparison endpoint, deliberately ordered so that the cheapest item delivers
the biggest competitive gain first. **The stages are not contiguous in time** - 12.6 gives the true
delivery order, with the multi-oracle prerequisites interleaved between Stage 1 and Stage 2.

| Stage | Deliverable | Effort | Unlocks |
|---|---|---|---|
| **1** | Versioned REST: `POST /api/v1/plan`, API-key auth, frozen response schema, published OpenAPI | days | BR-1, BR-2. Closes the single biggest gap versus the NAPCORE demonstrator |
| **2** | OJP 2.0: `POST /ojp` accepting `OJPTripRequest`, returning `OJPTripDelivery` | weeks | BR-3. Makes VIATOR legible to OJP4Europe / LinkingAlps / EU-Spirit |
| **2b** | Comparison: `POST /api/v1/compare` - VIATOR trips plus selected oracles plus alignment scoring, with `reference=` selection | weeks | **BR-4, BR-5, BR-6.** The differentiated product |
| **3** | Real-time: SIRI-SX/ET consumption | later, TEL TSI-driven | BR-7 |

Stage 2b is listed separately from Stage 2 because it is the only deliverable that satisfies BR-4,
BR-5 and BR-6, and because its prerequisites are different in kind: Stage 2 needs XML marshalling,
Stage 2b needs the multi-oracle schema work in 12.5.

**Stage 1 - publish the fanout as a versioned REST API.** FastAPI already generates OpenAPI.
`/api/journey/fanout` already exists; it is cookie-JWT-gated and has no stable public contract, and
its response shape changes without deprecation. Stage 1 adds a stable route, an API-key credential
path alongside the session cookie, a response-schema freeze, and a published OpenAPI JSON. Where
sensible the request/response shape deliberately mirrors MOTIS's `/api/v6/plan`, so that anything
already speaking MOTIS speaks VIATOR after a base-URL change. **That is borrowed vocabulary, not a
dependency**: the mirrored field names are frozen into VIATOR's own published schema and do not track
MOTIS's versioning afterwards. BR-8 forbids depending on an engine's contract; it does not forbid
copying a shape that callers already know.

**Stage 2 - the asset already in the repo.** `app/journey/ojp_client.py` is **723 lines of working
OJP 2.0 XML**, verified on the wire against the live opentransportdata.swiss endpoint. It already:

- builds `OJPTripRequest` (namespace map, `siri:` prefix, `version="2.0"` template),
- parses `OJPTripDelivery` / `TripResult` into VIATOR's canonical trip dicts,
- handles `siri:StopPointRef` extraction and OJP error payloads.

**Serving OJP is the inverse of code that already exists and is proven against a real endpoint.**
Stage 2 is therefore *marshalling, not protocol research*: parse the inbound request into the
existing fanout call, then emit `TripResult`s from the canonical journeys (#303:
`app/journey/canonical/mappers/ojp.py` is the proof of concept). Scope discipline matters more than speed here: **`OJPTripRequest` only**
to start, with `OJPLocationInformationRequest` second because `app/api/geocode.py` already performs
that lookup. Responses will be validated against the official XSDs from the VDVde/OJP repository
using lxml - the same technique already used for NeTEx XSD validation in this project.

**Two reference points now exist that did not when this was first sketched** (12.2), and they point
in opposite directions. OTP's `ext/ojp` sandbox is a working, **schema-valid** mapping of a router's
output onto `OJPTripDelivery`; its response mapper plus `ojp-java-model` shows how to do the
expensive part of this stage - stop-place and quay modelling, `TimedLeg` / `ContinuousLeg` /
`TransferLeg` structure, Transmodel mode-and-submode mapping - and is worth reading before writing
any of it, whatever the implementation language. It is a **partial** reference, not a template:
2 of OJP's 9 services, shipped off by default, and dormant since March 2026. MOTIS is the cautionary
half: a competent implementation that emits 23 schema violations because nothing ever checks it
against the standard.

**So XSD validation goes into CI on day one, not at the end.** It is the cheapest quality gate
available here and it is precisely what separates the two live implementations. A golden-file test
that diffs against your own output proves only that you are consistently wrong. The public Bruno test
corpus at `openTdataCH/ojp-tests-public` (Apache-2.0) is a ready-made request set to point at it.

**Stage 3 - real-time.** SIRI-SX/ET consumption, driven by the TEL TSI monitoring horizon. Note that
MOTIS already ingests SIRI-ET/SX/FM: if VIATOR keeps MOTIS as its engine, part of Stage 3 is a
configuration exercise rather than new code.

**Where the new code sits.** *(Developer detail - the point of the table is simply that the public
API adds routes, not logic: everything it needs already exists.)* The controlling constraint is that
the public surface must call the *same* fanout path the operator UI calls, so the two cannot drift.

| New piece | Sits relative to | Reuses |
|---|---|---|
| Public plan route (Stage 1) | Alongside `app/api/journey.py`, not inside it | The fanout body of `api/journey.py::fanout`, `config_service.get_all`, `concurrency.semaphores.journey`, `recorder` |
| API-key authentication | Alongside `security.py`'s `require_logged_in` family | `app/credentials.py` encryption, the existing audit trail |
| OJP request parser + response marshaller (Stage 2) | A new module in `app/journey/`, next to `ojp_client.py` | `ojp_client`'s namespace map and element templates, inverted; `defusedxml` for parsing |
| OJP route (Stage 2) | Alongside the plan route | Everything above, plus `api/geocode.py` for `OJPLocationInformationRequest` |
| Comparison route (12.4) | Alongside the plan route | `_build_comparison`, `signature.transit_fingerprint`, `network_coverage/alignment.py` |

**Open question:** the exact module and package names above are a proposal, not a decision. So is
whether the shared fanout logic is extracted into a service function called by both routes or whether
the public route delegates to the existing handler. Extraction is the safer default because it stops
the two surfaces diverging, but it touches an 838-line module that is the product's hot path, and
that trade has not been made yet.

---

### 12.4 The two-endpoint split

**Recommendation: two endpoints, cleanly separated.** Do *not* put oracle trips inside the OJP
response.

| Endpoint | Contents | Purpose |
|---|---|---|
| `POST /ojp` | **Strict OJP 2.0. VIATOR trips only.** | Interop. Boring on purpose |
| `POST /api/v1/compare` | VIATOR trips + selected oracles + alignment scoring | VIATOR's differentiated product |

Rationale, in the order that matters:

1. **OJP conformance is binary.** A generic OJP consumer - LinkingAlps, EU-Spirit, any passive-system
   client - reads a `TripDelivery` as *"these are the trips this system found."* Oracle trips mixed
   in are silently attributed to VIATOR. That breaks the exact interoperability the endpoint exists
   to buy, and it breaks it quietly: the consumer sees no error, only wrong provenance.
2. **The comparison payload is richer than OJP can express.** Alignment tiers, per-oracle
   provenance, coverage scores. Forcing that into OJP XML loses information, and the information it
   loses is the product.
3. **Different consumers.** OJP clients want trips. Comparison clients want the analysis. One
   endpoint serving both serves neither well.

Oracle selection therefore belongs on the comparison endpoint - for example
`reference=oebb,digitransit` - which is the surface that can carry it. This is also what satisfies
BR-4 and BR-5 without compromising BR-3.

#### 12.4.1 The `ParticipantRef` question, resolved against the XSDs

This was an open question in the strategy memo. It has now been checked directly against the `v2.0`
tag of the [VDVde/OJP](https://github.com/VDVde/OJP) schemas and the official generated documentation
tables. The answer is a split, and the split is what makes the recommendation above safe rather than
merely tidy.

| Where you might attribute a producer | Verdict | Evidence |
|---|---|---|
| `TripResult` | **Impossible.** No `ParticipantRef`, no `ProducerRef`, no `DataSourceRef` - **and no `Extension` / `xs:any`** | `OJP_Trips.xsd` 401-439; docs §11.41 |
| `Leg` | **Native and legal.** `ParticipantRef`, `siri:ParticipantRefStructure`, 0:1 - present since OJP 1.0 | `OJP_Trips.xsd:576`; docs §11.26 |
| `Trip` / `TripSummary` | Extension only - `Extension`, `xs:anyType`, 0:1 | `OJP_Trips.xsd:557`, `:496` |
| `OJPTripDelivery` | No producer field. It inherits `DelegatorRef`, which is request-chain tracking, not per-trip provenance | `OJP_Requests.xsd:214-225` |
| `siri:ServiceDelivery` envelope | `ProducerRef`, 0:1 - **exactly one producer identity for the whole response** | `siri_requests.xsd:705` |

So: **a single OJP response carrying trips from several producers, each attributed, is
standards-legal - but the attribution must ride on legs, not on trip results.** If VIATOR ever does
serve a mixed response, the shape is forced:

1. `siri:ServiceDelivery/siri:ProducerRef` = VIATOR's participant code. One per response, and honest:
   VIATOR *is* the producer of the aggregated answer.
2. `Leg/ParticipantRef` on every leg, naming the system that computed it. A trip is "a VIATOR trip"
   exactly when all its legs carry VIATOR's code - and this is also the correct encoding for a trip
   genuinely stitched from a VIATOR leg plus an oracle leg.
3. Never design anything that needs a field on `TripResult`. There is no extension point there, so
   any custom child breaks schema validity - silently, until someone validates.

**This does not overturn the two-endpoint split; it improves the reason for it.** Two facts keep
`POST /ojp` VIATOR-only:

- `Leg/ParticipantRef` is **optional**, and appears to be little used in practice - the Linking Alps
  distributed-planning example in the OJP repository does not populate it. Attribution would be legal
  and correct and still ignored by real clients today.
- Participant codes are bare `NMTOKEN`s with no registry, so they need out-of-band governance with
  each oracle operator before they mean anything.

**Limits of this check:** the CEN/TS 17118 text itself is paywalled, so the VDV GitHub repository was
used as the normative schema source. National profiles (the Swiss OJP profile in particular) were not
audited and may impose their own rules.

---

### 12.5 Multi-oracle support - what must change first

**Oracle is not the same as peer.** These two roles answer different questions and must never be
averaged into one "agreement" number.

The distinction is **what feeds them**, not how they are built:

| Role | Fed by | Question it answers | Examples |
|---|---|---|---|
| **Oracle** (ground truth) | the incumbent's own production data | Does NAP data reproduce what travellers actually get today? | ÖBB HAFAS, Swiss OJP, production Digitransit (matka.fi, peatus.ee) |
| **Peer** (benchmark) | the same National Access Points VIATOR uses | Does our implementation match another implementation of the same idea? | NAPCORE demonstrator, Transitous/MOTIS |

Cutting on the data axis matters because the same *software* can appear on both sides. Digitransit is
an oracle when queried as Finland and Estonia's production service, and the NAPCORE demonstrator is a
peer even though it is built on the same Digitransit platform - because it is fed from NAPs, as we
are.

The NAPCORE demonstrator is **NAP-fed, exactly like VIATOR**. Comparing against it isolates
*implementation* differences only; it cannot tell us whether the NAP data is *sufficient*, because it
shares our data premise. If a NAP fails to publish a service, both systems miss it, agree perfectly,
and are both wrong. Still worth doing - it is the fairest like-for-like available - but *"VIATOR
agrees with the NAPCORE demonstrator"* is a much weaker claim than *"VIATOR agrees with ÖBB
production."* The data model and any published report must keep the two roles distinct.

**The oracle map.** VIATOR can *ingest* 19 countries; it can only *benchmark* where an oracle exists.
Swiss OJP is CH-only, so the oracle map, not the NAP data, is the limiting factor on Mission A.

| Region | Oracle | Access | Confidence |
|---|---|---|---|
| CH | Swiss OJP, opentransportdata.swiss | Official **OJP 2.0**, token | verified, in use |
| DACH + Eurostar/TGV/AVE/Iberian + Nordic cross-border | ÖBB HAFAS `mgate.exe` | **Unofficial**, fragile | verified, in use |
| **FI + EE** | **Digitransit** - `https://api.digitransit.fi/routing/v2/finland/gtfs/v1` | **Official GraphQL**, registration required | **verified - the endpoint is literally labelled "Finland and Estonia"** |
| NO / Nordic | Entur JourneyPlanner (Transmodel GraphQL) | Official, open | not verified this session |
| LT | VINTRA (national multimodal planner, country-wide GTFS) | API status unclear | uncertain |
| LV | none found (Vivi is a rail operator, not a planner API) | - | **could not find one** |

Digitransit is strategically the best of these: official and documented, no ToS ambiguity, it closes
the biggest Baltic gap by covering Estonia, and it is the **same platform the NAPCORE demonstrator
team builds and operates**. Benchmarking VIATOR-on-NAP-data against Finland and Estonia's
*production* Digitransit is a head-to-head on NAPCORE's home geography using their own reference
implementation as the yardstick.

A missing oracle is itself an output, not just a blocker. Coverage measurement needs no oracle; only
agreement does:

| Oracle present? | What VIATOR can claim |
|---|---|
| Yes | *Agreement* - "NAP data reproduces the incumbent's result" (strong) |
| No | *Coverage* - "a route exists / does not exist at this hour" (weaker, still valid) |

So oracle absence must never block onboarding a country - it is a reported tier, and the absence is
itself a digital-maturity signal about that NAP. That signal has a customer: it is precisely the kind
of finding NAPCORE **Task 3.2** (data quality) exists to collect, which turns BR-6 from VIATOR
excusing a gap into VIATOR producing a deliverable someone actually wants.

**Pluggability status - an honest assessment.**

**Journey side: already pluggable.** `ojp_client` and `hafas_client` both emit the canonical trip
shape (chapter 4) and render side by side in the journey UI. Adding Digitransit or the NAPCORE
demonstrator is one more client following a pattern already implemented four times - OTP, MOTIS, OJP,
HAFAS. Low effort.

**Coverage side: hardcoded to ÖBB.** Three terms of art, since the rest of this section leans on
them: the coverage *sweep* tests every origin-destination pair in a grid; each pair is a *cell*; and
each cell is assigned a *tier* describing how well the two systems agreed (chapter 5 has the eight
tier strings). This is where the work is. The sweep calls
`fetch_oebb_two_step` directly, `_SOURCE_OEBB_HAFAS` is a module constant, the tier vocabulary
contains `one_sided_oebb`, and `external_*` is a *single* column set - so a cell cannot record "ÖBB
said X *and* Digitransit said Y".

Three prerequisites, in this order, before a second oracle lands:

| # | Change | Why it comes first |
|---|---|---|
| **1** | Rename `one_sided_oebb` → `one_sided_reference` | Otherwise the matrix legend becomes a lie the moment a non-ÖBB oracle writes that tier |
| **2** | Child table for per-oracle results, keyed **(cell, oracle)** | The `external_*` columns are one set per cell. Two oracles on one pair cannot coexist without it. `NetworkCoverageResult.external_source` already exists and can be retired into that table |
| **3** | Oracle selectable per run **and** per country | Different regions have different available oracles (see the map above); a global switch cannot express that. Satisfies the per-run and per-country half of BR-5 - the per-request override rides on the compare endpoint's `reference=` parameter |

Note that the good news is real: `external_source` (String) already records *which* oracle answered,
so routing different countries to different oracles is cheap once the child table exists.

---

### 12.6 Risks and sequencing

**Risk 1 - the ÖBB dependency is load-bearing and fragile.** `external_verify.py`'s own docstring is
careful and honest about this, and two things have drifted since it was written:

| Drift | Detail |
|---|---|
| **The neighbouring endpoint already died** | DB's `reiseauskunft.bahn.de/bin/mgate.exe` was silently retired mid-2026. ÖBB's can go the same way, without notice. The entire Mission-A benchmark currently rests on one unofficial endpoint |
| **Volume has outgrown the stated rationale** | The docstring justifies use as *"operator-driven verification of a handful of coverage gaps"* and notes that *"for high-volume use the partner API is the right answer"*. The sweep now queries **every non-skipped cell** - up to roughly 650 pairs per run at about 1 request per second. That is no longer a handful |

Mitigations worth taking:

1. **Cache and persist ÖBB responses per (pair, date)** so re-runs do not re-query. Cheapest, blocked
   by nothing, and it also makes benchmark results reproducible after the endpoint disappears.
2. **Make Swiss OJP the primary oracle wherever coverage overlaps.** It is official and licensed.
3. **Add Digitransit** as the second oracle, which both diversifies away from ÖBB and unlocks FI+EE.
   *Medium cost, not cheap: on the coverage side this one is gated by all three prerequisites in
   12.5.*
4. **Open a conversation with HACON about partner-API terms before scale, not after.**

**Risk 2 - the NAPCORE demonstrator is a moving target.** Between 2026-08-27 and 2026-08-28 the feed
set was renamed `NAPCOREX` → `NAPCOREX-PATCHED`, a `FINNLINES` feed appeared, and ferry service
calendars went from empty to populated, with ferry service ending 2026-08-31 as observed on
2026-08-28. Any benchmark against it must **pin and record the feed set and graph build date** it
compared against, or it measures noise. It is also a dev environment with no availability promise,
and it is unannounced. Internal use as a sanity check is fine *because it is a public,
unauthenticated endpoint*. External framing needs more care: publishing a "VIATOR versus NAPCORE"
scoreboard before NAPCORE has announced the demonstrator would be a poor opening move with *people
better held as allies*, especially while it is visibly mid-build. The far stronger framing is *"we
ran the same corridors through both stacks, here is what both of us miss"*, which hands NAPCORE's
data-quality workstream evidence it currently lacks and positions VIATOR as a peer contributor rather
than a competitor. Same finding either way; better opening move.

**What NOT to do.** Each of these has a specific, checkable reason:

| Do not | Because |
|---|---|
| **Treat MOTIS's `/ojp20` as a shortcut** | It ships today (12.2), but it serves a single session's graph rather than the fanout, and its output fails the official XSD. Useful as a local integration target; not the product, and not a dependency |
| **Copy MOTIS's marshalling approach** | Hand-written XML with no schema check in CI is exactly how it accumulated 23 violations. Bind generated classes, or validate every build - preferably both |
| **Use `openmove/ojp-middleware`** | It was an OJP→OTP wrapper, but it is **archived (Feb 2026)** and targets an OTP **1.5.4** fork. VIATOR's dormant OTP adapter targets 2.9 |
| **Adopt `ojp-java-model` as a dependency** | It is Java; VIATOR is Python. Its value here is the **XSD set it points at**, plus the schema-valid mapping OTP builds on top of it (12.3). Read both; depend on neither |
| **Put the API on an engine** | It belongs above both. See 12.2 and BR-8 |

**Sequencing.** Stage 1 is independent of everything in 12.5 and should ship first, because it is
days of work and it closes the largest competitive gap on its own.

**Scope of `POST /api/v1/compare`, stated here so its blockers can be derived rather than guessed:**
it returns the *live origin-destination comparison* - VIATOR's fanout trips, the selected oracles'
trips, and the alignment scoring for that one query. It does **not** serve stored coverage-run
matrices; those are a different resource and would get their own read endpoint. This matters because
12.5 found the journey side already pluggable and the *coverage* side hardcoded to ÖBB. So the
compare endpoint is gated only by having a journey client for each oracle it offers - **not** by the
coverage child table. The three coverage prerequisites gate the coverage sweep and any future
coverage-results endpoint.

The `one_sided_oebb` rename should land before any second oracle writes a row, and it is cheapest to
do while ÖBB is still the only writer.

| Order | Item | Blocked by |
|---|---|---|
| 1 | Stage 1 REST + API key + OpenAPI | nothing |
| 2 | Rename `one_sided_oebb` → `one_sided_reference` | nothing (do it before a second oracle) |
| 3 | Per-oracle child table, keyed (cell, oracle) | item 2 |
| 4 | Oracle selectable per run and per country | item 3 |
| 5 | ÖBB response cache per (pair, date) | nothing; do it before the next large sweep |
| 6 | Digitransit journey client (FI + EE) | nothing - the journey side is already pluggable |
| 7 | Digitransit as a *coverage* oracle | items 2, 3 and 4 |
| 8 | Stage 2 `POST /ojp` + XSD validation | item 1 (shared plumbing) |
| 9 | Stage 2b `POST /api/v1/compare` with `reference=` selection | item 1, plus item 6 for each oracle offered |
| 10 | Stage 3 SIRI-SX/ET | nothing hard; TEL TSI-driven timing |

---

### 12.7 Invariants and traps

- **The public API must never be an engine's API.** Proxying OTP GraphQL or MOTIS REST would publish
  the commodity part and put someone else's roadmap on VIATOR's critical path. Every published route
  must resolve through the fanout layer (BR-8).
- **An engine's OJP endpoint is not VIATOR's OJP endpoint.** Both MOTIS 2.9+ and OTP 2.9+ serve OJP
  2.0 (12.2), but each serves a single session's graph. Routing a caller there would publish the
  commodity part and silently drop the fanout, the merge and the comparison - the entire product.
- **Validate against the XSD in CI, on every build.** MOTIS ships 23 schema violations because its
  tests diff against its own output rather than against the standard. That is the failure mode to
  design out, not a MOTIS-specific bug. A response that only your own tests accept is not interop.
- **`POST /ojp` carries VIATOR trips only.** The envelope's `siri:ProducerRef` is 0:1, so one response
  has exactly one producer identity. Per-leg attribution through `Leg/ParticipantRef` is legal (12.4)
  but optional and largely ignored by clients today, so an oracle trip inside a `TripDelivery` is
  attributed to VIATOR in practice. A correctness invariant, not a style preference.
- **Never design anything that needs a field on `TripResult`.** It has no `ParticipantRef`, no
  `ProducerRef`, and - unlike `Trip` and `TripSummary` - **no extension point**. Any custom child
  breaks schema validity, and it breaks silently until someone validates.
- **Never average an oracle score with a peer score.** Agreement with ÖBB production and agreement
  with the NAPCORE demonstrator are different claims of different strength. Collapsing them into one
  number destroys the only thing Mission A measures.
- **Rename `one_sided_oebb` before the second oracle, not after.** The moment a Digitransit result
  writes that tier, every historical matrix legend becomes false and no migration can tell which rows
  meant what.
- **One oracle per cell is a schema fact, not a policy.** `external_*` is a single column set; until
  the (cell, oracle) child table exists, a second oracle overwrites the first rather than joining it.
- **A missing oracle is a result, not a skip.** Report coverage-only countries as their own tier.
  Silently dropping them turns a digital-maturity finding into a hole in the data (BR-6).
- **Pin the feed set and graph build date on any NAPCORE comparison.** The demonstrator changed
  materially inside 24 hours; an unpinned benchmark measures its churn, not VIATOR's quality.
- **Stage 2 is marshalling, not research - keep the scope that way.** `ojp_client.py` is 723 proven
  lines. `OJPTripRequest` first, `OJPLocationInformationRequest` second, and validate against the
  official XSDs with lxml. Widening the request vocabulary early is how a weeks-sized task becomes a
  months-sized one.
- **Reference clients must still never raise.** Chapter 4's rule survives contact with the API: any
  new oracle client added for the comparison endpoint must convert every failure into a `status`
  field, or a dead third party takes down VIATOR's own answers.
- **Doc status:** this chapter describes plans. Nothing in 12.3 to 12.6 is deployed, and the module
  paths in 12.3 are proposals. When the code lands, rewrite this chapter as as-built and move the
  open questions to whatever the answers turned out to be.

---

**© 2026 TrackOnPath SAS. All rights reserved.**

VIATOR is designed, developed and owned by TrackOnPath SAS. The software is distributed under the
**Apache License, Version 2.0**. Open-source licensing grants rights of use; it does **not** transfer
ownership of the intellectual property, which remains vested in TrackOnPath SAS. The Licence confers
no right to use the TrackOnPath or VIATOR names, trademarks or logos beyond the reasonable and
customary use required to describe the origin of the work.
