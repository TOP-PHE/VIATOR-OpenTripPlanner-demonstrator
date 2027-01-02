# Multimodal sessions — design proposal

How VIATOR goes from a rail planner to a planner that carries **all public transport**
(metro, tram, city and regional bus, boat, cable car) on a server whose memory is limited,
accepting that builds and some answers take longer.

**Status**: the six steps are coded. France + Switzerland + Germany run in one MOTIS session (§5).
Since 2027-01-01 a provider's NeTEx file can be read first, its GTFS file as the backup (§5): coded,
not built yet.
**First target**: a new MOTIS session holding France + Switzerland, all modes.
**Audience**: platform admins, implementers.

> Pairs with:
> - [multi-country-runbook.md](multi-country-runbook.md) — memory budgets measured so far (OTP).
> - [federated-planner-design.md](federated-planner-design.md) — stitching across sessions,
>   reused in step 6.
> - [nap-feed-resolvers.md](nap-feed-resolvers.md) — finding feeds through the NAP, reused in
>   step 2.

---

## 1. Where the code stands

| Topic | Today | Where |
|---|---|---|
| Build of a MOTIS session | One `motis config` then one `motis import` for every feed and the whole OSM file. No memory setting. Only the `tiles:` block is removed from the generated configuration. | `run_build_motis`, `app/worker.py` |
| Serving | One container per session, always running. | `_MOTIS_SVC_TEMPLATE`, `app/sessions_orchestrator.py` |
| Mode of a provider | A yes/no `rail_only`, and only for cross-border derived providers. | `app/ingestion.py`, `app/gtfs_cross_border_filter.py` |
| Mode of a NAP dataset | `rail / urban / bus / bike`, guessed from the dataset title. | `app/master/nap_importer.py` |
| Mode of a journey leg | Upper-case words (`RAIL`, `BUS`, `TRAM`, `SUBWAY`, `FERRY`…), mapped separately in each engine client. | `app/journey/*_client.py`, `app/network_coverage/external_verify.py` |
| Journey query to MOTIS | Always `transitModes: ["TRANSIT"]`. | `app/journey/motis_client.py` |

Two facts shape the design:

- **MOTIS already carries multimodal data on the server.** The `eu19` session loads the complete
  Swiss and German feeds, which contain buses and trams. OTP could not: its build and its serving
  both ran out of memory on dense feeds (runbook §3).
- **The new volume is French urban data.** France publishes several hundred city feeds. The Paris
  region feed alone has a `stop_times.txt` of 1.25 GB.

## 2. What is known about MOTIS and memory

Checked on 2026-12-24 against MOTIS's `docs/setup.md`, `README.md`, `include/motis/config.h` and
`exe/main.cc` (default branch).

| Fact | Consequence |
|---|---|
| `motis import --filter <task>` runs only the named tasks: `osr`, `adr`, `tt`, `adr_extend`, `osr_footpath`, `matches`, `route_shapes`, `tiles`. | The build can be cut in stages (step 3). |
| The pages do not say whether a second import skips the tasks already done; the source of 2.11.2 does (`src/import.cc`): a task that ends writes `meta/<task>.json`, hashes of its inputs and settings, and a later import skips a task whose file still matches. | A task done in one container is not done again by the next (step 3). |
| In one import MOTIS already runs its tasks one after the other, in one process (same file). | Cutting the import in stages does not by itself lower the most memory needed: the largest task sets it. It measures each task. |
| README: loading one year of timetable does not take much more memory than one month. | Shortening `timetable.num_days` is a **weak** lever. Not a priority. |
| `timetable.with_shapes` defaults to `true`; `timetable.railviz` defaults to `true` and "needs extra lookup structures". | Both can be switched off for a routing-only session (step 4). |
| `osr_footpath`, `geocoding`, `reverse_geocoding`, `street_routing` are each optional and each triggers its own import task. | Each is a separate decision per session (step 4). |
| No memory figure and no description of memory mapping in these pages. | The memory a France + Switzerland import needs is **not known**. It has to be measured (§5). |

Not checked: what the `motis config` command switches on by default in the file it generates. Read
one generated `config.yml` on the server before step 4.

## 3. Principle

Three places where time is traded for memory, in this order:

1. **At build**: one stage at a time, the other engines stopped, under a memory limit.
2. **At serving**: an engine runs only while it is used.
3. **In the data**: when one engine can no longer hold everything, cut by **country**, never by
   mode.

The third rule is the important one. MOTIS connects a tram to a train only when both are in the
same instance (stops of different feeds are linked by distance, inside one instance). Putting rail
in one session and urban transport in another would lose every such connection. Borders are the
opposite: few crossings, all of them railway stations, which is exactly where the federated planner
already stitches two sessions.

## 4. The six steps

### Step 1 — one mode vocabulary (`app/modes.py`) — coded, stand-alone

One module answers three questions that are answered in several places today:

- which **mode** a GTFS `route_type` is (`mode_for_route_type`);
- which canonical mode an engine's own word is (`normalize_leg_mode`: MOTIS `HIGHSPEED_RAIL`, OTP
  `GONDOLA`, lower-case OJP words…);
- which **group** a mode belongs to (`group_of`).

Groups are what an operator ticks:

| Group | Modes | GTFS `route_type` |
|---|---|---|
| `rail` | `RAIL` | 2, 100–117 |
| `urban` | `SUBWAY`, `TRAM`, `CABLE_CAR`, `MONORAIL` | 0, 1, 5, 12, 400–499, 900–999 |
| `bus` | `BUS`, `COACH`, `TROLLEYBUS` | 3, 11, 200–299, 700–899 |
| `ferry` | `FERRY` | 4, 1000–1099, 1200–1299 |
| `lift` | `AERIAL_LIFT`, `FUNICULAR` | 6, 7, 1300–1499 |
| `air` | `AIRPLANE` | 1100–1199 |
| `other` | `OTHER` | anything else |

Notes:

- The `rail` rule is exactly the rule of `_is_rail_route_type` today (2, or 100 to 117). A test
  compares the two over every value.
- A city bus and a regional bus cannot be told apart from `route_type`. "Urban transport" in the
  everyday sense is therefore the two groups `urban` + `bus`.
- `bike` stays a NAP catalogue word (shared bikes are not a timetable mode). It is not a group.
- A feed's `rail_only` flag translates to groups: `true` → `rail`, `false` → all groups
  (`groups_from_rail_only`).

Not done in step 1: replacing the existing code. Each replacement is a small later change
(`gtfs_cross_border_filter`, the engine clients, `external_verify`, the Search page filter).

### Step 2 — providers by country × group, generated from the NAP

- A provider's timetable gets `modes: [<group>…]`, replacing `rail_only` (which stays readable).
- The filter that today keeps rail routes becomes a filter on groups, applied when a feed is staged.
- The provider list of a session is **generated** from the NAP catalogue for a set of countries and
  groups, then reviewed by the operator. Several hundred French feeds cannot be typed by hand.
- Each feed is checked alone before the build (does it open, does it have service in the coming
  weeks, what is its licence) so that one bad feed does not cost a whole build.

Done:

- A cross-border derived provider stores `timetable.modes`; the session form shows one tick box per
  group in place of "Rail routes only"; `filter_to_cross_border(groups=…)` keeps the candidate
  routes by group. A provider saved with `rail_only` alone behaves as before.

- `app/nap_provider_list.py` generates the list for countries and groups. For France it reads the
  catalogue of transport.data.gouv.fr: one provider per main GTFS file, fetched through the `tdg`
  resolver, with the modes, the service dates, the size and the licence the catalogue states. For
  Switzerland and Germany it gives the one national GTFS. Every feed left out carries its reason
  (other modes, expired, unavailable, regional aggregate, licence, already in the session). From a
  shell: `python -m app.nap_provider_list --countries FR,CH --catalogue <file> --rows`.

- The list is on the Sessions page, panel "Generate providers from the NAPs" of a session: tick
  countries and modes, "Show the list" (`POST /api/sessions/{sid}/providers/generate`, preview),
  untick what is not wanted, "Add the ticked feeds" (same route, `preview: false` and the ticked
  provider ids). Adding validates, marks the sources as changed and writes an audit entry as the
  NAP import does; nothing is downloaded before "Refresh providers". Platform administrators only.
- Such a session holds hundreds of providers, so the list has a search box: it keeps the providers
  whose name or id holds every word typed (accents and capitals do not matter), and each title line
  shows the id beside the name. The search only hides lines: "Save config" still saves every provider.

Measured on the French catalogue of 2026-12-24, France + Switzerland, every group:

| | |
|---|---|
| Public-transport datasets in the catalogue | 507, of which 500 with a GTFS file |
| Feeds kept | 495 (494 French, 1 Swiss) |
| Feeds left out | 31 expired, 7 regional aggregates, 2 unavailable |
| Trips in the French feeds kept (as the catalogue counts them) | 3.18 million |
| Kept feeds whose dataset holds several main GTFS files | 109 |
| With `rail` + `urban` only | 48 feeds |

All 495 generated providers pass the session configuration check (`normalize_providers`).

**Germany, 2026-12-31.** DELFI publishes one GTFS for the whole country and every mode, each week.
The file of 28 December, read over the network:

| | |
|---|---|
| Size | 586 MB, 4.1 GB of `stop_times.txt` once unpacked |
| Trips | 3.05 million, about as many as the French feeds together |
| Stops | 500,648, of which 144,212 without a time to change: they get the 4 minutes of §5 |
| Times to change published | 1.05 million pairs, mostly 3 minutes |
| Repairs needed for MOTIS | none (no padded field, no folder, no byte order mark) |

Built with France and Switzerland the same day: measures in §5.

Left:

- Regional aggregates, the owner's rule of 2026-12-24: the single-network files are the source, and
  an aggregate gives only the networks no other feed carries, so that no timetable published only
  in an aggregate is lost. Today the aggregates are left out whole (or added whole with the tick
  box). The catalogue lists the networks of each file (`metadata.networks`); compared by name, 60
  of the 244 networks of the 7 aggregates are in no single-network file. That count is too high:
  the same network is often named differently in its own file and in the aggregate, so the
  comparison needs more than the name (the agencies inside the files, or the area covered). The
  rule also needs a filter by network when an aggregate is loaded, which does not exist yet.
- The 109 feeds whose dataset holds several files. Some are separate networks, some are the same network twice
  (a "complete" file beside one file per network, the current version beside the next one). The
  list flags them; a person or a rule has to choose, or every such bus runs twice.
- The licences. The list shows each feed's licence code and can be restricted to chosen codes; which
  codes VIATOR may use is the owner's decision.
- A check of each downloaded file before the build. The catalogue's dates and availability are
  checked here; the file itself is not opened.
- A mode filter for an ordinary (not derived) GTFS provider. A NeTEx feed cannot be filtered this
  way: its routes carry no `route_type`.

### Step 3 — a staged MOTIS build

