"""Federated planner — stitch a domestic leg onto the cross-border spine.

Phase 1 (hub-and-spoke, single transfer): when **no single serving session**
can route an origin→destination, find a session that serves the origin and a
session that serves the destination which **share a connection hub** — the UIC
intersection of their served stops, *derived from the feeds, not curated* — then
route origin→hub in one session and hub→destination in the other, time-
coordinated across the transfer, and stitch the two legs into one itinerary.

For **Paris → Fribourg** the origin-session is `nap-eu-corridors` (it serves
Paris and routes the international middle in-graph) and the destination-session
is `nap-ch-rail`; their shared hubs are the Swiss gateways (Basel, Bern, …) —
exactly the corridors-as-spine model in docs/federated-planner-design.md.

This is a **fallback**: `fanout()` calls it only when every session failed to
return an end-to-end itinerary, so through-trains and single-session results
always win and the common path stays fast.

The pure helpers (`served_uics`, `connection_hubs`, `rank_hubs`, `assemble_stitch`,
`earliest_next_departure`, `dedup_and_rank`) carry the logic and are unit-tested;
`plan_federated` is the async orchestration that drives per-session OTP queries.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from ..db_steps import db_step
from ..logging_config import one_line
from ..metrics import FEDERATED_PLANNER_TRIES_TOTAL
from .canonical import CanonicalJourney, CanonicalLeg, JourneySource
from .canonical.canonical_transfer import mark_transfers
from .canonical_adapters.trip_dict import to_trip_dict
from .signature import _uic_from_stop_id, transit_fingerprint

if TYPE_CHECKING:
    from sqlalchemy.orm import Session as DbSession

    from ..models import Session as SessionRow

log = logging.getLogger(__name__)

# Phase-1 knobs. Flat minimum connection time (rail↔rail, same station); per-hub
# MCT comes later from the enrichment layer. The fan-out bounds cap how many OTP
# calls one federated query can make (hubs x leg-1 options).
DEFAULT_MCT_SECONDS = 600  # 10 min
MAX_HUBS = 8  # per session pair; hubs are proximity-ranked first (see rank_hubs)
MAX_LEG1_OPTIONS = 3
MAX_RESULTS = 5
# A change is "worth" this much ride time when ranking: a clean 1-change journey
# should beat a 3-change slog that merely arrives a few minutes earlier.
TRANSFER_PENALTY_SECONDS = 1200  # 20 min
# Two junctions (origin session -> a session in between -> destination session),
# tried only when the two end sessions share no station. Each junction keeps its
# best hubs and each leg its first answer, so one route costs at most
# MAX_VIA_HUBS * (1 + 2 * MAX_VIA_HUBS) engine calls: 10 with these values.
MAX_VIA_HUBS = 2
MAX_VIA_ROUTES = 3


# ───────────────────────────── pure helpers ────────────────────────────────
def served_uics(stops: list[tuple[str | None, float | None, float | None]]) -> set[str]:
    """UIC codes a session serves, parsed from its GTFS `(stop_id, lat, lon)` rows.

    Rail feeds key stops by UIC (SBB 7-digit, SNCF 8-digit, …); `_uic_from_stop_id`
    extracts the canonical 7-digit code. Stops with no parseable UIC are skipped —
    they can't be a cross-feed hub anyway (a hub must be the *same* station in two
    feeds, which only the UIC identifies).
    """
    out: set[str] = set()
    for stop_id, _lat, _lon in stops:
        uic = _uic_from_stop_id(stop_id)
        if uic:
            out.add(uic)
    return out


# A position this close to 0,0 is an unset field, not a station (about 1 m).
_UNSET_DEGREES = 1e-5


def served_positions(
    stops: list[tuple[str | None, float | None, float | None]],
) -> dict[str, tuple[float, float]]:
    """The position of each UIC-keyed stop of `(stop_id, lat, lon)` rows that
    has one: the first usable position seen for a code. A row without a
    parseable UIC, or whose position is missing, not finite, out of range or
    the 0,0 of an unset field, gives nothing."""
    out: dict[str, tuple[float, float]] = {}
    for stop_id, lat, lon in stops:
        uic = _uic_from_stop_id(stop_id)
        if not uic or uic in out or lat is None or lon is None:
            continue
        if not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        if abs(lat) < _UNSET_DEGREES and abs(lon) < _UNSET_DEGREES:
            continue
        out[uic] = (lat, lon)
    return out


def connection_hubs(served_a: set[str], served_b: set[str]) -> set[str]:
    """The connection hubs between two sessions = the stations both serve (UIC)."""
    return served_a & served_b


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon points, in kilometres."""
    radius_km = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radius_km * math.asin(math.sqrt(a))


