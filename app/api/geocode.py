"""MOTIS geocoder proxy for the journey-form typeahead.

The journey UI's station typeahead (/api/stations/suggest) serves rail
stations: the station module's, or VIATOR's own list bootstrapped from
Trainline-eu/stations (rail mainline stations only — ~50k entries).
For sessions whose GTFS feed covers urban transit too (e.g. the full
Swiss national feed, which includes BVB Basel trams + Saint-Louis cross-
border tram terminus + every VBZ, TPG, etc. stop), MOTIS's own geocoder
already knows every stop — but the UI has no way to surface them today.

This endpoint forwards a free-text query to the `/api/v1/geocode` of every
serving MOTIS session a search fans out to (the page has no session chooser:
a search asks them all, so the suggestions come from them all), normalises
the answers to the row shape the typeahead's master_stations consumer
expects (`{name, latitude, longitude, country_iso, uic}` plus `kind`), and
is intended to be merged with the master_stations result list client-side.

Since 2026-12-28 the rows are stops, addresses and places: a search between
two streets is routed by position, MOTIS walking to the nearest stops. Until
then only the first MOTIS session by id was asked (eu19, rail only, so a
tram stop of another session was never proposed) and addresses were dropped.

Returns an empty list — never a 5xx — if no MOTIS session is serving or
no geocoder is reachable. The typeahead degrades gracefully to its
master_stations-only behaviour, which is exactly what users get today.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from .. import engine_demand
from ..db import get_db
from ..db_steps import db_step
from ..models import Session as SessionRow
from ..models import SessionState
from ..security import CurrentUser, require_logged_in

router = APIRouter(prefix="/api/geocode", tags=["geocode"])

log = logging.getLogger(__name__)

# Tight timeout — the typeahead is on the keystroke critical path.
# If MOTIS is slow we'd rather return master_stations alone than make
# every keystroke wait. 1.5 s is generous for an in-cluster HTTP hop.
_GEOCODE_TIMEOUT_S = 1.5

# At most this many sessions are asked for one keystroke, in id order.
_MAX_SESSIONS = 6

# MOTIS's location types (openapi `LocationType`) → the row's `kind`.
_KINDS = {"STOP": "stop", "ADDRESS": "address", "PLACE": "place"}


def _motis_session_ids(db: DbSession, chosen: list[str] | None = None) -> list[str]:
    """The ids of the MOTIS sessions to ask, among `chosen` when the search
    form names its sessions; the pooled connection is handed back before the
    geocoder calls (#397, the #380 pattern)."""
    ids = [row.id for row in _serving_motis_sessions(db, chosen)]
    db.close()
    return ids


def _serving_motis_sessions(db: DbSession, chosen: list[str] | None = None) -> list[SessionRow]:
    """The MOTIS sessions whose geocoder is asked: serving and in the fanout,
    ordered by id, at most `_MAX_SESSIONS`. A session whose engine is started
    on demand is left out: its engine may be stopped, and a keystroke must
    neither wait for it nor start it."""
    rows = (
        db.execute(
            select(SessionRow)
            .where(SessionRow.engine == "motis")
            .where(SessionRow.state == SessionState.SERVING.value)
            .where(SessionRow.include_in_fanout.is_(True))
            .order_by(SessionRow.id)
        )
        .scalars()
        .all()
    )
    always_on = [
        row
        for row in rows
        if not engine_demand.wants_on_demand(row.config) and (chosen is None or row.id in chosen)
    ]
    return always_on[:_MAX_SESSIONS]


def _default_area(item: dict[str, Any]) -> str:
    """The name of the area MOTIS marks as the one to show (the town), else ""."""
    areas = item.get("areas")
    if not isinstance(areas, list):
        return ""
    for area in areas:
        if isinstance(area, dict) and area.get("default") is True:
            name = area.get("name")
            return name if isinstance(name, str) else ""
    return ""


def _label(item: dict[str, Any], kind: str, name: str) -> str:
    """What the typeahead shows. A stop keeps its name as the feed gives it;
    an address gets its house number and its town, a place its town, since a
    street name alone exists in many towns. MOTIS 2.11.2 already ends an
    address's name with its house number ("Rue de Marsilly 13"), so the
    number is added only when the name does not hold it."""
    if kind == "stop":
        return name
    number = item.get("houseNumber")
    if (
        kind == "address"
        and isinstance(number, str)
        and number
        and number.lower() not in name.lower().split()
    ):
        name = f"{name} {number}"
    area = _default_area(item)
    return f"{name}, {area}" if area and area.lower() not in name.lower() else name


def _normalize_hit(item: Any) -> dict[str, Any] | None:
    """Map one MOTIS geocoder hit to the typeahead row shape.

    MOTIS returns STOP, ADDRESS and PLACE results. All three are kept, each
    with its `kind`: the picker needs only a name and a position, and a
    search from an address is routed by that position.
    """
    if not isinstance(item, dict):
        return None
    kind = _KINDS.get(item.get("type"))  # type: ignore[arg-type]
    if kind is None:
        return None
    lat = item.get("lat")
    lon = item.get("lon")
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        return None
    name = item.get("name")
    if not isinstance(name, str) or not name:
        return None
    return {
        "name": _label(item, kind, name),
        "latitude": float(lat),
        "longitude": float(lon),
        # MOTIS exposes ISO 3166-1 alpha-2 in `country` for most stops;
        # for some cross-border ones (e.g. Saint-Louis) it's absent — the
        # typeahead handles a null country_iso (just renders without the
        # `[CH]` chip).
        "country_iso": item.get("country"),
        # MOTIS stop ids aren't UIC — the journey form falls back to
        # lat/lon-based routing when uic is null, which is exactly what
        # we want here.
        "uic": None,
        # Tag the source so the UI can distinguish curated rail stops
        # from MOTIS-only ones (e.g. render a tram-icon badge later).
        "source": "motis",
        "kind": kind,
    }


def _extract_stops(payload: Any, size: int) -> list[dict[str, Any]]:
    """Filter and normalise MOTIS geocode raw hits into typeahead rows.

    Pure function — takes whatever JSON the geocoder returned (could be
    not-a-list, mixed types, etc.) and yields up to `size` rows (stops,
    addresses, places, in MOTIS's order) in the master_stations row shape. Easy to unit-test without HTTP.
    """
    if not isinstance(payload, list):
        return []
    out: list[dict[str, Any]] = []
    for item in payload:
        row = _normalize_hit(item)
        if row is None:
            continue
        out.append(row)
        if len(out) >= size:
            break
    return out


def _failure_reason(exc: httpx.HTTPError) -> str:
    """One word for why a geocoder call got no answer (#338). `str(exc)` is
    often empty (a read timeout has no message), which left the warning
    reading "unreachable for session …: " with nothing after it."""
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect"
    return "network"


async def _client_gone(request: Request) -> None:
    """Returns once the browser has dropped the request: the typeahead aborts
    a geocoder call that a newer keystroke, a pick or a blur has superseded."""
    message = await request.receive()
    while message["type"] != "http.disconnect":
        message = await request.receive()


async def _unless_client_gone(
    call: Awaitable[httpx.Response], client_gone: Callable[[], Awaitable[None]] | None
) -> httpx.Response | None:
    """The answer of `call`, or None when `client_gone` finishes first; the
    call still in flight is then cancelled, so MOTIS's answer is not awaited
    for nobody."""
    if client_gone is None:
        return await call
    fetch = asyncio.ensure_future(call)
    # The watcher starts here, once the client and its call exist, so it is
    # never created without being awaited.
    gone = asyncio.ensure_future(client_gone())
    try:
        await asyncio.wait({fetch, gone}, return_when=asyncio.FIRST_COMPLETED)
        if fetch.done():
            return fetch.result()
        if gone.exception() is None:
            return None
        # Listening for the browser failed: wait for MOTIS, as before.
        return await fetch
    finally:
        for task in (fetch, gone):
            task.cancel()
        await asyncio.wait({fetch, gone})
        if not gone.cancelled():
            gone.exception()  # retrieved, so asyncio does not report it as lost


async def _fetch_motis_geocode(
    session_id: str, q: str, client_gone: Callable[[], Awaitable[None]] | None = None
) -> Any:
    """HTTP fetch of MOTIS's geocoder. Returns the parsed JSON payload, or
    `[]` on any failure mode (network error, non-2xx, non-JSON body), or
    when the watcher `client_gone()` returns first (the browser dropped the
    request).

    Logging (#338): a superseded or cancelled call is INFO, a real failure
    (timeout, connection, other transport error, non-2xx, non-JSON) is
    WARNING with a reason word and the exception's type. Never the typed text
    `q`, nor `str(exc)`, which can carry the request's address.

    Kept separate from the endpoint so unit tests can substitute a fake
    httpx via MockTransport — see tests/unit/test_geocode_api.py.
    """
    # In-cluster docker-network URL — MOTIS doesn't terminate TLS, so http is
    # both correct and the only option. Same pattern as motis_client.fetch_journeys.
    url = f"http://motis-{session_id}:8080/api/v1/geocode"  # NOSONAR python:S5332
    try:
        async with httpx.AsyncClient(timeout=_GEOCODE_TIMEOUT_S) as c:
            r = await _unless_client_gone(c.get(url, params={"text": q}), client_gone)
    except asyncio.CancelledError:
        log.info("MOTIS geocoder call for session %s ended: reason=cancelled", session_id)
        raise
    except httpx.HTTPError as exc:
        log.warning(
            "MOTIS geocoder unreachable for session %s: reason=%s (%s)",
            session_id,
            _failure_reason(exc),
            type(exc).__name__,
        )
        return []
    if r is None:
        log.info("MOTIS geocoder call for session %s ended: reason=superseded", session_id)
        return []
    if r.status_code != 200:
        log.warning("MOTIS geocoder returned %s for session %s", r.status_code, session_id)
        return []
    try:
        return r.json()
    except ValueError:
        log.warning("MOTIS geocoder returned non-JSON for session %s", session_id)
        return []


def _merge(answers: list[list[dict[str, Any]]], size: int) -> list[dict[str, Any]]:
    """Up to `size` rows of several sessions' answers, taken in turn (first of
    each, then second of each, ...) so no session's rows fill the list alone;
    a row two sessions give (same kind, name and position to ~10 m) is kept
    once."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, float, float]] = set()
    for rank in range(max((len(rows) for rows in answers), default=0)):
        for rows in answers:
            if rank >= len(rows):
                continue
            row = rows[rank]
            key = (
                row["kind"],
                row["name"].lower(),
                round(row["latitude"], 4),
                round(row["longitude"], 4),
            )
            if key in seen:
                continue
            seen.add(key)
            out.append(row)
            if len(out) >= size:
                return out
    return out


async def _answers(
    session_ids: list[str], q: str, client_gone: Callable[[], Awaitable[None]]
) -> list[Any]:
    """Each session's geocoder payload, asked at once; `[]` when the browser
    drops the request first (the calls in flight are then cancelled). One
    watcher for all the calls: a request's `receive` is not read twice at once."""
    calls = asyncio.ensure_future(
        asyncio.gather(*(_fetch_motis_geocode(sid, q) for sid in session_ids))
    )
    gone = asyncio.ensure_future(client_gone())
    try:
        await asyncio.wait({calls, gone}, return_when=asyncio.FIRST_COMPLETED)
        if calls.done():
            return list(calls.result())
        if gone.exception() is None:
            log.info("MOTIS geocoder calls ended: reason=superseded")
            return []
        # Listening for the browser failed: wait for MOTIS, as before.
        return list(await calls)
    finally:
        for task in (calls, gone):
            task.cancel()
        await asyncio.wait({calls, gone})
        if not gone.cancelled():
            gone.exception()  # retrieved, so asyncio does not report it as lost
        if not calls.cancelled():
            calls.exception()


@router.get("")
async def geocode(
    request: Request,
    db: Annotated[DbSession, Depends(get_db)],
    _: Annotated[CurrentUser, Depends(require_logged_in)],
    q: Annotated[str, Query(min_length=2, max_length=200)],
    size: Annotated[int, Query(ge=1, le=50)] = 20,
    session: Annotated[list[str] | None, Query(max_length=50)] = None,
) -> list[dict[str, Any]]:
    """Proxy a free-text query to the serving MOTIS sessions of the fanout.

    Returns up to `size` rows (stops, addresses, places) shaped like
    master_stations: {name, latitude, longitude, country_iso, uic, source, kind}

    The endpoint never raises — a missing or unhealthy MOTIS session gives
    no row, so the typeahead degrades to master_stations alone.
    """
    # The session read runs in the thread pool (#397): a typeahead calls this
    # on every keystroke, on the event loop every request shares.
    session_ids = await db_step(_motis_session_ids, db, session)
    if not session_ids:
        return []
    payloads = await _answers(session_ids, q, lambda: _client_gone(request))
    return _merge([_extract_stops(payload, size) for payload in payloads], size)