`run_build_motis` moves out of `app/worker.py` into its own module and runs:

`config` → `osr` → `tt` → `matches` → `osr_footpath` → `adr` / `adr_extend`

each as its own `motis import --filter …` container, with a memory limit, the other engines stopped
(the existing "max memory" option), and its duration and peak memory recorded per stage. A failed
stage is reported by name, and the next build goes on from it (below).

**Status: built as an option, not yet run against MOTIS.**

- `app/motis_build.py` runs the import once per task (`osr`, `tt`, `tbd`, `matches`,
  `osr_footpath`, `adr`, `adr_extend`, `route_shapes`), then once with no filter, which does what
  is left (nothing, unless MOTIS has a task this list lacks). A task the configuration does not
  enable is passed over. The first container that fails ends the build.
- A session asks for it with the tick box "Build in stages (MOTIS)" of the Sessions page (config
  `motis_staged_build`). Without it the import is one container, as before: no existing session
  changes.
- The job log ends with one line per stage (time, most memory its container held, sampled from
  `docker stats` every 5 s) and names the stage a failed build stopped in.
- `run_build_motis` stays in `app/worker.py`: only the import step calls the new module. The
  memory cap (`MOTIS_BUILD_MEM_LIMIT`) and max-memory mode apply to each stage's container.
- A feed MOTIS refuses no longer stops the build (`app/motis_refused.py`, 2026-12-27). MOTIS ends
  its whole import on the first file it cannot load and names it; the first France + Switzerland
  build stopped three times on one feed out of 489. The build now removes the named dataset from
  its config.yml and runs the import again, from the stage that failed when in stages (the streets
  are not redone), up to 25 feeds. Each feed left out has a line in the job log with MOTIS's
  reason, and the log ends with their list. The feed stays in the session: the next build tries it
  again, so each rebuild pays for finding it again.
- A build takes what an earlier one has already done (`app/motis_reuse.py`, 2027-01-01, tested with
  a fake MOTIS only):
  - **The streets and the places of an unchanged map.** `osr` and `adr` read the OSM file only, and
    took 28 of the 42 minutes of the France + Switzerland + Germany build. They are copied from the
    session's last build made with the same OSM file and the same MOTIS. Copied, never hard-linked:
    `adr_extend` empties its files in place, which would empty those of the engine in service.
  - **The finished stages of a build that failed.** They are set aside in
    `graphs/motis/<sid>/_unfinished`, one folder per session. If no timetable, map or setting has
    changed, the next build goes on from the stage that failed, for two days (a timetable starts on
    the day it was read); otherwise it takes the streets and places only. A refresh that downloads
    a new file counts as a change.
  - Nothing is set aside when the disk would keep less than twice `BUILD_MIN_FREE_GB`, or when the
    only finished stages are copies of a build that is still there.
  - MOTIS has the last word: it compares its own hashes and does a stage again if they differ.
  - A folder says what it was made from in `viator-build.json`. Builds made before this have none
    and give nothing: the first build of each session does everything once more.
- Measured on the server, France + Switzerland, 27 Dec 2026: the first complete staged build, see
  §5. Over five builds stage `osr` took 4 min 43 s to 6 min 58 s and held 13.3 to 18.0 GiB at
  most: the figure is a 5 s sample, to read as an order of magnitude.

Not done:

- ~~Restarting from the failed stage.~~ Built 2027-01-01, see above; not yet run against a real
  MOTIS, and the time the copy takes on the server is not measured.
- ~~A run against a real MOTIS.~~ Done 2026-12-27 (§5): the stages ran one container each and the
  result served. The leaving-out of a refused feed did not come into play in that build (no feed
  was refused once the three repairs were in), so it is still tested with a fake docker only.

### Step 4 — VIATOR writes the MOTIS configuration

**Status: built, not yet run against MOTIS.**

What `motis config` writes when it is given an OSM file and feeds (MOTIS 2.11.2, `src/config.cc`,
`config::read_simple`, read 2026-12-25): street routing, geocoding and reverse geocoding **on**;
the timetable with `railviz` and `with_shapes` **on**; `osr_footpath` **off**; no trip-based
routing (`tb`), no routed shapes. So every session built so far has no walk computed on the streets
between nearby stops: a transfer exists only where a feed gives one or where MOTIS links two stops
by distance.

Done (`app/motis_config.py`): a session's config key `motis_import` holds four choices, each true
or false; one left out keeps what MOTIS wrote. The build writes them into `config.yml` between
`motis config` and `motis import`, and the job log says each one.

| Choice | `config.yml` | Effect |
|---|---|---|
| `footpaths` | `osr_footpath` | Walks between nearby stops computed on the streets (import task `osr_footpath`). Longer build. Not used by the searches, see below. |
| `geocoding` | `geocoding`, `reverse_geocoding` | MOTIS's place search (tasks `adr`, `adr_extend`). The search box uses it for stops the station list lacks. |
| `shapes` | `timetable.with_shapes` | Exact route of each trip, for a map. VIATOR draws none. |
| `railviz` | `timetable.railviz` | Index of the live vehicle map, built at each start of the engine (`src/data.cc`) and held in memory. VIATOR does not call `map/trips`; `map/stops` does not need it. |

**The searches do not use the walks of `footpaths`** (found 2026-12-29). MOTIS keeps them apart
from the feeds' own transfers (`src/compute_footpaths.cc`, foot profile) and takes them only when a
search says `useRoutedTransfers=true` (`src/endpoints/routing.cc`); VIATOR's requests do not. A
street walk counts its walking time alone, without the feed's change time. Measured, §5: they make
short changes shorter, so they stay off, and a build that leaves `footpaths` out loses nothing
today.