def _uic_country(uic: str) -> str:
    """The country part of a UIC code: its first two characters (fewer if
    the code is shorter, so a 1-character code matches only itself)."""
    return uic[:2]


def rank_hubs(
    hub_uics: set[str],
    coords: dict[str, tuple[float, float]],
    origin_uic: str,
    dest_uic: str,
) -> list[str]:
    """Order candidate hubs: destination-country hubs first, then by detour.

    Two signals, in priority order:

    1. **Destination country first.** The spoke (the destination session's
       hub->dest leg) is only dense *inside the destination country*. Cutting at
       an origin- or third-country border station forces that network to claw
       back across the border on sparse regional lines — which made
       Paris->Fribourg stitch via Besancon (FR) over 12 regional legs instead of
       via a Swiss gateway. A UIC's first two digits encode its country.
    2. **Detour cost** within each tier: great-circle (origin->hub) + (hub->dest)
       in km. A hub on the direct line scores near the direct distance, an
       off-route one scores far more. Tie-broken by UIC for determinism.

    A hub with no resolved coordinates is dropped (it can be neither scored nor
    routed). If no hub is in the destination country, every hub lands in tier 2
    and this degrades to pure proximity ranking. (Both signals replace the
    original lexicographic-by-UIC order, which dropped Swiss `85...` gateways
    behind every lower-numbered code.)
    """
    origin = coords.get(origin_uic)
    dest = coords.get(dest_uic)
    if origin is None or dest is None:
        return []
    dest_country = _uic_country(dest_uic)
    scored: list[tuple[int, float, str]] = []
    for uic in hub_uics:
        hub = coords.get(uic)
        if hub is None:
            continue
        outside_dest_country = 0 if _uic_country(uic) == dest_country else 1
        detour = _haversine_km(*origin, *hub) + _haversine_km(*hub, *dest)
        scored.append((outside_dest_country, detour, uic))
    scored.sort()  # (tier, detour, uic) — tier first, then proximity, then uic
    return [uic for _tier, _detour, uic in scored]


def earliest_next_departure(
    prev_arrival: datetime, mct_seconds: int = DEFAULT_MCT_SECONDS
) -> datetime:
    """When the onward leg may earliest depart: previous arrival + MCT, in UTC."""
    return prev_arrival.astimezone(UTC) + timedelta(seconds=mct_seconds)


def _join_legs_dropping_hub_walks(pieces: list[CanonicalJourney]) -> list[CanonicalLeg]:
    """Concatenate the pieces' legs, dropping the phantom walks at each stitch boundary.

    Each non-final piece's trailing walk (egress to the hub) and each non-first piece's
    leading walk (access from the hub) are the two halves of a single platform change —
    real inside OTP's per-leg search, but doubled and mislabelled ("-> Destination" /
    "Origin ->") once stitched, since each leg treats the hub as its own endpoint. The
    genuine origin-access and destination-egress walks (first piece's first leg, last
    piece's last leg) are kept. The hub change itself still counts as one transfer (see
    assemble_stitch).
    """
    last_index = len(pieces) - 1
    joined: list[CanonicalLeg] = []
    for i, piece in enumerate(pieces):
        legs = list(piece.legs)
        if i > 0 and legs and not legs[0].is_timed:
            legs = legs[1:]
        if i < last_index and legs and not legs[-1].is_timed:
            legs = legs[:-1]
        joined.extend(legs)
    return mark_transfers(joined)


