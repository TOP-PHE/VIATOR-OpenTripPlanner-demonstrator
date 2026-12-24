"""One vocabulary for transport modes.

Stand-alone: nothing in the application imports this module yet. It is step 1
of docs/multimodal-sessions-design.md, and answers in one place three questions
that are answered separately today (`gtfs_cross_border_filter`, the engine
clients, `network_coverage.external_verify`, `master.nap_importer`):

  * which mode a GTFS ``route_type`` is       -> `mode_for_route_type`
  * which canonical mode an engine's word is  -> `normalize_leg_mode`
  * which group a mode belongs to             -> `group_of`

Two levels:

  mode    what a journey leg shows, upper-case: RAIL, SUBWAY, TRAM, BUS, COACH...
  group   what an operator ticks for a feed or a session, lower-case:
          rail, urban, bus, ferry, lift, air, other

A city bus and a regional bus cannot be told apart from ``route_type``, so
"urban transport" in the everyday sense is the two groups ``urban`` + ``bus``.

Pure functions and constants only: no I/O, no database, no other app module.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

# ───────────────────────────── modes ─────────────────────────────

RAIL: Final = "RAIL"
SUBWAY: Final = "SUBWAY"
TRAM: Final = "TRAM"
CABLE_CAR: Final = "CABLE_CAR"  # street-level cable tram (GTFS 5)
MONORAIL: Final = "MONORAIL"
BUS: Final = "BUS"
COACH: Final = "COACH"
TROLLEYBUS: Final = "TROLLEYBUS"
FERRY: Final = "FERRY"
AERIAL_LIFT: Final = "AERIAL_LIFT"  # gondola, suspended cable car (GTFS 6)
FUNICULAR: Final = "FUNICULAR"
AIRPLANE: Final = "AIRPLANE"
OTHER: Final = "OTHER"

# Not transport: the canonical non-transit predicate of the journey code
# (`trip_normalize._NON_TRANSIT_MODES`) is {WALK, TRANSFER, ""}.
WALK: Final = "WALK"
TRANSFER: Final = "TRANSFER"
NON_TRANSIT_MODES: Final[frozenset[str]] = frozenset({WALK, TRANSFER, ""})

# ───────────────────────────── groups ─────────────────────────────

GROUP_RAIL: Final = "rail"
GROUP_URBAN: Final = "urban"
GROUP_BUS: Final = "bus"
GROUP_FERRY: Final = "ferry"
GROUP_LIFT: Final = "lift"
GROUP_AIR: Final = "air"
GROUP_OTHER: Final = "other"

# Display order. Each group lists its modes; every transit mode is in exactly
# one group (pinned by the tests).
GROUP_MODES: Final[dict[str, tuple[str, ...]]] = {
    GROUP_RAIL: (RAIL,),
    GROUP_URBAN: (SUBWAY, TRAM, CABLE_CAR, MONORAIL),
    GROUP_BUS: (BUS, COACH, TROLLEYBUS),
    GROUP_FERRY: (FERRY,),
    GROUP_LIFT: (AERIAL_LIFT, FUNICULAR),
    GROUP_AIR: (AIRPLANE,),
    GROUP_OTHER: (OTHER,),
}

ALL_GROUPS: Final[tuple[str, ...]] = tuple(GROUP_MODES)
TRANSIT_MODES: Final[frozenset[str]] = frozenset(m for ms in GROUP_MODES.values() for m in ms)

_GROUP_OF_MODE: Final[dict[str, str]] = {
    mode: group for group, group_modes in GROUP_MODES.items() for mode in group_modes
}

# The words of the NAP catalogue filter (`nap_importer`, `nap_catalogues`).
# `bike` is a catalogue word only: shared bikes are not a timetable mode.
CATALOGUE_MODES: Final[frozenset[str]] = frozenset({"rail", "urban", "bus", "bike"})

# ───────────────────────── GTFS route_type ─────────────────────────

# Basic GTFS values (https://gtfs.org/documentation/schedule/reference/#routestxt).
_BASIC_ROUTE_TYPES: Final[dict[int, str]] = {
    0: TRAM,
    1: SUBWAY,
    2: RAIL,
    3: BUS,
    4: FERRY,
    5: CABLE_CAR,
    6: AERIAL_LIFT,
    7: FUNICULAR,
    11: TROLLEYBUS,
    12: MONORAIL,
}

# Extended route types, by hundreds. Inclusive ranges. The rail range stops at
# 117 on purpose: it is the rule `gtfs_cross_border_filter._is_rail_route_type`
# applies today (2, or 100 to 117), and the tests compare the two value by value.
_EXTENDED_ROUTE_TYPES: Final[tuple[tuple[int, int, str], ...]] = (
    (100, 117, RAIL),
    (200, 299, COACH),
    (400, 404, SUBWAY),  # urban railway, metro, underground
    (405, 405, MONORAIL),
    (406, 499, SUBWAY),
    (700, 799, BUS),
    (800, 899, TROLLEYBUS),
    (900, 999, TRAM),
    (1000, 1099, FERRY),  # water transport
    (1100, 1199, AIRPLANE),
    (1200, 1299, FERRY),
    (1300, 1399, AERIAL_LIFT),
    (1400, 1499, FUNICULAR),
)


def parse_route_type(route_type: object) -> int | None:
    """The integer of a GTFS ``route_type`` cell, or None when it is not one.

    Accepts an int or a string with spaces around it (feeds do pad their
    fields). A bool, a float, an empty or non-numeric cell give None.
    """
    if isinstance(route_type, bool):
        return None
    if isinstance(route_type, int):
        return route_type
    if isinstance(route_type, str):
        # int() on the stripped text, as the rail-only filter does today, so
        # the two read every cell alike ("+2" and "0102" included).
        try:
            return int(route_type.strip())
        except ValueError:
            return None
    return None


def mode_for_route_type(route_type: object) -> str | None:
    """Canonical mode of a GTFS ``route_type``.

    None when the cell is not a number at all (the caller decides: the rail
    filter treats it as "not rail"). A number outside every known range is
    ``OTHER``.
    """
    rt = parse_route_type(route_type)
    if rt is None:
        return None
    basic = _BASIC_ROUTE_TYPES.get(rt)
    if basic is not None:
        return basic
    for low, high, mode in _EXTENDED_ROUTE_TYPES:
        if low <= rt <= high:
            return mode
    return OTHER


def group_for_route_type(route_type: object) -> str | None:
    """Group of a GTFS ``route_type``; None when the cell is not a number."""
    mode = mode_for_route_type(route_type)
    return None if mode is None else _GROUP_OF_MODE[mode]


def route_type_in_groups(route_type: object, groups: Iterable[str]) -> bool:
    """True when the route's group is one of ``groups``.

    A cell that is not a number belongs to no group, so it is never kept by a
    filter: the same answer as the rail-only filter gives today.
    """
    group = group_for_route_type(route_type)
    return group is not None and group in set(groups)


# ───────────────────────── engine leg modes ─────────────────────────

# Words an engine uses that are not canonical here. Keys are upper-case.
#   MOTIS (openapi `Mode`): the detailed rail classes, and the names it used
#     before 2.5.0 (METRO was renamed SUBURBAN, AREAL_LIFT AERIAL_LIFT).
#   OTP (`TransitMode`): GONDOLA, CARPOOL, TAXI.
#   OJP / HAFAS families already handled by their clients: METRO, WATER, AIR...
_LEG_MODE_ALIASES: Final[dict[str, str]] = {
    # rail
    "HIGHSPEED_RAIL": RAIL,
    "LONG_DISTANCE": RAIL,
    "NIGHT_RAIL": RAIL,
    "REGIONAL_RAIL": RAIL,
    "REGIONAL_FAST_RAIL": RAIL,
    "SUBURBAN": RAIL,  # S-Bahn, RER
    "TRAIN": RAIL,
    # urban
    "METRO": SUBWAY,
    "UNDERGROUND": SUBWAY,
    "TRAMWAY": TRAM,
    # bus
    "TROLLEY_BUS": TROLLEYBUS,
    # water
    "WATER": FERRY,
    "SHIP": FERRY,
    "BOAT": FERRY,
    # lift
    "GONDOLA": AERIAL_LIFT,
    "AREAL_LIFT": AERIAL_LIFT,
    "TELECABIN": AERIAL_LIFT,
    # air
    "AIR": AIRPLANE,
}


def normalize_leg_mode(raw: object) -> str:
    """Canonical mode of the word an engine gives for a leg.

    Case and surrounding spaces are ignored. A non-transit word (``WALK``,
    ``TRANSFER``) comes back upper-case and unchanged, a missing one as ``""``,
    so `is_transit` reads the answer directly. A word nobody knows is ``OTHER``.
    """
    if not isinstance(raw, str):
        return ""
    word = raw.strip().upper()
    if word in NON_TRANSIT_MODES or word in TRANSIT_MODES:
        return word
    return _LEG_MODE_ALIASES.get(word, OTHER)


def is_transit(mode: object) -> bool:
    """True when the leg rides a vehicle (anything but WALK, TRANSFER, nothing)."""
    return normalize_leg_mode(mode) not in NON_TRANSIT_MODES


def group_of(mode: object) -> str | None:
    """Group of a leg mode (canonical or an engine's word); None for a non-transit leg."""
    canonical = normalize_leg_mode(mode)
    if canonical in NON_TRANSIT_MODES:
        return None
    return _GROUP_OF_MODE[canonical]


# ───────────────────────── operator choices ─────────────────────────


def validate_groups(value: object) -> tuple[str, ...]:
    """A clean, ordered, duplicate-free tuple of groups from an operator's choice.

    None means "no filter" and gives every group. Raises ValueError on anything
    else that is not a non-empty list of known group names, with a message fit
    for the session form (the pattern of `osm_filter.validate_scope`).
    """
    if value is None:
        return ALL_GROUPS
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise ValueError(f"modes must be a list of {list(ALL_GROUPS)}, got {type(value).__name__}")
    chosen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or item.strip().lower() not in GROUP_MODES:
            raise ValueError(
                f"modes: {item!r} is not recognised. Valid options: {list(ALL_GROUPS)}"
            )
        chosen.add(item.strip().lower())
    if not chosen:
        raise ValueError(f"modes must name at least one of {list(ALL_GROUPS)}")
    return tuple(g for g in ALL_GROUPS if g in chosen)


def groups_from_rail_only(rail_only: bool) -> tuple[str, ...]:
    """The groups a provider's yes/no ``rail_only`` flag stands for."""
    return (GROUP_RAIL,) if rail_only else ALL_GROUPS


# ───────────────────────── MOTIS query modes ─────────────────────────

# What to send as `transitModes` to MOTIS's /api/v6/plan for a set of groups.
# Only MOTIS's own detailed values, never its aliases: its `RAIL` alias also
# covers the subway, which would put the metro in the `rail` group.
_MOTIS_MODES: Final[dict[str, tuple[str, ...]]] = {
    GROUP_RAIL: ("HIGHSPEED_RAIL", "LONG_DISTANCE", "NIGHT_RAIL", "REGIONAL_RAIL", "SUBURBAN"),
    GROUP_URBAN: ("SUBWAY", "TRAM"),
    GROUP_BUS: ("BUS", "COACH"),
    GROUP_FERRY: ("FERRY",),
    GROUP_LIFT: ("FUNICULAR", "AERIAL_LIFT"),
    GROUP_AIR: ("AIRPLANE",),
    GROUP_OTHER: ("OTHER",),
}


def motis_transit_modes(groups: Iterable[str] | None) -> list[str]:
    """MOTIS ``transitModes`` for the groups; ``["TRANSIT"]`` when all are asked.

    ``["TRANSIT"]`` is what `motis_client` sends today, so "every group" changes
    nothing for an existing session.
    """
    chosen = validate_groups(None if groups is None else list(groups))
    if chosen == ALL_GROUPS:
        return ["TRANSIT"]
    return [mode for group in chosen for mode in _MOTIS_MODES[group]]