A fifth choice, `merge_duplicates` (`timetable.merge_dupes_inter_src`, off in MOTIS), added
2026-12-25 for the owner's rule on duplicates (single-network files first, from an aggregate only
what exists nowhere else, so that no timetable is lost). MOTIS applies that rule per trip: two trips
of different feeds with the same number of stops, each stop linked by MOTIS to the other's at the
same rank, the same first departure minute, times differing in all by less than one minute a stop,
and a common day, run once on their common days; a trip only one feed carries is kept (nigiri
0a08a1c, `loader/merge_duplicates.cc`). So the first France + Switzerland build loads **every**
feed, the regional aggregates and the feeds marked "to review" included, with this choice on.
Measured since: many trips stay double, none of it visible in a search (§5, "Trips given twice").
The network-by-network comparison of step 2 is not needed for the searches.

A choice MOTIS would refuse (`config::verify`: walks without street routing, shapes off while
routed shapes are asked) is left out and the log says why. The Sessions page shows the four as tick
boxes under "What MOTIS prepares".

Not done:

- The timetable window (`first_day`, `num_days`): a weak lever (§2), left at MOTIS's 365 days.
- The dataset list is still MOTIS's (`motis config` names a dataset by its file).
- What each choice saves or costs in memory and time is **not measured**. The staged build (step 3)
  will say it for the import; the running engine's memory has to be read on the server.

### Step 5 — engines started on demand

The orchestrator keeps a small number of engines running (one or two). A query for a stopped session
starts it, waits until it answers, and the least recently used engine is stopped. Sessions then cost
disk, not memory. The first query after a start is slow; this is accepted.

**Status: built, not yet run on a server.** `app/engine_demand.py` holds the rule and the loop; the
worker gives it the docker calls.

- **Opt-in per session**: the tick box "Start the engine on demand" (config `engine_on_demand`).
  A session without it is never touched: its engine runs all the time, as before.
- **What is kept running**: the `ENGINES_ON_DEMAND_MAX_RUNNING` (default 1) most recently used
  on-demand engines. An engine never used is stopped. The worker's thread `engine-demand` applies
  this every 5 s, stopping before it starts.
- **A coverage run pins its engines**: the engine of a `running` run is always kept, even past the
  maximum, and is never stopped for another session's search. A fan-out run pins every on-demand
  session.
- **What starts an engine**: a search of that one session (`/plan`, or a fan-out that asks a single
  session), which waits up to `ENGINE_ON_DEMAND_WAIT_S` (default 300 s), and a coverage run, which
  waits the same time before its engine check. A fan-out over several sessions starts nothing: it
  would stop one on-demand engine to start the next at every search. It asks the engines that run
  and says which are stopped.
- **The record of use** is one file per session in `/data/generated/engine-demand/`, written by web
  and by the coverage executor, read by the worker. No table, no migration.
- **Reloads and max-memory rebuilds** leave the on-demand engines to the loop: a reload brings up
  only the always-on engines, a max-memory rebuild restarts only those, and the loop does nothing
  while that rebuild holds every engine down.

Limits, known and accepted for now:

- A full `docker compose up -d` on the host (the full-stack recovery) starts every engine at once;
  the loop stops the extra ones within seconds, but they did start together.
- Two people searching two on-demand sessions in turn, with one place, make the engines swap at
  each search. The second search of a session that lost its place ends "engine still starting".
- The federated planner and the station typeahead do not start an engine.
- The Sessions page still shows such a session as serving while its engine is stopped.
- A Stop of a coverage run is not seen during the wait for its engine.

### Step 6 — when one instance is not enough: cut by country

Each piece is a complete multimodal session of one country or group of countries. The federated
planner joins them at border stations. Today it queries OTP sessions and makes one junction; making
it query MOTIS sessions is new work, to be designed when step 5 is in place.

**Status: built, not yet run between real sessions. Which countries go together is an operator's
choice, made with the measurement of the first build.**

What the federated planner (`app/journey/federated_planner.py`) needed to join two multimodal MOTIS
sessions, read in the code:

- It already asks each session through the engine dispatcher, and the MOTIS client always routes
  by position, so a MOTIS session answers a leg like an OTP one. Now covered by tests of a stitch
  between two MOTIS sessions.
- It found the stations two sessions share in their GTFS `stops.txt` only: a NeTEx feed gave none.
  It now also reads the session's **stop extracts** (`inbox/<sid>/_extracts/`, made for the station
  module from GTFS and NeTEx alike), by the same code rule as before.
- A shared station had to have a `master_stations` (Trainline) position to be used. A station only
  the feeds place now takes the position its feed states; a position `master_stations` or the
  request gives is never replaced.

- **Two junctions.** When the session of the origin and the session of the destination share no
  station, the planner goes through a third session that shares stations with both (France →
  Switzerland → Italy). Tried only when one junction gave nothing. Each junction keeps its 2 best
  stations and each leg its first answer: at most 10 engine calls a route, 3 routes a search.

The cut itself needs no code: a piece is a session, made with the list generated from the NAP for
its countries (step 2). The first France + Switzerland build says how many countries a piece can
hold.

Not built:

- three junctions or more;
- a per-station connection time: a junction still uses a flat 10 minutes.

Limits to know:

- Two pieces are joined only at stations both feeds name with the same UIC code. A Swiss id whose
  number has fewer than four digits (`ch:1:sloid:10`, Basel SBB) gives no code in the shared parser.