def _changes(journey: CanonicalJourney) -> int:
    """The changes of one journey: the source's own count when it gave one."""
    if journey.source_transfer_count is not None:
        return journey.source_transfer_count
    return journey.transfer_count


def assemble_stitch(
    pieces: list[CanonicalJourney],
    *,
    via_hubs: list[str],
    session_ids: list[str],
) -> CanonicalJourney:
    """Join a chain of per-leg journeys into one stitched journey.

    Total duration is wall-clock (last arrival minus first departure, so transfer wait is
    counted); changes = the sum within each piece plus one per stitch. The phantom
    egress/access walks at each hub are dropped (see `_join_legs_dropping_hub_walks`) so the
    change reads as one platform change. The journey's source says where it comes from:
    the sessions it was stitched from and the hubs it goes through.
    """
    first, last = pieces[0], pieces[-1]
    duration = sum(piece.duration_seconds for piece in pieces)
    if first.departure is not None and last.arrival is not None:
        duration = int((last.arrival.timetabled - first.departure.timetabled).total_seconds())
    engines = {piece.source.engine for piece in pieces}
    return CanonicalJourney(
        id="federated:" + "/".join(via_hubs) + ":" + "+".join(piece.id for piece in pieces),
        source=JourneySource(
            provider=first.source.provider,
            role="viator",
            engine=first.source.engine if len(engines) == 1 else None,
            adapter_version=first.source.adapter_version,
            stitched_from_sessions=list(session_ids),
            via_hubs=list(via_hubs),
        ),
        legs=_join_legs_dropping_hub_walks(pieces),
        departure=first.departure,
        arrival=last.arrival,
        duration_seconds=max(0, duration),
        source_transfer_count=sum(_changes(piece) for piece in pieces) + len(pieces) - 1,
    )


def _arrival_text(journey: CanonicalJourney) -> str:
    return journey.arrival.timetabled.isoformat() if journey.arrival is not None else ""


def _rank_key(stitch: CanonicalJourney) -> tuple[int, str]:
    """Sort key: generalized time (ride seconds + a penalty per change), then
    earliest arrival as the tie-break. A clean 1-change journey thus outranks a
    transfer-heavy one that merely arrives a little earlier."""
    generalized = stitch.duration_seconds + TRANSFER_PENALTY_SECONDS * _changes(stitch)
    return (generalized, _arrival_text(stitch))


def journey_transit_fingerprint(journey: CanonicalJourney) -> str:
    """`transit_fingerprint` of a journey's legs as today's dicts: the key the fanout
    and the stitches have been deduplicated by since before #303 (its successor,
    `JourneyFingerprint`, is #304's to switch to)."""
    return transit_fingerprint(to_trip_dict(journey)["legs"])


def dedup_and_rank(
    stitches: list[CanonicalJourney],
    *,
    existing_fingerprints: set[str] | None = None,
    limit: int = MAX_RESULTS,
) -> list[CanonicalJourney]:
    """Rank stitched journeys by generalized time (ride time plus a fixed penalty per
    change, so a clean journey beats a transfer-heavy one that merely arrives a touch
    earlier), then drop any that duplicate each other or a journey a session already
    returned (by `transit_fingerprint`)."""
    seen = set(existing_fingerprints or set())
    out: list[CanonicalJourney] = []
    for stitch in sorted(stitches, key=_rank_key):
        fp = journey_transit_fingerprint(stitch)
        if fp and fp in seen:
            continue
        if fp:
            seen.add(fp)
        out.append(stitch)
        if len(out) >= limit:
            break
    return out


# ───────────────────────── IO: served-stop sets ────────────────────────────
# Cache a session's served-UIC set so repeated federated queries don't re-parse
# the GTFS. Keyed by session id; invalidated on a fresh promote (the worker
# rewrites the inbox) — for the demonstrator a process-lifetime cache is fine.
_SERVED_UICS_CACHE: dict[str, set[str]] = {}


