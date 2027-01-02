# CLAUDE.md — VIATOR journey-planner setup

Working notes for AI sessions resuming this project. Concise + structured.
Companion to: `README.md`, `VIATOR-strategy.md`, `VIATOR-technical-spec.md`, `docs/admin-guide.md`.

**Start with `docs/architecture.md` (#242)** if you are new to the code — chapter 2 is the map
(module map, runtime topology, the three principal flows) and every chapter ends with *Invariants &
traps*. This file is the operator's log: state, incidents and recipes. That one is the reference.

Last updated: 2027-01-01 (NeTEx first, GTFS as backup, MOTIS sessions only: a provider's `backup_for` names the provider it backs up, and a MOTIS build gives MOTIS one file of the two (`app/timetable_backup.py`, `worker._MotisBackups`): the backup when the NeTEx provider has no file, when its download's structure check found no course MOTIS reads, or when MOTIS refused it; each NeTEx file of 32 MiB at most is imported alone once after `motis config` (≤30 min a build, verdicts in `graphs/motis/<sid>/_trial/verdicts.json`, a refusal believed 7 days), and a refusal during the import puts the backup's block in `config.yml` and runs the import again (`motis_refused.run_leaving_out_refused(reserve=…)`); format `netex_fr` (French profile, download only); the generated list covers ten countries with "NeTEx first" and an account per portal, or per data set where the portal gives a key for each (Sweden: `SE-NETEX`, `SE-GTFS`; `nap_provider_list.accounts`) (`nap_provider_list`); a build whose inbox holds a NeTEx file sets `timetable.default_transfer_time: 4` (`motis_config.set_change_minutes`) and the GTFS copy then writes the 2 minutes of the stops it leaves at 2 (`gtfs_change_times`, copy key `:default=4`: every GTFS copy is made once more, on eu19 too); **never run on a real MOTIS or a real NeTEx file when written**; a NeTEx file MOTIS reads and takes no trip from is not detected; admin-guide §6.38, multimodal-sessions-design §5). Before it 2026-12-17 (the zip check counts only the entries MOTIS's zip reader refuses: `python -m app.zip_offsets eu19-transit-motis` on the server called ÖBB, NMBS, SBB and Styria unreadable too, but their exports give both sizes of every file as ZIP64 placeholders, and miniz makes its position check only when the compressed size is given in 32 bits (it then reads the ZIP64 field); only DB was refused (1603 of 30943 entries, position placeholder beside a real compressed size); `zip_offsets._refused` replays miniz's two checks (disk not 0 or 1, `position + 30 + compressed size > archive size` when the compressed size is real), the copy rewrites only the refused entries (their ZIP64 field keeps the sizes still given as placeholders), each new position must point at a local header with that member's name (`IndexUnreadable` otherwise), `REWRITER_VERSION` 2; SBB no longer gets a copy it does not need). Before it 2026-12-17 (MOTIS gets a copy of a timetable zip whose index its zip reader refuses: eu19's rebuilds of 16 and 17 Dec ended `unable to open zip at /inbox/eu19-transit-motis/netex/db.zip, error=0` (exit 1, at `tt 97% | Flex`, the feed before `db`), read with the capture of `docker logs` on the import container; DB's export of 16 Dec is 2.09 GiB (1.99 GB on 25 Nov) and gives its members' positions past 2 GiB as ZIP64 placeholders (0xFFFFFFFF + the ZIP64 extra field, as Python's zipfile does past `ZIP64_LIMIT`); nigiri's miniz (motis-project/miniz e857234, also in MOTIS's latest nigiri) checks `offset + 30 + compressed size <= archive size` on the raw 32-bit field (miniz_zip.c 821-825) and calls the zip corrupt; upstream miniz guards that check, nigiri's copy reverted the merge (Mar 2025); `app/zip_offsets.py` (`index_problem`, `write_readable_copy`, `REWRITER_VERSION`) rewrites only the central directory (members' bytes as published, each placeholder's value in its 32-bit field, ZIP64 extra dropped), up to 4 GiB; `worker._motis_zip_index_copy` checks whatever MOTIS reads (inbox file or `_netex`/`_gtfs` copy) and gives MOTIS `graphs/motis/<sid>/_zipindex/<netex|gtfs>/<name>` (the folder name keeps `motis_timezones._netex_file` working); `python -m app.zip_offsets [<session>]`; admin-guide §6.36). Before it 2026-12-17 (a failed MOTIS import keeps its message: on 16 Dec eu19's rebuild ended `motis import failed: exit 1` after 1 h 08 of MOTIS with no reason, because MOTIS 2.11 prints `unable to import: <e.what()>` then its whole configuration (exe/main.cc), which with 105 feeds alone fills the 32 000 characters `tick()` keeps, and `_discard_failed_build` deletes `logs/` with the folder (the import container is `--rm`); `worker._split_motis_error` leaves the configuration out and `run_build_motis` ends a failed import's log with `_motis_log_tail` (MOTIS's logs by time written, the last 12 lines of the last one written, read before the folder goes) and `[viator] motis stopped on an error: …`; admin-guide §6.35). Before it 2026-11-30 (MOTIS's copy of a NeTEx feed loses the stay-seated links that close a loop: eu19's rebuild of 29 Nov was stopped twice by the disk guard at `tt 94% | obb: Parse Files` (exit 137, ~290 GiB written in the `tt` step, 373 GiB free at the second start); an ÖBB-only `motis import --filter tt` reproduced it in 5 min, `logs/tt.txt` +2.2 GiB/min of `ERROR! NOT SORTED: transport_offset=1, offset=0` dumps, RAM ~600 MiB; nigiri 0a08a1c (MOTIS 2.11.2's `.pkg`) reads every `JourneyMeeting` and every `ServiceJourneyInterchange` whose StaySeated is "true" or missing as stay-seated, merged over the zip (`load_timetable.cc` `get_journey_meetings`), and `seated.cc` `build_seated_trips` walks them depth-first with no visited check; ÖBB's export of 29 Nov: 1 805 meetings, none with StaySeated, 67 self-loops, 64 loops (`Debug working docs/diag_obb_seated_links.py`); `_ZipPass` holds members with stay-seated links to the end, `netex_motis_repair.looping_pairs` picks self-loops and DFS back edges over the whole zip, `_cut_seated_loops` removes them; `CONVERTER_VERSION` 8; a member >512 MiB or a zip with base files is not checked; admin-guide §6.34). Before it 2026-11-29 (a MOTIS base file names only its own Operators: on 27 Nov eu19's rebuild stopped at `/motis import` (`"…netex::operätor" key "nmbssncb" not found`, `failed to parse base`, exit 1): NMBS's export added 15 course-less files of one Line each (`line-gr:nmbssncb:132.xml`, ~500 bytes), which the copy reads as shared, hence base files beside `common.xml` (NMBS's only Operator, 13 033 DayTypes), and `_give_lines_their_operator` gave their Lines that Operator; nigiri (18bf63c) reads base files one by one, each seeing only those before it, sorted only by SITE/SERVICECALENDAR/COMMON/RESOURCE/SERVICE in the name (none here: arbitrary order), and resolves a Line's `additionalOperators` with `at`; `_ZipPass.finish` now gives a base file an `OperatorContext` without the base files' Operators; `CONVERTER_VERSION` 7 remakes the cached copies; no course names those Lines; measured with `Debug working docs/diag_nmbs_base_files.py` in the worker; admin-guide §6.23). Before it 2026-11-25 (the stop extract's child gets 3 h of processor time and 4 h of wall clock, 40 and 45 min before: on 25 Nov 2026 SBB's NeTEx (0.68 GB zipped, 39.7 GB unpacked, 23.6 GB in June) and DB's (1.99 GB, 77.9 GB, 58.8 GB in June) each ended `cpu_limit`, each child alone on a core of an idle server, so real exports read under 16.5 and 32.5 MB/s, not the synthetic 60; 3 h read DB down to 7 MB/s and SBB down to 4; a refresh's pass (12 h ceiling) still holds two at their wall clock (`test_station_extract_bounds.py`); the changed limits make every remembered failure count no longer, so the next refresh reads SBB and DB again; admin-guide "Which limit, and what to do"). Before it 2026-11-23 (a rebuild can no longer fill the data disk: on 2026-11-23 a MOTIS import of eu19 hung 20 h at `/motis import` holding ~240 GB, the disk reached 100 %, postgres and web stopped and the deploy failed at `git pull`. `app/disk_guard.py`: a build does not start without `BUILD_MIN_FREE_GB` (30) free beyond the session's current build, and the cancel watcher stops it under that floor or past `BUILD_MAX_HOURS` (12), the reason in the job log; `GRAPH_BUILDS_KEPT` (2, was a fixed 3); every container's log capped at 3 × 50 MB (compose anchor, router template, `docker run` of the builds); the deploy refuses under 10 GB free (exit 6) and prunes unused images older than 14 days; admin-guide §5.6. Before it 2026-11-22 (Grafana and Prometheus are open to platform administrators only, and a client is counted by its own address: nginx's `/grafana/` and `/prometheus/` ask the new `GET /api/auth/proxy-validate-admin` (`require_platform_admin`, 403 for another role) and no longer pass `Authorization` on, while `/api/auth/proxy-validate` stays open to every signed-in role for the per-session engine routes and the station mapping module's include; Grafana takes no password login (`GF_AUTH_BASIC_ENABLED=false`, `GF_SECURITY_DISABLE_INITIAL_ADMIN_CREATION=true`; on an install made before, the built-in admin's password is replaced once, admin-guide §5.5); `security.client_ip` and the limiter's key (`rate_limit.client_key`) are nginx's `X-Real-IP`, never `X-Forwarded-For`, so each rate limit is per client address instead of one counter for the whole site and the audit's `actor_ip` is the address nginx saw; sign-in keeps two counters (`rate_limit.count_login_attempt`: 10/15 min per address and account, 20/15 min per address; admin-guide §6.32)). Before it 2026-11-22 (three checks at the edge of the platform: the per-session engine routes `/otp/<sid>/` and `/motis/<sid>/` carry nginx's `auth_request`, as `/grafana/` does, and forward neither the cookie nor a bearer token (`sessions_orchestrator.render_nginx`): a planner has no authentication of its own; a session's config is checked when it is created as when it is saved (`app/session_config.py`), and the orchestrator checks again the id, the category and the serve heap it renders into the compose fragment; web refuses to start on a published placeholder of `JWT_SECRET` or on one under 32 bytes (`settings.jwt_secret_problem`; admin-guide §5.4, INSTALL.md step 5). Before it 2026-11-18 (DB's German stops are placed by their DHID: DB's NeTEx names its German stations by DHID (`de:09162:100`) with no parent, and run 09d13313 showed #461's EVA numbers placed only the Austrian ones (DE–DE "could not be compared" 2 802 times, unchanged); `station_resolver._dhid` asks a MOTIS/OTP stop whose id (its parent's first) starts with `de:<AGS>:<n>` by that station-level DHID in the series of the new setting `COVERAGE_IFOPT_STOP_SERIES` (default `IFOPT_DHID`, read by `series_setting`, formerly `oebb_stop_series`), after its feed's and EVA keys; the module files its master's `ifopt_dhid` there (MSMM PR asked 18 Nov); admin-guide §6.28). Before it 2026-11-18 (DB's stops are placed by their EVA number: in eu19's `db` feed MOTIS names a long-distance stop by the ScheduledStopPoint that carries its station's EVA number (`DE::ScheduledStopPoint:8100002_DBDB_::`) with no parent, while the feed's extract holds StopPlaces only (`DE::StopPlace:…`), so no DB stop ever found its station and run 4ecb4710 compared 93 % of its cells by position, AT and DE pairs included (already so on 12 Nov, run f7165bd7; measured in the worker 18 Nov: the module holds the `db` extract since 5 Nov, 5 497 StopPlace keys, none of MOTIS's); `station_resolver._db_eva` / `keys_of` now also ask such a stop by that number in the series of `COVERAGE_OEBB_STOP_SERIES`, after its feed's key; FlixTrain points and DHID-named DB stops stay unplaced; admin-guide §6.28). Before it 2026-11-16 (ÖBB's stop list, the station module's 22.20 (the owner's decisions 69-73 of 13 Nov; MSMM #93, v0.3.26): the worker's thread `hafas-stop-list` (`app/hafas_stop_list.py`, started by `worker.main`) adds each ended coverage run with the ÖBB check once (`hafas_place_runs`, the runs already stored at start, then every 10 min) to the cumulative table `hafas_places` (`network_coverage/hafas_places.py`: one row per HAFAS place of type station (`A=1`) at an end of a train leg, its `extId`, name, position, the UIC `gidL` states, calls seen, first/last seen, the legs' operators; the check asks no pass list, so only boarding/alighting/change stations; a bus stop beside a station is never listed), and sends it to the module as the 22.2 extract of the feed `hafas:36f5256aac2ac2c0` (`station_module.hafas_identity` of `external_verify.OEBB_ENDPOINT`; version = sha256 of the places; one operator `ÖBB` so the module's operators guard does not hold every version; `station_extract.write_listed_extract` + `station_extract_upload.send_listed_feed`); `hafas_adapter` keeps every stated UIC in `codes.HAFAS_UIC` (never as `uic`); `ModuleStationResolver` asks an ÖBB number in the stop list (`station_resolver.OEBB_STOP_LIST`) first, then `COVERAGE_OEBB_STOP_SERIES` in order, each only for the numbers the one before places nowhere (`_in_turn`); the cell modal unchanged; the owner accepts the feed on MSMM's Timetable feeds screen with its licence (decision 69); `python -m app.hafas_stop_list [--totals]`; revision `20261116_1200_hafas_places`; admin-guide §11.7). Before it 2026-11-14 (ÖBB's stop numbers are looked up in an ordered list of series: `COVERAGE_OEBB_STOP_SERIES` holds names separated by commas, default `DELFI_stop_key,Trainline_EVA` (the module's 22.19, MSMM #86: Trainline's EVA numbers of stations outside DE/AT), and a number is asked in the next series only when the one before places it nowhere (the module's decision 72; a code of several stations is not silent); `station_resolver.oebb_stop_series` reads the setting, `ModuleStationResolver.resolve` asks in rounds (a feed's stops and the first series at once, then the next series for what is left), the cell modal's `oebb-stops/resolve` per number and series (answer `series` a list, each station its `series`); before #86 is deployed the module answers `Trainline_EVA` with no station; admin-guide §11.6). Before it 2026-11-12 (ÖBB's stop number is not a UIC: `hafas_adapter` keeps HAFAS's `extId` (ÖBB's EVA number) as a stop's `uic` only where `gidL` states the same number (`U`+`×`, Zürich HB 8503000), else it stays in `codes.OEBB_EXT` and the stop is placed by the station module or by position; Paris Gare de Lyon 8700012 vs SNCF 8768600, Milano Centrale 8300046 vs 8301700 made the engine veto the same train ("different first or last station"), run f7165bd7 scored 1 % on cells touching France; and ÖBB's product class `cls` (1, 2, 4, 8, 16, 32) makes a category the mode table lacks (FR, OGV, IRY, RB, RER, S-Bahn filed as `DB`) RAIL instead of OTHER; `tests/unit/test_oebb_stop_numbers.py`, admin-guide §6.28; runs before are not comparable there). Before it 2026-11-08 (the pages listing every cell of a coverage run no longer load every cell's journeys: `runner.get_run_with_results` reads a JSON column only when asked (`results_query`, the others deferred with `raiseload`): the run view polled every 5 s none, the share page `external_alignment_detail`, the download that too and `external_journeys` only up to 500 rows (`count_results` first); a 123-hub run's share page timed out (502) loading them; `tests/unit/test_coverage_result_columns.py` pins the columns, admin-guide §6.31). Before it 2026-11-08 (the coverage ÖBB check asks later pages: after page 1, one `TripSearch` a page from just after ÖBB's last departure until it reaches the cell's last VIATOR boarding, at most `COVERAGE_VERIFY_MAX_PAGES` (default 3, 1 = as before), `oebb_journeys.fetch_cell_answer`; the scored and stored ÖBB journeys span every page; `oebb_pages` in the cell's detail; §2 "same time range" row, admin-guide §6.30). Before it 2026-11-06 (the journey keys keep the date: `signature._round_minute` gives `YYYY-MM-DDTHH:MM`, so `trip_signature` (the fanout's merge, `journey_trips.trip_signature`) and `transit_fingerprint` (pagination and federated dedup) no longer merge or drop the same train on another day; the merge lists a session once per result with its shorter journey; the OTP-vs-MOTIS grid sorts on the time its cells show, `_engineSessionRow`; found on Tallinn-Riga, 6 Nov). Before it 2026-11-05 (#304 OTP vs MOTIS: the /journey OTP-vs-MOTIS grid's rows are the matching engine's pairs (`comparisons.engines`, built-in `journey_engines`, 60 s, no settings; `api/journey._engine_sides` picks one journey per merged slot and engine from the slot's `_journeys`, never sent, and sends `engine_journey_ids`; `_compare_with_references` became `_compare_journeys`); the page's own pairing and walk-free signature are gone, the walk-legs toggle changes durations only; not browser-checked before merge). Before it 2026-11-05 (#304 /journey: `/fanout` compares VIATOR's journeys with ÖBB's and OJP's by the matching engine (`journey_reference`, `JOURNEY_MATCH_*` settings, "Journey matching" on the config page; `api/journey._compare_with_references`, in a thread) and sends `comparisons.hafas` / `.ojp` (pairs, one-side journeys, reasons as sentences); ÖBB's paired grid reads them (the page's own first-boarding pairing and its train-label warning are gone), OJP's tags and strip keep their shapes; stations placed by the module for the comparison only, never sent (decision 68), 4 s a search; the OTP-vs-MOTIS grid unchanged; not browser-checked before merge). Before it 2026-11-05 (#304 coverage pages: the cell modal, the report and the share page list why a cell scored so, under its tier (`alignment.explain_cell` → `CellTripsDirection.alignment_lines` and the report cells' `alignment_lines`, words from `matching.reasons.SUMMARIES`), and mark a VIATOR trip after ÖBB's last connection (`outside_reference_window`, `api…network_coverage._with_window_marks`, the run's frozen tolerance); plain text, escaped, no ids: the share projection is unchanged; not browser-checked before merge). Before it 2026-11-05 (#304 coverage scoring: the ÖBB check scores a cell with the matching engine, profile `coverage_alignment` (`alignment.compute_alignment` → `CellAlignment(score, tier, detail)`; credits 1.0 same_service / 0.7 probably_same, same normalisation and tiers), M9 window (`alignment.reference_window`), the detail in `network_coverage_results.external_alignment_detail` (revision `20261105_1200_alignment_detail`), `COVERAGE_MATCH_*` settings frozen in `execution_snapshot`, station ids placed per session by `runner._SweepStations` for the scoring only; scores before and after are not comparable; admin-guide §6.28). Before it 2026-11-05 (#304 engine: `app/journey/matching/`, `compare(left, right, profile)` on canonical journeys, gates G2–G4, score, verdict, one-to-one pairing, reasons with their sentences, profiles `journey_reference` / `journey_engines` / `coverage_alignment`; pure, no I/O, not wired yet (the `/journey` then coverage wiring follow); design changelog "as built"). Before it 2026-11-05 (#303 PR 5: `app/journey/station_resolver.py`, the `StationResolver` backed by the station module's server-only bulk call `POST /internal/v1/stops/stations` (`station_module.stop_stations_outcome`, MSMM design 22.18, decision 68: no person's limits, the module's own 100,000 keys a day, ids only); not wired yet, #304's engine will; §3). Before it 2026-11-04 (#303 PR 4b: the coverage cell modal, the downloaded report and the share page read canonical journeys through `app/static/js/canonical_view.js` (the report embeds it as a script element built server-side, `canonical_view_script()`: no `|safe` in the template); the cell-trips API sends each trip's `journey` and ÖBB's `external_journeys` (the share endpoint projected by `coverage_share.shared_journey`: no stop ids, codes, coordinates or references); `VerifyLeg`/`VerifyItinerary` are gone; #227's review fixed: the walk-free header is the first ride's departure → the last ride's arrival from UTC instants, the summary's best says door to door, one toggle per section kept in step without a duplicate id, a row's chip and its hiding come from the leg's kind). Before it 2026-11-04 (#303 PR 4a: **the migration `20261104_1200_canonical_storage` deletes every recorded journey search and every coverage run** (owner decision D1); `journey_trips.journey` stores the canonical journey (no `legs`), `network_coverage_results.external_journeys` ÖBB's answer as canonical journeys (no `external_itineraries`); the coverage runner works on canonical journeys (`fetch_journeys`, dedup on the fingerprint's `strict_key`, window on the first boarding), the ÖBB check goes through the HAFAS adapter (`network_coverage/oebb_journeys.py`; its own parser is gone, a time past midnight is now right), the scorer reads the same leg dicts as before (D5); the cell modal, export and share page still get today's shapes, converted at the API (PR 4b moves them); `fetch_plan` of the OTP/MOTIS clients and `verify_via_oebb_hafas` are gone). Before it 2026-11-04 (#303 PR 3b: `/fanout` and `/plan` answer in canonical journeys (JSON per `docs/schemas/canonical-journey-v1.schema.json`), the federated planner stitches canonical journeys, the journey page reads them through one view module `app/static/js/canonical_view.js` (display model, `_canonical` for the `{}` inspector; no engine payload sent any more); the recorder still stores today's trip dicts until PR 4). Before it 2026-11-04 (#303 CanonicalJourney: the provider-neutral model in `app/journey/canonical/`, the four provider adapters in `app/journey/canonical_adapters/` (PR #433); since PR 3a the four clients build their trip dicts through the adapters and the temporary bridge `canonical_adapters/trip_dict.py`, removed when storage and coverage read canonical journeys (PR 4); design and the #304 matching engine design in PR #432, `docs/canonical-journey-design.md`, `docs/journey-matching-engine-design.md`). Before it 2026-11-03 (docs only: Austria's rail data set 67, VIATOR's `obb.zip`, holds ÖBB, Raaberbahn/GYSEV, Montafonerbahn, WESTbahn and ÖGEG only; GKB, Steiermarkbahn and all local transport are in the regional NeTEx data sets 59–65, so eu19 had no GKB train; `docs/nap-feed-resolvers.md` "Austria: the regional data sets", admin-guide §6.26; one licence covers every data set of that portal, accepted once per account; the portal's full list of data sets; Postbus has no data set of its own and is probably partly missing). Before it 2026-10-31 (a rebuild waits for its session's refresh: `worker._next_pending_job` + `refresh_progress.running_for`, also in the claim; a refresh queues its rebuild with its first new file, and with a 60 s debounce the build started on half the files while the next file queued a second job; a session's config `build_max_memory` ("Always for this session") makes every rebuild max-memory, those a refresh queues included, `ingestion.wants_max_memory`; admin-guide §6.25). Before it 2026-10-30 (a GTFS zip with padded fields gets a trimmed copy for MOTIS, `app/gtfs_motis_clean.py`, `graphs/motis/<sid>/_gtfs/`: Renfe Cercanías served no station; §2 MOTIS quirks, admin-guide §6.24). Before it 2026-10-29 (the MOTIS copy gives a mode-less Line rail/bus and copies a Line's own OperatorRef into `additionalOperators`, the only place MOTIS reads an operator: six NeTEx feeds had no operator in MOTIS; `CONVERTER_VERSION` 6; §2 MOTIS quirks (4)–(5), admin-guide §6.23). Before it 2026-10-29 (Belgium's NMBS NeTEx loaded no train in MOTIS: the build copy renames shared files as base files `_1_1_SCHWEIZ_<name>` when line files take their day types from them, rewrites a day type given a period AND single dates, and streams a calendar frame over 64 MiB; §2 MOTIS quirks, admin-guide §6.23). Before it 2026-10-28 (the MOTIS build copy of a NeTEx zip also repairs courses that skip pattern points, Lines of another file and dangling ParentSiteRefs, `app/netex_motis_repair.py`: ÖBB still lost 247 of 431 files after the zone fix; §2 MOTIS quirks). Before it 2026-10-28 (a MOTIS build gives every NeTEx feed its provider's country zone, `default_timezone`, `app/motis_timezones.py`: ÖBB's NAP file declares none and MOTIS dropped all 432 files; the rebuild log ends with MOTIS's loader errors from `logs/tt.txt`; §2 MOTIS quirks). Before it 2026-10-27 (the cell modal names ÖBB's stops by the station module's station for ÖBB's stop number: `station_module.resolve_code_outcome`, `POST .../oebb-stops/resolve`, `COVERAGE_OEBB_STOP_SERIES`; §3). Before it 2026-10-27 (one Refresh sends every stop extract: the refresh's pass waits for each feed, survives a web restart, and the refresh block ends with a verdict line, Complete / Complete with problems naming the feeds the module lacks). Before it 2026-10-27 (#418: the ÖBB sweep saves each answer as it comes and records its progress, `verify_progress.SweepWriter`, `verify_*` columns, pill "verifying", a resume asks only the cells left; §2, §8). Before it 2026-10-26 (#411: the hub picker's slug and short label from the name in Latin letters, `network_coverage/translit.py`; a display name for every bundled country, `osm_geo.BUNDLED_COUNTRY_NAMES`). Before it 2026-10-24 (#397: no async web handler makes a blocking call on the event loop; one shared MOTIS client per loop; one DB cancel check before a run's pairs; the web event-loop lag gauge and its alert). Before it 2026-10-23 (#392 durable part: coverage runs execute in the worker's coverage executor, claimed with a heartbeat and resumed after a restart; web never runs or fails a run). Before it 2026-10-23 (#398: Add/Edit hub picks its station in the module, country + name, `POST .../hubs/pick`). Before it 2026-10-22 (#392: a coverage run makes no blocking call on the web's event loop; startup WARNING names the runs a web restart ended). Before it 2026-10-15 (refresh progress steps after a download: verifying, checking structure with its bytes, storing, time per task; the slot copy off the event loop; before it the refresh progress record and block, #359; before it 2026-10-14: stop extracts of large national archives: ratio guard, NeTEx skip filter, remembered failures, smallest feeds first). §2/§3/§5/§7
curated through #245; #206–#227 triaged in the same pass.

**Rule: no query string and no token path in logs or spans.** Any URL that reaches a log line or an
OpenTelemetry span goes through `app/url_redaction.py` (already wired: uvicorn access filter,
structlog processor `redact_urls`, worker `RedactingFormatter`, `RedactingSpanExporter`; nginx mirrors
it with the `viator_redacted` log format and `error_log … crit`). Never log a URL around that path,
never add a secret-bearing or typed parameter to `SAFE_QUERY_KEYS`, and give a new route with a token
in its path its prefix in `TOKEN_PATH_PREFIXES` and in nginx's maps; after editing `nginx.conf`, restart
the nginx container (`nginx -s reload` keeps the old single-file mount). Put a secret or typed text in a
request body or header, never in a URL (`docs/architecture.md` ch. 9 traps, admin-guide §5.4).

**Read §7 items 1 and 2 before writing any coverage code.** `main` currently ships one PR whose own
title says DO NOT MERGE, and endpoint-UIC matching has never worked in production.

---

## 1. Objective + scope

**VIATOR** is a rail journey-planning **demonstrator** — not a production planner. It exists to **validate cross-border routing quality** by comparing the same OD query across multiple engines: VIATOR's own MOTIS/OTP, Swiss OJP reference, ÖBB HAFAS. Owner: TrackOnPath SAS (`patrick.heuguet@trackonpath.com`).

**Two main UIs:**
- **Search page** (`/journey`): one OD query → results from each enabled engine, optionally side-by-side comparison, with an honest "excluding walk legs" toggle and per-engine ÖBB/OJP reference panels
- **Network coverage matrix** (`/admin/network-coverage`): N×N origin→destination grid across selected hubs, run as a batch job, with a viridis ÖBB-alignment heatmap overlay and a click-cell VIATOR/ÖBB side-by-side detail modal. A "Download HTML" export produces a self-contained offline report mirroring the same heatmap.

Operator-driven (no end-user surface). Multi-session: each MOTIS/OTP session = one country/region timetable (`eu19` = 19-country EU via MOTIS, `ch-multi`, `eu-rail`, `eu11`, `sp-rail` MOTIS; `nap-fr-rail`, `nap-de-rail`, `nap-ch-rail`, `nap-sp-rail`, `nap-eu-corridors` OTP).

---

## 2. Architecture decisions (already made)

| Decision | Rationale | File:line / PR |
|---|---|---|
| Multi-MOTIS/OTP-session orchestrator | One docker container per session; sessions hot-swap on rebuild | `app/sessions_orchestrator.py` |
| **Coverage runs execute in the WORKER's coverage executor, never in web** (#392 durable part): web's POST creates the row `pending` and returns; `executor.CoverageExecutor` (a thread of `python -m app.worker` with its own event loop) polls every 10 s, claims atomically (`claim_next_run`: `SELECT … FOR UPDATE SKIP LOCKED`, then `running` + `claimed_by` + `heartbeat_at=now()` in one txn; a resume first, then the oldest pending; `COVERAGE_MAX_CONCURRENT_RUNS`, default 1), beats `heartbeat_at` every 30 s (`WHERE claimed_by=me AND status='running'`); a `running` run with no holder (released at SIGTERM by `worker._start_coverage_executor`: `claimed_by=NULL`, `heartbeat_at`=release time; or left by an old web) or a heartbeat >180 s old/NULL is claimed again = **resume** (`resume_count`+1, `summary.resumes` with `kind` release|crash). Only **crash** resumes (holder still set, heartbeat stale) count: past `COVERAGE_MAX_RESUMES`=5 of them → `failed`, `summary.resume_limit_reached` + `failure_reason` (shown on the page, `RunSummary.failure_reason`). An executor never re-claims a run in its own `_active` (`exclude=`). A transient DB error in phase 1 or a pair write is retried, then `runner.RunNeedsResume`: the run stays `running`+claimed for a crash resume (no settle); completion raises it too when a frozen pair has no result row (recount guard). The resumed run reads hub ids + knobs frozen at its first execution (`execution_snapshot`) and skips pairs that already have a result row. Stop = `cancel_requested_at` (read by the runner's DB check → in-process Stop → `cancelled` as before); a queued run, or a running one no live executor holds (`executor.cancel_unheld_run`), is cancelled by the route; a claim cancels a paused run with a Stop click instead of resuming it. A lost claim → `runner.abandon_run` (no terminal write); completion commits only while still claimed and still `running`, re-read under the row lock (#406). Web startup no longer marks runs failed | A full eu19 run is ~14 h; any web restart (deploy, autoheal, the unexplained 22 Oct one) ended the run in web and startup marked it failed (two lost that week). Exact resume rests on two facts: a pair's journey search (savepoint) + result row + counter increments are ONE txn (`runner._record_then_persist`; a kill commits none of it, so no orphan search), and `unique_result_per_run_pair` refuses a duplicate. **Never split that txn, never drop the done-pairs skip, the FOR UPDATE SKIP LOCKED or the heartbeat UPDATE** — `tests/integration/test_coverage_executor.py` kills/resumes/compares and catches each (mutation-checked). Thread in the worker rather than a new service: one image/process, no deploy-script change; the coverage code then shares a process with the docker socket | `app/network_coverage/executor.py`, `runner.py` `_phase1_snapshot_and_start` / `_frozen_inputs` / `_finalise_completed_run`, `worker.py::_start_coverage_executor`, alembic `20261023_1200_coverage_claim` — #392 |
| **A coverage run makes no blocking call on the web's event loop** (#392): every DB call of the runner goes through `runner._off_loop` (dedicated 2-thread executor `_DB_EXECUTOR`: phase 1, the DB cancel check `_run_stopped`, the recorder `_record_pair_journey_search`, the result row + counters, the fan-out merge, the terminal writes); the completion phase (recount + verify sweep, one shared ORM session) runs whole on a private loop in its own thread (`_run_on_private_loop`); `/healthz` and `/healthz/version` are `async def` constants (no request thread, never the DB) | The run shares web's loop with every request and the HEALTHCHECK (10 s timeout, 3 retries). The recorder makes 2–3 SELECTs per leg (trip signature: `stations_xref`, `route_aliases`), ~550 statements a pair, all on the loop: on 22 Oct health checks took 9–17 s mid-run, then an unrequested restart (origin under investigation in #392) ended a 3h40 run. Harness `tests/integration/test_coverage_web_health.py` (real runner, real Postgres, fake MOTIS): before, 30 590 statements on the loop and ~2 s worst health latency; after, none and ≤0.14 s. Results, order (recorder then result row), counters and cancel are unchanged. **Never call `SessionLocal()` or any blocking function from a coroutine in the runner**; the harness counts SQL on the loop thread and fails on one. Since the durable part the run's loop is the worker executor's, which also carries the heartbeat: a blocked loop would make the run look abandoned | `runner.py` `_off_loop` / `_run_on_private_loop` — #392 |
| **No `async def` web handler makes a blocking call on the event loop** (#397): a handler that awaits nothing is a plain `def` (thread pool: login, register-confirm, password-reset-confirm, check-token, bootstrap — each bcrypt ~0.3 s); one that awaits an engine/module/SMTP runs every database step through `db_steps.db_step` on the request's session, one step at a time (anyio's 40 threads while the session holds no connection; a 16-thread limiter once it holds one, so a commit never queues behind sync handlers waiting for an exhausted pool) (fanout/plan/replay/geocode/hub routes/verify-external/refreshes/uploads/NAP import/SMTP test/credential login check/Trainline refresh; `federated_planner` and `trainline.refresh` offload their own IO). Values needed after a commit are read in the thread before it (a lazy reload on the loop is a query on the loop). `motis_client` shares one `httpx.AsyncClient` per event loop (a new one cost ~19 ms on the loop per call), `Connection: close`, no connection cap, no keep-alive, per-request timeouts unchanged; closed at web shutdown and at the executor loop's end. Gauge `viator_web_event_loop_lag_seconds` (max lag of a 0.25 s timer over 60 s) → alert `WebEventLoopLagHigh` (`max_over_time(...[2m]) > 1` for 5 min: a stale marker from a scrape lost to a stall does not reset it; `rules/web.yml`, promtool-tested) + panel on "VIATOR — Resources" | Measured on PostgreSQL 16 (harness `tests/integration/test_web_loop_health.py`: fanout, plan, login, geocode, hub resolve, verify-external, replay, every statement slowed by 30 ms): before, 324 SQL statements on the loop thread and a 5.1 s worst `/healthz`; after, none and 7 ms. With a fast local DB the worst was 0.3 s (one bcrypt login). **Never add a sync DB call, file read/write or CPU-heavy step to an `async def` route; never share the request's session between two threads at once** (no `run_in_threadpool` inside a `gather`). Remaining on the loop on purpose: the ROLLBACK of a refresh's error paths, small JSON state files, Jinja rendering | `app/api/journey.py`, `app/api/auth/routes.py`, `app/api/admin/sessions.py`, `app/journey/motis_client.py`, `app/db_steps.py`, `app/metrics.py::LoopLagMonitor` — #397 |
| Cooperative cancel = in-memory `asyncio.Event` + DB-status check | SQL UPDATE alone wasn't reaching the runner; PR-186 added DB check | `app/network_coverage/runner.py` |
| K-slot time-slicing (K=6 default, 4h slots) | Apples-to-apples cross-engine + avoids per-pair timeout cliffs | PR-3 (#184); knobs in `CONFIG_SCHEMA` |
| `platform_config` table for runtime tuning | Operator can tune 17 `COVERAGE_*` knobs without redeploy | `app/config_schema.py` + `/admin/config` UI |
| Country filter must be threaded through BOTH `create_run` AND `execute_run` | PR-187 fixed regression where filter was dropped at exec time | `runner.py` |
| Cross-engine itinerary matching via `transit_fingerprint` | DB-free, UIC-normalised, was built for OTP-vs-OJP federation | `app/journey/signature.py` |
| `first_transit_leg_departure_utc` is the canonical "trip departs" timestamp | Excludes walk-leg start so OTP/MOTIS (`startTime`=walk) align with HAFAS (=board time) | `app/journey/trip_normalize.py` (PR-3) |
| ÖBB HAFAS as journey comparison engine | Mirrors OJP pattern; reuses `external_verify.fetch_oebb_two_step` adapter | `app/journey/hafas_client.py` (PR-185 / #185) |
| ÖBB alignment heatmap (9 tiers incl. one-sided + no-data) | Replaces broken binary "disagrees" filter (white-matrix bug: PR-E only verified failure cells, so `status='ok'` cells had NULL `external_ok` and were all hidden). Viridis palette, WCAG-AA contrast | PR-195 (#195, "PR-196a") |
| Sweep verifies EVERY non-skipped cell (was failures-only) | Root fix for the white-matrix bug above; sweep cost grows ~12× | `runner.py::_maybe_run_external_verify_sweep` |
| **The ÖBB sweep saves each answer as it comes and records its progress** (`verify_progress.SweepWriter`): every 25 answers or 5 s, one short txn that first UPDATEs the run row (`verify_done`, `verify_progress_at=now()`) `WHERE status='running' AND claimed_by=<executor>` — the fence, whose row lock keeps a cancel/claim out until the answers commit — then bulk-UPDATEs the rows' `external_*` (`SAVED_FIELDS`); `lock_timeout` 5 s; a failed write keeps its answers for the next; a fence matching nothing stops the writer and the sweep. The completion's commit still writes every answer. A resume asks only cells with `external_verified_at` NULL (only the sweep sets it). Page: pill **verifying** (held running run with `verify_started_at` set; outranks "stopping", since a Stop does not interrupt the completion), progress line + bar + time left at the current attempt's pace (`verify_done_at_start`), modal "ÖBB not asked yet" | A 12 882-cell sweep at ~1 cell/s takes 4–7 h; everything stayed in the completion's session until its one commit, so the page looked stuck at 100 % of pairs for hours, every cell read "no itineraries found" (= not asked), and a deploy threw the answers away and restarted from zero (prod, 26–27 Oct). Works only with `SessionLocal(autoflush=False)`: the completion's session never flushes its dirty run row, so the writer never waits on it. A SQL cancel now stops the sweep within seconds (it ran to its end before) | `app/network_coverage/verify_progress.py`, `runner.py::_maybe_run_external_verify_sweep` / `_verify_cell`, `api/admin/network_coverage.py::_display_status` / `_verify_seconds_left`, alembic `20261027_1200_verify_progress`, tests `test_coverage_verify_progress.py` (unit + integration) |
| **Since #304 the cell is scored by the matching engine** (`alignment.compute_alignment` → `compare(viator, oebb, coverage_alignment)`: credit 1.0 a `same_service` pair, 0.7 a `probably_same` one, `credits ÷ max(min(v,3), min(o,3))`, the nine tiers; M9: only VIATOR journeys within ÖBB's span; `external_alignment_detail` says why; stations by the module's id, else codes, else position for a time-matched leg; admin-guide §6.28). *The rest of this row is the history of the scorer #304 replaced:* exact `transit_fingerprint` match (1.0) + train-number-guarded ±5min fuzzy fallback (0.7), both behind an endpoint-UIC equality guard, both reading ÖBB's times in UTC (the HAFAS adapter converts Europe/Vienna once, since #303 PR 4a) | The fuzzy tier avoids false-positives on high-frequency corridors (same endpoints/minute, different trains). **Two preconditions decide whether either tier ever fires.** (1) ÖBB's Vienna wall clock must be made UTC first (#220; `_oebb_naive_to_utc_iso` until #303 PR 4a, the HAFAS adapter since) or the ÖBB side is a whole CET/CEST offset out and nothing matches. (2) `_is_fuzzy_candidate` requires both spines to share `(first_UIC, last_UIC)` and returns False *there*, before the train number is read — and `extract_uic` does not return UICs (see §3), **so the guard rejects essentially everything on main today.** #226 would have removed it; it was closed unmerged (§7 item 2) | `alignment.py` `_endpoint_uics` / `_first_train_number` / `_is_fuzzy_candidate` (~:194–257) |
| **One clock per coverage run**: `run.depart_at` is an instant anchored in that run's `window_timezone`; `reference_date` is DERIVED from it and never defaulted; ÖBB's persisted `dep_utc`/`arr_utc` are naive **Europe/Vienna** wall-clock strings that must be localised at every boundary | Before #224 `reference_date` defaulted to "tomorrow at run-create time" while every comparison anchored on `depart_at` — the K-slot grid searched one calendar day and the ÖBB sweep queried another. **Every `external_alignment_score` persisted before 2026-07-08 is structurally invalid.** #220 fixed the other half: the `_utc` suffix is aspirational (`_hafas_time_to_utc_iso` skips the conversion deliberately, for hot-loop simplicity), so both tiers saw a whole CET/CEST offset. #225 is the recovery PR — redefining what `depart_at` *means* broke four consumers that had been round-tripping the typed wall clock by accident | `runner.py::_anchor_reference_date`, `alignment.py::_oebb_naive_to_utc_iso`, `external_verify.py::_to_oebb_local`, `api/admin/network_coverage.py::_depart_at_local_iso` — #220, #224, #225 |
| **Both engines must be asked about the same time range** — and the fix runs in OPPOSITE directions per surface: coverage narrows VIATOR down to ÖBB, `/journey` widens ÖBB up to VIATOR | ÖBB HAFAS `TripSearch` is hardcoded `numF=5` — "the next 5 connections from one anchor", NOT a time span — while a coverage cell's VIATOR list spans the whole K-slot day. Comparing them scored `No overlap 0.00` on cells that visibly agreed. Paginating ÖBB across all K slots in the sweep was considered and REJECTED (high cost, low value), so on coverage the filter is the contract (M9 since #304). **Since 2026-11-08 the sweep pages ÖBB part of the way** (`oebb_journeys.fetch_cell_answer`): from one minute after ÖBB's last departure, one `TripSearch` a page between page 1's lids (`external_verify.fetch_oebb_trip_search`), until it reaches the cell's last VIATOR first boarding less the tolerance (`alignment.last_boarding_to_cover`), at most `COVERAGE_VERIFY_MAX_PAGES` (default 3; 1 = one page; run 4700065d: one page spans a median 3.8 h vs VIATOR's 6.3 h, 3 pages cover 72 % of the directions that needed more); same dedup / empty-page / all-dups / budget (2 × `COVERAGE_VERIFY_TIMEOUT_S`) / page-2+-error-is-partial rules as `/journey`, `COVERAGE_VERIFY_SLEEP_MS` before each later page; the stored and scored ÖBB journeys are every page's, so M9's span covers them all; `oebb_pages {asked, stopped, error?}` in the cell's detail; a run frozen before keeps 1 page on resume (`_config_from_snapshot`). The sweep runs after the last pair, so extra pages lengthen the "verifying" phase. `/journey` has one pair so pagination is affordable, but HAFAS's window is fixed before the concurrent fanout finishes, so it overshoots and is clipped afterwards. The anchor-advance + dedup loop lives ONCE in `trip_normalize`, shared by `ojp_client` and `hafas_client` — two copies had already drifted | `alignment.py::filter_trips_from_depart_at`, `hafas_client.py::fetch_plan_paginated`, `trip_normalize.py`, `api/journey.py::_truncate_hafas_to_viator_window` — #221, #223 |
| SBS paired grid: **since #304 the rows are the matching engine's pairs** (`/fanout`'s `comparisons.hafas`, profile `journey_reference`), and it dispatches ONLY when ÖBB HAFAS is the sole reference column and the comparison is there | Before #304 the page paired on the exact `first_transit_leg_departure_utc` (#222) and warned when a matched row's train labels differed; the engine now pairs within a tolerance, checks stations and train numbers, and its reasons are the note under a row ("Probably the same service · line labels differ: …"). Any OJP-involved layout keeps the independent-columns `CompareGrid.renderGrid` path. Nothing is dropped: an unpaired journey keeps a row with a "— not found by …" placeholder and why | `templates/journey.html::renderViatorOebbPairedGrid`, `api/journey.py::_compare_with_references` — #222, #304 |
| **Unauthenticated share link `/share/coverage/{run_id}` on its OWN router** (`app/api/coverage_share.py`), never under `/api/admin/*` | The run id IS the capability token — `gen_random_uuid()`, 128 bits — and this router deliberately has no listing route to discover one. "Unlisted, not secret", matching the data's real sensitivity. Own-router placement makes the missing auth structural: it cannot inherit `require_platform_admin` by accident, and an admin-wide auth change cannot silently break it. The 60/min limit is anti-scraping, NOT anti-guessing. **Never add a listing route.** Governing invariant: the public endpoint reveals only what the share page renders — #215 stripped `external_itineraries`, #216 made the page render the side-by-side and removed the strip. **Do not "re-fix" that**; the strip is still in git history with a security rationale and reads as a regression. Since #303 PR 4b the journeys are canonical JSON, which carries more than the page draws: the per-cell endpoint sends each one through `coverage_share.shared_journey` (names, times, labels, mode; no stop ids, codes, coordinates or references) | `app/api/coverage_share.py` (rationale in the module docstring); guards in `tests/unit/test_coverage_share.py` — #211, #216 |
| Share page and downloaded export are two deliberately DIFFERENT tiers: the share page embeds no trip detail (`lazy_trips`, fetched per cell at 120/min); the download embeds full detail only up to `_EXPORT_LEG_DETAIL_MAX_PAIRS = 500` rows, then keeps summaries and drops legs | An 8742-pair run pegged `web` at 128% CPU / 13.75 GB and never returned. Legs are ~1.7 KB/trip and ~90% of report bytes, so #214's per-cell trip cap still left a ~150 MB page: nginx's proxy timeout cuts it ("cannot download") and no browser opens it ("cannot open"). Lazy = a constant few-MB page at ANY run size. The no-legs query projects explicit columns so ~372 MB of legs JSON never leaves Postgres. The result rows follow the same rule: `runner.get_run_with_results` reads ÖBB's journeys (`external_journeys`) only for the small download and `external_alignment_detail` only for the share page and the download, never for the run view polled every 5 s (a 123-hub run's share page timed out on them, 8 Nov 2026). Lazy-fetch bookkeeping lives in a `Map` keyed by `pairKey` and must never be written onto the shared `CELLS` objects — the raw-JSON panel serialises them verbatim | `api/admin/network_coverage.py`, `templates/admin/network_coverage_export.html` — #214, #215 |
| Coverage fetches retry ONLY connection-level errors (`httpx.ConnectError`, `RemoteProtocolError`, `ConnectTimeout`) with 5s/15s/40s backoff (±20 % jitter; a Stop is checked before and after each backoff sleep). The retry wraps the whole K-slot fetch and fires only when EVERY slot fails to connect; a connection error on only some slots is not retried and those slots' trips are missing from the partial result (per-slot retry: follow-up). Worst case per pair: 4 × ceil(slots ÷ slots in parallel) × 5 s connect timeout + 60 s backoff, for MOTIS about 90–110 s with the defaults (6 slots, 3 at a time) and 110–130 s at 2 at a time; similar for OTP, whose connect timeout is now 5 s too; MOTIS healthcheck probe budget widened to `wget --timeout=15` / docker `timeout: 20s`, `interval`/`retries` untouched | A bounced session takes 90–180 s to cold-boot and every pair scheduled in that window used to persist as a wrong `'error'` cell — one transient bounce became dozens of misleading matrix cells. A bounce landing MID-request surfaces as `RemoteProtocolError`, not `ConnectError` (#209). A `ConnectTimeout` means the request never reached the engine (accept queue briefly full under load), so it says nothing about the pair; httpx makes it a timeout, not a `ConnectError`, hence named on its own (#388). Read and write timeouts, `PoolTimeout` (fresh client per call, so only local contention), HTTP errors and bad shapes must NOT be retried — a genuinely broken pair should report fast. Widening only the probe budget stops "briefly busy with real work" reading as "hung" without softening zombie detection | `runner.py::_call_with_connect_retry` / `_slot_failure`, `otp_client.py::_plan_timeout`, `sessions_orchestrator.py::_MOTIS_SVC_TEMPLATE` — #207, #209, #388 |
| **Coverage runs check their engines** — before the pairs (also at a resume, when pairs are left), each engine the run asks (its session's, or every session of a fanout) must give an HTTP answer, any status, to the GET its container health check makes (MOTIS `/`, OTP `/otp/`: `motis_client.health_url` / `otp_client.health_url`), within 3 probes 20 s apart (10 s timeout each); else the run ends `failed`, no pair asked, `failure_reason` "the routing engine did not answer, so the pairs left were not asked: session <sid> (MOTIS) …". During a single-session run, `COVERAGE_ENGINE_DOWN_PAIRS` (default 10, 0 = off, frozen with the run) pairs in a row failing on a connection error (`_CONNECT_RETRY_EXCEPTIONS`, after their 5/15/40 s retries) stop it like a Stop, and it ends `failed` ("… stopped answering …"), not `cancelled`; an answer or any other error starts the count again, and a Stop click's own connection errors are not counted. Fanout runs: the check before the pairs only | 22–24 Nov 2026: eu19's MOTIS could not start (`exec "/motis": stat /motis: no such file`, its container broken after a rebuild without max-memory) and an AT/DE/FR run, through 7 resumes, asked every pair of the stopped engine: only error cells, read at first as a coverage collapse. Any HTTP status counts as alive (MOTIS answers 400 on a bare API call); only transport errors count as down (name not resolved = container gone, refused = starting or stopped, 10 s of silence). A read timeout restarts the count: the engine accepted the request | `runner.py` `_check_engines_before_pairs` / `_engines_not_answering` / `_engine_answers` / `_count_pair_outcome` / `_stopped_for_engine_down`, `config_schema.py` `COVERAGE_ENGINE_DOWN_PAIRS` |
| Coverage runs are HARD-deleted; hubs stay SOFT-deleted; delete returns 409 while `status=='running'` | A run is referenced by nothing (`NetworkCoverageResult.run_id` is `ondelete=CASCADE`), so one clean DELETE; a hub is referenced by many historical runs' `hub_id` strings with no FK, so it can only be deactivated. The 409 is not tidiness — deleting an in-flight run races the executor about to write terminal-state fields onto that row; delete reads the row `FOR UPDATE` so it cannot race a claim (#392) | `api/admin/network_coverage.py::delete_run` — #206 |
| Country band hues confined to 160–345° (teal→magenta), fixed alphabetical country→hue map, duplicated in Python AND JS on purpose | The `ok`/`no_route`/`error` status colours and the viridis heatmap occupy the red-orange-green band this range skips, so no country colour can be misread as a cell status. The live matrix renders client-side from `HUBS`, the export is server-rendered Jinja, and they share no runtime — the same tradeoff already accepted for the viridis palettes (§7). The colspan merge assumes hubs arrive sorted by `(country, sort_order, id)`; re-sort and each band silently fragments into stripes | `_COUNTRY_HUES` in `api/admin/network_coverage.py` + `COUNTRY_HUES` in `templates/admin/network_coverage.html` — #212 |
| In BOTH matrix templates, `table-layout: fixed` + explicit `<colgroup>` + `width: max-content` are load-bearing, and every sticky band carries an explicit `z-index` | Sticky columns' `left` offsets are `calc()`'d from DECLARED widths, so anything letting a column render narrower opens a gap that scrolled data shows through. `table-layout: auto` shrinks a column below its declared width when every cell is narrower (the type band is one `?` glyph); `fixed` with `width: auto` proportionally shrinks them back to fit and recreates the identical gap. A rowspan'd sticky `<th>` with no explicit `z-index` loses to plain `<td>`s from later rows in Chromium. Trip-wire tests pin all three — if one fails, do not "simplify" it away | both matrix templates, `tests/unit/test_coverage_country_bands.py` — #217 |
| Shared `CompareGrid` JS/CSS primitive (`app/static/{css,js}/compare_grid.js`) | One source of truth for the N-column side-by-side layout, used by both `/journey` and the coverage cell modal | PR-197 (#197, "PR-196b") |
| Side-by-side VIATOR column label derived from `payload.executions[*].engine`, not hardcoded | Was showing "VIATOR · MOTIS / OTP" even when Engine=MOTIS-only was selected | PR-198 (#198) |
| "Compare excluding walk legs" toggle lives on the SBS wrapper itself, not only inside the OTP+MOTIS comparison grid (since #304 it changes only the durations shown: the OTP-vs-MOTIS rows are the engine's pairs) | Toggle vanished entirely when only one engine ran (its old only-host required both engines) | PR-198 (#198) |
| willfarrell/autoheal watchdog, opt-in via `viator.autoheal="true"` label | Docker doesn't auto-restart on `(unhealthy)` alone; the eu19-transit-motis incident (below) ran undetected for ~10h | PR-199 (#199) |
| Coverage cell modal "Re-run" link coerces coords via `Number.isFinite`, gates the whole link on all 4 non-null | A stale/null hub coord produced `from_lat=undefined` in the URL, which journey.html's `setPair()` treats as truthy → `parseFloat("undefined")` → NaN at submit → "search does nothing" | PR-200 (#200) |
| Offline HTML export mirrors the live matrix's alignment heatmap, opt-in toggle, all CSS inlined | Export is `Content-Disposition: attachment`, zero external assets, must stay viewable offline forever | PR-201 (#201) |
| Coverage cell modal "Re-run" link also passes `&from_uic=&to_uic=` | Prep for the UIC backfill (Scope B, not yet built); safe no-op today since coverage hubs carry no UIC column | PR-202 (#202) |
| `AutohealExcessiveRestarts` Prometheus alert (`>3 restarts/hour`) + cadvisor `viator.autoheal` label-whitelist fix | Autoheal restarting silently forever would mask a *recurring* problem exactly as it did in the 07-01 slot-window incident (below) — restarts alone aren't a fix if the same container keeps flipping unhealthy | PR-203 (#203) |
| **Every Python package comes from a hashed lock file**: `requirements*.in` hold the hand pins, `uv pip compile --universal --python-version 3.14 --generate-hashes --emit-build-options` writes the `requirements*.txt` locks; every `pip install` is `--require-hashes --only-binary :all: -r <lock>`; pre-commit hooks are all `repo: local`, `language: system`; Dependabot uses its `uv` updater | Unhashed installs let a re-uploaded or typo-squatted file in, and an sdist runs its build script at install time (SonarQube S8544/S8541). A universal lock serves Linux CI, the linux/amd64 image and a Windows workstation at once (pip-compile cannot). CI recompiles every lock and fails on drift. Never edit a lock by hand; never `pip install <pkg>` bare in a workflow or Dockerfile | `requirements*.in`, CI step "Lock files match their sources", `tests/unit/test_hashed_lock_files.py`, spec 15.2.5 — same design as MSMM PR #34 |
| **Dockerfile linting lives ONLY in `docker.yml`'s `hadolint` job** — the pre-commit `hadolint-docker` hook is gone | It ran the same linter twice. The pre-commit copy's entry carried no image tag so it resolved `:latest` and drifted (`rev:` pins the hook definition, never the image; `v2.13.1-beta` has no image tag at all). Worse, `--all-files` linted Dockerfiles on **every** PR, reintroducing the docs-only stall `docker-gate` exists to prevent. The action is SHA-pinned and Dependabot-managed, so it stays current *and* each bump is a reviewable PR. Also means `pre-commit` no longer needs a local Docker daemon | #244 (after #243's stop-gap pin) |
| **Trivy `skip-files` excludes embedded SBOMs** — `**/pip/_vendor/bom.cdx.json`, `**/dist-info/sboms/**` | Trivy treats *any* embedded SBOM as authoritative for the whole language ecosystem and stops walking the filesystem. pip's vendored manifest made it report phantom HIGHs **and ignore the ~100 packages actually installed** — a real CVE would have gone unreported. See §8 recipe | #245 |
| Scan image tagged `:scan-${{ github.run_id }}`; buildx `provenance`/`sbom` attestations off for the scan build | Both were diagnostics that did **not** fix #245's mismatch. Kept as defence in depth: a unique tag can't collide with a cached result, and an attestation is a second route to the same embedded-SBOM bug | #245 |

**MOTIS quirks operationally important:**
- **MOTIS matches GTFS column names and ids exactly and trims nothing** (Renfe Cercanías, 29 Oct: every line of every file padded with spaces to ~150 chars; `end_date` + spaces in calendar.txt's header → no service runs; `10T0001C1  ` in routes.txt vs `10T0001C1` in trips.txt → no trip finds its route; the feed served no station, no error in `tt.txt`). The build gives MOTIS a trimmed copy (`gtfs_motis_clean.clean_zip`, `CLEANER_VERSION`, cache `graphs/motis/<sid>/_gtfs/`, note `[viator] gtfs for MOTIS: … rewritten (…)`) when one of a member's first 20 rows has a padded field; csv reads/writes the rows (quotes kept), non-UTF-8 bytes pass through (surrogateescape), a member csv cannot read is copied as published. `worker._MOTIS_COPIES` maps `gtfs`/`netex` to their copy (converters looked up at call time: tests replace them). Per-feed audit recipe of a live graph (29 Oct, 100 feeds): `map/stops` refuses a large area (`422 too many stops`): split it in four until it answers; a dataset of `config.yml` absent from the stop ids served no station (that day: NMBS, Trenord, Renfe Cercanías, `collectivitdec-2` whose dates ended 9 Mar 2026; `rgionrunion` is only outside Europe's box)
- **A NeTEx feed can load its stations and run no train, silently** (NMBS, 29 Oct; `netex_calendar` + `netex_motis_repair`, `CONVERTER_VERSION` 5). (1) Line files that take stations/operator/day types from shared files with no course (`stops.xml`, `common.xml`): nigiri resolves a reference only in the same file or a base file, recognised by SBB's naming only (`SCHWEIZ` + `_1_1_` in the path; `base_paths` has no MOTIS setting) → every line file dropped. The copy renames the shared files `_1_1_SCHWEIZ_<name>` (`base_file_name`) when a line file names a DayType only they define (`_ZipPass.finish`: course-less members are held in the temp folder and written last). **A base file that fails to parse aborts the whole import** (`failed to parse base`): keep the rule tied to that dependency. (2) A day type given a `UicOperatingPeriod` AND single `Date` assignments (NMBS: 59 838 periods of zeros + 5 M dates): nigiri keeps a day type's FIRST assignment only (`days.emplace`; one without OperatingPeriodRef reads as every day) → no day, no error; `_Calendar.needs_conversion` now also rewrites that form, only when every period named is defined in the frame (SBB's date-only holiday day types stay as published). (3) A ServiceCalendarFrame over `_FRAME_IN_MEMORY` (64 MiB; NMBS 1.1 GB) is spooled to a temp file and read with `iterparse`, freeing each element (peak 760 MB, 10 min for NMBS), assignments applied in file order. `GET /api/v6/map/stops` lists only stations a train serves: 0 stops there with N locations in `tt.txt` = no train runs. (4) A Line without `TransportMode` → route type 1700, shown **OTHER** (all 2 182 NMBS Lines): the copy gives it `rail`, or `bus` when its ShortName says so (`_give_lines_their_mode`; NMBS's 285 `BUS` lines). (5) **MOTIS reads a Line's operator only from `additionalOperators/OperatorRef`**, never from the Line's own `OperatorRef` (NeTEx's main operator): measured 29 Oct, ÖBB, SBB, SI-NAP, Trenitalia, Trenord and Italo name theirs only there (DB, CFL use additionalOperators). It is what a course naming no operator itself shows: ÖBB (75 % of departures at ÖBB stops had none) and NMBS; SBB's, SI-NAP's, Trenitalia's, Italo's courses name theirs (per-feed audit of the live graph, 29 Oct). The copy adds `additionalOperators` naming it, and gives an operator-less Line the zip's only Operator (NMBS) — only an Operator in the file or a base file (a base file: its own only, since nigiri reads base files one by one in an order their names do not fix and a base file it cannot read stops the import; 27 Nov 2026), since MOTIS drops the file on one it cannot resolve; line files needing a base file's Operator are held to the end (`needs_zip_operators`, `OperatorContext`). SBB (a zip with base files) is never repaired. `MAX_MEMBER_BYTES` is 512 MiB since 29 Oct (was 256): SI-NAP's ~495 MB national file and Trenitalia's ~426 MB one were passed through unrepaired, so every Slovenian train was a nameless TRAM (route type 0: patterns without `RouteView/LineRef`, repair (5) below). Train numbers: MOTIS reads only `trainNumbers`/a `TripNr` key; NMBS gives none (number 0)
- **MOTIS drops a whole NeTEx file for three more forms, which the build copy now repairs** (`app/netex_motis_repair.py`, run by `netex_calendar.convert_zip` in the same pass, `CONVERTER_VERSION` 4; measured 28 Oct on ÖBB after the time-zone fix: 247 of 431 line files still dropped). (1) A course whose `passingTimes` skip points of its `ServiceJourneyPattern` (10 836 courses, 232 files, e.g. 7 for 8): nigiri pairs them by position (`utl::zip` + `utl::verify` on ids) → `utl::zip container size mismatch`; the course gets a derived pattern with only its points (`<id>-viator-<n>`), or is dropped (out of order, <2 points) with the file's JourneyMeetings/ServiceJourneyInterchanges naming it. (2) A `LineRef` (RouteView or calls-course) to a Line of another file (59 files): copied from its file with the Operator/Authority/TypeOfProductCategory it names (a reference with nowhere to go is removed → MOTIS default); such a member is held in a temp folder until the whole zip is seen. (3) A dangling `ParentSiteRef` (60 files, `map::at(): key not found`): removed. Measured on the repaired copy (ÖBB-only MOTIS: 10 836 courses refitted into 6 403 patterns, 122 lines copied, 75 parents removed, errors ~250 → 44), two more: (4) AvailabilityConditions (with ValidDayBits) under `ServiceFrame/validityConditions`, named by stay-seated JourneyMeetings: MOTIS 2.11.2 reads them only from `ServiceCalendarFrame/validityConditions` (44 files, `"std::unique_ptr<bitset<512> >" key … not found`) → copied into a `validityConditions` opening the first ServiceCalendarFrame; (5) patterns without `RouteView/LineRef`: a passingTimes course's line is read only there, so MOTIS gave every ÖBB train its empty default line (no name, route type 0 = **TRAM**) → the pattern gets its Route's LineRef, else the one most of its courses name, else the file's only own Line. A course whose pattern is in another file is left alone, and a zip with base files (`SCHWEIZ` + `_1_1_`, SBB) is never repaired: base definitions are visible to every file. Members >`MAX_MEMBER_BYTES` (512 MiB) are only streamed. MOTIS 2.11.4 (nigiri 18bf63c) reads all three the same way: an upgrade does not help. Build log: `[viator] netex for MOTIS: obb.zip rewritten (…)` at the end
- **MOTIS drops a NeTEx file without a time zone, and says so only in `<build>/logs/tt.txt`** (nigiri `get_intermediate`: the file's `FrameDefaults/DefaultLocale/TimeZone`, else the dataset's `default_timezone`; neither → `ERROR:  not found in timezone database` in 2.11.2, "missing timezone" later; `SummerTimeZoneOffset` 2 reads as CET). Measured 28 Oct: ÖBB's NAP file (MENTZ, EPIP 1.10, 431 line files + `EU_PI_STOP_OFFER`) declares none, MOTIS kept **no ÖBB stop** (eu19 had only the ÖBB trains DB's German file carries; an ÖBB-only import: 428 such errors, 0 stops), and eu19's `tt.txt` held 2 580 such lines. MOTIS's import log goes to `logs/<task>.txt` (`clog_redirect`), never to stdout/stderr, so a dropped file never showed in the rebuild log. Fix (`app/motis_timezones.py`): between `config` and `import` the build writes `default_timezone` = the provider's `country_iso` zone (`COUNTRY_TIMEZONES`) into each NeTEx dataset's block (after its `path:` line; GTFS untouched, `agency_timezone` is mandatory there; a file's own zone still wins), and appends at the END of the build output (the job log keeps the last 32 000 chars) one note per NeTEx feed + `motis import errors (logs/tt.txt): N` with the 10 most frequent messages. `_motis_dataset_timezones` reads the providers and never fails the build. A NeTEx provider with no Country gets no default: give it one. `netex_structure` warns "no time zone" at download. Diagnose a graph by feed: `GET /api/v6/map/stops?min=&max=` (stop ids `<dataset>_…`, dataset = inbox file stem), `GET /api/v6/stoptimes?center=&radius=` (admin-guide §6.22)
- **MOTIS's zip reader refuses a valid zip whose index gives a member's position as a ZIP64 placeholder beside a real compressed size** (DB's 2.09 GiB NeTEx, 16 Dec 2026: `unable to open zip at …, error=0`, exit 1, every rebuild). Zip writers such as Python's give every position past 2 GiB as `0xFFFFFFFF` + a ZIP64 extra field; nigiri's miniz (e857234) checks the raw 32-bit field first, but only when the compressed size is in 32 bits: exports giving both sizes as placeholders too (ÖBB, NMBS, SBB, Styria) open fine. The build gives MOTIS a copy with only the index rewritten (`app/zip_offsets.py`, `worker._motis_zip_index_copy`, cache `graphs/motis/<sid>/_zipindex/<subdir>/`, note `[viator] zip for MOTIS: … copied with an index MOTIS can open (…)`); VIATOR's own copies (written by Python) go through it too. Past 4 GiB nothing helps: the note says so. The copy keeps the inbox subdir as its folder name: `motis_timezones` finds a NeTEx dataset by it
- MOTIS HTTP server can die silently while process stays alive → docker healthcheck uses `wget --spider` (PR-191 / #191)
- MOTIS doesn't notice client disconnect → orphans pile up CPU; httpx now sends `Connection: close` (PR-188 / #188)
- `docker compose restart` hangs on uvicorn graceful shutdown when BackgroundTasks in flight → use `docker kill` + `docker compose up -d` (coverage runs are no longer web background tasks since #392; a worker kill pauses a run, which resumes)
- **Silent-death + no auto-restart**: on 2026-06-30/07-01, `motis-eu19-transit-motis` sat `(unhealthy)` at 99% CPU for ~10 hours (healthcheck correctly flagged it, but nothing acted — docker doesn't auto-restart on unhealthy, that's a k8s liveness-probe feature, not a plain-docker one). PR-199's autoheal watchdog is the fix; PR-203 (open) adds a Prometheus alert (`AutohealExcessiveRestarts`, >3 restarts/hour) so a *recurring* unhealthy condition pages someone instead of silently auto-recovering forever. **No Alertmanager/Grafana contact point exists yet** — the alert fires and is visible in the UI but nobody gets paged externally until a notification channel (SMTP/webhook) is configured.
- **Full stack recovery recipe** when things look broken after a VPS reboot: `docker compose -p viator down && docker compose -p viator up -d` — recreates the docker network cleanly (fixes a `postgres` DNS-resolution failure observed once after an unclean host reboot) and re-runs the sessions-orchestrator regen on `web` boot, so newly-templated `viator.autoheal` labels land on MOTIS/OTP containers that predate PR-199.
- **Autoheal restarting ≠ autoheal fixing — a second, different-cause incident (2026-07-01)**: mid-sweep on a fresh eu19 coverage run, `viator-autoheal-1` restarted `motis-eu19-transit-motis` **8 times in ~43 minutes** (every ~6 min). This time MOTIS was NOT a zombie — `platform_config.COVERAGE_SLOT_COUNT` was stuck at `2` (a stale manual override from earlier incident tuning) instead of the code default `6`, widening each K-slot RAPTOR query to a 12h search window instead of the documented-safe 4h (`runner.py` comments: RAPTOR cost scales near-quadratically with window size). Even just ~2 concurrent 12h-window queries pegged MOTIS at 199.91% CPU, starving its own `GET /` healthcheck → flagged unhealthy → autoheal restarted it → repeat every ~6 min, each restart wiping in-flight pairs (the coverage matrix showed scattered fully-red origin rows interleaved with rows that had real durations — not a clean single-point crash). Fix: `DELETE FROM platform_config WHERE key='COVERAGE_SLOT_COUNT';` to restore the default, then re-run (the polluted run's error cells aren't real `no_route` findings). **Two gotchas that cost debugging time**: (1) the autoheal container is named `viator-autoheal-1` (compose v2 `<project>-<service>-<replica>`, no `container_name:` override) — not bare `autoheal`; (2) `docker inspect --format='{{.RestartCount}}'` stays `0` for autoheal-triggered restarts because autoheal calls the Docker API directly rather than going through the container's own `restart:` policy — don't let `restarts=0` next to an obviously-fresh `Up 11 seconds` fool you into thinking nothing restarted it.

---

## 3. OSCaR / OSDM conventions

- **Stop IDs**: UIC numeric code is canonical (`8503000` = Zürich HB). Adapters normalise via regex:
  - MOTIS form: `ScheduledStopPoint:8503000` or `feed:NNNNNNN`
  - **HAFAS form — use `external_verify.oebb_stop_id()`, NEVER `extract_uic`.** `extract_uic`'s regex
    is `(?<!\d)(\d{7,8})(?!\d)` used with `.search()`, i.e. the *first standalone 7–8 digit run
    anywhere in the string*, and a real lid carries the coordinates first — so it returns a
    **coordinate**. Verified against a live ÖBB probe 2026-09-07:
    `A=1@O=Amsterdam Centraal@X=4899427@Y=52379191@U=81@L=8400058@` → **`UIC:4899427`** (= 4.899427°E)
    instead of the real UIC `8400058` sitting in `L=`. Three regimes, since `m.group(1)[:7]` also
    truncates: |lon| ≥ 10 → 8-digit run cut to `UIC:1637460` (neither coordinate nor id);
    1 ≤ |lon| < 10 → the longitude verbatim; |lon| < 1 → falls through to the **latitude**. This never
    worked in production, in any country. Every pre-existing fixture uses a stripped lid
    (`A=1@L=8000207@`) with no `X=`/`Y=`, which is exactly why the suite was green.
    **Fixed 2026-09-08.** `oebb_stop_id()` reads HAFAS's `extId` (present 7/7 in the probe) and falls
    back to the lid's `L=` parsed **by field name**. It emits three states — `UIC:NNNNNNN` (normalised
    into the shared namespace), `OEBB:<payload>` (a real ÖBB id we could NOT place there — Wien Hbf's
    coords resolve to a *bus* terminal `904050`, 6 digits, not a UIC), or `None`. `extract_uic` itself
    is unchanged and still correct for VIATOR-side ids; `test_extract_uic_must_never_be_called_on_a_
    hafas_lid` is the permanent trip-wire against a new call site.
    *(An earlier version of this note claimed real `L=` values are 9-digit zero-padded and so "would
    not match even if reached". The probe contradicts that — `8400058`, `8898004`, `904050` are all
    unpadded. `oebb_stop_id` absorbs padding regardless, since BE/AT MOTIS shapes do carry it.)*
    **Every alignment score written before the fix was computed from coordinates** — NULLed by
    `20260908_1200_null_pre_extid`; a re-sweep is required. §7 item 2
  - Canonical: `UIC:8503000`
  - Fallback: lat/lon rounded to ~110 m when no UIC available
  - **The station module (MSMM) is the reference for a station; VIATOR edits none** (MSMM step 3, decisions 52–55): `master_stations` is the Trainline list, kept fresh by the daily import and "Refresh from Trainline", used as the fallback of the typeahead and of the Stations page and as the key of VIATOR's internal joins (federated planner, `stations_xref`; they stay on Trainline until code agreement is measured, #331; the session country gate also accepts a country the module serves, `station_module.countries()`, D-R12 B, the Trainline list alone when the module does not answer). The Stations page (`/admin/master/stations`) is a search (`POST /api/master/stations/search`, the typeahead's functions, ≤10 results labelled MSMM or Trainline, no list/paging/total); a text that folds (module rule: hyphens, apostrophes, punctuation made spaces, `station_suggest.module_fold`) to <3 characters is a 422 with no module call and no Trainline rows, and a module 422 is answered the same way, logged at WARNING as `station_module.refused` without the text (it means the copied rules drifted); the list, PATCH and drift routes are gone. Revision `20261010_1200_edit_archive` archived the old `manual` rows and drift rows in `master_stations_edit_archive` before handing the rows back to the import, which overwrites only the fields its CSV fills (an edited operator code, position or parent that Trainline leaves empty survives, marked `trainline`; admin-guide §11.1 has the `psql` line that lists them); the import's `manual` branch and the drift table are dormant. Never add a write path that sets `source='manual'`.
  - **The station module's contract, phase 2** (VIATOR PR 10 of the MSMM referential): module rows carry `viator_id` (`ZZ-99999` form, `station_module.is_viator_id`), `uic_origin` (`MN`/`CM`/`VM`/`TL`/`FD`, anything else None) and `licence` (shape-checked by `_licence`; its texts are a third party's, shown as text only); near/lookup add `parent_viator_id`, lookup `replaced_by`; absent fields (older module) are None. `uic` may be null only with a valid `viator_id`; such a station has no stop-id routing (coordinates), and a VIATOR id is never a code (`Coord.uic` drops it; never into `uic`, `stations_xref` or signatures). Store `station_module.current_id(row)` (`replaced_by or viator_id`), never `viator_id` alone; key stations by id, never assume id↔uic one to one. `station_module.lookup(uics, user, ids=...)` sends `uics`/`ids` only when non-empty (an older module refuses `ids`: the hub routes then retry with codes alone). No module station is copied into `master_stations`. A hub write that follows a module call goes through `_guarded_write` (WHERE code and id as read before the call), never through the ORM objects read before the await.
  - **A MOTIS graph build waits for the station module's build first** (MSMM decision 6, option B, owner 12 Oct; `app/station_builds.py`, called by `worker._run_engine_build`): `POST /internal/v1/builds` then `GET /internal/v1/builds/{id}` every 10 s, 5 s a call, ≤30 min. Every end of the wait (done, up to date, failed, 409/429/403, a 404, the 30 min, the module unreachable) builds the graph anyway, on the module's last committed build, with one WARNING `station_build.unavailable reason=<word>`; only an operator's cancel stops it. The steps go into `rebuild_jobs.log` (`[viator] station-build=<step>`) and come back as the Sessions page pill (`station_build_text`); no migration. The worker container gets `STATION_MODULE_URL`/`STATION_MODULE_TOKEN` like `web`: **a token change recreates `web` and `worker`** (admin-guide §11, §11.3). Deploy the module's version with these calls (MSMM PR #35) first; before it VIATOR gets a 404 and just builds. OTP builds do not wait.
  - **Each feed version gets a stop extract for the station module** (MSMM referential, VIATOR PR 4; MSMM design 22.2 point 6): `app/station_extract.py` (`build_extract`, `feed_key_for`, `EXTRACTOR_VERSION`; readers `station_extract_gtfs`/`_netex`, streaming) writes a gzip CSV of the rail stations of the feed into `inbox/<sid>/_extracts/`, from a FastAPI background task after a refresh or an upload. **Every caller uses `ensure_extract(..., session_id=...)`**, which runs the extraction in a spawned child (2 GiB address space, 3 h CPU, 4 h wall (40/45 min before 25 Nov 2026), nice 10, dies with its parent, one at a time via `flock` on `inbox/.station-extract.lock`); the web process queues warms with `queue_warm` for one dedicated thread, never the request thread pool and raises `ExtractError` only; `build_extract` is in-process, for that child and tests — never call it from `web` or `worker`. The readers bound their input (unpacked bytes: stored/deflated members only, a member ≤200× its packed size and ≤160 GiB, the members read together ≤200× the archive, a pass ≤160 GiB, checked first from the zip's central directory; GTFS record/field/id sizes, NeTEx depth/text/token/element counts, no XML entities). **Large national archives** (prod 14 Oct: DB's 1.95 GB NeTEx was `input_too_large` under the old 4/8 GiB caps): nothing is unpacked to disk, so the bound that matters is CPU; the NeTEx reader's `station_extract_skip.SkipFilter` drops from the raw bytes every element no pass reads (`_SKIPPED`, plus the other passes' targets) — never add to `_SKIPPED` an element a pass reads or that can hold one; GTFS `stop_times.txt` is read by column position; measured ~60 MB/s NeTEx, ~0.7 M stop times/s (`scripts/bench_station_extract.py`, not in CI) on synthetic shapes, but real national NeTEx exports read slower: under 16.5 MB/s (SBB) and 32.5 MB/s (DB) on 25 Nov 2026. Deterministic failures are remembered (`<cache>.failed` with the format read, keyed by `_limits_signature()` — every bound and `_code_signature()` of the readers' files: add every new bound there; a wall-clock stop only the second time in a row); the warm and the send pass take the smallest files first (ready ones first in the pass). `app/station_extract_upload.py` sends it (PR 5, next item); no VIATOR build reads it. The feed key and the file form must stay byte-for-byte MSMM's (`feed_intake.resolver_identity`/`url_identity`/`check_extract`): one bad item refuses the whole file there, so everything is cleaned first, and past a limit nothing is written (`ExtractError.reason`). `feed_version` is the sha256 of the downloaded bytes (fetch state), never of the re-wrapped slot file. Raise `EXTRACTOR_VERSION` when the rows for the same archive change. **Two country lookups, never swapped:** `iso2_point` comes from `osm_geo.country_of_position` (since version 5, #404, first the v1 border patch `app/data/country_borders_v1_patch.geojson`: within 10 km of a land border between two v1 countries, LSIB lines via geoBoundaries CGAZ on Natural Earth 1:10m land, the country of the patch polygon, none within `V1_BORDER_DOUBT_KM` = 0.5 km of another v1 country's patch line, inside a non-v1 country's 1:50m polygon or within `BORDER_DOUBT_KM` of its line; elsewhere every bundled European country and Turkey, the 10 km coast fallback, none within `BORDER_DOUBT_KM` of another bundled country's line, every border since version 4 (25 Oct; the module then takes the matched station's country), none in `NEIGHBOUR_COUNTRIES` or, from the coast fallback, within `BORDER_DOUBT_KM` of one beyond the nearest, Crimea `UA`); the OSM crop, the detection and the hubs' country use `country_for_point` (v1 only, 1:50m, never the patch); the hub dialog calls `country_of_position` only to pick the transliteration rules (`hub_derive.derive`), so that choice does read the patch. Any change to `app/data/country_borders.geojson` or to the patch (rebuilt by hand with `scripts/build_v1_border_patch.py`, not in CI) changes the rows: raise `EXTRACTOR_VERSION` with it (`test_osm_geo` pins both files' sha256; the patch stays under the 1024 KB cap).
  - **Every session sends its stop extracts to the station module** (MSMM 22.3, D-R15 A; `app/station_extract_upload.py`, VIATOR PR 5, stacked on the extractor `app/station_extract.py`): after every refresh (`refresh_sources`/`refresh_provider` call `after_refresh`, which queues the pass for one sender thread per process; **since 2026-10-27 it waits for every feed**: `REFRESH_BUDGET_SECONDS` 12 h (a ceiling only) and `REFRESH_PATIENCE` (`Retry-After` ≤31 min, 48 waits a call, 12 retries 30 s apart for a module restarting), so one Refresh sends every extract; not a FastAPI background task, because PR 4's tests pin its warm-up as the request's only task) and at the start of every rebuild job, OTP or MOTIS (`worker._send_station_extracts`, **before** the MOTIS station build wait so the build sees the new extracts; 5 min budget, **cache only**: `ensure_extract(..., cache_only=True)`, no extraction ever starts before a build, a feed without one is `skipped not_cached` and goes with the refresh's pass; a MOTIS rebuild can thus be `running` ~35 min before its container: 5 min upload + 30 min station-build wait). Per provider with a feed key: `HEAD /internal/v1/feeds/{key}/{sha256}?extractor_version=` (sha256 = downloaded bytes from the fetch state, or the upload row's), on 404 **`station_extract.ensure_extract` only, never `build_extract`** (after a refresh: cache, else limited child, one at a time, `wait_seconds` = budget left, on a `provider_archive_snapshot` that PR 4 checks by size+sha against the fetch state, `no_snapshot`/`archive_changed` when it cannot vouch; every extractor reason is `skipped <reason>`). Module down (no answer after retries, or a PUT 404): the feeds left are `unavailable` without a call. Pauses ≥1 s, ≤6 waits a call, no PUT with <30 s left, a HEAD 403 is `token`, 3xx/2xx≠200 `unavailable`, `shape` never resent; status file cleared on slot upload and provider removal; the sender queue lives in web's memory (one uvicorn process): a beater thread keeps each waiting pass's record alive (`refresh_progress.touch_queued`), and web's startup re-queues every pass the last process left queued or running (`resume_after_restart` → `refresh_progress.resume_passes`, refreshes ended ≤24 h ago, marked `resumed`); then `PUT .../extract` gzip streamed from file with `Content-Length` (never chunked); `X-Viator-Session-Id: <sid>` only when it fits `[A-Za-z0-9._-]{1,64}`; token, no user id; per-call `asyncio.timeout` 10 s / 120 s; `Retry-After` of 503 `busy`/429 `extract_window` honoured within the budget (worker: `build_patience()`, ≤120 s, 408/5xx/timeouts twice more 5 s apart; refresh: `REFRESH_PATIENCE`), other 4xx refusals (reason word only). Never blocks a refresh or a graph; a cancel during it builds nothing (`_CANCELLED_WHILE_SENDING`). Last outcome per provider in `inbox/<sid>/_fetch_state/provider[<id>].station_extract.json` (own key, never the fetch record) → `providers/status` `station_extract` → feed-status panel column "Station module" (sent / already held / refused <reason> / skipped / module unavailable, the reason word visible beside it and `detail`, a fixed `REASON_TEXTS` sentence, under it — never exception text); feeds sent ready-first then smallest archive first, outcomes in session order (`_send_order`); job log line `[viator] station-extracts: …`; no migration. Logs never hold the token, the session id or a feed key (the key is in the URL path by MSMM's contract: httpx's INFO lines stay quiet, `QUIET_HTTP_CLIENT_LOGGERS`). Deploy MSMM #42 first; before it HEAD/PUT answer 404 → "module unavailable", builds go on. A new feed stays `pending` in the module until accepted there.
  - **Coverage hubs (`network_coverage_hubs`) carry a nullable station code** (`uic`, `uic_origin` = `msmm` | `manual`, MSMM step 3, #332): proposed by the station module and confirmed by an administrator, or typed by hand; no FK/join to `master_stations` (a MERITS code need not be a Trainline `uic`). The Re-run link's `&from_uic=&to_uic=` (PR-202) carries it; it is empty for an unresolved hub. "Propose station codes" (`POST .../hubs/resolve`) finds the station **by the hub's position first**: one module near call per hub (`station_module.near_outcome`, 300 m, ≤5 stations), ≤10 hubs a click, stop at the first 429. **Only when the near call gives no usable candidate** (or the hub has no usable position) it searches the hub's name (`station_module.admin_search_outcome`, owner decision 10 Oct, GRAZ HBF stored ~560 m from its station): VIATOR computes the unrounded haversine distance (300 m compared exactly, as the module's near call does; shown rounded up), shows ≤5 nearest first, never `proposed` (always to pick), those beyond 300 m (or at an unknown distance) with a `warning`, those beyond 50 km dropped and counted (`far_dropped`). **When the full name keeps nothing** (and the hub has a usable position) the name is shortened word by word (spaces, hyphens, apostrophes and the module's punctuation, `station_suggest.MODULE_SEPARATORS`, mirroring MSMM decision 64; ≤3 more searches, the form before the first punctuation boundary always among them, an abbreviation's full stop such as "St." not counting; owner decision 10 Oct, a hub "Marseille Saint-Charles" vs the module's "Marseille-St-Charles - …"): first form keeping a candidate within 50 km wins, each such candidate carries `shortened_name` (shown as text on the page, a "looser match" warning beyond 300 m); never logged. Per-click call budget `RESOLVE_CALL_BUDGET` = 15 (a hub costs ≤5: near + full name + 3 shortened; a hub starts only if its worst case fits), so 4 worst clicks a minute on the person's 60/min (3 before, at 20; production met the limit clicking Propose/Check in a row), 25 with its confirm; like a lookup, a near or admin-search failure never starts the client's 30 s pause (module decision 62; the module's near quota is 30/min and 200/day a person, 500/day overall). A 429 from a near window (`Outcome.code` `near_*`) answers `near_limited: true` and the panel holds only Propose/next, never Save/Check (they use the lookup); a 404 says the module needs v0.3.4+. The coverage runner still routes by position and never calls the module. Since contract phase 2 a hub also has `station_id` (the module's VIATOR id, CHECK `^[A-Z]{2}-[0-9]{5}$`, revision `20261015_1200_hub_station_id`): stored by confirm (the current id), moved to the survivor / filled by check (asks by id when set, else by code), cleared when a code is typed; origin and licence are read live by check (D-R11 A), never stored; a hub with an id and no code counts as resolved. **Add/Edit hub picks the station** (#398): country (`GET .../hubs/countries`: the module's, else `osm_geo.COUNTRY_NAMES`; names, there and in the hubs list's country headers, from `osm_geo.BUNDLED_COUNTRY_NAMES`, every bundled country, #411) + a typed name → `POST .../hubs/pick` (a country outside the module's `countries()`, or without that list outside `station_module.SEARCH_COUNTRIES` = assigned ISO + XK, is refused with no call; then one `admin_search_outcome(..., country=)`, ≤10 rows with proposed `short` ≤12 and a `slug` unique over every hub id; both from the name in Latin letters, #411: `translit.to_latin`, an explicit table, no dependency, Cyrillic by the station's country (BG Streamlined System, RU BGN/PCGN plain, UA national 2010, RS/ME/BA Serbian Latin, MK official; other countries the RU table), Greek ELOT 743, then `fold_ascii` for the slug (`ß` ss, `ł` l, `ø` o, …); input made NFC, a Cyrillic letter no table holds takes its NFD base's form or stays; `latin_name` when the name is not Latin, `slug_placeholder` when only the bare `hub` is left, `latin_incomplete` when non-Latin letters remain (the dialog says so; an empty short label too); a saved slug never changes, the admin guide says how to replace one: soft-delete, re-add); so a 422 to `country` means a module before MSMM #69: retried without it, rows of other countries dropped, `incomplete`. The page saves the hub as typed, then the station via `.../hubs/confirm` (never as a typed `uic`); the manual form stays, folded. The client's `country` is sent only when given: never add it to an existing caller.
  - **The stations of journeys' stops come from the module's server-only bulk call** (#303 PR 5; MSMM design 22.18, decision 68 of 5 Nov): `station_module.stop_stations_outcome(feed=, stops=)` / `(series=, codes=)`, `POST /internal/v1/stops/stations`, 1 to 50 distinct keys a call in ≤4096 bytes (`stop_stations_body` refuses the rest before any call), the token and **no `X-Viator-User-Id`**, so it uses no person's limits (the typeahead's 60 a minute stay theirs) but the module's own ceiling (100,000 keys a UTC day, 429 `stops_day`); 3 s a call; a failure never starts the pause. Answer: per key the current VIATOR id of each station and its parent's, ids only. `app/journey/station_resolver.py::ModuleStationResolver` (the `StationResolver` of `canonical/station_resolution.py`): a MOTIS stop by its dataset's provider (dataset = provider id in small letters) → `station_extract.feed_key_for`, asked by its `parentId`'s local id first, then its own (the module's members are the extract's stations: GTFS `parent_station`, NeTEx root StopPlace); an OTP stop by its local id; an ÖBB stop by its number (extId, else its token's) in the series of `COVERAGE_OEBB_STOP_SERIES` in their order, the next series only for the numbers the one before places nowhere (since 2026-11-14); a MOTIS/OTP stop that is one of DB's ScheduledStopPoints named by an EVA number (`DE::ScheduledStopPoint:8100002_DBDB_::`) also by that number in the same series, after its feed's key (since 2026-11-18: DB's extract holds StopPlaces only, MOTIS gives these points no parent); a MOTIS/OTP stop whose id (its parent's first) starts with a German DHID, by its station's DHID (`de:09162:100`) in the series of `COVERAGE_IFOPT_STOP_SERIES` (since 2026-11-18, DB's German stations); a code of several stations places nothing; answers kept 6 h per process, a failed call keeps nothing and ends the resolution. **Use it only for VIATOR's own matching**: never with a code a person typed, never on the share page (decision 68). Not wired before #304
  - **The cell modal names ÖBB's stops by the module** (`station_module.resolve_code_outcome`: `POST /internal/v1/stops/resolve {"series", "code"}`, ≤10 served stations carrying the code in that series, one per MERITS code, `matched_by` code|link, `asserted`, `tier`; one call on the person's limits; a failure never starts the pause; series/code 1–100 chars, no NUL/surrogate, `resolve_text_refused`). The page sends ÖBB's stop numbers (the leg's `from_id_raw`/`to_id_raw` = HAFAS `extId`, else the number of its `UIC:`/`OEBB:` token) in the body of `POST /api/admin/network-coverage/oebb-stops/resolve` (≤40, `[0-9A-Za-z._-]{1,40}`, distinct); the route asks one number at a time in the series of `COVERAGE_OEBB_STOP_SERIES` in their order (default `DELFI_stop_key,Trainline_EVA` since 2026-11-14; the next series only when the one before has no station for the number), caches each answer per (series, number) 6 h in web's memory (≤5000), stops at the first failure (`unanswered`, `_failure` sentence); the modal writes the name with `textContent`, ⚠ + ÖBB's own name when no station carries it in any series. **Why that series, measured 27 Oct**: HAFAS's `extId` is ÖBB's internal EVA number (Bischofshofen 8100042, Graz Hbf 8100173), not a MERITS code; its `gidL` holds `U×<UIC>` (8101134, 8103172) and `B×<abbreviation>`; ÖBB's NAP feed files its stops in the module under their NeTEx ids (`OeBB_NAP_stop_key`, `at:45:52099`), which HAFAS never returns; the EVA numbers are in the module as DELFI stop keys (`DELFI_stop_key`, linked T0_code via ÖBB GeoNetz). Graz Hbf shows the point of it: the module's MERITS 8103171 vs HAFAS's `U×8103172`. The series is the module's data (its links file's `code_series`), never guessed: a setting, not a constant. **Only DE/AT numbers are in that series**: a Swiss, French or Italian stop showed ⚠ (Buchs SG 8574041); since MSMM #86 (13 Nov) the module also files Trainline's `db_id`/`obb_id` of the other countries' stations as series `Trainline_EVA`, asked second (VIATOR, 14 Nov). **Since 2026-11-12 the `extId` is never a UIC unless `gidL` says so**: measured on TripSearch, Zürich HB 8503000 = `U×8503000`, but Paris Gare de Lyon 8700012 (no `U×`; SNCF 8768600), Lyon Part-Dieu 8700152 (`U×8772219`), Milano Centrale 8300046 (`U×8301700`), Mulhouse Ville 8700031 (`U×8718200`), München Hbf 8000261 (`U×8020347`). A differing `U×` is not used either (Graz shows it can be off by one)
- **Timezones**: IANA names everywhere (`Europe/Zurich`, never `CET`/`CEST`)
- **One timezone per coverage run**: `run.depart_at` is an instant anchored in that run's
  `window_timezone`, and `reference_date` is derived from it. `depart_at` is `timestamptz` so psycopg
  hands back UTC — every UI surface goes through `_depart_at_local_iso`, and the ÖBB wire through
  `external_verify._to_oebb_local` (HAFAS reads `outDate`/`outTime` as Europe/Vienna local)
- **ÖBB's times are UTC since #303.** The HAFAS adapter converts ÖBB's Europe/Vienna wall clock
  (`date` + `HHMMSS` with a day-roll prefix) once; the stored journeys, the scorer
  (`oebb_journeys.scoring_legs`) and the pages read instants. Before #303 PR 4 the coverage check
  stored naive Vienna strings (`VerifyLeg.dep_utc`, "UTC" in name only) and read a time past
  midnight (`01024500`) as 01:02 of the same day; the cell modal then showed ÖBB in Vienna time and
  VIATOR in the viewer's
- **The canonical non-transit predicate is `{WALK, TRANSFER, ''}`**, not `mode !== 'WALK'`. A bare
  WALK check leaves a MOTIS `TRANSFER` leg or a `mode: null` section VISIBLE while excluding it from
  any recompute — a divergence #222 already had to fix once in `journey.html`
- **Time semantics**: trip "departs" at `first_transit_leg_departure_utc` (boarding time of the first non-walk/non-transfer leg)
- **Mode vocabulary**: upper-case (`WALK`, `RAIL`, `BUS`, `TRAM`, `SUBWAY`, `FERRY`, `COACH`)
- **Coverage filter "trains only"** actually means "excluding walk legs" — does NOT filter out bus/tram (PR-194 / #192 renamed the label to be honest)
- **Alignment tier vocabulary** (9 values, `Literal` at the API boundary in `app/api/admin/network_coverage.py`): `agree` (1.00) / `mostly_agree` (≥0.70) / `partial` (≥0.40) / `disagree` (>0) / `no_overlap` (0.0, both sides non-empty) / `one_sided_viator` / `one_sided_oebb` / `no_service` (both empty) / `no_data` (never scored — legacy row or sweep skipped it)

---

## 4. Build / test / run

```bash
# Dev setup
python -m venv .venv && source .venv/bin/activate  # or .venv\Scripts\activate on Windows
pip install --require-hashes --only-binary :all: -r requirements-dev.txt   # the hashed dev lock (runtime included)
pre-commit install && pre-commit install --hook-type pre-push
# Every hook is `repo: local`, `language: system` (ruff, mypy, pre-commit-hooks' file checks): it runs
# the program on PATH, so commit and push from this activated venv with the dev lock installed, or a
# hook fails with "Executable `…` not found". The pre-push hook is `mypy app/` (CI's command, #327).
# Run it by hand:
#   pre-commit run mypy --hook-stage pre-push --all-files

# Python packages: hashed lock files (VIATOR-technical-spec.md 15.2.5). Edit the pins in
# requirements*.in, NEVER the requirements*.txt locks; then recompile all three with the pinned uv:
#   uv pip compile --universal --python-version 3.14 --generate-hashes --emit-build-options requirements.in -o requirements.txt
#   uv pip compile --universal --python-version 3.14 --generate-hashes --emit-build-options requirements-dev.in -o requirements-dev.txt
#   uv pip compile --universal --python-version 3.14 --generate-hashes --emit-build-options requirements-build.in -o requirements-build.txt
# and commit sources + locks together. CI's "Lock files match their sources" step fails otherwise.
# Every `pip install` (workflows, Dockerfile) is `--require-hashes --only-binary :all: -r <lock>`.

# Test loop
pytest                                              # unit + integration (integration skips without Postgres)
pytest tests/unit/test_coverage_*.py -v             # coverage subsystem
pytest tests/unit/test_hafas_client.py -v           # HAFAS adapter
ruff check . && ruff format --check .
pre-commit run --all-files

# Local stack
cd docker && docker compose -p viator up -d

# VPS deploy (after merge to main + tag push)
git tag -a v0.1.43.X -m "..." && git push origin v0.1.43.X
# Triggers docker.yml on `push: tags: ['v*']` → builds + publishes GHCR image
ssh viator@vps "cd /opt/viator/docker && docker compose -p viator pull web worker && docker compose -p viator up -d --force-recreate web worker"

# Recovery patterns (operational gotchas)
docker compose -p viator kill <container>          # force-kill when restart hangs
docker compose -p viator up -d <container>         # bring back fresh
docker logs -f viator-motis-<sid>-1 --tail 0       # watch MOTIS during cold start (90-180s for eu19)

# Full-stack clean recovery (VPS reboot, or "everything looks broken")
docker compose -p viator down && docker compose -p viator up -d
# Recreates the network + regenerates sessions-orchestrator fragments (backfills
# viator.autoheal labels onto pre-PR-199 MOTIS/OTP containers for free).
```

---

## 5. Key files

```
app/
├── main.py                              FastAPI entry; /static/app mount (compare_grid CSS/JS); no coverage-run cleanup (#392)
├── hafas_stop_list.py                   MSMM 22.20: ÖBB's stop list sent to the module (feed `hafas:…`, provider
│                                        OEBB_HAFAS) by the worker's thread; `python -m app.hafas_stop_list [--totals]`
├── config_schema.py                     CONFIG_SCHEMA — 17 COVERAGE_* keys + OTP/OJP/HAFAS/fanout
├── config_service.py                    get_all(db) with 30s in-process cache
├── sessions_orchestrator.py             MOTIS/OTP docker container lifecycle (per-session); both templates carry viator.autoheal="true"
├── netex_motis_repair.py                Repairs in MOTIS's NeTEx copy: courses skipping pattern points, Lines of
│                                        another file, dangling ParentSiteRef (run by netex_calendar.convert_zip);
│                                        shared files' base-file name (base_file_name, has_courses, *_day_types);
│                                        stay-seated links that close a loop over the zip (looping_pairs)
├── gtfs_motis_clean.py                  MOTIS's GTFS copy: padded fields trimmed (Renfe Cercanías)
├── gtfs_change_times.py                 MOTIS's GTFS copy: 4 min to change where the feed publishes none
├── sncf_change_times.py                 SNCF's own times to change (its file apart, a provider's `mct_url`): given to
│                                        MOTIS in that copy within its limits, exact on /journey (`change_minimums`)
├── timetable_backup.py                  NeTEx first, GTFS as backup (MOTIS): the pairs of a session's providers
│                                        (`backup_for`), which file of each MOTIS reads (choose), the verdicts of
│                                        NeTEx files tried alone (`_trial/verdicts.json`); admin-guide §6.38
├── motis_reuse.py                       What a MOTIS build takes from an earlier one: streets and places of the same OSM
│                                        file (copied, never hard-linked), finished stages of a failed build
│                                        (`graphs/motis/<sid>/_unfinished`); `viator-build.json`; admin-guide §6.37
├── zip_offsets.py                       MOTIS's copy of a zip whose index MOTIS's zip reader refuses
│                                        (DB past 2 GiB); index only rewritten; `python -m app.zip_offsets [<session>]`
├── netex_calendar.py                    MOTIS's NeTEx copy: calendars into UicOperatingPeriod + ValidDayBits
│                                        (_Calendar; frames >64 MiB spooled + iterparse), convert_zip's _ZipPass
├── motis_timezones.py                   A MOTIS build's default_timezone per NeTEx feed (provider country → zone) +
│                                        MOTIS's loader errors from <build>/logs/tt.txt at the end of the rebuild log
├── url_redaction.py                     The one rule for URLs in logs/spans (query values outside SAFE_QUERY_KEYS and
│                                        token path segments → REDACTED); used by logging_config, worker and tracing
├── tls_contexts.py                      Bundled TLS intermediates for hosts that omit them (#407): allow-list
│                                        INTERMEDIATE_HOSTS only (the AT NAP user./data.mobilitaetsverbuende.at),
│                                        via httpx mounts=tls_mounts(); chain still ends at certifi's root; never verify=False
├── data/tls/extra-intermediates.pem     GoDaddy G2 intermediate (public; provenance, SHA-256, expiry 2031-05-03 in its
│                                        header + NOTICE); every refresh client loads it — never move it
├── refresh_progress.py                  Progress of provider / OSM refreshes in the DB (#359, `source_refresh_progress`):
│                                        one refresh of a kind per session (409 `refresh_already_running`, never joined),
│                                        30 s heartbeat / 5 min lease → `interrupted`, writes fenced by run_id, bytes ≤ 1
│                                        write per 2 s or 5 %; labels and counts only, never a URL or a skip reason;
│                                        each current task's step (feed_fetch.task_step: downloading → verifying →
│                                        checking_structure with bytes → storing) and its start (elapsed per task)
├── api/
│   ├── admin/network_coverage.py        Coverage matrix API (runs, results, cell-trips, verify-external, export,
│   │                                    stop, delete). Also hosts _build_export_context / _build_cell_trips_response /
│   │                                    _fetch_trips_by_search, which the UNAUTHENTICATED share router imports —
│   │                                    edits here have a public blast radius. Size guards
│   │                                    _MAX_TRIPS_PER_CELL_EXPORT (#214), _EXPORT_LEG_DETAIL_MAX_PAIRS (#215);
│   │                                    depart_at semantics _depart_at_local_iso (#225); _COUNTRY_HUES (#212)
│   ├── coverage_share.py                **PUBLIC, NO AUTH**: GET /share/coverage/{run_id} + per-cell trips.
│   │                                    Its own router on purpose — see §2. Rationale in the module docstring
│   ├── admin/config.py                  Platform config CRUD
│   └── journey.py                       /plan + /fanout (live UI); semaphores.journey gate (limit 20);
│                                        _truncate_hafas_to_viator_window clips ÖBB pagination back (#223)
├── network_coverage/
│   ├── runner.py                        execute_run + cancel registry + K-slot fan-out + alignment persistence;
│   │                                    resume: execution_snapshot, done-pairs skip, abandon_run (#392)
│   ├── executor.py                      #392 coverage executor (worker thread): atomic claim, heartbeat,
│   │                                    resume / resume limit, release at SIGTERM, settle_unfinished
│   ├── verify_progress.py               SweepWriter: the ÖBB sweep's answers saved on the rows as they come +
│   │                                    its progress (verify_* columns), fenced on running + held; a resume
│   │                                    asks only cells with external_verified_at NULL
│   ├── external_verify.py               ÖBB HAFAS transport (LocGeoPos→TripSearch two-step, fetch_oebb_two_step) +
│   │                                    the verdict (VerifyResult; `journeys` only on the click-to-verify answer) +
│   │                                    oebb_stop_id + _to_oebb_local. Trap: extract_uic returns a longitude on a lid,
│   │                                    not a UIC (§3)
│   ├── oebb_journeys.py                 #303 PR 4: ÖBB's answer → canonical journeys (hafas_adapter), stored in
│   │                                    external_journeys; scoring_legs = the leg dicts the scorer compares (today's
│   │                                    tokens, oebb_mode: an unknown category is RAIL, UTC times);
│   │                                    fetch_cell_answer = page 1 + ÖBB's later pages toward VIATOR's last
│   │                                    boarding (PagePolicy, COVERAGE_VERIFY_MAX_PAGES, CellAnswer.pages_detail)
│   ├── hafas_places.py                  MSMM 22.20: the HAFAS places of the stored ÖBB journeys (train-leg ends of type
│   │                                    station) added once per ended run to `hafas_places` (upsert, never shrinks);
│   │                                    `totals` = the measures (counts by country, with UIC), never a number
│   ├── alignment.py                     #304: the cell's score by the matching engine (coverage_alignment):
│   │                                    compute_alignment → CellAlignment(score, tier, detail), reference_window
│   │                                    (M9), journeys_from_depart_at (#221)
│   └── hubs.py                          Static fallback hub list (DB takes precedence); no UIC field yet
├── journey/
│   ├── motis_client.py                  MOTIS /api/v6/plan adapter (Connection: close per PR-188)
│   ├── otp_client.py                    OTP GraphQL adapter
│   ├── ojp_client.py                    Swiss OJP 2.0 reference comparison
│   ├── hafas_client.py                  Journey-level ÖBB HAFAS wrapper (PR-185); fetch_plan_paginated (#223);
│   │                                    _localise_when (the journey twin of external_verify._to_oebb_local)
│   ├── signature.py                     transit_fingerprint (UIC-normalised cross-engine hash)
│   ├── matching/                        #304: the matching engine on canonical journeys (pure, no I/O): profiles,
│   │                                    identifiers (§5 three answers), stations (§6, M4 fallback), spines (M10,
│   │                                    alignments), features, scoring (gates, score, verdict, M8), engine.compare
│   │                                    + JourneyComparison, reasons (codes + sentences). Wired: /journey
│   │                                    (`api/journey._compare_journeys`: journey_reference vs ÖBB/OJP,
│   │                                    journey_engines OTP vs MOTIS); coverage (alignment.py)
│   ├── station_resolver.py              #303 PR 5: ModuleStationResolver, stops → MSMM station ids through the
│   │                                    module's server-only bulk call (MSMM 22.18); kept 6 h; wired by #304;
│   │                                    ÖBB's number: the stop list `OEBB_STOP_LIST` first, then the series (MSMM 22.20)
│   ├── canonical/                       #303 CanonicalJourney V1 (Pydantic frozen, OJP Trip semantics): journey, leg,
│   │                                    stop place (uic by the fingerprint's own rules, MSMM station_id slot), service
│   │                                    (line / train number / category / published label kept apart), JourneyFingerprint,
│   │                                    #304 match structures, StationResolver, mappers/ (OJP, OSDM PoC), schema.py →
│   │                                    docs/schemas/canonical-journey-v1.schema.json. Imports no client (test_provider_neutrality)
│   ├── canonical_adapters/              the only provider-aware code: motis/otp/hafas/ojp adapters (raw answer →
│   │                                    CanonicalJourney; HAFAS one adapter for /journey and coverage, Vienna → UTC once);
│   │                                    trip_dict.py = bridge back to the old trip dicts, for the rules still written on
│   │                                    them (trip_signature, transit_fingerprint, the scorer's VIATOR side), until #304
│   ├── trip_normalize.py                first_transit_leg_departure_utc + the SHARED reference-engine pagination
│   │                                    helpers dedup_batch_and_track_latest_dep / next_anchor_or_none, used by
│   │                                    BOTH ojp_client and hafas_client (#223) — the reuse surface for a 3rd engine
│   ├── planner_dispatch.py              Engine→client routing
│   └── federated_planner.py             Hub-stitched cross-NAP fallback
├── models/network_coverage.py           NetworkCoverageRun (depart_at is timestamptz — psycopg returns UTC) +
│                                        NetworkCoverageResult (incl. external_*, alignment_*) +
│                                        NetworkCoverageHub (modes String(20) nullable, #212; still NO uic column)
├── static/
│   ├── css/compare_grid.css             Shared N-column grid CSS + alignment-tier-pill palette (modal variant)
│   └── js/compare_grid.js               window.CompareGrid.{renderGrid, tierPill, escHTML}
│   └── js/canonical_view.js             #303: CanonicalJourney JSON → the display model of /journey (fromFanout) and of
│                                            the coverage modal / report / share page (journey, rides_* walk-free span);
│                                            the report embeds its text (no `</script` in it)
└── templates/
    ├── journey.html                     Search UI + side-by-side compare-grid; URL-param prefill (from_lat/lon/name/uic, depart_at)
    └── admin/
        ├── network_coverage.html        Coverage matrix UI + heatmap + country/type header bands (#212) +
        │                                VIATOR/ÖBB side-by-side cell modal + Re-run link. The `.cov-matrix` CSS
        │                                block's fixed layout / colgroup / z-index are load-bearing (#217, §2).
        │                                Lines ~1786–2238 are #227's REJECTED recompute — read §7 item 1 first
        └── network_coverage_export.html Dual-purpose: the downloadable report AND the share page. Self-contained
                                         only in the non-lazy, ≤500-row mode (#215)
docker/
├── docker-compose.yml                   Main stack incl. autoheal service (opt-in via viator.autoheal label)
└── prometheus/
    ├── prometheus.yml                   Scrape config + rule_files stanza (added by #203)
    ├── rules/autoheal.yml               AutohealExcessiveRestarts alert (PR-203, merged; no notification channel wired yet)
    ├── rules/coverage.yml               #392 CoverageRunHeartbeatStale / CoverageRunNotClaimed (web's viator_coverage_* gauges)
    ├── rules/web.yml                    #397 WebEventLoopLagHigh (max over 2 min of viator_web_event_loop_lag_seconds > 1, for 5 min)
    └── tests/*_test.yml                 promtool unit tests of the rules (CI: `promtool test rules`)
alembic/versions/                        Migrations (YYYYMMDD_HHMM_descriptor.py pattern). **Revision id must be
                                         ≤32 chars** — alembic_version.version_num is varchar(32) and the house
                                         prefix burns 14, leaving 18 for the descriptor. Over that, the file
                                         imports fine and `alembic history` looks fine; it fails at upgrade time
                                         with StringDataRightTruncation (#212)
tests/unit/                              ~200 unit tests, no DB needed
tests/integration/                       Integration tests (skip without Postgres)
docs/                                    (#242) Reference documentation set
├── architecture.md                      12 chapters, one per module cluster, each ending "Invariants & traps".
│                                        Ch.2 is the map (module map, topology, the 3 principal flows);
│                                        ch.12 is the PROPOSED OJP API — plan, not as-built
├── user-guide.md                        Task-oriented, no dev experience assumed
├── diagrams/                            6 diagrams, .svg (renders on GitHub) + .png (embedded in Word)
├── brand/                               TrackOnPath logo + the symbol-only mark used in page footers
├── VIATOR-*.docx                        Word builds: title page, copyright/licence page, per-page footer
└── _build/                              Regenerates all of the above. Node only — no pandoc, no LibreOffice.
                                         `npm install docx sharp` then build-diagrams.js / md2docx.js.
                                         READ _build/README.md before touching it: the .docx must stay
                                         under 1024 KB for check-added-large-files, which is why the
                                         diagram PNGs are palette-quantised
```

---

## 6. What ships today

**Live on VPS: v0.1.43.28** (tag pushed + deployed 2026-07-01).

**Merged to main since the last update (12 PRs, #194→#203)**:
- #194 CLAUDE.md (this file, first version)
- #195 ÖBB alignment heatmap + sweep verifies ALL cells ("PR-196a")
- #196 hotfix: TDZ ReferenceError broke the journey-search submit button entirely (v0.1.43.25 regression from #192 — a top-level IIFE read a `let`/`const` declared ~700 lines below it)
- #197 side-by-side VIATOR/ÖBB cell-detail modal ("PR-196b") + shared `CompareGrid` primitive
- #198 hotfix: SBS column label hardcoded "VIATOR · MOTIS / OTP" regardless of engine filter + walk-toggle vanished in single-engine SBS
- #199 willfarrell/autoheal watchdog (opt-in label, no self-heal loop, docker socket `:ro`)
- #200 hotfix: coverage modal Re-run link leaked `from_lat=undefined` on stale/null hub coords → journey search appeared to "do nothing"
- #201 offline HTML export renders the alignment heatmap (was PR-E's binary legend only)
- #202 wires `&from_uic=&to_uic=` into the Re-run link (Scope A of the UIC backfill); safe no-op today since coverage hubs carry no UIC column yet
- #203 `AutohealExcessiveRestarts` Prometheus alert + cadvisor `viator.autoheal` label-whitelist fix; **still no Alertmanager/Grafana contact point configured**, so nobody is paged externally yet

**Merged 2026-09-04 (4 PRs, #242→#245)** — a docs set, and two CI faults found while trying to land it:

- **#242 docs set.** `docs/architecture.md` (12 chapters, 6 diagrams), `docs/user-guide.md`, Word
  builds of both with logo + copyright/licence page, and `docs/_build/` so they stay reproducible.
  The diagrams were built from ground truth read out of the code, which corrected three things prose
  had blurred: `journey`↔`network_coverage` are **not** mutually dependent (the reverse is one line,
  `hafas_client`→`external_verify`, and `external_verify` imports nothing internal so no chain
  closes); `web` and `worker` **share no Python at all**; `configured` and `deleted` are in
  `SessionState` and are **never assigned**.
- **#243 → #244 hadolint.** #243 pinned the pre-commit hadolint image as a stop-gap; #244 removed the
  hook entirely. See §2. Net effect: Dockerfile linting has one home, stays current via Dependabot,
  and no longer blocks PRs that contain no Dockerfile.
- **#245 Trivy was lying.** It failed the `web` build on two HIGH CVEs that were **not in the image**.
  Cause: pip's vendored SBOM (`pip/_vendor/bom.cdx.json`). See §2 and the §8 recipe. **The false
  positive was the harmless half** — while Trivy read that SBOM it reported pip's vendor manifest
  *instead of* the ~100 real packages, so green scans were not trustworthy. Now 89 real targets, 0
  findings.

Also enabled `deleteBranchOnMerge` on the repo (it was off; hundreds of stale branches had accumulated).

**Merged #206→#227 (22 PRs, 2026-07-01 → 2026-07-08)** — triaged into §2/§3/§5/§7; the table of commit
subjects that stood here is gone. One arc dominates: making VIATOR and ÖBB **comparable**. #220/#224/#225
fixed the timebase (ÖBB's persisted timestamps are naive Vienna, and coverage runs had been searching the
wrong calendar day invisibly); #221/#223 made both engines answer for the same time range; #222 paired them
row-for-row in the SBS view. In parallel, an 8742-pair run made the coverage report unopenable and
#211/#214/#215/#216 rebuilt it as a lazy, publicly shareable surface; #212/#217 gave the matrix country and
mode header bands and stopped scrolled cells bleeding through the sticky columns; #206–#209/#213 cleaned up
run deletion, autoheal false-positives and a crash that was silently voiding ÖBB scores.

Two carry live consequences:

- **#227 is MERGED on `main` and its own title says DO NOT MERGE.** Verified: `gh pr view 227` returns
  state `MERGED`, title *"DO NOT MERGE — fix(coverage): modal transit times (approach rejected by
  review)"*. There is no revert. Sonar passed it. `main` today can display a wrong duration for a night
  train when "Show walk legs" is unchecked. **Do not read a friendly commit subject as an endorsement** —
  check the PR title and comments before building on merged code. §7 item 1.
- **#226 was closed unmerged** (title also *"DO NOT MERGE — … design rejected by review"*), so the
  endpoint-UIC guard it would have removed is still live and rejecting pairs. §7 item 2.

Treat every alignment score currently in the database as unusable — §7 item 3 gives three independent
reasons.

**Open PRs: none** (as of 2026-09-07). Two waves of Dependabot PRs were cleared:

- **2026-09-04, the backlog** — #241, #246, #233, #231, in that order. Their pre-merge check results
  had been stale (they ran against a `main` whose hadolint was drifting on `:latest` and whose Trivy
  was reporting phantom CVEs) so each was re-run after `gh pr update-branch`; #241 doubled as the first
  live test of #244's pre-emptive `DL3066`/`DL3025` ignores, and #246 as the first full web build/scan
  under the Trivy `skip-files` fix. Both held.
- **2026-09-07** — #251 (ruff 0.16.0→0.16.6, mypy 2.3.1, pre-commit 4.6.2), #252 (msgpack floor
  `>=1.2.1`→`>=1.2.2`, the GHSA-6v7p-g79w-8964 entry), #253 (`actions/setup-python` v6.3.0 → **v7.0.0**).
  #251 re-confirmed the `*.md` ruff exclusion below survives a ruff bump; #252 re-ran the full web
  build+scan, so the Trivy fix is confirmed twice over.

**On #253, because it is a major bump:** v7.0.0's only breaking change is the removal of the
`pip-install` input. Neither call site uses it — `ci.yml:55` and `ci.yml:189` pass only
`python-version: "3.12"` and `cache: pip`, and those two jobs (Python lint+type+test, SonarCloud) are
exactly the jobs fed by the action, both green on v7 at normal duration so `cache: pip` still resolves.
The rest of v7 is internal: ESM migration, `@actions/cache` 6.2.0, dropping EOL Pythons.
*(Since #325, CI runs Python **3.14**, the image's (`FROM python:3.14-slim`): both `setup-python` call
sites — the Python lint+type+test job and the pre-commit job — pass `python-version: "3.14"`, and
mypy's `python_version` and `sonar.python.version` say 3.14 (ruff's `target-version` stays py312 on
purpose, see `pyproject.toml`); `tests/unit/test_ci_python_is_the_image_python.py` holds them together.
Change them with the Dockerfile, never apart: v0.1.44.13 passed every check on 3.12 and crash-looped on
3.14 (#324).)*

**One of those merges carries a policy change worth knowing about.** #233 bumped `ruff 0.15.20 → 0.16.0`,
and 0.16 began formatting Python code blocks **inside Markdown files**. It flagged `VIATOR-strategy.md`,
`VIATOR-technical-spec.md` and `docs/architecture.md`. Rather than accept the reformat, `"*.md"` was
added to `extend-exclude` in `pyproject.toml` (with the reasoning in a comment there) — the one real
change it wanted was expanding a deliberately compact 2-line `CONFIG_SCHEMA` summary in
`docs/architecture.md` into 8 lines, and the docs' snippets carry `...` placeholders and are laid out
for reading, not execution. **Ruff owns `app/`, `tests/` and `alembic/`; prose is not source.**

> **Local trap when reproducing this:** `ruff format --check .` reports ~126 files on a Windows checkout
> versus 3 in CI — CRLF line endings, not real formatting drift. Never run `ruff format` across the tree
> here; scope it to the specific files CI names.

**Incident #1 (2026-06-30/07-01)**: `motis-eu19-transit-motis` silent-death (~10h at 99% CPU, undetected) during a coverage run. Root-cause confirmed via direct MOTIS curl post-recovery: **not** a walk-graph/coord problem (Brussels-Midi routes correctly once MOTIS is healthy) — it was purely the zombie process. Fixed operationally with `docker compose down/up`; PR-199 + PR-203 are the structural fix so it self-heals + eventually pages next time.

**Incident #2 (2026-07-01), same alarm, different cause**: with PR-199+203 live, a fresh eu19 sweep hit the exact same "autoheal keeps restarting the container" symptom (8 restarts in ~43 min) — but this time it wasn't a zombie, it was a **stale `platform_config.COVERAGE_SLOT_COUNT=2` override** (should be the code default `6`) tripling each K-slot query's RAPTOR search window to 12h instead of the documented-safe 4h. The override was real and resetting it was correct. **The stated mechanism is now disputed**: this file originally recorded ~199.91% CPU as "MOTIS pegged, starving its own healthcheck", but #207's commit message points out the host has 18 cores — so 199.91% is ~2 of them, an idle machine — and attributes the restarts instead to a healthcheck probe budget (`wget --timeout 5s`) too tight for a container briefly busy with real RAPTOR work: a false-positive restart. #207 widened the probe to 15s and added connect-level retries. **DISPUTE RESOLVED 2026-09-10 — neither story was the mechanism.** The healthcheck probed `http://localhost:8080/`, and inside the container `localhost` resolves to `::1` first. MOTIS binds IPv4 only (`listening on 0.0.0.0:8080`), and BusyBox wget stops at ECONNREFUSED without falling back to IPv4. **The probe was refused in microseconds, always** — it never timed out and was never starved of CPU. Measured on the VPS, same container, same instant: `wget http://127.0.0.1:8080/` exits 0; `wget http://localhost:8080/` is refused; `curl` from the `web` container gets 200. So this healthcheck had **never passed since PR-191 introduced it**, autoheal restarted a healthy MOTIS every ~4 min indefinitely, and #207's timeout widening treated a symptom that did not exist. ~6 min between restarts is simply `retries: 3` x `interval: 30s` plus a cold start. Fixed by probing `127.0.0.1` (PR after #258). The `COVERAGE_SLOT_COUNT=2` override was real and resetting it was still correct — it just wasn't what autoheal was reacting to.

**Lesson**: "autoheal is restarting this container repeatedly" has **four** known causes — a genuine zombie (incident #1), a knob really overloading the engine, a probe budget too tight for healthy work, and **a probe that cannot reach the server at all**. Before theorising about load, run the probe by hand from inside the container and confirm it can connect: `docker exec <c> wget -q -O /dev/null http://127.0.0.1:8080/; echo $?`. A probe that fails instantly is refused, not slow — and `localhost` is not `127.0.0.1` when the server is IPv4-only.

**Data gap discovered**: eu19 MOTIS session's Dutch (NS) GTFS appears stale/incomplete — Amsterdam↔Rotterdam and Amsterdam↔Leiden return `no_route` from VIATOR while ÖBB HAFAS confirms real trains exist. Needs an NS GTFS re-import into the eu19 graph (not yet actioned).

---

## 7. Next steps (priorities)

1. **Decide #227** — `main` ships code its own review REJECTED. `gh pr view 227` returns state MERGED
   with the title "DO NOT MERGE — … (approach rejected by review)" and an owner comment listing 10
   confirmed findings; there is no revert. Live symptom: unchecking "Show walk legs" in the coverage
   cell modal recomputes a NightJet 21:00→02:45 from a correct 5h45 to 4h02, and the number differs
   per viewer's browser timezone. Root cause is structural — `VerifyLeg` carries no per-leg
   `duration_seconds` (VIATOR legs have one; ÖBB's was dropped when `VerifyLeg` was built), so
   client-side timestamp subtraction was the only option available. *(Since #303 PR 4a the stored
   ÖBB journeys are canonical; **fixed by #303 PR 4b**: the walk-free header is the first ride's
   departure → the last ride's arrival and the time between, from UTC instants (`CanonicalView`
   `rides_*`), so midnight, DST and the viewer's zone no longer matter; the summary's best says
   "door to door"; one toggle per direction section, kept in step, no duplicate id; a row's chip
   and its hiding both come from the leg's kind. Kept below for the history.)* Either revert, or land the design
   the review specified: `total_duration − Σ(non-transit leg durations)`, pure second arithmetic,
   immune to tz/DST/day-roll/>24h. That touches persisted JSONB, so it needs a coverage re-run.
   Alignment TIERS are unaffected (`_strip_walk_legs` already runs on both sides) — display only.
   Also delete or fix `test_modal_non_transit_modes_matches_the_backend_set`: it never imports the
   backend set, and its `assert ".toUpperCase()" in template_text` is satisfied by unrelated
   country-filter code, so the protection it claims can be removed with CI green.
2. **Endpoint identity: (a) is a bug — fix it. (b) is an OPEN QUESTION — measure it, don't assume it.
   (c) is a rejected approach.** *(Rewritten 2026-09-07 after a live ÖBB probe + adversarial review;
   the previous text asserted a namespace thesis that the probe refuted. See "What changed" below.)*
   *(a) ✅ **FIXED 2026-09-08*** — `extract_uic` had never worked on a lid, anywhere. `_UIC_RE =
   (?<!\d)(\d{7,8})(?!\d)` with `.search()` takes the leftmost standalone 7–8 digit run, and a real
   HAFAS lid orders its fields `A= @ O= @ X= @ Y= @ U= @ L=`, so it returned the **X longitude in
   micro-degrees** and never reached `L=`:
   `A=1@O=Amsterdam Centraal@X=4899427@Y=52379191@U=81@L=8400058@` → `UIC:4899427` (= 4.899427°E).
   **Three failure regimes by longitude:** at |lon| ≥ 10 the run is 8 digits and `m.group(1)[:7]`
   truncates it further (Wien → `UIC:1637552`, neither coordinate nor id); at 1 ≤ |lon| < 10 it returns
   the longitude verbatim; at |lon| < 1 the X run is too short to match and it falls through to the
   **latitude**. Every pre-existing fixture used a stripped lid with no `X=`/`Y=`, which is why the
   suite was green on a function that never worked.
   **The fix:** `oebb_stop_id()` reads HAFAS's `extId` (present on 7/7 TripSearch `locL` entries in the
   live probe) and falls back to the lid's `L=` parsed **by field name**, never by substring search.
   `_index_hafas_locations` now keeps `ext_id` — dropping it there was the proximate cause.
   `extract_uic`'s code is **unchanged** and stays mirrored with `signature._uic_from_stop_id`; what
   changed is that nothing calls it on a lid.
   **Three-state token, and the middle state is load-bearing:** `UIC:NNNNNNN` (normalised into the
   shared namespace) / `OEBB:<payload>` (a real ÖBB id we could NOT place there) / `None` (no id).
   Do NOT "simplify" `OEBB:` away to `None`: `VerifyLeg` has no lat/lon, so a None endpoint becomes the
   literal `"?,?"` — exactly what a VIATOR leg with neither id nor coordinates produces — and with equal
   mode, minutes and route name the two hash identically and score a false `agree` on **zero** endpoint
   evidence. `alignment._OEBB_UNKNOWN_ENDPOINT` closes that channel. Likewise `_oebb_opaque_payload`
   strips leading zeros so an `OEBB:` payload can never contain a 7–8 digit run and re-parse back into
   a UIC (raw `00904050` would have become the fabricated `UIC:0090405`).
   **Do NOT simply feed `extId` into `_UIC_RE`** — its 7–8 digit width returns `None` for 6-digit ids
   (`904050`, and six of Wien's eight nearest candidates). A naive extId fix looks like a fix and is
   not one; that is why `_OEBB_UIC_RE` is a separate `fullmatch` with `0*` padding absorption.
   *(b) Whether the ÖBB id and the VIATOR id share a namespace is UNMEASURED.* The previous claim here
   — "it is ÖBB's INTERNAL station id" — **was wrong**, and traces to a single misattribution in #226's
   `f2c166b`: it read `extract_uic`'s broken output (`4899427`), assumed that was the `L=` field, and
   named it an internal id. It is a longitude. Live probe: Amsterdam's `L=` **is** the NL UIC `8400058`;
   Brussels resolves to `8898004` (Midi Eurostar, rank 0 — *not* `8800004`, which is rank 1 and which
   the app never sees); Wien resolves to `904050`, not a UIC in any scheme. So *"sometimes not a UIC"*
   is right and *"is ÖBB's internal id"* is wrong — it is station-by-station.
   ⚠️ **The old "MOTIS reports `stopCode=8814001`" was UNSOURCED and must not be reused.** `stopCode`
   appears exactly once in this repo — in the sentence that has now been deleted. `motis_client.py:270`
   reads `stopId`, formatted `<feed>_<local>`; and no captured MOTIS response exists in the tree.
   *(Corrected 2026-09-12: this note also cited `test_hub_derive.py` calling 8814001 Bruxelles-**Nord**.
   That comment was wrong and #261 fixed it — Trainline `stations.csv` gives `8814001` as
   Bruxelles-**Midi**'s `uic`; Nord is `8812005`. The id is plausible for Midi; what stays unsourced
   is that MOTIS emits it.)*
   **Capture one real MOTIS response for Amsterdam→Brussels before designing anything on this.**
   **Do NOT drop the guard.** #226 proposed exactly that and was rejected for the right reason: it
   trades a *visible* false negative (`no_overlap` on a correct match) for *invisible* false positives
   (`mostly_agree` on a different train), which for a validation oracle is strictly worse. Keep the
   guard and make its rejections **legible** instead — record per cell whether the fuzzy tier failed on
   endpoints, train number or time — so an id-artefact `no_overlap` is distinguishable from a real one.
   Salvage from #226 afterwards: `_first_train_number` should extract the numeric run ("EUR 9322" →
   9322, None for digit-less brand labels) — but land it *after* the diagnostic, since it loosens
   matching. Guard ordering confirmed: `_is_fuzzy_candidate` (`alignment.py:249-251`) returns False on
   endpoints before `_first_train_number` (`:252`); there is a **second, earlier gate** at
   `_fuzzy_match:278` that aborts on the VIATOR side before any candidate is examined.
   *Separate live defect, same file — currently 100% silent.* `_build_locgeopos_body` sets `maxLoc: 1`
   (`:280`) and `_extract_lids_from_locgeopos` takes `loc_l[0]` (`:313`), so a hub coordinate snaps to
   the nearest *stop*, not the nearest *station*. Wien Hbf snaps to "Wien Hbf (Busbahnhof Regional)" — a
   **bus terminal** 52 m away (`904050`). The canonical station *was* among the eight nearest, just not
   rank 0: Wien Hbf's EVA `8103000` (Trainline `db_id`/`obb_id`, the id ÖBB HAFAS uses) sat at 197 m.
   *(Corrected 2026-09-11 against Trainline `stations.csv` and DELFI: this note used to call `8100002`
   canonical — that is **Salzburg Hbf's** EVA. Wien Hbf's international-series code, Trainline `uic` as
   used by SBB and Trenitalia, is `8101003` — which is also **Wien Blumental's** EVA, so a bare 7-digit
   id does not identify a station without its namespace.)* The docstring's
   "railway stops only" claim is false. The resolved lid is used for the TripSearch and then discarded
   by the `verify_via_oebb_hafas` facade — **no log line, no UI field, no persisted column records which
   station ÖBB actually answered about.** Surface it before fixing it; resolve it properly in item 7
   (`parent_uic` is the only correct fix — Midi/Midi-Eurostar merge because the data says parent/child,
   St Pancras/King's Cross never merge at any distance).
   *Recommended order:* **Step 0** — pure observability (persist resolved `lid`/`extId`/`name`/`dist` +
   per-cell rejection reason; zero behaviour change, merges alone). **Step 1** — thread `extId` through
   with a new `_uic_from_extid` that handles 6- and 9-digit ids, plus a characterization test that pins
   today's longitude return *before* flipping it. **Step 2** — measure on ~20 mixed pairs, not 8742; the
   rejection histogram, not an argument, decides whether item 7 blocks item 3.
   *Where #226's rejected code actually is:* branch `fix/coverage-alignment-cross-namespace`, single
   commit `f2c166b` *"fix(coverage): score alignment across engine id/label namespaces"* — **not** on
   `main`. It survives on origin and is checked out locally in the `wt-align-match` worktree (the only
   worktree kept after the 2026-09-07 cleanup, kept precisely for this item). Read it before re-deriving
   the approach from scratch; the review rejected the *design*, not every line of it.
   *(c) Do NOT "fix" this with coordinate proximity.* It was considered and rejected on measurement:
   St Pancras ↔ King's Cross is **247 m** and must stay separate, while Bruxelles-Midi ↔ Midi Eurostar
   is **53 m** and must merge. (Paris Nord ↔ Est 549 m, St Pancras ↔ Euston 588 m.) That leaves a
   53–247 m window — under 5× spread, no margin for feed coordinate error, and it fails on the Eurostar
   corridor specifically. Proximity is a legitimate *input to resolution* (item 7), never a runtime
   matcher. **Blocks item 3.**
3. **Run a full eu19 validation sweep** with `verify_externally=true` — still the first "real"
   alignment-heatmap dataset, but not runnable until item 2 lands, and every earlier sweep is invalid
   for at least one of three separate reasons: pre-#213 (2026-07-04) sweeps lost their ÖBB scores to a
   swallowed `AttributeError` persisted as `external_error='sweep_exception'`; pre-#224 (2026-07-08)
   runs asked the two engines about DIFFERENT CALENDAR DAYS; and endpoint matching has never worked
   (item 2). The 2026-07-01 run's error cells are additionally restart-loop collateral, not genuine
   `no_route`. **Treat every alignment score currently in the DB as unusable.**
4. **Re-import NS (Netherlands) GTFS** into the eu19 MOTIS session — confirmed data gap, not a code
   bug (incident #1). Cheap sanity check first: the evidence came from a coverage run predating #224,
   so re-confirm Amsterdam↔Rotterdam with one `/journey` search before spending an import cycle.
5. **Decide a notification channel** for #203's alert: Alertmanager (new subsystem) vs.
   Grafana-provisioned alerting (fits the existing dashboards-as-code pattern better) — either needs a
   real SMTP/webhook contact point that does not exist today. Incident #2 reinforces this: the alert
   would have fired (8 restarts/hour ≫ the >3 threshold) but nobody was paged.
6. **Reconcile `depart_at` vs `first_transit_leg_departure_utc`** — #221's two window filters key off
   `JourneyTrip.departure_at` (an itinerary start that may be a walk leg) while the runner's own window
   gate uses `first_transit_leg_departure_utc`. #224 filed the divergence knowingly; it is still open.
   Pick one and make §2's canonical-departure row true again.
7. **Give both engines a shared namespace via `master_stations`** — the durable fix for item 2, and the
   old "hub UIC backfill" item reframed. The registry is already built for exactly this problem: it is
   UIC-keyed and carries **per-operator code columns** (`uic8_sncf`, `trigramme_sncf`, `db_code`,
   `trenitalia_code`, `renfe_code`, `atoc_code`) plus `latitude`/`longitude` and a self-referencing
   `parent_uic`. So:
   - **Add an ÖBB code column**, following the pattern the other operators already set. Resolution then
     becomes a lookup, not a guess, and `alignment` compares real UICs on both sides.
   - **`parent_uic` is what makes Brussels correct structurally.** Bruxelles-Midi and Midi Eurostar are
     parent and child of one complex — merged because the data says so, not because they happen to be
     53 m apart. St Pancras and King's Cross are separate roots and can never merge at any distance.
   - **Coordinates + name drive the resolution, offline and once**, with ambiguous cases surfaced for a
     human. Resolve a station once and it stays resolved; a threshold re-guesses on every cell of an
     8742-pair sweep and leaves no record of what it decided.
   - The hubs' `uic` column exists since #332 (MSMM step 3: proposed through the station module,
     confirmed by an administrator, or typed as `manual`), which PR-202's `&from_uic=` passthrough
     now carries; the ÖBB code column and the offline resolution above remain to do. Since MSMM
     step 3 stations are corrected only in the station module, and VIATOR's internal joins stay on
     Trainline's codes until code agreement is measured (#331): any resolution work starts there.
   - Separately, populate `NetworkCoverageHub.modes`: #212 shipped the column and the R/T/M/B/C header
     band, but every hub renders `?`, so the band is decorative until something classifies them.

   **The schema half of this and of item 1 is done by #303 PR 4a**: ÖBB's answer is stored as canonical
   journeys, each stop with ÖBB's lid, `extId` (`codes.OEBB_EXT`), name and position, each leg with its
   `duration_seconds`; the resolution itself is #303 PR 5 (MSMM station ids).
8. **Hub trim for eu19**: 94 hubs × both directions = 8742 pairs runs ~14 h at current knob defaults.
   Recommendation: 3 hubs/country ≈ 42 hubs = 1722 pairs ≈ 90–150 min. Operational decision (toggle
   `is_active` in Manage Hubs), not a code change — ask before building an automated top-3 picker.
   *(The reporting half of this item is DONE: #214/#215 made the 8742-pair report openable.)*
9. **Reconcile the 3 near-duplicate viridis palettes + the country-hue table** (compare_grid.css
   modal-pill, network_coverage.html live matrix, network_coverage_export.html; plus `_COUNTRY_HUES`
   in Python vs `COUNTRY_HUES` in JS, added by #212 with a comment deferring to this item). PR-201
   aligned the export to the WCAG-AA-safe values; the live matrix still carries the old `#e76f51` /
   `#8a8a8a` / `#8a939d`, confirmed still divergent 2026-09-04.
10. **Small known defects, batched** — none individually worth a session: the two `TEMP DEBUG (2026-07)`
    logs #220 left on main (`journey/motis_client.py:128`, `network_coverage/external_verify.py:764`);
    the Manage Hubs lat/lon inputs at `templates/admin/network_coverage.html:748,752` still using
    `step="0.0001"`, the identical trap #210 removed from journey.html and the very form #212 points
    operators at; and #225's deliberately-unfixed limitation that `expected_reference_date` re-derives
    a historical run's window from the LIVE `CoverageConfig` when the run's window columns are NULL, so
    editing `COVERAGE_DEFAULT_TIMEZONE` can move the banner verdict for a run near a date boundary
    (real fix: freeze the resolved window onto the run row).
11. **Audit `platform_config` for stale `COVERAGE_*` overrides** and clamp obviously-unsafe values —
    e.g. warn if the effective per-slot window (`day_window / slot_count`) exceeds ~6 h. The schema
    bound is only `min: 1, max: 24`, which does not prevent the `slot_count=2` that triggered incident
    #2. Demoted from the top of this list because that incident's mechanism turned out to be the broken
    healthcheck, not the knob (§6, resolved 2026-09-10) — this
    is hygiene, not an incident fix.
12. **Counter race** on `completed_pairs`: a cancelled run showed 1857/342. Note the per-pair path
    already uses an atomic SQL-side increment (`completed_pairs = NetworkCoverageRun.completed_pairs + 1`,
    runner.py:2136) which is NOT racy, while two other sites overwrite it with `len(rows)`
    (runner.py:1269, :1298). So the likely fault is the increment overcounting before a reconcile pass,
    not a race on the increment itself. Investigate before the next major coverage feature.
13. **PKP Intercity GTFS** (Polish national rail) not in eu19 — Warsaw missing from station typeahead.
    Needs auth FTP credentials per `docs/eu19-compliance-summary.md`.
14. **More reference engines**: DB Navigator / SBB CFF / SNCF. The reuse surface is
    `trip_normalize.dedup_batch_and_track_latest_dep` + `next_anchor_or_none` (#223), NOT copying
    `hafas_client.py` a third time — two copies of the anchor-advance loop had already drifted, which
    is why #223 extracted them.

---

## 8. Recurring operational patterns

**Coverage run debugging recipe** (when matrix is stuck or hammering MOTIS):
```bash
# 1. Find the rogue process
docker stats --no-stream viator-motis-<sid>-1
docker exec viator-motis-<sid>-1 sh -c 'cat /proc/net/tcp | awk "\$2~/:1F90/" | head -10'

# 2. Cancel runs in DB
docker compose -p viator exec postgres psql -U viator -d viator -c \
  "UPDATE network_coverage_runs SET status='cancelled', finished_at=NOW() WHERE status='running';"

# 3. Since #392 the run lives in the WORKER's coverage executor. Step 2's UPDATE ends it (the
#    runner's DB check stops the pairs); `UPDATE … SET cancel_requested_at = now()` is the Stop
#    button. Killing the worker does NOT stop a run any more: it resumes on the next worker.
docker compose -p viator logs worker --since 10m | grep coverage_executor

# 4. If MOTIS itself is the culprit (hot CPU / many open sockets after web is calm)
docker stats --no-stream viator-motis-<sid>-1
docker exec viator-motis-<sid>-1 sh -c 'cat /proc/net/tcp | awk "\$2~/:1F90/" | wc -l'
docker compose -p viator kill motis-<sid> && docker compose -p viator up -d motis-<sid>
# 90-180s cold start for eu19; watch: docker compose -p viator logs -f motis-<sid> --tail 0

# 5. Verify calm
docker logs viator-motis-<sid>-1 --tail 5 --since 30s  # should be empty
```

**A coverage run ended `failed` with `summary.orphaned_by_restart = true`**: only runs from before #392's durable
part (web restarted while the run lived in web). Start it again; runs now execute in the worker and resume.

**A coverage run shows "verifying" for hours**: normal with "Verify externally" — the ÖBB sweep asks every cell at
~1 cell/s (12 882 cells ≈ 4–7 h with one page a cell; later pages, `COVERAGE_VERIFY_MAX_PAGES`, make it longer;
admin-guide §6.21, §6.30). The page shows the count and the time left; the worker logs one
`hafas.trip_search.request` per page asked and `external-verify progress run=… done=… total=…` (cells) every 500 answers
(`docker compose -p viator logs worker --since 10m | grep -c hafas.trip_search.request`: ~300–600 requests is the normal pace).
Stop does not end it; `UPDATE network_coverage_runs SET status='cancelled' WHERE id=…` does, within ~5 s, keeping the
answers saved. **Never deploy mid-sweep on a version before this change**: it saved nothing until the end.

**A coverage run shows "resuming"** (#392): `running` with no holder (released), no heartbeat or one older than
180 s, i.e. no worker holds it. Stop on it cancels it at once. Normal for seconds during a deploy (released at SIGTERM, resumed at the next worker's first poll) or ~3
min after a worker kill. Longer: `docker compose -p viator ps worker`, `docker compose -p viator logs worker | grep
coverage_executor` (`claimed`, `resumed … heartbeat_age_s=`, `resume_skips done=… to_run=…`, `released`,
`poll_failed` — e.g. the migration not applied yet, `heartbeat_failed`, `claim_lost`). Alerts
`CoverageRunHeartbeatStale` (15 min, counted from the release for a released run) / `CoverageRunNotClaimed`.
**Ended `failed` with `resume_limit_reached`**: the worker stopped without releasing the run more than
`COVERAGE_MAX_RESUMES` times (crash resumes; deploys do not count); the page shows `failure_reason` (with
`missing_pairs` / `last_interruption` when set); read `summary.resumes` (kind, times, previous executor, pairs
done) against the worker log (`left_for_resume reason=…` for a DB outage).
**Ended `failed`, "the routing engine did not answer" or "… stopped answering"**: the run's engine check (decision row above). `docker compose -p viator ps | grep <sid>`; `Exited` or restarting → its logs; a container that exits at once with `exec "/motis": stat /motis: no such file` although its image is intact → `docker compose -p viator up -d --force-recreate motis-<sid>` (24 Nov 2026, eu19: healthy after ~4 min). Then start a new run (a failed run is not resumed). `COVERAGE_ENGINE_DOWN_PAIRS=0` turns off only the stop during the pairs.

**Diagnosing "is this a MOTIS-health problem or a real routing gap?"** — curl MOTIS directly, bypassing the runner entirely:
```bash
docker compose -p viator exec web sh -c \
  "curl -s -m 30 'http://motis-<sid>:8080/api/v6/plan?fromPlace=<LAT>,<LON>&toPlace=<LAT>,<LON>&time=<ISO8601>&numItineraries=3&searchWindow=3600&transitModes=TRANSIT' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({\"itineraries\": len(d.get(\"itineraries\",[])), \"from\": d.get(\"from\"), \"to\": d.get(\"to\")}, indent=2))'"
```
(No `jq` in the web image — pipe through `python3 -c` instead.) `itineraries: 0` + `from.stopId: null` on ONE direction only = walk-graph dead-zone at that coord (nudge it). Zero on BOTH directions = real data gap (missing GTFS feed). Non-zero once MOTIS is freshly restarted = it was just the zombie.

**Diagnosing an autoheal restart-loop (recurring unhealthy, not a one-off zombie)**:
```bash
# Is autoheal actually cycling this container, and how often?
docker logs viator-autoheal-1 --tail 50 | grep -i <sid>
# (container is `viator-autoheal-1` — no container_name override — not bare `autoheal`)
# 3+ restarts within an hour = NOT a one-off zombie; something is making it
# unhealthy repeatedly. `docker inspect .RestartCount` will misleadingly
# read 0 here — autoheal restarts via the Docker API directly, bypassing
# the container's own `restart:` policy counter.

# Before assuming it's a repeat of the zombie-MOTIS incident, check for a
# stale coverage knob overload instead:
docker compose -p viator exec postgres psql -U viator -d viator -c \
  "SELECT key, value FROM platform_config WHERE key LIKE 'COVERAGE_%' ORDER BY key;"
# COVERAGE_SLOT_COUNT below the code default (6, with the default 24h day
# window) means each slot's searchWindow is wider than the documented-safe
# 4h — RAPTOR cost scales near-quadratically with it, and even 2 concurrent
# queries at 12h+ windows can peg MOTIS's CPU enough to starve its own
# healthcheck (confirm live with `docker stats --no-stream <container>`).
# Reset the stale override:
docker compose -p viator exec postgres psql -U viator -d viator -c \
  "DELETE FROM platform_config WHERE key = 'COVERAGE_SLOT_COUNT';"
```

**Coverage run finishes green but the ÖBB alignment column is empty, unscored, or `No overlap 0.00`**
— four distinct causes, checked in this order. All four are silent; the sweep is best-effort and
swallows per-cell.

```bash
# 0. Was the cell asked at all? Since PR-196a the sweep asks about EVERY non-skipped
#    cell, ok ones included (_VERIFY_STATUSES is dead code; this line used to say ok
#    cells are never sent, which was wrong). external_verified_at NULL = not asked yet:
#    the run is still "verifying" (the modal says "ÖBB not asked yet"), or the run had
#    no "Verify externally", or the check was cancelled before that cell.

# 1. Cells carry external_error='sweep_exception'? → an exception inside _verify_cell.
#    It never surfaces in the UI. The verify sweep runs in the WORKER since #392 (web before):
docker compose -p viator logs worker --since 2h | grep -i "external_verify\|sweep_exception"
#    Known instance: HAFAS returning a NUMERIC product category blew up
#    _hafas_cat_to_mode with "'int' object has no attribute 'upper'" (#213).
#    General rule: HAFAS field types are untrusted — str() before any string method.

# 2. Amber "reference_date != depart_at" banner showing, or the run predates
#    2026-07-08? → the grid was searched on one calendar day and OeBB queried on
#    another (#224). Recognition WITHOUT the banner: the cell modal reads
#    "Status: ok · 26 itineraries · best 37m" directly above "no itineraries found"
#    (num_itineraries is a run-time len() persisted on the row, never re-queried),
#    and leg times render HH:MM with NO DATE so the wrong day is invisible.
#    Not fixable after the fact — re-run.

# 3. Both columns visibly show the SAME train at the SAME minute, yet the tier is
#    no_overlap/disagree? → the matcher, not the data.
#      - whole 1-2h skew across the board = OeBB timestamps not localised (#220,
#        fixed; VerifyLeg.dep_utc is naive Europe/Vienna despite the name)
#      - if the run predates 2026-09-08 = the endpoint-UIC guard. extract_uic
#        returned a LONGITUDE, not a UIC (§3), so the guard compared two
#        coordinates and rejected nearly everything. FIXED by oebb_stop_id();
#        pre-fix scores are NULLed by 20260908_1200_null_pre_extid — re-sweep
#        before reading anything into them.
#      - on a POST-fix run, check the endpoint tokens in the cell modal. Two
#        `OEBB:` tokens = OeBB named stations we could not map into the UIC
#        namespace (expected at Wien Hbf, whose coords snap to a BUS terminal —
#        the maxLoc:1 defect, still open). A `UIC:` vs `OEBB:` pair = genuine
#        cross-namespace divergence. Neither is a matcher bug. §7 item 2.
```

**The `web` container pegs at ~128% CPU and 13 GB+ RAM and never returns** (#214/#215): someone opened
a coverage export or share link for a large run. **The misleading fix** is capping trips per cell —
legs are ~1.7 KB/trip and ~90% of report bytes, so a count cap barely dents a bytes problem; the same
run still produced a ~150 MB page (nginx's proxy timeout cuts it → "cannot download"; no browser opens
it → "cannot open"). The working fix already shipped: lazy per-cell fetching on the share page, and
dropping leg detail above `_EXPORT_LEG_DETAIL_MAX_PAIRS = 500` in the download. Do not reach for a
different trip cap.

**After any squash-merge that raced a push to the same branch**, confirm nothing was left behind:

```bash
git diff <branch-head-sha> origin/main -- app/     # empty = the branch really is on main
```

#224 was squash-merged at its first commit; the adversarial-review rework was pushed afterwards and
never reached `main`. GitHub's UI shows the branch as merged either way, so nothing flags it. Cost:
`main` shipped two bugs the review had already caught, plus a wrong predicate, and needed a whole
recovery PR (#225).

**Setting a coverage knob without admin UI** (psql fallback):
```sql
INSERT INTO platform_config (key, value) VALUES
  ('COVERAGE_PAIR_PARALLELISM', '2'),
  ('COVERAGE_SLOT_TIMEOUT_MS', '60000')
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
```
Runner reads config at the run's first execution and freezes it on the row (`execution_snapshot`) for its
lifetime, resumes included (#392); `COVERAGE_MAX_CONCURRENT_RUNS` / `COVERAGE_MAX_RESUMES` are read by the
executor at each poll.

**Trivy reports a CVE for a version the image does not contain** (#245, 2026-09-04):

```bash
# 1. Name the SBOM Trivy is reading. NOTHING else names it — the SARIF only
#    says "Python". Add to the trivy-action step, then remove once diagnosed:
#      env:
#        TRIVY_DEBUG: "true"
#    Look for:  file_path="...bom.cdx.json" name="pip"

# 2. Prove what is ACTUALLY in the image, without needing Docker locally.
#    The pipeline already produces a Syft SBOM — download and grep it:
gh run download <run-id> --name sbom-web.cyclonedx.json --dir /tmp/sbom
python -c "import json;d=json.load(open('/tmp/sbom/sbom-web.cyclonedx.json'));\
print([f\"{c['name']} {c['version']}\" for c in d['components'] if c['name'] in ('setuptools','msgpack')])"
```

Tells that Trivy is reading an embedded SBOM rather than the filesystem: the warning
`Third-party SBOM may lead to inaccurate vulnerability detection`, `Number of language-specific
files: num=1`, a target named literally `Python` instead of a path, and per-package
`dist-info/METADATA` rows all showing `0` while the summary reports findings. Fix by adding the file
to `skip-files` in **both** Trivy steps (keep them identical, or the Security tab disagrees with what
gated the build). **Do not reach for `.trivyignore`** — that file is for findings with no upstream
fix, and this is not a finding at all.

**Git operations fail with permission / "Invalid argument" errors** — OneDrive marks files read-only
in this tree. It silently breaks `git worktree prune` (33 stale admin dirs had accumulated against 5
real worktrees), half-applies `git pull` with `unable to unlink old '<file>': Invalid argument`, and
blocks folder deletion. Run this first:

```bash
attrib.exe -R "<path>\*.*" /S /D
```

To recover a half-applied pull: it leaves tracked files on disk with HEAD unmoved, so they show as
*untracked*. Verify they match `origin/main` (`git hash-object` vs `git rev-parse origin/main:<path>`),
confirm `git rev-list --count origin/main..main` is 0 and no tracked file is modified, then
`git reset --hard origin/main`.

**Sonar coverage gate** is strict (≥80% on new code, CC≤15/function). Patterns that have bitten multiple PRs this project:
- Add tests for tiny utility helpers (regex parsers, format helpers) — Sonar counts them generously toward the ratio.
- **Contrast findings on new CSS**: WCAG AA needs ≥4.5:1 for normal-size text/badges. Known-safe replacements already adopted project-wide: `#e76f51`→`#c4452a`, `#8a8a8a`→`#6e6e6e`, `#8a939d`(text)→`#5b6470` — reuse these exact hex values rather than re-deriving new ones each time a palette gets flagged.
- **Cognitive complexity on JS in Jinja templates**: extract the offending nested-if/ternary block into a small named helper function (matches the existing style: `fmtDuration`, `fmtTime`, `statusPill`, etc. in `network_coverage_export.html` / `journey.html`).
- **`window` vs `globalThis`**: Sonar prefers `globalThis` for new code.
- **Empty/comment-only `catch` blocks**: add a `console.warn(...)` that names the operation + references the caught error.
- **A red gate on MAIN is not necessarily your PR's fault.** All three conditions in #208 were
  pre-existing debt surfaced by a screenshot, unrelated to the work in flight. Check whether the
  finding is on new code before rewriting anything.
- **Sonar's taint tracker only recognises library sanitizers, not project-local ones**, so any log call
  fed by `_sanitize_for_log` raises `pythonsecurity:S5145` forever. Suppress with a trailing
  `# NOSONAR python:S5145` on the log-call line (established convention in `nap_importer.py`) rather
  than "fixing" the sanitizer.

**A refresh "stopped by an unexpected error" (19 Oct, admin guide §6.16).** One task's unexpected
exception (there: the DB pool's `TimeoutError` while a NAP lookup read its credential) now skips that
task only (`_refresh_one_task`, `_materialise_derived_provider`: reason `unexpected error (<Type>);
see the web log`, one ERROR line, rollback of the request's session); a CancelledError still ends the
refresh. So "stopped by an unexpected error" in the progress block now means the refresh's own code
broke. The pool ran out because the Sessions page sent one `GET /api/sessions` per provider card: a
fetch shared by many callers caches its in-flight promise and drops a failed one
(`derivedSessions`, `loadCredentialList` in `admin/sessions.html`), and a read endpoint that builds
large answers closes its session first (`list_sessions`).

**A format switch left the old file in the inbox (20 Oct, issue #381, admin guide §6.17).** GTFS and
NeTEx slots share the name `<id>.zip`; only the subdir differs, and every build (OTP entrypoint, MOTIS
`worker._motis_timetable_files`, snapshot inputs) globs both `gtfs/*.zip` and `netex/*.zip`. The orphan
sweep (`app/inbox_sweep.py`) therefore compares `(subdir, filename)` slots from
`ingestion.provider_slot` — the subdir is `STAGE_INTO_OTP_INBOX[kind]`, the mapping `place` uses (never
write a second format→folder table), and a derived (`cross_border_filter`) provider is always GTFS
whatever it declares. The refresh sweeps **after `_relock_session`**, from the config re-read under that
lock (never the one captured at its start, never a lazy `s.config` after a rollback). A config save
(`patch_session`, row locked `with_for_update`) plans its renames before the commit and renames only
**after** it (`plan_save_quarantine` / `apply_save_quarantine`, then a `session.format_switch.quarantined`
audit row). An unreadable provider list (`None`) renames nothing; an empty one means every file is an
orphan; a taken `.orphaned` name gets a UTC time stamp, never overwritten.

**Two front-end traps no test and no code review will catch** — both found only in a real browser:

- **A valid lat/lon refused when promoting a station to a hub**, with a NATIVE browser bubble (not
  VIATOR's styling), nothing in the server log, and a suggested value that is the typed one truncated:
  that is the HTML `step` attribute acting as a hard validation grid, never backend precision (the API
  range-checks only). Fix is `step="any"` (#210). Still live at
  `templates/admin/network_coverage.html:748,752`.
- **New CSS in the matrix templates silently not rendering**: bare classes (0,1,0) lose to the
  pre-existing `.cov-matrix thead/tbody th` rules (0,1,2), with no error anywhere. Scope new matrix
  cell styling under `.cov-matrix th.`. When verifying sticky-column behaviour, measure geometrically
  AND hit-test with `elementFromPoint` (it proves what is PAINTED, not merely positioned), at ~20 hubs
  / 4 countries / mixed name lengths so the matrix actually scrolls.
