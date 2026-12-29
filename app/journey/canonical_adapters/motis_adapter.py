"""MOTIS `/api/v6/plan` → CanonicalJourney.

Field names verified against a real Renfe AVE answer (Phase-0.5 spike, Madrid Atocha →
Barcelona Sants, 2026-06-19) and the live eu19 session:
- place coordinates are `lat` / `lon`; route and agency fields are top-level on the leg
  (`routeShortName`, `agencyName`), no nested `route` / `agency` object;
- `stopId` is `<feed>_<local>` (underscore, OTP uses `:`), at platform level: Amsterdam
  Centraal comes as three `stopId`s sharing `parentId = nl-nap_stoparea:18188`;
- `stopCode` is the station code when the feed publishes one, measured 2026-09-07 on 30 GTFS
  feeds: only `eurostar` puts a UIC there (`8400058` = ÖBB HAFAS's `extId`), `nl-nap` a local
  short code (`1101`), IDFM/OURA/transilien platform ordinals. So it is kept as a code and
  trusted as a UIC only when UIC-shaped (`signature.stop_token`);
- no leg distance;
- `tripShortName` carries the train number, as the feed writes it (`train_number_from`): GTFS
  `trip_short_name`, or for NeTEx the number of `TrainNumberRef`, else of a `TripNr` key, `0`
  when the file gives neither (NMBS, Trenitalia).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from ..canonical import (
    CanonicalJourney,
    CanonicalLeg,
    CanonicalLocation,
    CanonicalOperator,
    CanonicalService,
    JourneySource,
    TransportMode,
    mode_family,
)
from ..trip_normalize import clean_operator_name
from ._common import (
    continuous_mode,
    is_timed_mode,
    location,
    mark_transfers,
    parse_instant,
    position,
    text_or_none,
    timing,
    viator_stop_place,
)

# 2: `train_number` read from `tripShortName`; a journey stored with 1 has none.
ADAPTER_VERSION = 2

# The words of a trip's short name: `E (HL 8002)` is `E`, `HL`, `8002`.
_WORDS = re.compile(r"[^\s()\[\],;]+")
_NUMBER_WORD = re.compile(r"(\d{1,6})([a-z]?)", re.IGNORECASE)
_LABEL_SEPARATORS = re.compile(r"[\s\-._]+")


def train_number_from(short_name: Any, line: str | None = None) -> str | None:
    """The train number in a rail trip's `tripShortName`, None when it states no single one.

    The number is the only word made of 1 to 6 digits, with or without a letter: `ICE 15` gives
    `15`, `R1 - 10101` `10101`, `IC 801 MECSEK` `801`. None for a name (`Tallinn - Rapla`), an
    internal code (`AW303100`), a train of two numbers (`50438/9`) and `0`. Padding zeros are
    dropped (`083651`), and so is the `8` French regional feeds put before a five-digit TER
    number (`881854` is TER 81854).

    A number of one or two digits is not read when the whole name repeats the leg's line: `S 7`
    on the line `S7` names the line."""
    text = unicodedata.normalize("NFKC", str(short_name or "")).strip()
    found = [m for m in map(_NUMBER_WORD.fullmatch, _WORDS.findall(text)) if m is not None]
    if len(found) != 1:
        return None
    digits = found[0].group(1).lstrip("0")
    if not digits:
        return None
    if len(digits) < 3 and line and _same_label(text, line):
        return None
    if len(digits) == 6 and digits.startswith("8"):
        digits = digits[1:]
    return digits + found[0].group(2)


def _same_label(left: str, right: str) -> bool:
    def compact(text: str) -> str:
        return _LABEL_SEPARATORS.sub("", unicodedata.normalize("NFKC", text).casefold())

    return compact(left) == compact(right)


def feed_id_from_motis_id(motis_id: str | None) -> str | None:
    """The feed of a MOTIS stop or trip id: `renfe-ld` of `renfe-ld_60000`.

    A NeTEx local id carries `:` (`DE::ScheduledStopPoint:8700014_DBDB`) and may itself contain
    `_`, while a feed tag never contains `:`: so the split is made within the part before the
    first `:` (`db_DE::…` gives `db`). None for an id without the `<feed>_<local>` shape; the
    federated planner then stitches by coordinates."""
    if not motis_id or "_" not in motis_id:
        return None
    head = motis_id.split(":", 1)[0] if ":" in motis_id else motis_id
    if "_" not in head:
        return None
    return head.rsplit("_", 1)[0] or None


def journeys_from_plan(
    raw: Mapping[str, Any], *, session_id: str | None = None, extra_change_minutes: int = 0
) -> list[CanonicalJourney]:
    """One journey per itinerary of a `plan` answer, in the engine's order.

    `extra_change_minutes`: the `additionalTransferTime` the plan was asked with.
    MOTIS counts it in the walk between two vehicles; it is taken off again, so
    that a walk is the walk and the rest is time to spare."""
    source = JourneySource(
        provider="motis",
        role="viator",
        session_id=session_id,
        engine="motis",
        adapter_version=ADAPTER_VERSION,
    )
    out: list[CanonicalJourney] = []
    for rank, itinerary in enumerate(raw.get("itineraries") or []):
        if not isinstance(itinerary, Mapping):
            continue
        legs = [_leg(leg) for leg in itinerary.get("legs") or [] if isinstance(leg, Mapping)]
        legs = mark_transfers(legs)
        if extra_change_minutes > 0:
            legs = [_without_extra(leg, extra_change_minutes * 60) for leg in legs]
        transfers = itinerary.get("transfers")
        out.append(
            CanonicalJourney(
                id=f"motis:{session_id or '-'}:{rank}",
                source=source,
                legs=legs,
                departure=timing(parse_instant(itinerary.get("startTime"))),
                arrival=timing(parse_instant(itinerary.get("endTime"))),
                duration_seconds=int(itinerary.get("duration") or 0),
                source_transfer_count=int(transfers) if transfers is not None else None,
            )
        )
    return out


def _without_extra(leg: CanonicalLeg, extra_seconds: int) -> CanonicalLeg:
    """A walk between two vehicles, ended `extra_seconds` earlier. The walks to the
    first vehicle and from the last carry no extra time."""
    if leg.kind != "transfer":
        return leg
    seconds = min(extra_seconds, leg.duration_seconds)
    arrival = leg.arrival
    return leg.model_copy(
        update={
            "duration_seconds": leg.duration_seconds - seconds,
            "arrival": timing(arrival.timetabled - timedelta(seconds=seconds) if arrival else None),
        }
    )


def _end(place: Mapping[str, Any]) -> CanonicalLocation:
    name = text_or_none(place.get("name"))
    at = position(place.get("lat"), place.get("lon"))
    ref = place.get("stopId")
    if not ref:
        return location(None, name, at)
    stop = viator_stop_place(
        source=f"motis:{feed_id_from_motis_id(str(ref)) or '-'}",
        ref=str(ref),
        name=name,
        at=at,
        stop_code=place.get("stopCode"),
        parent_ref=text_or_none(place.get("parentId")),
    )
    return location(stop, name, at)


def _operator(leg: Mapping[str, Any]) -> CanonicalOperator | None:
    ref = text_or_none(leg.get("agencyId"))
    name = clean_operator_name(leg.get("agencyName"))
    url = text_or_none(leg.get("agencyUrl"))
    if ref is None and name is None and url is None:
        return None
    return CanonicalOperator(ref=ref, name=name, url=url)


def _leg(leg: Mapping[str, Any]) -> CanonicalLeg:
    mode = leg.get("mode")
    origin_place = leg.get("from") or {}
    duration = leg.get("duration")
    timed = is_timed_mode(mode)
    service = None
    if timed:
        line = text_or_none(leg.get("routeShortName"))
        family = mode_family(str(mode))
        service = CanonicalService(
            mode=family,
            line=line,
            # Rail only: a bus or tram trip has a number too, but a course's, not a train's.
            train_number=train_number_from(leg.get("tripShortName"), line)
            if family == TransportMode.RAIL
            else None,
            published_name=line,
            route_long_name=text_or_none(leg.get("routeLongName")),
            line_ref=text_or_none(leg.get("routeId")),
            journey_ref=text_or_none(leg.get("tripId")),
            destination_text=text_or_none(leg.get("headsign")),
            operator=_operator(leg),
            feed=feed_id_from_motis_id(text_or_none(origin_place.get("stopId"))),
        )
    return CanonicalLeg(
        kind="timed" if timed else "continuous",
        origin=_end(origin_place),
        destination=_end(leg.get("to") or {}),
        departure=timing(parse_instant(leg.get("startTime"))),
        arrival=timing(parse_instant(leg.get("endTime"))),
        duration_seconds=int(duration) if duration is not None else 0,
        distance_meters=None,
        service=service,
        continuous_mode=None if timed else continuous_mode(mode),
        source_mode=text_or_none(mode),
    )