def _read_stop_ids(gtfs_dir: Path) -> list[str]:
    """Every `stop_id` across the GTFS zips in a directory (best-effort).

    Stdlib only — kept here rather than importing the admin API (which pulls
    the DB layer) so this module stays light and unit-testable.
    """
    import csv
    import io
    import zipfile

    out: list[str] = []
    if not gtfs_dir.exists():
        return out
    for zip_path in sorted(gtfs_dir.glob("*.zip")):
        try:
            with zipfile.ZipFile(zip_path) as zf, zf.open("stops.txt") as fh:
                for row in csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig")):
                    sid = row.get("stop_id")
                    if sid:
                        out.append(sid)
        except (KeyError, zipfile.BadZipFile, OSError, UnicodeDecodeError):
            continue
    return out


# A stop extract (app/station_extract.py) lists the rail stations of one feed,
# GTFS or NeTEx: `stop_key`, `lat`, `lon` among its columns. At most this many
# rows of one file are read (the extractor itself keeps 200,000).
_EXTRACT_ROWS_MAX = 250_000
_EXTRACT_POSITIONS_CACHE: dict[str, dict[str, tuple[float, float]]] = {}


def _number(text: str | None) -> float | None:
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _read_extract_stops(extracts_dir: Path) -> list[tuple[str | None, float | None, float | None]]:
    """`(stop_key, lat, lon)` of every station in a session's cached stop
    extracts (`inbox/<sid>/_extracts/*.csv.gz`), best-effort.

    This is what lets a NeTEx feed take part: its stations are in no
    `stops.txt`, but the extract made for the station module lists them, with
    their positions. Stdlib only, like `_read_stop_ids`; a file that cannot be
    read, or that is not an extract, gives nothing.
    """
    import csv
    import gzip

    out: list[tuple[str | None, float | None, float | None]] = []
    if not extracts_dir.exists():
        return out
    for path in sorted(extracts_dir.glob("*.csv.gz")):
        try:
            with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
                for count, row in enumerate(csv.DictReader(fh)):
                    if count >= _EXTRACT_ROWS_MAX:
                        break
                    key = row.get("stop_key")
                    if key:
                        out.append((key, _number(row.get("lat")), _number(row.get("lon"))))
        except (OSError, EOFError, UnicodeDecodeError, csv.Error):
            continue
    return out


def _session_served_uics(session: SessionRow) -> set[str]:
    """Served-UIC set for a session (cached): the stops of its staged GTFS and
    the stations of its stop extracts, which cover its NeTEx feeds too. The
    extracts' positions are kept beside it (`_extract_positions`)."""
    cached = _SERVED_UICS_CACHE.get(session.id)
    if cached is not None:
        return cached
    from ..settings import settings

    inbox = Path(str(settings.inbox_dir)) / session.id
    extract_stops = _read_extract_stops(inbox / "_extracts")
    uics = served_uics([(sid, None, None) for sid in _read_stop_ids(inbox / "gtfs")])
    uics |= served_uics(extract_stops)
    _EXTRACT_POSITIONS_CACHE[session.id] = served_positions(extract_stops)
    _SERVED_UICS_CACHE[session.id] = uics
    return uics


def _extract_positions(sessions: list[SessionRow]) -> dict[str, tuple[float, float]]:
    """A position per UIC from the sessions' stop extracts (read with the
    served sets): the first session, in the given order, that places a code."""
    out: dict[str, tuple[float, float]] = {}
    for session in sessions:
        for uic, position in _EXTRACT_POSITIONS_CACHE.get(session.id, {}).items():
            out.setdefault(uic, position)
    return out


def _fill_positions_from_extracts(
    coords: dict[str, tuple[float, float]], wanted: set[str], sessions: list[SessionRow]
) -> int:
    """Give each wanted code still missing from `coords` the position a
    session's own feed states for it. `master_stations` and the request's
    position come first, so a code they place is planned exactly as before; a
    hub only the feeds know (no Trainline row) could not be used at all
    without this. Returns how many codes were placed."""
    missing = wanted - coords.keys()
    if not missing:
        return 0
    known = _extract_positions(sessions)
    placed = 0
    for uic in sorted(missing):
        if uic in known:
            coords[uic] = known[uic]
            placed += 1
    return placed


