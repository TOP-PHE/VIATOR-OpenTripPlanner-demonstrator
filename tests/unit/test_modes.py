"""Tests for `app.modes` — the one mode vocabulary (docs/multimodal-sessions-design.md, step 1).

The module is stand-alone, so the tests that matter most are the ones holding it
equal to the code it is meant to replace later: the rail rule of the cross-border
filter, and the non-transit set of `trip_normalize`.
"""

from __future__ import annotations

import pytest

from app import modes
from app.gtfs_cross_border_filter import _is_rail_route_type
from app.journey import trip_normalize

# ─────────────────────── vocabulary shape ───────────────────────


def test_every_transit_mode_is_in_exactly_one_group() -> None:
    listed = [m for group_modes in modes.GROUP_MODES.values() for m in group_modes]
    assert len(listed) == len(set(listed))
    assert set(listed) == modes.TRANSIT_MODES
    assert not modes.TRANSIT_MODES & modes.NON_TRANSIT_MODES


def test_non_transit_set_is_the_journey_codes_set() -> None:
    assert modes.NON_TRANSIT_MODES == trip_normalize._NON_TRANSIT_MODES


def test_documented_leg_vocabulary_is_canonical() -> None:
    # CLAUDE.md §3 "Mode vocabulary".
    for word in ("RAIL", "BUS", "TRAM", "SUBWAY", "FERRY", "COACH"):
        assert modes.normalize_leg_mode(word) == word
    assert modes.normalize_leg_mode("WALK") == "WALK"


def test_catalogue_words_other_than_bike_are_groups() -> None:
    assert modes.CATALOGUE_MODES - {"bike"} <= set(modes.ALL_GROUPS)


# ─────────────────────── GTFS route_type ───────────────────────


@pytest.mark.parametrize(
    ("route_type", "mode", "group"),
    [
        ("0", "TRAM", "urban"),
        ("1", "SUBWAY", "urban"),
        ("2", "RAIL", "rail"),
        ("3", "BUS", "bus"),
        ("4", "FERRY", "ferry"),
        ("5", "CABLE_CAR", "urban"),
        ("6", "AERIAL_LIFT", "lift"),
        ("7", "FUNICULAR", "lift"),
        ("11", "TROLLEYBUS", "bus"),
        ("12", "MONORAIL", "urban"),
        ("100", "RAIL", "rail"),
        ("101", "RAIL", "rail"),  # high speed
        ("109", "RAIL", "rail"),  # suburban railway
        ("117", "RAIL", "rail"),
        ("200", "COACH", "bus"),
        ("401", "SUBWAY", "urban"),
        ("405", "MONORAIL", "urban"),
        ("700", "BUS", "bus"),
        ("704", "BUS", "bus"),
        ("800", "TROLLEYBUS", "bus"),
        ("900", "TRAM", "urban"),
        ("1000", "FERRY", "ferry"),
        ("1100", "AIRPLANE", "air"),
        ("1200", "FERRY", "ferry"),
        ("1300", "AERIAL_LIFT", "lift"),
        ("1400", "FUNICULAR", "lift"),
        ("1500", "OTHER", "other"),  # taxi
        ("1700", "OTHER", "other"),  # what MOTIS gives a NeTEx Line with no mode
        ("118", "OTHER", "other"),
        ("8", "OTHER", "other"),
    ],
)
def test_route_type_mode_and_group(route_type: str, mode: str, group: str) -> None:
    assert modes.mode_for_route_type(route_type) == mode
    assert modes.group_for_route_type(route_type) == group


@pytest.mark.parametrize("cell", ["", "  ", "rail", "2.0", "²", None, True, 2.0])
def test_a_cell_that_is_not_a_number_has_no_mode(cell: object) -> None:
    assert modes.mode_for_route_type(cell) is None
    assert modes.group_for_route_type(cell) is None
    assert not modes.route_type_in_groups(cell, modes.ALL_GROUPS)


def test_int_and_padded_string_read_alike() -> None:
    assert modes.mode_for_route_type(2) == modes.mode_for_route_type(" 2 ") == "RAIL"


def test_rail_group_is_exactly_the_cross_border_filters_rail_rule() -> None:
    cells: list[str | None] = [str(n) for n in range(-5, 2000)]
    cells += [None, "", " 2 ", "x", "2.0", "0102", "+2", "1_00", "²"]
    for cell in cells:
        ours = modes.route_type_in_groups(cell, ["rail"])
        assert ours == _is_rail_route_type(cell), cell


