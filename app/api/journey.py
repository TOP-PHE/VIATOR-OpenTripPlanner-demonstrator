"""Journey endpoints — fanout (default), plan (single session), searches/<id>."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from .. import (
    concurrency,
    config_service,
    engine_demand,
    ingestion,
    sncf_change_times,
    station_module,
)
from ..db import get_db
from ..db_steps import db_step
from ..journey import (
    hafas_client,
    matching,
    motis_client,
    ojp_client,
    planner_dispatch,
    recorder,
    station_resolver,
    timetable_window,
)
from ..journey.canonical import CanonicalJourney, CanonicalTiming, MatchReason
from ..journey.canonical.station_resolution import StationResolver, with_resolved_stations
from ..journey.canonical_adapters.trip_dict import to_trip_dict
from ..journey.matching import reasons as match_reasons
from ..journey.outclassed import outclassed_slots
from ..models import GraphSnapshot, JourneySearch
from ..models import Session as SessionRow
from ..models.sessions import SessionState
from ..security import CurrentUser, client_ip, require_logged_in

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/journey", tags=["journey"])


# ────────────────────────── schemas ──────────────────────────


class Coord(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    label: str | None = None
    # Station code set by the journey UI when the operator picks a station
    # from the dropdown: the station module's code when STATION_MODULE_URL
    # is set (since MSMM step 2), else Trainline's `uic` from
    # master_stations — the two may differ (issue #331). When present, the
    # server builds an OTP stop id (`<feedId>:<uic>`) and routes via
    # `planConnection`'s stopLocation input — bypassing the lat/lon →
    # walk-graph snap, which fails for small/border stations whose
    # walking neighbourhood was stripped by rail-focused OSM filtering.
    # Optional: searches without it fall through to coordinate routing
    # unchanged. See app/journey/otp_client.py and docs/nap-ch-rail.md §9.1.
    uic: str | None = None

    @field_validator("uic")
    @classmethod
    def _never_a_viator_id(cls, value: str | None) -> str | None:
        """A VIATOR id of the station module (`ZZ-99999`) is no station code:
        it never enters stop-id routing nor the federated planner, which are
        keyed by UIC (the module's design 22.12). Read as no code, so the
        search routes by the coordinates, as for any station without one."""
        return None if station_module.is_viator_id(value) else value


class FanoutBody(BaseModel):
    from_: Coord = Field(alias="from")
    to: Coord
    depart_at: datetime | None = None
    arrive_by: datetime | None = None
    modes: list[str] = Field(default_factory=lambda: ["TRANSIT", "WALK"])
    # When true AND the platform has OJP comparison configured
    # (OJP_COMPARISON_ENABLED + OJP_API_TOKEN), the fanout also queries
    # the external reference OJP endpoint and returns its itineraries
    # under `ojp_reference` for side-by-side display. Off by default —
    # opt-in per search, see docs/ojp-reference-comparison-design.md.
    compare_ojp: bool = False
    # When true AND HAFAS_COMPARISON_ENABLED is set, the fanout also
    # queries ÖBB's public HAFAS backend (`fahrplan.oebb.at/bin/
    # mgate.exe`) and returns its itineraries under `hafas_reference`.
    # HAFAS needs no API token (the embedded Scotty app id is public),
    # so the feature is enabled by default at the platform level and
    # the operator-side checkbox is the only gate. Covers DACH +
    # cross-border + Eurostar/TGV/AVE/Iberian + Nordic-cross-border —
    # see app/network_coverage/external_verify.py for the empirical
    # 43-pair validation.
    compare_hafas: bool = False
    # P2 MOTIS — optional engine filter. None = no filter (default, fan out
    # across every fanout-enabled session regardless of engine). When set,
    # the fanout restricts to sessions whose `engine` column matches.
    # Used by the search form's engine dropdown to compare planner outputs.
    engine: str | None = None
    # The sessions the operator ticked in the search form. None = every
    # serving session of the fanout (the default). A session that is not
    # serving or not in the fanout is never asked, chosen or not.
    session_ids: list[str] | None = Field(default=None, max_length=50)

    model_config = {"populate_by_name": True}


class PlanBody(FanoutBody):
    session_id: str


# ────────────────────────── helpers ──────────────────────────


def _resolve_when(body: FanoutBody) -> tuple[str, datetime]:
    if body.arrive_by is not None:
        return "arrive_by", body.arrive_by
    return "depart_at", body.depart_at or datetime.now(UTC)


def _primary_feed_id(session: SessionRow) -> str | None:
    """Return the first provider's OTP feedId from session.config.

    Per nap-fr-rail.md §2.1, each provider's `id` IS the OTP feedId
    namespace prefix on every stop_id from that feed. For single-provider
    sessions (the common case for the nap-*-rail demonstrators) this is
    unambiguous. For multi-provider sessions we pick the first one and
    rely on otp_client's coordinate fallback for the cases where the
    chosen feedId doesn't match the stop being routed to.

    A future improvement would be to build a per-session UIC→stop_id
    index by querying OTP after each successful build, which would let
    us route exactly across feeds — out of scope for now; the fallback
    is good enough for the demonstrator.
    """
    providers = ((session.config or {}).get("sources") or {}).get("providers") or []
    for p in providers:
        if isinstance(p, dict):
            fid = p.get("id")
            if isinstance(fid, str) and fid:
                return fid
    return None


def _stop_id_for(session: SessionRow, uic: str | None) -> str | None:
    """Build an OTP stop id of the form `<feedId>:<uic>` from a UIC code.

    SBB's GTFS uses UIC codes as stop_ids directly, so `SBB:8771500`
    resolves cleanly to Pontarlier without any feed-specific mapping.
    Feeds that don't key stops by UIC (notably SNCF, which uses
    `OCETrain-NNNNNNNN` style ids) won't resolve via this naive
    construction — `planConnection` returns LOCATION_NOT_FOUND for those
    and otp_client falls back to coordinate routing. Net effect:
    SBB-style feeds get stop-id routing; others keep coordinate routing.
    """
    if not uic:
        return None
    feed_id = _primary_feed_id(session)
    if not feed_id:
        return None
    return f"{feed_id}:{uic}"


def _session_timezone(session: SessionRow) -> str | None:
    """The session's configured OTP timezone, if any.

    Passed to otp_client so a naive depart time (the journey UI's
    `datetime-local` input has no offset) is localised to the graph's
    timezone for `planConnection`'s `earliestDeparture` — preserving the
    "operator picks 12:51 → OTP searches 12:51 graph-local" semantics
    the legacy `plan` query had implicitly.
    """
    tz = (session.config or {}).get("otp_timezone")
    return tz if isinstance(tz, str) and tz else None


async def _query_session(
    db: DbSession,
    session: SessionRow,
    body: FanoutBody,
    timeout_ms: int,
    *,
    num_itineraries: int,
    search_window_seconds: int,
    start_engine: bool = True,
    engine_wait_s: float = 0.0,
    extra_change_minutes: int = 0,
) -> _QueryResult:
    """Returns (status, raw, journeys, response_ms, outside_timetable).

    A session whose engine is started on demand (`engine_demand`) is first
    asked whether it is up: with `start_engine` its use is recorded, which makes
    the worker start it, and the answer is awaited `engine_wait_s`; without
    (a fan-out over several sessions) a stopped engine is left stopped. No
    answer: status "error" with the reason in the fifth place.

    `outside_timetable` is set when the engine refused the date because its
    loaded timetable does not cover it (#338): MOTIS with an HTTP 400 (status
    stays "error"), OTP with an OUTSIDE_SERVICE_PERIOD routing error (status
    stays "no_route"). The statuses are the database's; the page shows the
    reason instead.

    `num_itineraries` / `search_window_seconds` come from platform_config
    (OTP_NUM_ITINERARIES / OTP_SEARCH_WINDOW_SECONDS, both runtime-editable).
    Both engines accept the knobs (motis_client.fetch_journeys mirrors otp_client's
    signature) so the comparison view can show the same time window on each side.
    `extra_change_minutes` (MOTIS_EXTRA_CHANGE_MINUTES) is for MOTIS; OTP ignores it.
    """
    start = time.monotonic()
    not_ready = await _engine_not_ready(session, start=start_engine, wait_s=engine_wait_s)
    if not_ready is not None:
        return "error", {}, [], _elapsed_ms(start), not_ready
    try:
        _when_kind, when = _resolve_when(body)
        raw, trips = await planner_dispatch.get_planner(session).fetch_journeys(
            session_id=session.id,
            from_lat=body.from_.lat,
            from_lon=body.from_.lon,
            to_lat=body.to.lat,
            to_lon=body.to.lon,
            when=when,
            timeout_ms=timeout_ms,
            num_itineraries=num_itineraries,
            search_window_seconds=search_window_seconds,
            from_stop_id=_stop_id_for(session, body.from_.uic),
            to_stop_id=_stop_id_for(session, body.to.uic),
            session_timezone=_session_timezone(session),
            extra_change_minutes=extra_change_minutes,
        )
        refusal = None if trips else timetable_window.from_otp_answer(raw)
        status = "ok" if trips else "no_route"
        return status, raw, trips, _elapsed_ms(start), refusal
    except (TimeoutError, httpx.TimeoutException):
        return "timeout", {}, [], _elapsed_ms(start), None
    except httpx.HTTPStatusError as exc:
        refusal = timetable_window.from_motis_refusal(exc.response)
        return "error", {}, [], _elapsed_ms(start), refusal
    except httpx.HTTPError:
        return "error", {}, [], _elapsed_ms(start), None


async def _engine_probe(url: str) -> bool:
    return await motis_client.gives_http_answer(url, timeout_s=engine_demand.PROBE_TIMEOUT_S)


async def _engine_not_ready(
    session: SessionRow, *, start: bool, wait_s: float
) -> engine_demand.NotReady | None:
    """None when the session's engine can be asked: always for a session whose
    engine runs all the time (nothing is done), else `engine_demand.ready`."""
    if not engine_demand.wants_on_demand(session.config):
        return None
    return await engine_demand.ready(
        session.id,
        planner_dispatch.get_planner(session).health_url(session.id),
        wait_s=wait_s,
        probe=_engine_probe,
        start=start,
    )


def _elapsed_ms(start: float) -> int:
    """Milliseconds since `start`, a `time.monotonic()` reading."""
    return int((time.monotonic() - start) * 1000)


async def _query_ojp_reference(
    cfg: dict[str, Any],
    body: FanoutBody,
    when: datetime,
) -> dict[str, Any]:
    """Query the external OJP reference endpoint for a side-by-side compare.

    Returns a result dict shaped for the fanout response payload
    (`{status, trips, response_ms, error?}`) and **never raises** — a
    failing reference call must not affect VIATOR's own results. The
    caller only invokes this once it has confirmed the feature is
    enabled and a token is set.

    The result is intentionally not persisted (see ojp_client's module
    docstring — `journey_search_executions.session_id` is FK'd to
    `sessions.id`; OJP isn't a session). Phase 1 is live display only.
    """
    start = time.monotonic()

    def _ms() -> int:
        return int((time.monotonic() - start) * 1000)

    try:
        # v0.1.35.06 — anchor-time pagination. OJP's TripRequest caps by
        # alternative count (~6), not by time window; OTP's planConnection
        # covers `searchWindow` (currently 6h). Without pagination, the
        # comparison strip shows spurious `otp_only` itineraries in OTP's
        # tail. fetch_reference_paginated issues up to 4 sequential OJP
        # requests, anchored at successively-later times, deduplicating
        # boundary trips via transit_fingerprint. Target window matches
        # OTP's fetch_plan default (6h = 21600s).
        trips, _ojp_total_ms, pages = await ojp_client.fetch_reference_paginated(
            from_lat=body.from_.lat,
            from_lon=body.from_.lon,
            to_lat=body.to.lat,
            to_lon=body.to.lon,
            when=when,
            timeout_ms=int(cfg["OJP_TIMEOUT_MS"]),
            endpoint=str(cfg["OJP_API_ENDPOINT"]),
            token=str(cfg["OJP_API_TOKEN"]),
            from_name=body.from_.label,
            to_name=body.to.label,
            target_window_seconds=21600,
            max_pages=4,
        )
        result: dict[str, Any] = {
            "status": "ok" if trips else "no_route",
            "trips": trips,
            "response_ms": _ms(),
        }
        # Surface page count so the UI / operator can see whether
        # pagination actually fired. >1 = OJP needed multiple calls to
        # catch up to OTP's window.
        if pages > 1:
            result["pages"] = pages
        return result
    except (TimeoutError, httpx.TimeoutException):
        return {"status": "timeout", "trips": [], "response_ms": _ms()}
    except httpx.HTTPStatusError as exc:
        # 429 surfaced distinctly so the UI can say "rate-limited" rather
        # than a flat error — the OJP free tier is 50 req/min.
        code = exc.response.status_code
        return {
            "status": "rate_limited" if code == 429 else "error",
            "trips": [],
            "response_ms": _ms(),
            "error": f"OJP endpoint returned HTTP {code}",
        }
    except httpx.HTTPError as exc:
        return {
            "status": "error",
            "trips": [],
            "response_ms": _ms(),
            "error": f"OJP request failed: {type(exc).__name__}",
        }


async def _query_hafas_reference(
    cfg: dict[str, Any],
    body: FanoutBody,
    when: datetime,
) -> dict[str, Any]:
    """Query ÖBB's public HAFAS backend for a side-by-side compare.

    Sibling of `_query_ojp_reference` — same return-shape contract
    (`{status, trips, response_ms, error?}`), same never-raises
    discipline (a failing reference call must not affect VIATOR's
    own results). Caller invokes this only after confirming the
    feature is enabled at the platform level.

    Unlike OJP, HAFAS needs no API token (the embedded Scotty app
    id is public — see external_verify module docstring); the only
    gate is `HAFAS_COMPARISON_ENABLED` + the per-search checkbox.

    HAFAS adapters return errors via `raw.status` / `raw.error`
    rather than raising, so the exception fan-out below is mostly
    defensive — catches any future regression in the underlying
    client that lets an httpx exception escape."""
    start = time.monotonic()

    def _ms() -> int:
        return int((time.monotonic() - start) * 1000)

    try:
        # v0.1.45 — anchor-time pagination (same fix as OJP's
        # fetch_reference_paginated). HAFAS's TripSearch is hardcoded to
        # numF=5 connections from one anchor time, not a time span, so
        # a single fetch_plan call stops far short of MOTIS/OTP's wider
        # searchWindow — the ÖBB panel reads as "found far less" when it
        # was only ever asked about a narrow slice of the day. Target
        # window matches the SAME OTP_SEARCH_WINDOW_SECONDS config used
        # for VIATOR's own fanout, so both sides were asked about
        # (approximately) the same span. This runs in parallel with the
        # VIATOR session fanout (not after it), so the target window is
        # this configured default rather than VIATOR's actual result
        # span — see the post-fanout truncation in `fanout()` for the
        # step that clips HAFAS down to VIATOR's ACTUAL last departure.
        hafas_timeout_ms = int(cfg.get("HAFAS_TIMEOUT_MS", 10_000))
        raw, trips = await hafas_client.fetch_plan_paginated(
            from_lat=body.from_.lat,
            from_lon=body.from_.lon,
            to_lat=body.to.lat,
            to_lon=body.to.lon,
            when=when,
            timeout_ms=hafas_timeout_ms,
            from_name=body.from_.label,
            to_name=body.to.label,
            target_window_seconds=int(cfg["OTP_SEARCH_WINDOW_SECONDS"]),
            max_pages=4,
            # `hafas_task` is awaited bare inside the journey concurrency
            # semaphore, so an unbounded paginated call (4 pages x the
            # per-page timeout = 40 s) would stall /fanout far past the
            # single-page latency this endpoint was sized for. Cap the
            # whole paginated call at 2x one page's budget; pagination
            # returns whatever it collected when the budget runs out.
            total_timeout_ms=hafas_timeout_ms * 2,
        )
        # `raw.status` is the engine-level verdict ("ok" / "no_route" /
        # "error"). Lift it into the response so the journey UI's
        # comparison panel can colour-code it without re-deriving from
        # `trips` length.
        status = str(raw.get("status") or ("ok" if trips else "no_route"))
        result: dict[str, Any] = {
            "status": status,
            "trips": trips,
            "response_ms": _ms(),
        }
        if raw.get("error"):
            result["error"] = str(raw["error"])
        # A page-2+ failure keeps the trips collected so far but means
        # ÖBB's coverage is short of the target window — say so instead
        # of letting the panel imply a complete result set.
        if raw.get("partial"):
            result["partial"] = True
        # Surface page count so the UI / operator can see whether
        # pagination actually fired — same convention as OJP's `pages`.
        if raw.get("pages"):
            result["pages"] = raw["pages"]
        return result
    except (TimeoutError, httpx.TimeoutException):
        return {"status": "timeout", "trips": [], "response_ms": _ms()}
    except httpx.HTTPError as exc:
        return {
            "status": "error",
            "trips": [],
            "response_ms": _ms(),
            "error": f"HAFAS request failed: {type(exc).__name__}",
        }


def _refusal_fields(refusal: _Refusal | None) -> dict[str, Any]:
    """The fields an execution gets when its engine refused the date (#338):
    `reason`, a fixed `detail` sentence, and the loaded `timetable_window`
    when the engine named it. Nothing of the engine's own text. An engine
    started on demand that gave no answer has its own reason and sentence."""
    if refusal is None:
        return {}
    if isinstance(refusal, engine_demand.NotReady):
        return {"reason": engine_demand.NOT_READY, "detail": refusal.detail()}
    fields: dict[str, Any] = {
        "reason": timetable_window.OUTSIDE_TIMETABLE,
        "detail": refusal.detail(),
    }
    window = refusal.window()
    if window is not None:
        fields["timetable_window"] = window
    return fields


def _current_snapshot(db: DbSession, sid: str) -> GraphSnapshot | None:
    return db.execute(
        select(GraphSnapshot)
        .where(GraphSnapshot.session_id == sid)
        .where(GraphSnapshot.is_current.is_(True))
        .limit(1)
    ).scalar_one_or_none()


# ──────── #304 — VIATOR's journeys against each reference's, OTP's against MOTIS's ────────
#
# The matching engine (`app/journey/matching/`) pairs VIATOR's journeys (each merged slot's
# `best`) with each reference's one to one (profile `journey_reference` with the
# `JOURNEY_MATCH_*` settings) and, when both engines answered, OTP's journeys with MOTIS's
# (profile `journey_engines`). Its pairs replace the page's own pairings (ÖBB on the same first
# boarding instant, OTP-vs-MOTIS on a signature, OJP on fingerprint sets); the reasons go to the
# page as sentences.

# Each comparison by its key in `comparisons`, and how its sentences name the two sides.
_COMPARISON_SIDES: dict[str, tuple[str, str]] = {
    "ojp": ("VIATOR", "OJP"),
    "hafas": ("VIATOR", "ÖBB"),
    "engines": ("OTP", "MOTIS"),
}
# The engines of the OTP-vs-MOTIS grid, its left side first.
_ENGINES = ("otp", "motis")
# The station module's answers for one search's comparison, at most this long: past it the
# journeys are compared by their codes and positions (the answers already in are kept for
# the next search).
_STATION_BUDGET_S = 4.0
# OJP's per-card tags (today's shapes) by the engine's bucket.
_OJP_TAG_LEFT = {"common": "common", "left_only": "otp_only", "uncomparable": "uncomparable"}
_OJP_TAG_RIGHT = {"common": "common", "right_only": "ojp_only", "uncomparable": "uncomparable"}


def _answered(reference: dict[str, Any] | None) -> list[CanonicalJourney] | None:
    """A reference's journeys when it answered (`status` ok), else None: nothing to compare."""
    if reference is None or reference.get("status") != "ok":
        return None
    return list(reference.get("trips") or [])


def _station_resolvers(
    db: DbSession, sessions: list[SessionRow], cfg: dict[str, Any]
) -> tuple[dict[str, StationResolver], StationResolver]:
    """(DB step) The station resolver of each fanout session (its feeds and uploads) and the
    one of ÖBB's numbers (ÖBB's stop list, then `COVERAGE_OEBB_STOP_SERIES`, the series the
    coverage check uses, in their order); DHID-named stops in the series of
    `COVERAGE_IFOPT_STOP_SERIES`."""
    # The upload sender's module imports the extractor, which needs `fcntl`: imported here.
    from ..station_extract_upload import latest_upload_sha256

    series = station_resolver.series_setting(cfg.get("COVERAGE_OEBB_STOP_SERIES"))
    ifopt = station_resolver.series_setting(cfg.get("COVERAGE_IFOPT_STOP_SERIES"))
    resolvers: dict[str, StationResolver] = {}
    for session in sessions:
        sid = session.id
        resolvers[sid] = station_resolver.resolver_for_session(
            session.config or {},
            latest_upload_sha256(db, sid),
            series,
            ifopt_series=ifopt,
            oebb_stop_list=station_resolver.OEBB_STOP_LIST,
        )
    return resolvers, station_resolver.ModuleStationResolver(
        station_resolver.SessionFeeds({}, {}),
        series,
        ifopt_series=ifopt,
        oebb_stop_list=station_resolver.OEBB_STOP_LIST,
    )


async def _placed_by_session(
    journeys: list[CanonicalJourney], resolvers: dict[str, StationResolver]
) -> list[CanonicalJourney]:
    """VIATOR's journeys, each placed by the resolver of the session that found it."""
    groups: dict[str, list[int]] = {}
    for index, journey in enumerate(journeys):
        sid = journey.source.session_id
        if sid in resolvers:
            groups.setdefault(sid, []).append(index)
    placed = list(journeys)
    for sid, indices in groups.items():
        done = await with_resolved_stations([journeys[i] for i in indices], resolvers[sid])
        for index, journey in zip(indices, done, strict=True):
            placed[index] = journey
    return placed


async def _with_stations(
    db: DbSession,
    cfg: dict[str, Any],
    sessions: list[SessionRow],
    viator: list[CanonicalJourney],
    references: dict[str, list[CanonicalJourney]],
) -> tuple[list[CanonicalJourney], dict[str, list[CanonicalJourney]]]:
    """The journeys with the station module's stations placed where it can (design D8, §6),
    **for the comparison only**: the journeys sent to the page keep none (the module's
    decision 68: its answers serve VIATOR's own matching). ÖBB's stops by their numbers; OJP's
    are never asked. Unchanged when the module is not configured, and on any failure or past
    `_STATION_BUDGET_S` (logged, never a 500): the engine then compares codes and positions."""
    if not station_module.enabled():
        return viator, references
    # The database step runs whole, outside the time limit: a cancelled step would leave its
    # thread on the request's session.
    try:
        resolvers, oebb = await db_step(_station_resolvers, db, sessions, cfg)
    except Exception as exc:
        log.warning("journey.stations_unresolved step=resolvers error=%s", type(exc).__name__)
        return viator, references
    try:
        async with asyncio.timeout(_STATION_BUDGET_S):
            placed_viator = await _placed_by_session(viator, resolvers)
            placed = dict(references)
            if "hafas" in placed:
                placed["hafas"] = await with_resolved_stations(placed["hafas"], oebb)
            return placed_viator, placed
    except Exception as exc:  # TimeoutError included
        log.warning("journey.stations_unresolved step=module error=%s", type(exc).__name__)
        return viator, references


def _engine_sides(
    merged_trips: list[dict[str, Any]], executions: list[dict[str, Any]]
) -> dict[str, list[CanonicalJourney]] | None:
    """OTP's journeys and MOTIS's for the OTP-vs-MOTIS grid, when an execution of each engine
    answered (one not in error, as the page's `_shouldRenderComparison` asks); None otherwise.
    One journey per slot and engine: of the sessions of that engine that found it, the shortest
    (the one the grid's cell shows). **Mutates each slot**: `engine_journey_ids` (engine → that
    journey's id) is how the page finds a pair's rows."""
    engine_of = {e.get("session_id"): e.get("engine") or "otp" for e in executions}
    answering = {e.get("engine") or "otp" for e in executions if e.get("status") != "error"}
    if not answering.issuperset(_ENGINES):
        return None
    sides: dict[str, list[CanonicalJourney]] = {engine: [] for engine in _ENGINES}
    for slot in merged_trips:
        ids: dict[str, str] = {}
        for engine in _ENGINES:
            found = [
                journey
                for sid, journey in slot.get("_journeys", {}).items()
                if engine_of.get(sid) == engine
            ]
            if found:
                pick = min(found, key=lambda journey: (journey.duration_seconds, journey.id))
                sides[engine].append(pick)
                ids[engine] = pick.id
        slot["engine_journey_ids"] = ids
    return sides


def _distinct(journeys: Iterable[CanonicalJourney]) -> list[CanonicalJourney]:
    """The journeys, each id once (the first kept), in order."""
    seen: dict[str, CanonicalJourney] = {}
    for journey in journeys:
        seen.setdefault(journey.id, journey)
    return list(seen.values())


_Task = tuple[list[CanonicalJourney], list[CanonicalJourney], matching.MatchProfile]


def _compare_all(tasks: dict[str, _Task]) -> dict[str, matching.JourneyComparison]:
    """Each comparison: (left, right, profile) by key (pure; run in a thread: CPU)."""
    return {
        key: matching.compare(left, right, profile) for key, (left, right, profile) in tasks.items()
    }


async def _compare_journeys(
    db: DbSession,
    cfg: dict[str, Any],
    sessions: list[SessionRow],
    merged_trips: list[dict[str, Any]],
    references: dict[str, dict[str, Any] | None],
    engines: dict[str, list[CanonicalJourney]] | None = None,
) -> dict[str, matching.JourneyComparison]:
    """The search's comparisons by key: `ojp` / `hafas`, VIATOR's journeys (each slot's
    `best`) against each reference that answered (`journey_reference` with the
    `JOURNEY_MATCH_*` settings); `engines`, OTP's journeys against MOTIS's (`_engine_sides`;
    the built-in `journey_engines`: the same feeds, so 60 s, the settings left out: their
    defaults are the references' 120 s). `{}` when there is nothing to compare. The stations
    are placed once for all of VIATOR's journeys (`_with_stations`)."""
    asked = {
        key: found
        for key, reference in references.items()
        if (found := _answered(reference)) is not None
    }
    if not asked and engines is None:
        return {}
    best = [slot["best"] for slot in merged_trips]
    sides = engines or {}
    own = _distinct([*best, *(journey for side in sides.values() for journey in side)])
    placed_own, placed_refs = await _with_stations(db, cfg, sessions, own, asked)
    by_id = {journey.id: journey for journey in placed_own}
    reference = matching.profile_from_config(cfg, matching.JOURNEY_REFERENCE.name)
    tasks: dict[str, _Task] = {
        key: ([by_id[j.id] for j in best], found, reference) for key, found in placed_refs.items()
    }
    if engines is not None:
        tasks["engines"] = (
            [by_id[j.id] for j in engines["otp"]],
            [by_id[j.id] for j in engines["motis"]],
            matching.JOURNEY_ENGINES,
        )
    return await asyncio.to_thread(_compare_all, tasks)


def _notes(
    found: Iterable[MatchReason], left: str, right: str, *, unpaired: bool = False
) -> list[str]:
    """The sentences of reasons, most important first, each once; a hidden one left out, and
    for an unpaired journey `no_candidate` too (its row already says the other side has none)."""
    out: list[str] = []
    for item in found:
        if unpaired and item.code == match_reasons.NO_CANDIDATE:
            continue
        text = match_reasons.sentence(item, left, right)
        if text and text not in out:
            out.append(text)
    return out


def _comparison_json(
    comparison: matching.JourneyComparison, left: str, right: str
) -> dict[str, Any]:
    """A comparison as the page reads it, the sides named `left` and `right` (VIATOR and a
    reference, or OTP and MOTIS), their journeys by id; each pair's verdict and score, and for a
    pair or an unpaired journey the codes of its reasons and their sentences (`notes`, plain
    text the page escapes). No station id, code or feature value."""
    return {
        "engine_version": comparison.engine_version,
        "profile": comparison.profile,
        "left": left,
        "right": right,
        "summary": comparison.summary.model_dump(),
        "pairs": [
            {
                "left_id": pair.left_id,
                "right_id": pair.right_id,
                "verdict": pair.verdict,
                "score": round(pair.score, 2),
                "reasons": [item.code for item in pair.reasons],
                "notes": _notes(pair.reasons, left, right),
            }
            for pair in comparison.pairs
        ],
        **{
            side: [
                {
                    "journey_id": item.journey_id,
                    "reasons": [found.code for found in item.reasons],
                    "notes": _notes(item.reasons, left, right, unpaired=True),
                }
                for item in unpaired
            ]
            for side, unpaired in (
                ("left_only", comparison.left_only),
                ("right_only", comparison.right_only),
            )
        },
        "uncomparable_left": list(comparison.uncomparable_left),
        "uncomparable_right": list(comparison.uncomparable_right),
    }


def _tag_ojp_comparison(
    merged_trips: list[dict[str, Any]],
    ojp_reference: dict[str, Any] | None,
    comparison: matching.JourneyComparison | None,
) -> dict[str, int] | None:
    """The OJP comparison in its page shapes: a `comparison` tag on each slot (`common`,
    `otp_only`, `uncomparable`), the reference's `comparison` (OJP journey id → `common`,
    `ojp_only`, `uncomparable`) and the summary `{common, otp_only, ojp_only}` it returns;
    None when OJP was not compared. **Mutates `merged_trips` and `ojp_reference`.**

    Since #304 the engine decides (`journey_reference`): a pair is `common`, whatever its
    verdict; the counts are of journeys paired one to one, no longer of distinct fingerprints."""
    if comparison is None or ojp_reference is None:
        return None
    left, right = comparison.metadata()
    for slot in merged_trips:
        found = left.get(slot["best"].id)
        if found is not None:
            slot["comparison"] = _OJP_TAG_LEFT[found.bucket]
    ojp_reference["comparison"] = {
        journey_id: _OJP_TAG_RIGHT[found.bucket] for journey_id, found in right.items()
    }
    summary = comparison.summary
    return {
        "common": summary.same_service + summary.probably_same,
        "otp_only": summary.left_only,
        "ojp_only": summary.right_only,
    }


def _slot_json(slot: dict[str, Any]) -> dict[str, Any]:
    """A merged slot as the API sends it: its best journey as JSON; the sessions' journeys it
    keeps for the comparisons (`_journeys`) are not sent."""
    sent = {key: value for key, value in slot.items() if key != "_journeys"}
    sent["best"] = _journey_json(slot["best"])
    return sent


def _journey_json(journey: CanonicalJourney) -> dict[str, Any]:
    """A canonical journey as the API sends it: its own fields only (design D3: no engine
    payload; the derived values are the page's to compute)."""
    return journey.model_dump(mode="json")


def _change_minimums(
    session_ids: Iterable[str], journeys: Iterable[CanonicalJourney]
) -> dict[str, dict[str, dict[str, Any]]]:
    """By journey id then leg boarded, the time SNCF publishes for that change, from the
    first session that holds its file: `minutes` is None for a change SNCF does not allow.
    MOTIS plans with less than some of them (`sncf_change_times`), so the page says it.
    Reads a file: called in a thread."""
    inboxes = (ingestion.session_inbox(sid) for sid in session_ids)
    times = next(filter(None, map(sncf_change_times.times_of, inboxes)), None)
    if times is None:
        return {}
    found: dict[str, dict[str, dict[str, Any]]] = {}
    for journey in journeys:
        changes = {
            str(leg): {
                "minutes": None if minutes == sncf_change_times.FORBIDDEN else minutes,
                "by": sncf_change_times.PUBLISHER,
            }
            for leg, minutes in sncf_change_times.minimums_of(journey, times).items()
        }
        if changes:
            found[journey.id] = changes
    return found


def _instant_json(timing: CanonicalTiming | None) -> str | None:
    """A time as the journey JSON writes it (UTC, `…Z`)."""
    return timing.model_dump(mode="json")["timetabled"] if timing is not None else None


def _reference_json(reference: dict[str, Any]) -> dict[str, Any]:
    """A reference engine's answer with its journeys as JSON."""
    return {**reference, "trips": [_journey_json(j) for j in reference.get("trips") or []]}


def _origin_flag(found_in: list[str], all_fanout: list[str]) -> str:
    """ALL / NAP_ONLY / MERITS_ONLY / <session>_ONLY / SUBSET."""
    s = set(found_in)
    if s == set(all_fanout):
        return "ALL"
    if len(s) == 1:
        return f"{next(iter(s)).upper()}_ONLY"
    return "SUBSET"


def _boarding_ts(trip: CanonicalJourney) -> float | None:
    """The trip's BOARDING instant as an epoch float, or None.

    Prefers `first_transit_leg_departure_utc` — the repo's canonical
    "when did this itinerary actually board" field, computed on a
    consistent UTC basis by every engine client (see
    `trip_normalize.first_transit_leg_departure_utc`). Falls back to the
    itinerary-level `departure_at` only when no transit leg exists (a
    walk-only itinerary), since `departure_at` is the START of the whole
    trip — usually a walk leg — and comparing one engine's walk start
    against another's would shift the boundary by the access-walk length.
    """
    boarding = trip.first_boarding or trip.departure
    return boarding.timetabled.timestamp() if boarding is not None else None


def _truncate_hafas_to_viator_window(
    hafas_reference: dict[str, Any] | None, viator_trips: list[dict[str, Any]]
) -> None:  # viator_trips: the merged slots, each with its `best` CanonicalJourney
    """Mutate `hafas_reference['trips']` in place, dropping any ÖBB trip
    boarding after VIATOR's own latest boarding.

    v0.1.45 — `hafas_client.fetch_plan_paginated` targets a FIXED window
    (`OTP_SEARCH_WINDOW_SECONDS`) chosen before VIATOR's own fanout even
    starts (the two run concurrently — see `_query_hafas_reference`).
    If ÖBB's pagination overshoots VIATOR's ACTUAL result span (VIATOR
    returned fewer/earlier trips than the configured window would
    suggest, e.g. MOTIS ran dry after 3 sessions), the side-by-side
    comparison would show ÖBB with MORE coverage in a time range VIATOR
    was never even displayed for — the mirror image of the original
    "ÖBB looks artificially worse" complaint this pagination fixes, and
    just as misleading. Clips to what VIATOR's fanout actually
    returned, not what it was merely configured to search for.

    Compares BOARDING times (`_boarding_ts`) on both sides, not the
    walk-inclusive `departure_at`: the two engines produce different
    access walks for the same physical train, so a `departure_at`
    boundary would clip ÖBB trips VIATOR did in fact cover (or keep
    ones it didn't) by however many minutes the walks differ.
    """
    if not hafas_reference or not viator_trips:
        return
    latest_viator_ts = _latest_boarding_ts(t["best"] for t in viator_trips if t.get("best"))
    if latest_viator_ts is None:
        return
    trips = hafas_reference.get("trips") or []
    # An unparseable ÖBB boarding time is KEPT: silently hiding a
    # malformed-but-real result is a worse failure mode than one extra card.
    kept = [t for t in trips if (ts := _boarding_ts(t)) is None or ts <= latest_viator_ts]
    if len(kept) != len(trips):
        hafas_reference["trips"] = kept
        hafas_reference["trimmed_to_viator_window"] = True


def _latest_boarding_ts(trips: Iterable[CanonicalJourney]) -> float | None:
    """Max `_boarding_ts` across `trips`, or None if none are parseable."""
    stamps = [ts for t in trips if (ts := _boarding_ts(t)) is not None]
    return max(stamps) if stamps else None


# ────────────────────── P2 MOTIS — engine filter helpers ──────────────────────
#
# Extracted as pure helpers (rather than inline in the route) so they're
# unit-testable without spinning up the full FastAPI + Postgres + auth
# stack. The actual SQL execution stays in the route — the helpers cover
# the validation and SQL-builder shape, which is where Phase-2 review focus
# lives.


def _validate_engine_filter(engine: str | None) -> None:
    """Raise HTTPException(400) when `engine` is set but not a known
    SessionEngine value. None = no filter (legacy behaviour) — never raises.

    Validated here (rather than as a Pydantic constraint) so unknown values
    surface as a 400 with a human-readable message rather than as a 422
    with Pydantic's validator-noise envelope.
    """
    from ..models.sessions import SessionEngine

    if engine is not None and engine not in {e.value for e in SessionEngine}:
        valid = sorted(e.value for e in SessionEngine)
        raise HTTPException(400, f"Invalid engine {engine!r}. Must be one of {valid}")


def _no_serving_sessions_message(engine: str | None) -> str:
    """409 message body. Differentiates the no-sessions-at-all case from the
    no-sessions-with-this-engine case so operators can spot which filter
    they need to relax."""
    if engine is None:
        return "No serving sessions are enabled for fanout"
    return f"No serving fanout-enabled sessions with engine={engine!r}"


_NO_CHOSEN_SESSION = "None of the chosen sessions is serving and enabled for fanout"


def _select_fanout_sessions(
    db: DbSession, engine: str | None, session_ids: list[str] | None = None
) -> list[SessionRow]:
    """Resolve the serving + fanout-enabled session list, optionally
    restricted by engine and to the sessions the operator chose. Pulled out
    of the route so the SQL shape is obvious from one place — but kept thin
    (no caching, no extra joins) so the route's flow stays linear."""
    stmt = (
        select(SessionRow)
        .where(SessionRow.state == SessionState.SERVING.value)
        .where(SessionRow.include_in_fanout.is_(True))
    )
    if engine is not None:
        stmt = stmt.where(SessionRow.engine == engine)
    if session_ids is not None:
        stmt = stmt.where(SessionRow.id.in_(session_ids))
    return list(db.execute(stmt).scalars().all())


# ────────────────────────── routes ──────────────────────────


@router.post(
    "/fanout",
    summary="Run a search across every fanout-enabled session",
    responses={
        # P2 MOTIS — declared so SonarPython S8415 is satisfied at the
        # decorator level (rule asks for OpenAPI doc on every status code
        # the handler may raise).
        400: {"description": "Invalid engine filter value."},
        409: {"description": "No serving fanout-enabled sessions matched the query."},
    },
)
async def fanout(
    body: FanoutBody,
    request: Request,
    db: Annotated[DbSession, Depends(get_db)],
    user: Annotated[CurrentUser, Depends(require_logged_in)],
) -> dict[str, Any]:
    """#397 — every database step (the sessions, the search row, the
    executions and their trip signatures, the commit) runs in the thread
    pool, one after the other on the request's session; the event loop only
    awaits the engines."""
    cfg, sessions = await db_step(_fanout_sessions, db, body.engine, body.session_ids)

    when_kind, when = _resolve_when(body)
    overall_start = time.monotonic()
    ip = client_ip(request)

    try:
        async with concurrency.semaphores.journey.acquire_or_fail():
            search = await db_step(_begin_search, db, body, user.id, ip, "fanout", when_kind, when)
            timeout_ms = int(cfg["FANOUT_TIMEOUT_MS"])
            num_itineraries = int(cfg["OTP_NUM_ITINERARIES"])
            search_window_seconds = int(cfg["OTP_SEARCH_WINDOW_SECONDS"])
            extra_change_minutes = int(cfg["MOTIS_EXTRA_CHANGE_MINUTES"])

            ojp_task, hafas_task = _start_reference_tasks(cfg, body, when)
            results = await asyncio.gather(
                *[
                    _query_session(
                        db,
                        s,
                        body,
                        timeout_ms,
                        num_itineraries=num_itineraries,
                        search_window_seconds=search_window_seconds,
                        # Several sessions: a stopped on-demand engine stays stopped
                        # (each search would otherwise stop one to start the next).
                        start_engine=len(sessions) == 1,
                        engine_wait_s=float(cfg["ENGINE_ON_DEMAND_WAIT_S"]),
                        extra_change_minutes=extra_change_minutes,
                    )
                    for s in sessions
                ]
            )
            # Neither `_query_ojp_reference` nor `_query_hafas_reference`
            # raises — both convert errors into status fields — so safe
            # to await bare without exception handling here.
            ojp_reference = await ojp_task if ojp_task is not None else None
            hafas_reference = await hafas_task if hafas_task is not None else None
    except concurrency.ConcurrencyExceeded as exc:
        raise HTTPException(503, str(exc), headers={"Retry-After": "5"}) from exc

    sids_in_fanout = [s.id for s in sessions]
    federate = bool(body.from_.uic and body.to.uic)
    recorded = await db_step(
        _record_fanout, db, search, sessions, results, cfg, overall_start=overall_start
    )
    status = recorded.status

    slots = list(recorded.by_signature.values())
    merged_trips = [
        {
            **slot,
            "origin_flag": _origin_flag(slot["found_in_sessions"], sids_in_fanout),
            # The page folds these away; they stay in the answer and in the comparisons.
            "outclassed": outclassed,
        }
        for slot, outclassed in zip(
            slots, outclassed_slots([slot["_journeys"] for slot in slots]), strict=True
        )
    ]

    # v0.1.45 — clip ÖBB HAFAS's paginated results down to VIATOR's own
    # actual result window (not merely its configured search window —
    # see _truncate_hafas_to_viator_window's docstring). Must run AFTER
    # merged_trips is final; hafas_reference was fetched concurrently
    # with the fanout above and can't know VIATOR's actual span until now.
    _truncate_hafas_to_viator_window(hafas_reference, merged_trips)

    # v0.1.41 — federated fallback (hub-and-spoke). When no single session
    # returned an end-to-end itinerary, try stitching a domestic leg onto the
    # cross-border spine at a data-derived hub (a stop both sessions serve).
    # Only when the form sent UIC endpoints — the planner queries stations by
    # UIC. Best-effort: a failure here never 500s the whole search.
    # See docs/federated-planner-design.md.
    federated_trips: list[CanonicalJourney] = []
    if not merged_trips and federate:
        federated_trips = await _federated_fallback(
            db, body, when, sessions, timeout_ms, extra_change_minutes
        )
        if federated_trips and status != "error":
            status = "ok"

    # #304 — VIATOR's journeys against each reference that answered, and OTP's against
    # MOTIS's when both engines answered, by the matching engine. OJP's per-card tags and its
    # one-line strip keep their shapes (v0.1.36's Phase 2); ÖBB's paired grid and the
    # OTP-vs-MOTIS grid read the pairs (`comparisons.hafas`, `comparisons.engines`): the page
    # no longer pairs anything itself.
    comparisons = await _compare_journeys(
        db,
        cfg,
        sessions,
        merged_trips,
        {"ojp": ojp_reference, "hafas": hafas_reference},
        _engine_sides(merged_trips, recorded.executions),
    )
    comparison_summary = _tag_ojp_comparison(merged_trips, ojp_reference, comparisons.get("ojp"))

    response: dict[str, Any] = {
        "search_id": str(recorded.search_id),
        "status": status,
        "trips": [_slot_json(slot) for slot in merged_trips],
        "executions": recorded.executions,
    }
    # Present only when the operator opted into the OJP comparison and the
    # feature is configured — the journey UI renders it as a separate
    # "Reference (Swiss OJP)" panel. Never merged into `trips`/`executions`
    # and never persisted (Phase 1 — live display only).
    if ojp_reference is not None:
        response["ojp_reference"] = _reference_json(ojp_reference)
    # Same shape, separate panel — ÖBB HAFAS as a second comparison
    # engine alongside OJP. Operators can toggle either or both per
    # search; the UI renders one panel per reference.
    if hafas_reference is not None:
        response["hafas_reference"] = _reference_json(hafas_reference)
    if comparison_summary is not None:
        response["comparison_summary"] = comparison_summary
    # #304 — per comparison (each reference that answered, `engines`): the engine's pairs,
    # the journeys on one side only and the sentences of why.
    if comparisons:
        response["comparisons"] = {
            key: _comparison_json(found, *_COMPARISON_SIDES[key])
            for key, found in comparisons.items()
        }
    # Stitched cross-session itineraries (hub-and-spoke fallback). Rendered as a
    # separate "Federated (via hub)" group in the journey UI — never merged into
    # `trips`, since each spans 2+ sessions and a hub.
    if federated_trips:
        response["federated_trips"] = [_journey_json(j) for j in federated_trips]
    change_minimums = await asyncio.to_thread(
        _change_minimums, sids_in_fanout, [slot["best"] for slot in merged_trips] + federated_trips
    )
    if change_minimums:
        response["change_minimums"] = change_minimums
    return response


# ───────────── #397 — the routes' database steps, run in the thread pool ─────────────
#
# `fanout` and `plan` stay `async def` (they await the engines) but make no
# database call on the event loop: each blocking step below is one
# `db_step` call on the request's session (app/db_steps.py), never two at once.


def _start_reference_tasks(
    cfg: dict[str, Any], body: FanoutBody, when: datetime
) -> tuple[asyncio.Task[dict[str, Any]] | None, asyncio.Task[dict[str, Any]] | None]:
    """The reference comparisons a fanout runs beside its sessions, as tasks
    (awaited after the sessions): (OJP, ÖBB HAFAS), None for one not asked."""
    # v0.1.35 — optional external OJP reference comparison. Kicked
    # off as a task so it runs concurrently with the OTP session
    # calls; awaited after. Only when the operator opted in AND
    # the platform has the feature enabled with a token set.
    ojp_task: asyncio.Task[dict[str, Any]] | None = None
    if body.compare_ojp and cfg.get("OJP_COMPARISON_ENABLED") and cfg.get("OJP_API_TOKEN"):
        ojp_task = asyncio.create_task(_query_ojp_reference(cfg, body, when))

    # Sibling — ÖBB HAFAS comparison. Same concurrent-task model
    # as OJP. No API-token gate (HAFAS credentials embedded in
    # external_verify are public), so only the per-search opt-in
    # + the platform-level enabled flag govern whether it runs.
    hafas_task: asyncio.Task[dict[str, Any]] | None = None
    if body.compare_hafas and cfg.get("HAFAS_COMPARISON_ENABLED"):
        hafas_task = asyncio.create_task(_query_hafas_reference(cfg, body, when))
    return ojp_task, hafas_task


async def _federated_fallback(
    db: DbSession,
    body: FanoutBody,
    when: datetime,
    sessions: list[SessionRow],
    timeout_ms: int,
    extra_change_minutes: int,
) -> list[CanonicalJourney]:
    """The federated planner's stitched journeys; `[]` when it fails (logged,
    never a 500)."""
    import logging

    from ..journey import federated_planner

    try:
        # `_record_fanout`'s commit expired the session rows: loaded again in
        # the thread pool, never lazily on the event loop, and inside the try
        # (a session deleted since the commit gives `[]`, not a 500).
        await db_step(_reload_sessions, db, sessions)
        return await federated_planner.plan_federated(
            db,
            origin_uic=body.from_.uic,
            dest_uic=body.to.uic,
            when=when,
            sessions=list(sessions),
            timeout_ms=timeout_ms,
            session_timezone_for={s.id: _session_timezone(s) for s in sessions},
            origin_position=(body.from_.lat, body.from_.lon),
            dest_position=(body.to.lat, body.to.lon),
            extra_change_minutes=extra_change_minutes,
        )
    except Exception:
        logging.getLogger(__name__).exception("federated planner failed (non-fatal)")
        return []


def _reload_sessions(db: DbSession, sessions: list[SessionRow]) -> None:
    """Load the session rows again (a commit expired them)."""
    for session in sessions:
        db.refresh(session)


# Why an engine gave no journeys, when VIATOR can say it: the date is outside its
# timetable, or the engine (started on demand) did not answer.
_Refusal = timetable_window.OutsideTimetable | engine_demand.NotReady

# (status, raw engine answer, canonical journeys, response ms, the refusal)
_QueryResult = tuple[str, dict[str, Any], list[CanonicalJourney], int, _Refusal | None]


def _fanout_sessions(
    db: DbSession, engine: str | None, session_ids: list[str] | None = None
) -> tuple[dict[str, Any], list[SessionRow]]:
    """The platform config and the sessions to fan out to; 400 for an unknown
    engine, 409 when no session matches."""
    cfg = config_service.get_all(db)
    _validate_engine_filter(engine)
    sessions = _select_fanout_sessions(db, engine, session_ids)
    if not sessions:
        raise HTTPException(
            409,
            _no_serving_sessions_message(engine) if session_ids is None else _NO_CHOSEN_SESSION,
        )
    return cfg, sessions


def _begin_search(
    db: DbSession,
    body: FanoutBody,
    user_id: uuid.UUID | None,
    ip: str | None,
    endpoint: str,
    when_kind: str,
    when: datetime,
) -> JourneySearch:
    """The pending journey_searches row of a fanout or a plan."""
    return recorder.begin_search(
        db,
        user_id=user_id,
        ip=ip,
        endpoint=endpoint,
        origin_lat=body.from_.lat,
        origin_lon=body.from_.lon,
        origin_label=body.from_.label,
        dest_lat=body.to.lat,
        dest_lon=body.to.lon,
        dest_label=body.to.label,
        requested_time_kind=when_kind,
        requested_time=when,
        modes=",".join(body.modes),
    )


@dataclass(frozen=True)
class _RecordedFanout:
    search_id: uuid.UUID
    status: str
    by_signature: dict[str, dict[str, Any]]
    executions: list[dict[str, Any]]


def _record_fanout(
    db: DbSession,
    search: JourneySearch,
    sessions: list[SessionRow],
    results: list[_QueryResult],
    cfg: dict[str, Any],
    *,
    overall_start: float,
) -> _RecordedFanout:
    """Record each session's execution (with its trips' signatures), merge
    the trips by signature, finish the search and commit."""
    by_signature: dict[str, dict[str, Any]] = {}
    executions_summary: list[dict[str, Any]] = []
    statuses: list[str] = []

    for session, result in zip(sessions, results, strict=True):
        statuses.append(result[0])
        executions_summary.append(_record_session_execution(db, search, session, result, cfg))
        _merge_by_signature(db, by_signature, session.id, result[2])

    overall_ms = int((time.monotonic() - overall_start) * 1000)
    status = _fanout_status(statuses, bool(by_signature))
    recorder.finish_search(
        db,
        search,
        total_response_ms=overall_ms,
        total_trips_unique=len(by_signature),
        status=status,
    )
    search_id = search.id
    db.commit()
    return _RecordedFanout(search_id, status, by_signature, executions_summary)


def _record_session_execution(
    db: DbSession,
    search: JourneySearch,
    session: SessionRow,
    result: _QueryResult,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """One session's execution row (and its trips), and its summary for the
    response."""
    status, raw, trips, response_ms, refusal = result
    snap = _current_snapshot(db, session.id)
    # Note: a missing graph_snapshots row is NOT an error — it just
    # means the worker hasn't written a snapshot record yet (Phase-3
    # wiring). The OTP query itself succeeded. Pre-this-fix we forced
    # status="error" whenever snap was None, which made every search
    # render "(error)" in the journey UI even when the itineraries
    # were perfect. Now we just leave snapshot_id NULL on the
    # execution row and trust `status` from `_query_session`.
    exe = recorder.record_execution(
        db,
        search_id=search.id,
        session_id=session.id,
        graph_snapshot_id=snap.id if snap else None,
        status=status,
        response_ms=response_ms,
        raw_response=raw if cfg.get("STORE_RAW_RESPONSE", True) else None,
        error_message=refusal.detail() if refusal else None,
        journeys=trips,
    )
    summary: dict[str, Any] = {
        "session_id": session.id,
        # P2 MOTIS — engine surfaced so the journey UI can switch
        # into the OTP-vs-MOTIS comparison view when both engines
        # actually participated in the fanout (rather than guessing
        # from session id naming conventions).
        "engine": getattr(session, "engine", "otp") or "otp",
        "graph_snapshot_id": (str(exe.graph_snapshot_id) if exe.graph_snapshot_id else None),
        "status": status,
        "num_itineraries": exe.num_itineraries,
        "response_ms": response_ms,
    }
    summary.update(_refusal_fields(refusal))
    return summary


def _merge_by_signature(
    db: DbSession,
    by_signature: dict[str, dict[str, Any]],
    session_id: str,
    journeys: list[CanonicalJourney],
) -> None:
    """Merge one session's journeys by signature for the response payload: the signature
    keeps its rules (on the journey's legs as today's dicts), `best` is the shortest
    journey of the slot. A session that gives the slot two journeys (same stops, minutes
    and lines) is listed once, with the shorter."""
    from ..journey.signature import trip_signature

    for journey in journeys:
        sig = trip_signature(db, session_id=session_id, legs=to_trip_dict(journey)["legs"])
        slot = by_signature.setdefault(
            sig,
            {
                "signature": sig,
                "found_in_sessions": [],
                "by_session": {},
                "best": journey,
                # Each session's journey of the slot, for the OTP-vs-MOTIS comparison
                # (`_engine_sides`); never sent (`_slot_json`).
                "_journeys": {},
            },
        )
        kept = slot["_journeys"].get(session_id)
        if kept is None:
            slot["found_in_sessions"].append(session_id)
        if kept is None or journey.duration_seconds < kept.duration_seconds:
            slot["_journeys"][session_id] = journey
            slot["by_session"][session_id] = {
                "duration_seconds": journey.duration_seconds,
                "departure_at": _instant_json(journey.departure),
                "arrival_at": _instant_json(journey.arrival),
            }
        if journey.duration_seconds < slot["best"].duration_seconds:
            slot["best"] = journey


def _fanout_status(statuses: list[str], any_trip: bool) -> str:
    """The search's status from its executions': partial, ok, no_route or error."""
    any_ok = "ok" in statuses
    any_error = any(status != "ok" for status in statuses)
    if any_ok and any_error:
        return "partial"
    if any_ok or any_trip:
        return "ok"
    if not any_error:
        return "no_route"
    return "error"


def _plan_session(db: DbSession, session_id: str) -> tuple[SessionRow, dict[str, Any]]:
    """The serving session of a plan (404 otherwise) and the platform config."""
    s = db.get(SessionRow, session_id)
    if s is None or s.state != SessionState.SERVING.value:
        raise HTTPException(404, f"No serving session {session_id!r}")
    return s, config_service.get_all(db)


def _record_plan(
    db: DbSession,
    search: JourneySearch,
    s: SessionRow,
    result: _QueryResult,
    cfg: dict[str, Any],
) -> uuid.UUID:
    """Record a plan's execution, finish its search and commit; the search id."""
    status, raw, trips, response_ms, refusal = result
    snap = _current_snapshot(db, s.id)
    # Same as the fanout path — missing graph_snapshots row isn't an error,
    # just deferred Phase-3 wiring. Don't poison status with "error" here.
    recorder.record_execution(
        db,
        search_id=search.id,
        session_id=s.id,
        graph_snapshot_id=snap.id if snap else None,
        status=status,
        response_ms=response_ms,
        raw_response=raw if cfg.get("STORE_RAW_RESPONSE", True) else None,
        error_message=refusal.detail() if refusal else None,
        journeys=trips,
    )
    recorder.finish_search(
        db,
        search,
        total_response_ms=response_ms,
        total_trips_unique=len(trips),
        status=status,
    )
    search_id = search.id
    db.commit()
    return search_id


@router.post("/plan", summary="Plan against a single explicit session")
async def plan(
    body: PlanBody,
    request: Request,
    db: Annotated[DbSession, Depends(get_db)],
    user: Annotated[CurrentUser, Depends(require_logged_in)],
) -> dict[str, Any]:
    """#397 — the database steps run in the thread pool (see `fanout`)."""
    s, cfg = await db_step(_plan_session, db, body.session_id)
    when_kind, when = _resolve_when(body)
    ip = client_ip(request)

    try:
        async with concurrency.semaphores.journey.acquire_or_fail():
            search = await db_step(_begin_search, db, body, user.id, ip, "plan", when_kind, when)
            result = await _query_session(
                db,
                s,
                body,
                int(cfg["JOURNEY_TIMEOUT_MS"]),
                num_itineraries=int(cfg["OTP_NUM_ITINERARIES"]),
                search_window_seconds=int(cfg["OTP_SEARCH_WINDOW_SECONDS"]),
                engine_wait_s=float(cfg["ENGINE_ON_DEMAND_WAIT_S"]),
                extra_change_minutes=int(cfg["MOTIS_EXTRA_CHANGE_MINUTES"]),
            )
    except concurrency.ConcurrencyExceeded as exc:
        raise HTTPException(503, str(exc), headers={"Retry-After": "5"}) from exc

    search_id = await db_step(_record_plan, db, search, s, result, cfg)
    status, _raw, trips, _response_ms, refusal = result
    return {
        "search_id": str(search_id),
        "status": status,
        "trips": [_journey_json(journey) for journey in trips],
        **_refusal_fields(refusal),
    }


@router.get("/searches/{search_id}")
def get_search(
    search_id: uuid.UUID,
    db: Annotated[DbSession, Depends(get_db)],
    user: Annotated[CurrentUser, Depends(require_logged_in)],
) -> dict[str, Any]:
    from ..models import JourneySearch, JourneySearchExecution, JourneyTrip

    s = db.get(JourneySearch, search_id)
    if s is None:
        raise HTTPException(404, "Search not found")
    if user.role != "platform_admin" and s.user_id != user.id:
        raise HTTPException(403, "Not your search")

    execs = (
        db.execute(select(JourneySearchExecution).where(JourneySearchExecution.search_id == s.id))
        .scalars()
        .all()
    )
    out: dict[str, Any] = {
        "id": str(s.id),
        "endpoint": s.endpoint,
        "status": s.status,
        "executions": [],
    }
    for exe in execs:
        trips = (
            db.execute(
                select(JourneyTrip)
                .where(JourneyTrip.execution_id == exe.id)
                .order_by(JourneyTrip.rank_in_response)
            )
            .scalars()
            .all()
        )
        out["executions"].append(
            {
                "session_id": exe.session_id,
                "status": exe.status,
                "num_itineraries": exe.num_itineraries,
                "response_ms": exe.response_ms,
                "trips": [
                    {
                        "signature": t.trip_signature,
                        "duration_seconds": t.duration_seconds,
                        "num_transfers": t.num_transfers,
                        "departure_at": t.departure_at.isoformat(),
                        "arrival_at": t.arrival_at.isoformat(),
                        "modes": t.modes,
                        "journey": t.journey,
                    }
                    for t in trips
                ],
            }
        )
    return out


# Note: previously this module had `_placeholder_snapshot_id()` returning the
# all-zero UUID for sessions without a recorded snapshot. That was a known
# FK-violation footgun (the all-zero UUID isn't in graph_snapshots → every
# fanout call against a freshly-built session crashed with IntegrityError).
# Removed in favour of `graph_snapshot_id=None` on the model, with the
# corresponding alembic migration `20260429_0700_exec_snap_nullable`. The
# proper fix — having the worker write a graph_snapshots row after every
# successful build — remains a Phase-3 milestone.