def _served_by_session(sessions: list[SessionRow]) -> dict[str, set[str]]:
    """Each session's served-UIC set, by session id."""
    return {s.id: _session_served_uics(s) for s in sessions}


def invalidate_served_uics_cache(session_id: str | None = None) -> None:
    """Drop the served-UIC cache (a session was rebuilt). None ⇒ drop all."""
    if session_id is None:
        _SERVED_UICS_CACHE.clear()
        _EXTRACT_POSITIONS_CACHE.clear()
    else:
        _SERVED_UICS_CACHE.pop(session_id, None)
        _EXTRACT_POSITIONS_CACHE.pop(session_id, None)


# ───────────────────────────── orchestration ───────────────────────────────
def _ends_lacking(origin_lacks: bool, dest_lacks: bool) -> str:
    """Which end failed a check, as a fixed word (never a code or a name)."""
    if origin_lacks and dest_lacks:
        return "both"
    return "origin" if origin_lacks else "destination"


def _record_outcome(outcome: str, ends: str | None = None) -> None:
    """Count how a try ended (issue #331) and log the two checks' failures.

    The counter's label and the log line hold fixed words only: the outcome
    from `metrics.FEDERATED_PLANNER_OUTCOMES` and which end failed.
    """
    FEDERATED_PLANNER_TRIES_TOTAL.labels(outcome=outcome).inc()
    if ends is not None:
        log.info("federated try ended: %s (%s)", outcome, ends)


@dataclass(frozen=True)
class _LegContext:
    """Shared inputs for the per-leg OTP calls (passed down so the helpers stay
    free of closures and each keeps a low, independently-measured complexity)."""

    coords: dict[str, tuple[float, float]]
    timeout_ms: int
    tz_for: dict[str, str | None]
    extra_change_minutes: int = 0


def _candidate_hubs(
    origin_sessions: list[SessionRow],
    dest_sessions: list[SessionRow],
    served: dict[str, set[str]],
) -> set[str]:
    """Union of connection hubs across every (origin-session, dest-session) pair."""
    hubs: set[str] = set()
    for so in origin_sessions:
        for sd in dest_sessions:
            if so.id != sd.id:
                hubs |= connection_hubs(served[so.id], served[sd.id])
    return hubs


@dataclass(frozen=True)
class _ViaRoute:
    """A way through a third session: the two end sessions share no station,
    but each shares some with `middle`."""

    origin: SessionRow
    middle: SessionRow
    dest: SessionRow
    first_hubs: frozenset[str]
    second_hubs: frozenset[str]


def _routes_between(
    so: SessionRow, sd: SessionRow, sessions: list[SessionRow], served: dict[str, set[str]]
) -> list[_ViaRoute]:
    """The sessions that share stations with both `so` and `sd`."""
    routes: list[_ViaRoute] = []
    for middle in sessions:
        if middle.id in (so.id, sd.id):
            continue
        first = connection_hubs(served[so.id], served[middle.id])
        second = connection_hubs(served[middle.id], served[sd.id])
        if first and second:
            routes.append(_ViaRoute(so, middle, sd, frozenset(first), frozenset(second)))
    return routes


def _via_routes(
    origin_sessions: list[SessionRow],
    dest_sessions: list[SessionRow],
    sessions: list[SessionRow],
    served: dict[str, set[str]],
) -> list[_ViaRoute]:
    """The two-junction routes, in the sessions' order: for each pair of end
    sessions with no station in common, each other session that shares stations
    with both. A pair that does share a station is the single junction's."""
    routes: list[_ViaRoute] = []
    for so in origin_sessions:
        for sd in dest_sessions:
            if so.id != sd.id and not connection_hubs(served[so.id], served[sd.id]):
                routes.extend(_routes_between(so, sd, sessions, served))
    return routes