def test_route_type_in_groups() -> None:
    assert modes.route_type_in_groups("0", ["urban", "bus"])
    assert modes.route_type_in_groups("3", ["urban", "bus"])
    assert not modes.route_type_in_groups("2", ["urban", "bus"])
    assert not modes.route_type_in_groups("2", [])


# ─────────────────────── engine leg modes ───────────────────────


@pytest.mark.parametrize(
    ("raw", "canonical", "group"),
    [
        ("HIGHSPEED_RAIL", "RAIL", "rail"),
        ("LONG_DISTANCE", "RAIL", "rail"),
        ("NIGHT_RAIL", "RAIL", "rail"),
        ("REGIONAL_RAIL", "RAIL", "rail"),
        ("REGIONAL_FAST_RAIL", "RAIL", "rail"),
        ("SUBURBAN", "RAIL", "rail"),
        ("METRO", "SUBWAY", "urban"),
        ("tram", "TRAM", "urban"),
        (" Bus ", "BUS", "bus"),
        ("COACH", "COACH", "bus"),
        ("TROLLEYBUS", "TROLLEYBUS", "bus"),
        ("GONDOLA", "AERIAL_LIFT", "lift"),
        ("AREAL_LIFT", "AERIAL_LIFT", "lift"),
        ("FUNICULAR", "FUNICULAR", "lift"),
        ("water", "FERRY", "ferry"),
        ("AIRPLANE", "AIRPLANE", "air"),
        ("OTHER", "OTHER", "other"),
        ("ODM", "OTHER", "other"),
        ("something new", "OTHER", "other"),
    ],
)
def test_engine_words(raw: str, canonical: str, group: str) -> None:
    assert modes.normalize_leg_mode(raw) == canonical
    assert modes.group_of(raw) == group
    assert modes.is_transit(raw)


@pytest.mark.parametrize("raw", ["WALK", "walk", "TRANSFER", "", "  ", None, 3])
def test_non_transit_legs(raw: object) -> None:
    assert not modes.is_transit(raw)
    assert modes.group_of(raw) is None


def test_every_alias_points_at_a_canonical_mode() -> None:
    for word, target in modes._LEG_MODE_ALIASES.items():
        assert word == word.upper()
        assert word not in modes.TRANSIT_MODES
        assert target in modes.TRANSIT_MODES


# ─────────────────────── operator choices ───────────────────────


def test_validate_groups_orders_and_dedupes() -> None:
    assert modes.validate_groups(["bus", "Rail", " urban ", "bus"]) == ("rail", "urban", "bus")
    assert modes.validate_groups(None) == modes.ALL_GROUPS
    assert modes.validate_groups(("ferry",)) == ("ferry",)


@pytest.mark.parametrize("bad", ["rail", [], ["bike"], ["rail", 3], 5, ["RAIL", "metro"]])
def test_validate_groups_refuses(bad: object) -> None:
    with pytest.raises(ValueError, match="modes"):
        modes.validate_groups(bad)


def test_groups_from_rail_only() -> None:
    assert modes.groups_from_rail_only(True) == ("rail",)
    assert modes.groups_from_rail_only(False) == modes.ALL_GROUPS


# ─────────────────────── MOTIS query modes ───────────────────────


def test_motis_modes_for_every_group_is_todays_value() -> None:
    assert modes.motis_transit_modes(None) == ["TRANSIT"]
    assert modes.motis_transit_modes(modes.ALL_GROUPS) == ["TRANSIT"]


def test_motis_modes_for_some_groups() -> None:
    assert modes.motis_transit_modes(["urban", "rail"]) == [
        "HIGHSPEED_RAIL",
        "LONG_DISTANCE",
        "NIGHT_RAIL",
        "REGIONAL_RAIL",
        "SUBURBAN",
        "SUBWAY",
        "TRAM",
    ]


def test_motis_modes_come_back_into_the_group_they_were_asked_for() -> None:
    assert set(modes._MOTIS_MODES) == set(modes.ALL_GROUPS)
    for group, motis_words in modes._MOTIS_MODES.items():
        for word in motis_words:
            assert modes.group_of(word) == group, word
        # Never MOTIS's aliases: its RAIL alias also covers the subway.
        assert "RAIL" not in motis_words
        assert "TRANSIT" not in motis_words