- The stations of an extract are rail stations: a junction is never a tram or bus stop.
- A stitched journey is two searches joined after the fact. A single session, when it fits in
  memory, always gives better connections at the border.

## 5. First target: France + Switzerland in one session

Steps 1 to 4 are enough. Steps 5 and 6 are for what comes after.

The first build is a **measurement**. Record, per stage: duration, peak memory, size on disk, and
the memory of the running engine. Three outcomes:

| Outcome | Next |
|---|---|
| Fits with the other sessions running | Nothing more to do for this target. |
| Fits only alone on the server | Step 5. |
| Does not fit alone | Drop shapes and `railviz` (step 4), crop the OSM file to the two countries, then step 6. |

### Measured, 2026-12-27 (v0.1.46.21)

Session `fr-ch-all-motis`: 502 providers generated from the NAPs with the regional aggregates, 489
timetable files in the build (the others were never fetched), every mode, GTFS only; OSM of
France and Switzerland merged into one file (5.4 GB). Settings: walks between stops on, place
search on, shapes off, live map index off, merging of duplicate trips on. Max-memory build, in
stages.

| Stage | Time | Most memory held | Second build, 2026-12-31 (v0.1.46.26) |
|---|---|---|---|
| `osr` (streets) | 5 min 12 s | 18.0 GiB | 6 min 58 s · 17.9 GiB |
| `tt` (timetables) | 4 min 04 s | 6.3 GiB | 4 min 29 s · 6.1 GiB |
| `matches` | 57 s | 5.6 GiB | 1 min 21 s · 5.5 GiB |
| `osr_footpath` (walks between stops) | 2 min 57 s | 21.5 GiB | 3 min 30 s · 19.6 GiB |
| `adr` (place search) | 7 min 20 s | 9.7 GiB | 11 min 15 s · 9.4 GiB |
| `adr_extend` | 41 s | 6.5 GiB | 43 s · 6.3 GiB |
| All stages | 21 min 25 s | 21.5 GiB | 28 min 33 s · 19.6 GiB |

The second build had the change times below; why every stage took longer is not known. The running
engine held 6.1 GiB a quarter of an hour after its first start, before any search; the six engines
of the server then held about 46 GiB of 94. On 2026-12-31, right after three searches of twelve
journeys, it held 5.2 GiB. Size on disk: not measured.

Outcome: **the first row**. It fits with the other sessions running, and neither step 5 nor
step 6 is needed for this target. What costs memory is the streets, not the timetables: 489
feeds of every mode hold 6.3 GiB at most. More countries will weigh by their OSM file first.

### France + Switzerland + Germany, 2026-12-31 (v0.1.46.28)

The same session with Germany's feed added and the OSM files of the three countries merged (10.8 GB).
Same settings. Two builds ran one after the other. The first started before the German feed was
downloaded: it had the three countries' streets, but the timetables of France and Switzerland only.

| Stage | All three countries | Streets of three, timetables of two |
|---|---|---|
| `osr` | 10 min 24 s · 22.0 GiB | 11 min 44 s · 21.9 GiB |
| `tt` | 6 min 08 s · 8.6 GiB | 4 min 09 s · 5.9 GiB |
| `matches` | 1 min 51 s · 9.0 GiB | 1 min 31 s · 7.0 GiB |
| `osr_footpath` | 4 min 24 s · 23.4 GiB | 3 min 45 s · 21.0 GiB |
| `adr` | 17 min 34 s · 17.0 GiB | 17 min 44 s · 16.8 GiB |
| `adr_extend` | 1 min 17 s · 11.5 GiB | 5 min 47 s · 13.5 GiB |
| `remaining` | 4 s | 5 min 50 s · 30.6 GiB |
| All stages | 41 min 54 s · 23.4 GiB | 50 min 55 s · 30.6 GiB |

Why `remaining`, a few seconds in every other build, was the heaviest stage of the first one is not
known. A provider refresh was replacing timetable files during that build. Until it is explained,
30.6 GiB is the figure to plan with.

The engine held 8.9 GiB after its start, before any search, and the six engines of the server 49 GiB
of 94. Before the build, 40 GiB for the build and 12 GiB for the engine had been estimated from the
size of the files: with an OSM file twice as large, `osr` and `osr_footpath` hold a tenth to a quarter
more, not twice as much.

Three searches asked of the engine right after (Tuesday 5 January 2027, 8:00, a window of four
hours, five journeys):

| From, to | Time to answer | Fastest journey |
|---|---|---|
| Strasbourg, Berlin | 12.2 s | 6 h 22: tram, direct high-speed train, S-Bahn, U-Bahn |
| Freiburg, Basel | 3.7 s | 51 min: high-speed train, tram |
| La Rochelle, Bern | 10.1 s | 8 h 54: bus, train, metro, train, train, bus |

A journey goes from one country's feed to the next. Two of the three answers took more than 10 s,
the default time the Journey page gives a search (`FANOUT_TIMEOUT_MS`), and the page asks for more
(six hours, twelve journeys): a session of this size needs a higher value.

### Trips given twice, 2027-01-01

Measured on the live engine (France + Switzerland + Germany, MOTIS 2.11.2, merging of duplicate
trips on) with `scripts/measure_double_trips.py`: departures of Tuesday 12 January 2027, 7:00 to
9:00, within 120 m of stops drawn at random. Two feeds give the same departure when they are a
minute apart at most and end at the same place.