def _resolve_coords(db: DbSession, wanted_uics: set[str]) -> dict[str, tuple[float, float]]:
    """`(lat, lon)` for each requested UIC, from MasterStation.

    Coordinates are needed both to rank hubs (see `rank_hubs`) and as OTP's
    routing fallback when a feed doesn't key its stops by UIC.
    """
    from ..models import MasterStation

    coords: dict[str, tuple[float, float]] = {}
    for ms in db.query(MasterStation).filter(MasterStation.uic.in_(wanted_uics)).all():
        if ms.latitude is not None and ms.longitude is not None:
            coords[ms.uic] = (ms.latitude, ms.longitude)
    return coords


def _fill_endpoint_positions(
    coords: dict[str, tuple[float, float]],
    endpoints: list[tuple[str, tuple[float, float] | None]],
) -> bool:
    """Give an endpoint code missing from `coords` the position the request sent.

    Since MSMM step 2 the typeahead can put the station module's code in the
    form, and that code may have no `master_stations` row, or a row with no
    position (issue #331). The request's lat/lon is the position of the very
    station the person picked, already range-checked by the API model, so it
    stands in for the missing one. A code that `master_stations` does place
    keeps that position: the request's never overrides it, so a found code is
    planned exactly as before. Returns True when a request position was used.
    """
    used = False
    for code, position in endpoints:
        if code not in coords and position is not None:
            coords[code] = position
            used = True
    return used


def _primary_feed_id(session: SessionRow) -> str | None:
    """First provider's OTP feedId (== the stop_id namespace prefix on that
    feed). Mirrors `app.api.journey._primary_feed_id`; kept local so this
    module needn't import the API layer. `getattr` tolerates the lightweight
    session stand-ins used in unit tests (which carry no `config`)."""
    config = getattr(session, "config", None) or {}
    providers = (config.get("sources") or {}).get("providers") or []
    for p in providers:
        if isinstance(p, dict):
            fid = p.get("id")
            if isinstance(fid, str) and fid:
                return fid
    return None


def _stop_id(feed_id: str | None, uic: str) -> str | None:
    """`<feedId>:<uic>` so a UIC-keyed feed (e.g. SBB) routes by the exact
    station. Feeds that don't key by UIC (e.g. SNCF's `OCETrain-…`) won't
    resolve and otp_client falls back to coordinate routing — so this is a
    strict improvement: precise where it can be, unchanged where it can't."""
    return f"{feed_id}:{uic}" if feed_id else None


async def _fetch_leg(
    ctx: _LegContext, session: SessionRow, frm: str, to: str, dep: datetime
) -> list[CanonicalJourney]:
    """One per-session engine query (by stop-id with coordinate fallback); `[]` on
    a missing endpoint or error."""
    if frm not in ctx.coords or to not in ctx.coords:
        return []
    from . import planner_dispatch

    (flat, flon), (tlat, tlon) = ctx.coords[frm], ctx.coords[to]
    feed_id = _primary_feed_id(session)
    try:
        _raw, journeys = await planner_dispatch.get_planner(session).fetch_journeys(
            session_id=session.id,
            from_lat=flat,
            from_lon=flon,
            to_lat=tlat,
            to_lon=tlon,
            when=dep,
            timeout_ms=ctx.timeout_ms,
            from_stop_id=_stop_id(feed_id, frm),
            to_stop_id=_stop_id(feed_id, to),
            session_timezone=ctx.tz_for.get(session.id),
            extra_change_minutes=ctx.extra_change_minutes,
        )
    except Exception as exc:  # network/OTP error on one leg shouldn't 500 the query
        log.warning(
            "federated leg %s %s->%s failed: %s", session.id, one_line(frm), one_line(to), exc
        )
        return []
    return journeys


