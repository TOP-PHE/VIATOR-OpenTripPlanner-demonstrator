"""Canonical CONFIG_SCHEMA for VIATOR's runtime-editable platform settings.

This is the **single source of truth** for which keys exist, what types they
take, what bounds apply, and which fields are sensitive (masked in GET responses).

See spec §12.1.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

FieldType = Literal["str", "int", "bool", "secret"]


class FieldSpec(TypedDict, total=False):
    type: FieldType
    default: Any
    min: int  # for int fields
    max: int  # for int fields
    choices: list[str]  # for str fields with enumerated values
    sensitive: bool


# Sentinel used in GET responses for non-empty sensitive fields and (round-trip safe)
# accepted by PATCH as "no change for this field".
MASK_SENTINEL = "********"


CONFIG_SCHEMA: dict[str, FieldSpec] = {
    # ── SMTP ──────────────────────────────────────────────────────────
    "SMTP_HOST": {"type": "str", "default": ""},
    "SMTP_PORT": {"type": "int", "default": 587, "min": 1, "max": 65535},
    "SMTP_SECURE": {"type": "str", "default": "starttls", "choices": ["none", "starttls", "tls"]},
    "SMTP_USER": {"type": "str", "default": ""},
    "SMTP_PASS": {"type": "secret", "default": "", "sensitive": True},
    "SMTP_FROM": {"type": "str", "default": "no-reply@viator.local"},
    # ── Concurrency / server protection ───────────────────────────────
    "MAX_CONCURRENT_JOURNEYS": {"type": "int", "default": 20, "min": 1, "max": 200},
    "MAX_CONCURRENT_REBUILDS": {"type": "int", "default": 1, "min": 1, "max": 4},
    "MAX_CONCURRENT_UPLOADS": {"type": "int", "default": 3, "min": 1, "max": 20},
    "JOURNEY_TIMEOUT_MS": {"type": "int", "default": 8000, "min": 1000, "max": 60000},
    # ── Fanout behaviour ──────────────────────────────────────────────
    "FANOUT_TIMEOUT_MS": {"type": "int", "default": 10000, "min": 1000, "max": 60000},
    "FANOUT_PARTIAL_OK": {"type": "bool", "default": True},
    "STORE_RAW_RESPONSE": {"type": "bool", "default": True},
    # ── Engines started on demand (app/engine_demand.py) ──────────────
    # Only for sessions whose config says `engine_on_demand`. How many of
    # their engines run at the same time (an engine a coverage run asks is
    # kept beyond it), and how long a search of one session waits for its
    # engine to start. nginx cuts a request at 600 s: the wait stays under.
    "ENGINES_ON_DEMAND_MAX_RUNNING": {"type": "int", "default": 1, "min": 0, "max": 10},
    "ENGINE_ON_DEMAND_WAIT_S": {"type": "int", "default": 300, "min": 0, "max": 540},
    # ── Journey query depth ───────────────────────────────────────────
    # How wide each engine searches per fanout call. Both OTP and MOTIS
    # accept these knobs (their fetch_plan signatures match). Defaults
    # are OTP's live-UI historical values (12/6h); operators tune up for
    # apples-to-apples engine comparison on dense corridors. Cost is OTP
    # RAPTOR's near-quadratic searchWindow scaling — bumping window to
    # 12h roughly triples wall-time per query on dense national feeds.
    "OTP_NUM_ITINERARIES": {"type": "int", "default": 12, "min": 1, "max": 50},
    "OTP_SEARCH_WINDOW_SECONDS": {"type": "int", "default": 21600, "min": 600, "max": 86400},
    # Minutes a search asks MOTIS to add to every change, the ones whose time
    # the provider publishes included (`additionalTransferTime`). 0, the
    # default: the build gives a time where a GTFS feed publishes none
    # (app/gtfs_change_times.py), and only there. For a session whose feeds are
    # NeTEx, which the build cannot do. Searches of the Journey page and their
    # replay only, not coverage runs. OTP has its own (`transferSlack`,
    # app/router_config.py).
    "MOTIS_EXTRA_CHANGE_MINUTES": {"type": "int", "default": 0, "min": 0, "max": 15},
    # ── Swiss OJP reference comparison ────────────────────────────────
    # Opt-in journey-search comparison against an external reference OJP
    # endpoint (opentransportdata.swiss OJP 2.0). See
    # docs/ojp-reference-comparison-design.md. The feature stays dormant
    # until OJP_COMPARISON_ENABLED is true AND OJP_API_TOKEN is set — the
    # journey-UI toggle is hidden otherwise. The token is a platform-level
    # secret, stored here like SMTP_PASS (not in the per-provider
    # credential vault — it's not a provider feed credential).
    "OJP_COMPARISON_ENABLED": {"type": "bool", "default": False},
    "OJP_API_ENDPOINT": {
        "type": "str",
        "default": "https://api.opentransportdata.swiss/ojp20",
    },
    "OJP_API_TOKEN": {"type": "secret", "default": "", "sensitive": True},
    "OJP_TIMEOUT_MS": {"type": "int", "default": 10000, "min": 1000, "max": 60000},
    # ── ÖBB HAFAS reference comparison ────────────────────────────────
    # Opt-in journey-search comparison against ÖBB's public HAFAS
    # backend (fahrplan.oebb.at/bin/mgate.exe). Unlike OJP, this engine
    # needs no API token — the Scotty mobile-app credentials embedded
    # in `app/network_coverage/external_verify.py` are public and have
    # been stable since 2019. HAFAS_COMPARISON_ENABLED therefore
    # defaults to True (the journey-UI toggle is rendered as soon as
    # this is on); the operator still has to tick the per-search
    # checkbox to actually run it. Coverage is empirically broader
    # than Swiss OJP — DACH + cross-border partners + Eurostar/TGV/
    # AVE/Iberian and Nordic-cross-border — see the module docstring
    # on `external_verify.py` for the 43-pair validation note.
    "HAFAS_COMPARISON_ENABLED": {"type": "bool", "default": True},
    "HAFAS_TIMEOUT_MS": {"type": "int", "default": 10000, "min": 1000, "max": 60000},
    # ── Journey matching (#304, docs/journey-matching-engine-design.md §10) ──
    # How a search pairs VIATOR's journeys with ÖBB's and with Swiss OJP's: the
    # profile `journey_reference` of `app/journey/matching/profiles.py` with these
    # laid over it, read at each search. (The OTP-vs-MOTIS grid uses the built-in
    # `journey_engines` profile instead: the same feeds, 60 s; these keys' defaults
    # would widen it to the references' 120 s.)
    # M1: first boarding and last alighting within these seconds.
    "JOURNEY_MATCH_DEPARTURE_TOLERANCE_S": {"type": "int", "default": 120, "min": 0, "max": 1800},
    "JOURNEY_MATCH_ARRIVAL_TOLERANCE_S": {"type": "int", "default": 120, "min": 0, "max": 1800},
    # The verdicts' thresholds, in percent of the score.
    "JOURNEY_MATCH_SAME_SERVICE_MIN_PCT": {"type": "int", "default": 90, "min": 0, "max": 100},
    "JOURNEY_MATCH_PROBABLE_MIN_PCT": {"type": "int", "default": 75, "min": 0, "max": 100},
    # M2 (owner, 2026-11-05): two different train numbers veto a pair, unless the
    # leg is the same minute at both ends on both sides.
    "JOURNEY_MATCH_TRAIN_NUMBER_CONFLICT": {
        "type": "str",
        "default": "veto_unless_same_minutes",
        "choices": ["veto", "veto_unless_same_minutes", "penalty"],
    },
    # M4: an endpoint the station data cannot compare is allowed on a search.
    "JOURNEY_MATCH_UNRESOLVED_ENDPOINTS": {
        "type": "str",
        "default": "allow",
        "choices": ["allow", "reject"],
    },
    # M4's fallback: a time-matched leg's stops within this many metres agree; 0 = off.
    "JOURNEY_MATCH_POSITION_FALLBACK_M": {"type": "int", "default": 1000, "min": 0, "max": 5000},
    # M8: "shorter transfer" when one side's change is shorter by this many seconds.
    "JOURNEY_MATCH_TRANSFER_DIFFERENCE_S": {
        "type": "int",
        "default": 300,
        "min": 60,
        "max": 3600,
    },
    # ── Network coverage matrix ───────────────────────────────────────
    # Tunables for the background coverage runner (app/network_coverage/
    # runner.py). Defaults are bit-identical to the prior hardcoded
    # module constants so flipping any operator-tunable here is a
    # behaviour-neutral change. Config is read once at execute_run start
    # and frozen for the run's lifetime — editing mid-run does not
    # disturb the in-flight job.
    #
    # `_NUM_ITINERARIES` / `_SEARCH_WINDOW_SECONDS` mirror the OTP-side
    # query depth knobs above but apply to the coverage path (which uses
    # a wider window than the live UI to surface ALL alternatives per pair
    # within the depart window — see runner module docstring for the
    # 4h-vs-24h analysis). They're separate from OTP_* so operators can
    # tune coverage independently of the live journey-UI experience.
    #
    # `_PAIR_PARALLELISM` = 5 keeps OTP comfortable while cutting wall-
    # time ~5x vs sequential. `_PAIR_TIMEOUT_MS` = 60s matches OTP's
    # apiProcessingTimeout default. The VERIFY_* trio governs the
    # opt-in ÖBB-HAFAS external-verify sweep (PR-E): low parallelism (2)
    # + 500ms inter-call sleep keeps us under HAFAS's documented soft
    # cap of ~1-2 req/s/IP.
    "COVERAGE_NUM_ITINERARIES": {"type": "int", "default": 50, "min": 1, "max": 200},
    "COVERAGE_SEARCH_WINDOW_SECONDS": {"type": "int", "default": 14400, "min": 600, "max": 86400},
    "COVERAGE_PAIR_TIMEOUT_MS": {"type": "int", "default": 60000, "min": 5000, "max": 300000},
    "COVERAGE_PAIR_PARALLELISM": {"type": "int", "default": 5, "min": 1, "max": 20},
    "COVERAGE_VERIFY_PARALLELISM": {"type": "int", "default": 2, "min": 1, "max": 10},
    "COVERAGE_VERIFY_TIMEOUT_S": {"type": "int", "default": 30, "min": 5, "max": 300},
    "COVERAGE_VERIFY_SLEEP_MS": {"type": "int", "default": 500, "min": 0, "max": 10000},
    # How many pages of ÖBB connections (5 a page, `numF: 5`) the check may ask
    # per cell, page 1 included: later pages are asked from just after ÖBB's
    # last departure until it reaches VIATOR's last first boarding in the cell
    # (`oebb_journeys.fetch_cell_answer`), with COVERAGE_VERIFY_SLEEP_MS between
    # pages and twice COVERAGE_VERIFY_TIMEOUT_S for all of a cell's pages.
    # 1 = one page, as before. Measured on run 4700065d: of the directions where
    # VIATOR had journeys after ÖBB's last connection, 3 pages cover 72 %, 4
    # pages 83 %.
    "COVERAGE_VERIFY_MAX_PAGES": {"type": "int", "default": 3, "min": 1, "max": 10},
    # The code series of the station module under which ÖBB HAFAS's own stop
    # numbers (its `extId`, an EVA number such as 8100042 for Bischofshofen)
    # are filed, separated by commas, in the order they are asked: a number is
    # asked in the next series only when the one before has no station for it
    # (the module's decision 72). The cell modal asks the module, by `POST
    # /stops/resolve {series, code}`, which station each ÖBB stop number is
    # linked to, and shows that station's name; the matching asks the
    # stations of many numbers at once. ÖBB's own NAP feed files its stops
    # under their NeTEx ids (series `OeBB_NAP_stop_key`, `at:45:52099`), which
    # HAFAS does not return; the EVA numbers of Germany and Austria reach the
    # module as the stop keys of the German DELFI feed (`DELFI_stop_key`),
    # with ÖBB's GeoNetz as the link's evidence; the others as Trainline's
    # `db_id`/`obb_id` (`Trainline_EVA`, the module's design 22.19, MSMM #86).
    # A series is the module's data (its links file, its master), never
    # guessed: change it here when the module files them under another one.
    "COVERAGE_OEBB_STOP_SERIES": {"type": "str", "default": "DELFI_stop_key,Trainline_EVA"},
    # The code series of the station module under which a station's German DHID (IFOPT,
    # `de:09162:100` for München Hbf) is filed, separated by commas, in the order they are
    # asked. DB's NeTEx names its German stations by DHID with no parent, and the extract of
    # that feed holds its StopPlaces only (`DE::StopPlace:…`): such a stop of a journey is asked
    # by its station's DHID here, after its feed's key (`station_resolver._dhid`). The module
    # files the master's `ifopt_dhid` under this series; a module without it answers no
    # station. Empty: DHID-named stops are not asked by a code.
    "COVERAGE_IFOPT_STOP_SERIES": {"type": "str", "default": "IFOPT_DHID"},
    # ── Coverage matching (#304, docs/journey-matching-engine-design.md §10) ──
    # How the ÖBB check pairs a cell's VIATOR journeys with ÖBB's: the profile
    # `coverage_alignment` of `app/journey/matching/profiles.py` with these laid
    # over it. Read at a run's first execution and frozen with its other knobs
    # (`execution_snapshot`), so a resumed run scores as it started.
    # M1: first boarding and last alighting within these seconds.
    "COVERAGE_MATCH_DEPARTURE_TOLERANCE_S": {"type": "int", "default": 120, "min": 0, "max": 1800},
    "COVERAGE_MATCH_ARRIVAL_TOLERANCE_S": {"type": "int", "default": 120, "min": 0, "max": 1800},
    # The verdicts' thresholds, in percent of the score.
    "COVERAGE_MATCH_SAME_SERVICE_MIN_PCT": {"type": "int", "default": 90, "min": 0, "max": 100},
    "COVERAGE_MATCH_PROBABLE_MIN_PCT": {"type": "int", "default": 75, "min": 0, "max": 100},
    # M2 (owner, 2026-11-05): two different train numbers veto a pair, unless the
    # leg is the same minute at both ends on both sides (Eurostar's 94xx / 93xx).
    "COVERAGE_MATCH_TRAIN_NUMBER_CONFLICT": {
        "type": "str",
        "default": "veto_unless_same_minutes",
        "choices": ["veto", "veto_unless_same_minutes", "penalty"],
    },
    # M4: an endpoint the station data cannot compare refuses the pair on coverage.
    "COVERAGE_MATCH_UNRESOLVED_ENDPOINTS": {
        "type": "str",
        "default": "reject",
        "choices": ["allow", "reject"],
    },
    # M4's fallback (owner, 2026-11-05): a time-matched leg's stops within this many
    # metres of each other agree; 0 turns it off.
    "COVERAGE_MATCH_POSITION_FALLBACK_M": {"type": "int", "default": 1000, "min": 0, "max": 5000},
    # M8: "shorter transfer" when one side's change is shorter by this many seconds.
    "COVERAGE_MATCH_TRANSFER_DIFFERENCE_S": {
        "type": "int",
        "default": 300,
        "min": 60,
        "max": 3600,
    },
    # ── Coverage K-slot time-slicing (PR-3) ───────────────────────────
    # The legacy per-pair coverage call was one numItineraries=50,
    # window=4h request. That worked for the 08:00 "morning peak"
    # baseline but threw away the apples-to-apples comparison surface
    # across MOTIS/OTP/OJP — each planner had its own preferred
    # internal anchor, so two engines could return a similar count but
    # cover wildly different time bands.
    #
    # PR-3 replaces that with K time-slot calls per pair: each slot is
    # `window/K` seconds wide (default K=6, window=86400 = 4h slots),
    # all engines see the same time grid, and the runner filters every
    # returned trip on whether its FIRST TRANSIT LEG's scheduled
    # departure falls in [day_start, day_end) of the origin's local
    # timezone. K=1 preserves the legacy single-call behaviour — this
    # IS the rollback flag.
    #
    # `_NUM_ITINERARIES_PER_SLOT` is intentionally lower than the
    # legacy `COVERAGE_NUM_ITINERARIES` (10 vs 50) because we're now
    # querying K times — 6 * 10 = 60 max trips/pair instead of 50, but
    # spread evenly across the day instead of clustered at one anchor.
    # Each slot's per-call timeout (20s) is well under OTP's 60s
    # apiProcessingTimeout default.
    #
    # `_WITHIN_PAIR_PARALLELISM` bounds the slot fan-out per pair so we
    # don't multiplicatively saturate OTP when combined with
    # `COVERAGE_PAIR_PARALLELISM`. Effective concurrency ceiling is
    # PAIR_PARALLELISM * WITHIN_PAIR_PARALLELISM = 3*3 = 9 simultaneous
    # fetch_plan calls (vs PR-2's 5 single calls).
    "COVERAGE_SLOT_COUNT": {"type": "int", "default": 6, "min": 1, "max": 24},
    "COVERAGE_NUM_ITINERARIES_PER_SLOT": {"type": "int", "default": 10, "min": 1, "max": 50},
    "COVERAGE_SLOT_TIMEOUT_MS": {"type": "int", "default": 20000, "min": 5000, "max": 120000},
    "COVERAGE_WITHIN_PAIR_PARALLELISM": {"type": "int", "default": 3, "min": 1, "max": 10},
    # ── Coverage executor (#392) ──────────────────────────────────────
    # Runs are executed by the worker's coverage executor
    # (app/network_coverage/executor.py), read at each poll (not frozen per
    # run). MAX_CONCURRENT_RUNS: how many runs one executor holds at once
    # (the others wait `pending`, shown "queued"). MAX_RESUMES: how many
    # times a run whose executor stopped (deploy, worker restart, crash) is
    # claimed again and resumed; one more stop marks it failed with
    # `summary.resume_limit_reached` instead (a run that keeps killing its
    # worker must not loop forever).
    "COVERAGE_MAX_CONCURRENT_RUNS": {"type": "int", "default": 1, "min": 1, "max": 4},
    "COVERAGE_MAX_RESUMES": {"type": "int", "default": 5, "min": 0, "max": 50},
    # How many pairs in a row of a single-session run may fail on a connection
    # error, after their retries (5/15/40 s), before the run is stopped and
    # marked failed: its engine stopped answering (`runner._count_pair_outcome`).
    # 0 = never stop. Every run also checks, before its pairs, that each engine
    # it asks answers (no setting). Prompted by 22-24 Nov 2026: eu19's MOTIS
    # had stopped and a run wrote only error cells, through 7 resumes. Frozen
    # with the run's other knobs.
    "COVERAGE_ENGINE_DOWN_PAIRS": {"type": "int", "default": 10, "min": 0, "max": 1000},
    # Day-window defaults (per-run overridable via the create-run form).
    # The string-time format is "HH:MM" 24-hour; "24:00" is special-cased
    # server-side to mean "end of day" so 00:00-24:00 = full day. Per-
    # run window/timezone columns on `network_coverage_runs` default to
    # NULL = "use the platform_config defaults here".
    "COVERAGE_DEFAULT_WINDOW_START": {"type": "str", "default": "00:00"},
    "COVERAGE_DEFAULT_WINDOW_END": {"type": "str", "default": "24:00"},
    "COVERAGE_DEFAULT_TIMEZONE": {
        "type": "str",
        "default": "UTC",
        "choices": [
            "UTC",
            "Europe/Berlin",
            "Europe/Vienna",
            "Europe/Paris",
            "Europe/Madrid",
            "Europe/Stockholm",
            "Europe/Warsaw",
            "Europe/Budapest",
            "Europe/Prague",
            "Europe/Helsinki",
            "Europe/Athens",
            "Europe/Brussels",
            "Europe/Amsterdam",
            "Europe/Lisbon",
            "Europe/Rome",
        ],
    },
    # ── Master data refresh ───────────────────────────────────────────
    "MASTER_STATIONS_REFRESH_DAYS": {"type": "int", "default": 30, "min": 1, "max": 365},
    "MASTER_CARRIERS_REFRESH_DAYS": {"type": "int", "default": 90, "min": 1, "max": 365},
    # ── Worker timing (v0.1.11) ───────────────────────────────────────
    # How long the worker coalesces rebuild requests for one session in a
    # window. Default 1800 = 30 min (matches the legacy `.env`
    # DEBOUNCE_SECONDS the worker was reading from before v0.1.11).
    # Set to 0 for "rebuild starts on click" (demo-friendly; no coalescing).
    # The cache TTL is 30 s, so changes here take effect within 30 s.
    "REBUILD_DEBOUNCE_SECONDS": {"type": "int", "default": 1800, "min": 0, "max": 7200},
    # How often the worker polls the rebuild_jobs table. Lower = rebuilds
    # start sooner after their debounce window expires; higher = less DB
    # chatter. 15 was the hardcoded default before v0.1.11.
    "WORKER_TICK_SECONDS": {"type": "int", "default": 15, "min": 5, "max": 300},
    # ── Replay safety caps ────────────────────────────────────────────
    "REPLAY_MAX_BATCH_SIZE": {"type": "int", "default": 1000, "min": 10, "max": 10000},
    "REPLAY_MAX_RPS": {"type": "int", "default": 5, "min": 1, "max": 50},
    # ── Registration policy ───────────────────────────────────────────
    "REGISTRATION_OPEN": {"type": "bool", "default": True},
    "REGISTRATION_DEFAULT_ROLE": {
        "type": "str",
        "default": "end_user",
        "choices": ["end_user", "content_manager"],
    },
    # ── Retention (three tiers, see §11.1) ────────────────────────────
    "AUDIT_RETENTION_DAYS": {"type": "int", "default": 365, "min": 30, "max": 3650},
    "JOURNEY_SEARCH_RETENTION_DAYS": {"type": "int", "default": 365, "min": 30, "max": 3650},
    "JOURNEY_TRIPS_RETENTION_DAYS": {"type": "int", "default": 180, "min": 30, "max": 3650},
    "JOURNEY_RAW_RESPONSE_RETENTION_DAYS": {"type": "int", "default": 30, "min": 7, "max": 365},
}


# ────────────────────────────────── helpers ──────────────────────────────────


def is_sensitive(key: str) -> bool:
    spec = CONFIG_SCHEMA[key]
    return bool(spec.get("sensitive")) or spec["type"] == "secret"


def coerce(key: str, raw: Any) -> Any:
    """Convert a value (often a str from DB or HTTP body) to the schema type.

    Raises ValueError with a precise message if the value is invalid.
    """
    if key not in CONFIG_SCHEMA:
        raise ValueError(f"unknown config key: {key!r}")
    spec = CONFIG_SCHEMA[key]
    t = spec["type"]

    if raw is None:
        return None

    if t in ("str", "secret"):
        s = str(raw)
        choices = spec.get("choices")
        if choices is not None and s not in choices:
            raise ValueError(f"{key}: must be one of {choices}, got {s!r}")
        return s

    if t == "int":
        try:
            n = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key}: expected int, got {raw!r}") from exc
        lo = spec.get("min")
        hi = spec.get("max")
        if lo is not None and n < lo:
            raise ValueError(f"{key}: {n} below minimum {lo}")
        if hi is not None and n > hi:
            raise ValueError(f"{key}: {n} above maximum {hi}")
        return n

    if t == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            normalized = raw.strip().lower()
            if normalized in ("true", "1", "yes", "on"):
                return True
            if normalized in ("false", "0", "no", "off"):
                return False
        raise ValueError(f"{key}: expected bool, got {raw!r}")

    raise ValueError(f"{key}: unsupported field type {t!r}")


def serialize(key: str, value: Any) -> str | None:
    """Convert a typed value back to a string for storage in platform_config.value."""
    if value is None:
        return None
    spec = CONFIG_SCHEMA[key]
    t = spec["type"]
    if t == "bool":
        return "true" if value else "false"
    return str(value)


def default_for(key: str) -> Any:
    return CONFIG_SCHEMA[key].get("default")