| Stops drawn from | Stops | Departures | Given twice |
|---|---|---|---|
| The 7 regional aggregates | 300 | 3,551 | 27.1 % |
| Other French feeds | 300 | 4,893 | 8.2 % |
| Switzerland | 100 | 1,924 | 0.3 % |
| Germany | 100 | 1,263 | 0.1 % |

**No search showed one.** 68 short local searches gave 465 journeys, none repeated with the trips of
another feed. Two journeys with the same times and the same number of changes count as one for
MOTIS. What doubles cost is memory, and a board of departures would show them: VIATOR has none.

Why MOTIS kept both, on 120 of them: nothing missing for 80, not the same number of stops for 21, a
stop placed more than 100 m apart for 16, times that differ along the way for 3.

The 80 come from a flaw of MOTIS. At a minute when several trips of a line leave, on different days,
it compares the first of one feed with the first of the other, the second with the second, and
skips the other pairs (nigiri 0a08a1c, `find_duplicates`). Its method replayed on the real files,
for the 12 January:

| Network, files | Doubles | Left by MOTIS | Left when every trip of a minute is compared |
|---|---|---|---|
| Tours, 80694 and 83521 | 2,053 | 2,050 | 0 |
| Thonon, 82178 and 84108 | 643 | 152 | 0 |
| Quimper, 83408 and 81559 | 782 | 42 | 0 |

MOTIS has rewritten this part (nigiri, December 2026): it compares every trip close in time and
accepts stops 600 m apart. No release has it yet, 2.11.4 of October 2026 being the last. So nothing
changes in VIATOR for now. With the first release that has it: raise the version
(`app/engine_versions.py`), rebuild, and run the script again with the same options.

### Repairs the feeds needed

Three repairs were needed before MOTIS loaded every feed, each found by a build that stopped:

- a GTFS-Flex `locations.geojson` starting with a byte order mark (2 feeds);
- an agency with no time zone (the dataset now gets its provider's country zone as default);
- GTFS files kept in a folder of the zip (3 feeds).

Looked at since: a door-to-door trip across the border (La Rochelle to Bern) and its changes, below.
Not looked at yet: how many duplicate trips were merged and how many remain.

### Time to change, measured 2026-12-29 (v0.1.46.25)

MOTIS proposes a change as soon as the walk, or the feed's change time, fits between two vehicles:
nothing is left to spare. Twelve searches on `fr-ch-all-motis`, three trips asked four ways
(4 January 2027, 08:15, six hours, 12 journeys asked). "Tight" counts the changes with less than
two minutes left once the walk is done; each cell gives tight / all changes, then the fastest and
the median journey in minutes.

| Asked | La Rochelle → Bern | Lyon → Grenoble | Basel → Interlaken |
|---|---|---|---|
| as before | 17 / 63 · 491 · 873 | 6 / 33 · 161 · 164 | 0 / 7 · 125 · 128 |
| two minutes added to every change | 0 / 63 · 501 · 879 | 0 / 26 · 163 · 164 | 0 / 7 · 125 · 128 |
| street walks | 17 / 62 · 491 · 873 | 1 / 26 · 163 · 164 | 6 / 16 · 121 · 123 |
| street walks and two minutes | 0 / 63 · 491 · 909 | 0 / 25 · 161 · 164 | 0 / 7 · 122 · 127 |

Decision of the owner, 2026-12-29: **two more minutes only where the provider publishes no time**.
Added to a search they lengthen every change, a published one too (Zürich HB: 7 minutes become 9),
and MOTIS's answer does not say which case a change is. So the rule is applied to the feed, in the
copy the build makes for MOTIS (`app/gtfs_change_times.py`):

| In the feed's `transfers.txt` | What MOTIS reads |
|---|---|
| A time, whatever it is | The same time |
| Nothing for the platform, a time for its station | The station's time: GTFS applies it to every platform, MOTIS to none |
| Nothing for the stop | A row of 4 minutes: MOTIS's own 2, and 2 to spare |
| Nothing for the stop, less than 4 minutes to another stop | That shorter time, or no row under 3: MOTIS applies a stop's own time to every walk that touches it, and would lengthen the published one |
| A "recommended" change (type 0) without a time | 4 minutes. MOTIS reads the empty field as 0 |
| A guaranteed connection (type 1) without a time | As published. The provider holds the second vehicle: in the Swiss feed 11,456 of 13,581 leave the minute the first arrives |

Tried on feeds of the national access points (files of 2026 kept on the development machine, not the
server's). No published time was changed:

| Feed | Stops given a time | Time to make the copy |
|---|---|---|
| Switzerland | 45,766 | 8 s |
| Île-de-France | 3,232 | 6 s |
| SNCF TGV, Intercités and TER (publishes none) | 5,364 | under 1 s |
| Auvergne-Rhône-Alpes | 30,596, and 37,695 rows without a time | 2 s |
| TER Hauts-de-France (publishes all) | 0, no copy | under 1 s |

**On the live engine, 2026-12-31** (v0.1.46.26, `fr-ch-all-motis` built again): 403 feeds copied only
for this, 445,307 stops given a time in them; the feeds also copied for another repair come on top.
The same three searches:

| | La Rochelle → Bern | Lyon → Grenoble | Basel → Interlaken |
|---|---|---|---|
| Changes under 4 minutes / all | 0 / 63 | 0 / 26 | 0 / 7 |
| Fastest · median journey, before | 491 · 873 | 161 · 164 | 125 · 128 |
| Fastest · median journey, with the rule | 501 · 879 | 163 · 164 | 125 · 128 |
| Shown in red on the Journey page | 11 | 1 | 0 |

The journeys last as long as with two minutes added to every change, and published times are kept.
The 12 in red are all walks between two different stops, 240 to 650 m apart, with less than two
minutes to spare: MOTIS counts 4 to 13 minutes for them, so a minimum of 4 changes nothing. They stay
as they are.
"Red" is not the "tight" of the table above: a change that keeps the stop's own minimum time is not
red. Three trips of one morning do not prove it elsewhere.

- It takes effect at the next build of a session, for its GTFS feeds. Nearly every GTFS feed is now
  copied: `graphs/motis/<sid>/_gtfs/` takes about as much disk as the feeds themselves.
- NeTEx feeds get nothing from this copy: MOTIS reads no change time from them. Since 2027-01-01 a
  build with a NeTEx file gives their stops 4 minutes through MOTIS's own default ("NeTEx first",
  below). `MOTIS_EXTRA_CHANGE_MINUTES` (`additionalTransferTime`, 0 by default) adds minutes to
  every change of a search, published ones included, for the Journey page, its replay and the
  federated planner, not for coverage runs.
- A walk longer than 4 minutes between two stops gets no time to spare (Montparnasse to Pasteur,
  12 minutes for 584 m). The Journey page shows it in red.
- Street walks stay off: they replace the feed's change time by a shorter one, and VIATOR may
  lengthen a provider's change time, never shorten it.

### SNCF's own times (code and first build of 2026-12-31)

SNCF's TGV, Intercités and TER feed has an empty `transfers.txt`; the times are in a data set of
their own, "Temps de correspondance minimaux", regenerated every day. A provider's **MCT URL** names
the file (the list generated from the NAP fills it for SNCF), a refresh stores it, and
`app/sncf_change_times.py` reads it for two uses.

**The Journey page** compares each change between two SNCF trains or coaches with SNCF's exact time:
"Change: 8m — 15m asked by SNCF, 7m too short", in red. A change SNCF does not allow is red too.

**The MOTIS build** writes the times in its copy of the feed, where the feed itself gives none. The
engine cannot be given all of them:

| What SNCF publishes | What MOTIS gets | Why |
|---|---|---|
| Several times for one station (Paris Gare de Lyon: 15 minutes between trains, 5 from a train to a coach) | At the stop, the smallest; between two stops of the station, the time asked there | A stop has one time, and it is also the least any walk from it takes. With 15, the metro would be 15 minutes away |
| 15 minutes or more | 10 at most at a stop, 14 between two stops | MOTIS drops a walk of 15 minutes or more: the stop would lose every change to another stop |
| Two times, train to coach and coach to train (usually 5 and 10) | The longer, both ways | One walk has one time. VIATOR may lengthen a published time, never shorten it |
| A change not allowed (9 stations) | An ordinary time | MOTIS has no way to say it |

Not read: 188 rows by carrier, nearly all abroad, and 168 pairs of trains with their dates.

Measured on the development machine, with SNCF's file of 2026-12-31 and its feed of September 2026:

- 5,308 of SNCF's 5,364 stops get a time of 3 to 10 minutes (5 for 5,077 of them); the other 56 ask
  for two or less, MOTIS's own. 1,924 pairs of stops get one. Reading the file takes 2.5 s. The
  first build on the server, with SNCF's feed of the day: 5,166 stops and 1,921 pairs.
- One day of the feed, 88,000 first changes between two SNCF vehicles, the engine's rules replayed:

| | 4 minutes everywhere | SNCF's times |
|---|---|---|
| Proposed with less than SNCF asks | 9.1 % | 1.5 % |
| Not proposed although SNCF allows it | 0.6 % | 0.6 % |

The 1.5 % left are the ones the page shows in red. Most of the last 0.6 % are changes from a train to a
coach, held at 10 minutes where SNCF asks 5. The metro stops around Montparnasse, Gare de Lyon and
Gare du Nord stay within reach (engine's walk rules replayed, not a build).

To use it on a session made before: put the file's address in the SNCF provider's MCT URL, refresh
that provider, rebuild. The page follows from the refresh, the engine from the build.

### NeTEx first, GTFS as backup (code of 2027-01-01, no build yet)

The owner's choice of 2027-01-01: where a provider publishes its timetable in both formats, the
NeTEx file is read first and the GTFS file is the backup. **None of it has run on a real MOTIS or
on a real NeTEx file yet**: the tests use a simulated MOTIS, and the first build of
`fr-ch-all-motis` with it is the trial.

**Two providers and a link.** The NeTEx file is a provider of its own, added beside the GTFS one,
which gets `backup_for: <id of the NeTEx provider>`. Both are refreshed and nothing is removed, so
going back is removing the NeTEx provider. A backup whose other provider is gone, or is itself a
backup, loses its link when the configuration is saved. Only a MOTIS build reads one file of the
two: a link, and the French format below, are refused on a session of another engine.

**The French profile.** The French NAP's NeTEx files follow the French profile, which VIATOR did
not accept as a timetable. The format `netex_fr` ("NeTEx (French profile, MOTIS only)") accepts
it, by download only.

**The list.** "NeTEx first, GTFS as backup", in the panel "Generate providers from the NAPs" of a
MOTIS session, lists a timetable published in both formats twice: its NeTEx file as the provider,
its GTFS file as the backup. A GTFS provider the session already has becomes the backup of the
NeTEx one added beside it. A dataset with several files of one format cannot be paired: its NeTEx
files are left out ("several files"). The list covers ten countries (AT, BE, CH, DE, DK, FR, LU,
NL, NO, SE); for a portal that asks for an account a saved credential is chosen per account: one
for Austria's portal, one per data set for Sweden, whose portal Trafiklab gives a key for each.

Measured with the generator on the French catalogue of 2026-12-24, nothing downloaded:

| | |
|---|---|
| France, Switzerland, Germany, on a session that holds their 431 GTFS providers | 115 NeTEx feeds to add (113 French, the Swiss and the German national files); 109 GTFS providers become backups |
| Left out there | 116 expired, 15 with several files, 14 aggregates, 9 NeTEx files without a timetable, 2 unavailable |
| AT, BE, LU, NO, NL, DK, SE | 29 feeds: 16 NeTEx, 13 GTFS of which 11 backups; 20 need an account |

**The build** gives MOTIS one file of each pair:

| Case | File MOTIS reads | Known from |
|---|---|---|
| The NeTEx provider has no file yet | The backup | The inbox |
| The structure check of the download found no course MOTIS reads: no `ServiceJourney`, or courses that follow plain `JourneyPattern`s | The backup | The fetch state; MOTIS is not run |
| MOTIS refused the NeTEx file, tried alone or in an earlier import | The backup | The verdicts kept (below) |
| MOTIS refuses it during the import | The backup, and the import runs again | MOTIS's message |
| Otherwise | The NeTEx file | |

A NeTEx file MOTIS refuses and that has no backup is left out of the build, with a line in the log.

**The trial.** After `motis config` and before the import, each NeTEx file the build reads, of
32 MiB at most and not judged yet, is imported alone, without the map. MOTIS's answer is kept for
that version of the file in `graphs/motis/<sid>/_trial/verdicts.json`: an accepted file is not
tried again until it changes; a refusal is believed for 7 days, then tried again, since a later
VIATOR may repair the file. Only a message from MOTIS or a crash is a refusal: a trial that is
stopped, or that fails without a message, says nothing of the file. The trials of one build stop
after 30 minutes and the files left are tried at the next build. A larger file is not tried alone;
if MOTIS refuses it during the import, that refusal is kept the same way and the next build reads
the backup at once. How long a trial takes is not measured.

**Four minutes at a NeTEx stop.** MOTIS reads no time to change in a NeTEx file and gives every such
stop its own default, 2 minutes. When the session's inbox holds a NeTEx file, the build sets
`timetable.default_transfer_time: 4`, MOTIS's one value for the whole timetable. The GTFS stops the
4-minute rule deliberately leaves at 2 minutes (the provider publishes a shorter link from them)
then get their 2 minutes in writing in the GTFS copy, so **every GTFS copy is made once more** at
the first such build. This holds for every MOTIS session with a NeTEx file, `eu19-transit-motis`
included: at its next rebuild its NeTEx stops go from 2 to 4 minutes, and coverage results there
may change.

**What reading NeTEx costs:**

- A provider's published times to change are not read for its stops: MOTIS reads them in GTFS
  `transfers.txt` only. Switzerland's and Germany's NeTEx stops get the flat 4 minutes.
- SNCF's main dataset is published in both formats. Its own times (above) go with its GTFS file,
  so with its NeTEx file read the engine gives SNCF's stops 4 minutes. The Journey page recognises
  SNCF's stops by the ids of the GTFS file; whether the NeTEx file names them the same way is not
  checked.
- The first build reads larger files (Germany: 2 GB in NeTEx, 559 MB in GTFS) and makes every GTFS
  copy again.

**Not covered:** a NeTEx file MOTIS reads without an error and takes no trip from, or fewer. The
build cannot see it. After the first build, compare per dataset the stations the engine serves
(`GET /api/v6/map/stops`, stop ids `<dataset>_…`; admin-guide §6.38). Also not known: whether
MOTIS 2.11.2 loads the French profile at all, and Norway's Nordic profile, whose courses follow
plain `JourneyPattern`s: by the structure rule its GTFS backup is read.

**Beside the build:** a French-profile provider's stops are extracted for the station module like
any NeTEx feed's (`station_extract` now reads `netex_fr`), so each one is a new feed there, to
accept, beside its GTFS backup's.

## 6. Open points

1. ~~Memory of a France + Switzerland import.~~ Measured 2026-12-27, §5: 21.5 GiB at most for the
   build, 6.1 GiB for the engine at rest, 5.2 GiB after searches. With Germany, 2026-12-31: 23.4 and
   30.6 GiB over two builds, 8.9 GiB for the engine at rest.
2. ~~Whether `motis import` skips finished tasks on a second run.~~ It does (§2, read in the
   source of 2.11.2), and since 2027-01-01 VIATOR relies on it (step 3). To confirm on the server at the
   second build after that version: its log must say `motis stage osr: already done, not run again`.
3. ~~What `motis config` enables by default.~~ Read in the source: see step 4.
4. ~~Licences.~~ Decided by the owner, 2026-12-25: a licence never leaves a feed out, VIATOR being
   a proof of concept and not a commercial product. The list still shows each feed's licence.
5. Transfer times: MOTIS reads them from GTFS `transfers.txt` only, not from NeTEx. Where a GTFS feed
   gives none, the build writes 4 minutes (§5), or SNCF's own times at SNCF's stops. Raising
   MOTIS's longest walk (`timetable.max_footpath_length`, 15 minutes) would let it hold SNCF's long
   times in full; what that costs a build is not measured. A NeTEx stop gets 4 minutes since
   2027-01-01, whatever its provider publishes (§5, "NeTEx first").
6. The OSM extract must keep footpaths in cities; the `rail-focused` filter was built for OTP and is
   not meant for this.