async def _stitch_pair(
    ctx: _LegContext,
    so: SessionRow,
    sd: SessionRow,
    hubs: list[str],
    *,
    origin_uic: str,
    dest_uic: str,
    when: datetime,
    mct_seconds: int,
) -> list[CanonicalJourney]:
    """Stitches for one session pair: origin->hub (so) then hub->dest (sd), per hub."""
    out: list[CanonicalJourney] = []
    for hub in hubs:
        leg1 = await _fetch_leg(ctx, so, origin_uic, hub, when)
        for t1 in leg1[:MAX_LEG1_OPTIONS]:
            if t1.arrival is None:
                continue
            nxt = earliest_next_departure(t1.arrival.timetabled, mct_seconds)
            leg2 = await _fetch_leg(ctx, sd, hub, dest_uic, nxt)
            if leg2:
                out.append(
                    assemble_stitch([t1, leg2[0]], via_hubs=[hub], session_ids=[so.id, sd.id])
                )
    return out


async def _finish_via(
    ctx: _LegContext,
    route: _ViaRoute,
    leg1: CanonicalJourney,
    hubs: tuple[str, str],
    dest_uic: str,
    mct_seconds: int,
) -> CanonicalJourney | None:
    """The two last legs of a stitch through a third session, after `leg1`
    has reached the first hub; None when one of them has no answer."""
    first, second = hubs
    if leg1.arrival is None:
        return None
    after_first = earliest_next_departure(leg1.arrival.timetabled, mct_seconds)
    leg2 = await _fetch_leg(ctx, route.middle, first, second, after_first)
    if not leg2 or leg2[0].arrival is None:
        return None
    after_second = earliest_next_departure(leg2[0].arrival.timetabled, mct_seconds)
    leg3 = await _fetch_leg(ctx, route.dest, second, dest_uic, after_second)
    if not leg3:
        return None
    return assemble_stitch(
        [leg1, leg2[0], leg3[0]],
        via_hubs=[first, second],
        session_ids=[route.origin.id, route.middle.id, route.dest.id],
    )


async def _stitch_via(
    ctx: _LegContext,
    route: _ViaRoute,
    *,
    origin_uic: str,
    dest_uic: str,
    when: datetime,
    mct_seconds: int,
) -> list[CanonicalJourney]:
    """Stitches through a third session: origin -> first hub (origin session),
    first hub -> second hub (the session in between), second hub -> destination
    (destination session), each leg leaving after the one before has arrived
    and the connection time has passed. The first answer of each leg is taken."""
    first_hubs = rank_hubs(set(route.first_hubs), ctx.coords, origin_uic, dest_uic)[:MAX_VIA_HUBS]
    second_hubs = rank_hubs(set(route.second_hubs), ctx.coords, origin_uic, dest_uic)[:MAX_VIA_HUBS]
    out: list[CanonicalJourney] = []
    for first in first_hubs:
        leg1 = await _fetch_leg(ctx, route.origin, origin_uic, first, when)
        if not leg1:
            continue
        for second in second_hubs:
            if second == first:
                continue
            stitch = await _finish_via(ctx, route, leg1[0], (first, second), dest_uic, mct_seconds)
            if stitch is not None:
                out.append(stitch)
    return out


async def _collect_stitches(
    ctx: _LegContext,
    origin_sessions: list[SessionRow],
    dest_sessions: list[SessionRow],
    served: dict[str, set[str]],
    *,
    origin_uic: str,
    dest_uic: str,
    when: datetime,
    mct_seconds: int,
) -> list[CanonicalJourney]:
    """Drive each distinct session pair through `_stitch_pair`, trying the
    MAX_HUBS most on-route shared hubs (proximity-ranked, so the natural
    gateway — e.g. Basel SBB on Paris->Fribourg — is always among them)."""
    stitches: list[CanonicalJourney] = []
    for so in origin_sessions:
        for sd in dest_sessions:
            if so.id == sd.id:
                continue
            hubs = rank_hubs(
                connection_hubs(served[so.id], served[sd.id]),
                ctx.coords,
                origin_uic,
                dest_uic,
            )[:MAX_HUBS]
            stitches.extend(
                await _stitch_pair(
                    ctx,
                    so,
                    sd,
                    hubs,
                    origin_uic=origin_uic,
                    dest_uic=dest_uic,
                    when=when,
                    mct_seconds=mct_seconds,
                )
            )
    return stitches


async def plan_federated(
    db: DbSession,
    *,
    origin_uic: str | None,
    dest_uic: str | None,
    when: datetime,
    sessions: list[SessionRow],
    timeout_ms: int,
    session_timezone_for: dict[str, str | None] | None = None,
    existing_fingerprints: set[str] | None = None,
    mct_seconds: int = DEFAULT_MCT_SECONDS,
    origin_position: tuple[float, float] | None = None,
    dest_position: tuple[float, float] | None = None,
    extra_change_minutes: int = 0,
) -> list[CanonicalJourney]:
    """Phase-1 single-transfer stitch. Returns ranked stitched journeys.

    Requires UIC origin/destination (the form sends them when the operator picks
    from the station dropdown). Returns `[]` when there's no UIC, no hub, or no
    leg combination connects — a correct "no federated result".

    Two checks decide whether a try can go on:

    1. each endpoint code is a station some session's feed serves — that is
       how the planner knows which sessions to route each end in, so it stays;
    2. each endpoint has a position. `master_stations` gives it; when it has
       no row or no position for the code, `origin_position` /
       `dest_position` (the request's `(lat, lon)`) stand in (issue #331).

    Each try that gets past the code guard and reaches a decision is counted
    once in `viator_federated_planner_tries_total` by how it ended (a try that
    raises is not counted; the fanout logs it), so the share of
    module codes that the feeds or master_stations do not know can be
    measured on the server.
    """
    if not origin_uic or not dest_uic or origin_uic == dest_uic:
        return []

    # #397 — the served-stop sets (a GTFS read on a cache miss, asyncio's
    # default executor) and the coordinates (a query on the request's
    # session, `db_step`) are blocking: worker threads, one after the other,
    # never the event loop.
    served = await asyncio.to_thread(_served_by_session, sessions)
    origin_sessions = [s for s in sessions if origin_uic in served[s.id]]
    dest_sessions = [s for s in sessions if dest_uic in served[s.id]]
    if not origin_sessions or not dest_sessions:
        _record_outcome("code_not_served", _ends_lacking(not origin_sessions, not dest_sessions))
        return []

    candidate_hubs = _candidate_hubs(origin_sessions, dest_sessions, served)
    via_routes = _via_routes(origin_sessions, dest_sessions, sessions, served)[:MAX_VIA_ROUTES]
    if not candidate_hubs and not via_routes:
        _record_outcome("no_shared_hub")
        return []
    for route in via_routes:
        candidate_hubs = candidate_hubs | route.first_hubs | route.second_hubs

    coords = await db_step(_resolve_coords, db, {origin_uic, dest_uic} | candidate_hubs)
    from_request = _fill_endpoint_positions(
        coords, [(origin_uic, origin_position), (dest_uic, dest_position)]
    )
    _fill_positions_from_extracts(coords, {origin_uic, dest_uic} | candidate_hubs, sessions)
    if origin_uic not in coords or dest_uic not in coords:
        # can't query OTP without endpoint coordinates
        _record_outcome(
            "position_missing", _ends_lacking(origin_uic not in coords, dest_uic not in coords)
        )
        return []
    _record_outcome("planned_request_positions" if from_request else "planned_master_positions")

    ctx = _LegContext(
        coords=coords,
        timeout_ms=timeout_ms,
        tz_for=session_timezone_for or {},
        extra_change_minutes=extra_change_minutes,
    )
    stitches = await _collect_stitches(
        ctx,
        origin_sessions,
        dest_sessions,
        served,
        origin_uic=origin_uic,
        dest_uic=dest_uic,
        when=when,
        mct_seconds=mct_seconds,
    )
    # Two junctions only when one gave nothing: a route through a third session
    # exists only for end sessions that share no station.
    if not stitches:
        for route in via_routes:
            stitches.extend(
                await _stitch_via(
                    ctx,
                    route,
                    origin_uic=origin_uic,
                    dest_uic=dest_uic,
                    when=when,
                    mct_seconds=mct_seconds,
                )
            )
    return dedup_and_rank(stitches, existing_fingerprints=existing_fingerprints)
