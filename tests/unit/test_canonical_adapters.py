"""#303 — the four adapters fill the canonical fields right.

PR 2 proved, on these fixtures, that `to_trip_dict(adapter(raw))` equalled each client's own
normaliser key for key. Since PR 3a the clients' normalisers ARE the adapter plus that bridge,
so that comparison would only compare the bridge with itself: the clients' own tests
(`test_motis_client.py`, `test_hafas_client.py`, `test_ojp_client.py`,
`test_journey_stop_id_routing.py`) pin the dict values, and these tests pin the new fields.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.journey.canonical import CanonicalJourney, TransportMode, mode_family
from app.journey.canonical_adapters import hafas_adapter, motis_adapter, ojp_adapter, otp_adapter
from app.journey.matching.identifiers import Agreement, compare_services
from app.network_coverage import oebb_journeys
from tests.unit import canonical_fixtures as fx

# ── MOTIS ──────────────────────────────────────────────────────────────────────────────


def _motis() -> list[CanonicalJourney]:
    return motis_adapter.journeys_from_plan(fx.MOTIS_PLAN, session_id="eu19")


def test_motis_sub_modes_fold_into_the_rail_family_and_keep_their_spelling() -> None:
    s7 = _motis()[0].legs[1]
    assert s7.service is not None
    assert s7.service.mode is TransportMode.RAIL
    assert s7.source_mode == "REGIONAL_RAIL"
    assert _motis()[1].legs[0].service.mode is TransportMode.RAIL  # HIGHSPEED_RAIL


def test_motis_stop_identity_platform_parent_and_uic() -> None:
    s7 = _motis()[0].legs[1]
    graz = s7.origin.stop_place
    assert graz is not None
    assert graz.ref == "styria_at:46:4012:0:3"
    assert graz.parent_ref == "styria_at:46:4012"
    assert graz.source == "motis:styria"
    assert graz.uic is None  # Styria's NeTEx carries no UIC: the case station resolution is for
    eurostar = _motis()[1].legs[0]
    assert eurostar.origin.stop_place.uic == "8400058"  # from stopCode
    assert eurostar.origin.stop_place.codes == {"GTFS_STOP_CODE": "8400058"}
    assert _motis()[1].legs[2].origin.stop_place.uic == "8814001"  # from the id


def test_motis_service_and_operator() -> None:
    s7 = _motis()[0].legs[1].service
    assert s7 is not None
    assert (s7.line, s7.published_name, s7.feed) == ("S7", "S7", "styria")
    assert s7.operator is not None
    assert s7.operator.name == "GKB"
    eurostar = _motis()[1].legs[0].service
    assert eurostar.operator.name == "EUROSTAR"  # the DELFI code prefix is removed
    assert eurostar.train_number is None  # the answer has no `tripShortName`


@pytest.mark.parametrize(
    ("short_name", "line", "number"),
    [
        # As the feeds write it (public rail feeds and the NAP NeTEx files, 2026-12-22).
        ("9423", "FRPNO -> DEBEC", "9423"),  # Eurostar
        ("ICE 15", "79", "15"),  # DELFI
        ("083651", "RB56", "83651"),  # DELFI, padded
        ("09725", "AVE", "9725"),  # Renfe, padded
        ("004105", "IC", "4105"),  # Rejseplanen, padded
        ("TGV 6461", "TGV", "6461"),  # Ouigo España
        ("RJ 251", "RJ 251", "251"),  # Austrian railways
        ("R1 - 10101", "R1", "10101"),  # Trenord
        ("E (HL 8002)", "E", "8002"),  # Finnish commuter trains
        ("113 Silesia (Px61)", "EC", "113"),  # Polish trains
        ("8410", "S7", "8410"),  # Styria's GKB
        ("834358", "P54", "34358"),  # a TER in the Swiss file
        ("IC 801 MECSEK", None, "801"),
        ("601A", "IC", "601A"),
        ("881854", "SUD_IV15", "81854"),  # ZOU: TER 81854
        ("732277", "RS11", "732277"),  # a six-digit number that is no TER's
        # No single train number.
        ("0", "IC", None),  # NMBS: MOTIS's number for a file without one
        ("", "IC", None),
        (None, "IC", None),
        ("Tallinn - Rapla", "R21", None),  # Elron
        ("50438/9", "AR", None),  # Polish trains: 50438 and 50439
        ("5402/3 Ex04", "EIP", None),
        ("141568-141569", "C", None),  # Transilien, two numbers
        ("PPIT22", "B", None),  # Île-de-France: a mission code
        ("EC 141 / 142", "EC", None),
        ("AW303100", "TfW Rail", None),  # Great Britain: an internal code
        ("3100007", "Wendelsteinbahn", None),
        ("S 7", "S7", None),  # the line, not a train
        ("78", "78", None),
    ],
)
def test_motis_train_number_as_the_feeds_write_it(
    short_name: str | None, line: str | None, number: str | None
) -> None:
    assert motis_adapter.train_number_from(short_name, line) == number


def _motis_service(mode: str, **fields: Any) -> Any:
    plan = copy.deepcopy(fx.MOTIS_PLAN)
    plan["itineraries"][0]["legs"][1].update(mode=mode, **fields)
    return motis_adapter.journeys_from_plan(plan, session_id="eu19")[0].legs[1].service


def test_motis_train_number_is_read_on_rail_legs_only() -> None:
    s7 = _motis_service("REGIONAL_RAIL", tripShortName="4512")
    assert (s7.train_number, s7.line, s7.published_name) == ("4512", "S7", "S7")
    assert _motis_service("HIGHSPEED_RAIL", tripShortName="ICE 15").train_number == "15"
    for mode in ("BUS", "TRAM", "SUBWAY", "FERRY"):
        assert _motis_service(mode, tripShortName="4512").train_number is None


def test_motis_train_number_agrees_with_oebbs_on_the_same_train() -> None:
    """The case this field is for: MOTIS's line code says nothing, both numbers do."""
    rj = _hafas()[0].legs[0].service
    same = _motis_service("HIGHSPEED_RAIL", routeShortName="83", tripShortName="RJ 1141")
    other = _motis_service("HIGHSPEED_RAIL", routeShortName="83", tripShortName="001143")
    unnumbered = _motis_service("HIGHSPEED_RAIL", routeShortName="83", tripShortName="0")
    assert compare_services(same, rj).agreement is Agreement.AGREE
    assert compare_services(other, rj).agreement is Agreement.CONFLICT
    assert compare_services(unnumbered, rj).kind != "number"


def test_motis_journeys_say_which_adapter_read_them() -> None:
    assert {journey.source.adapter_version for journey in _motis()} == {2}


def test_motis_leg_kinds_and_the_walk_only_journey() -> None:
    first, eurostar, walk_only = _motis()
    assert [leg.kind for leg in first.legs] == ["continuous", "timed"]
    assert first.legs[0].origin.kind == "coordinate"
    assert [leg.kind for leg in eurostar.legs] == ["timed", "transfer", "timed"]
    assert eurostar.legs[1].continuous_mode == "WALK"
    assert eurostar.legs[1].source_mode == "TRANSFER"
    assert eurostar.legs[0].distance_meters is None  # MOTIS gives no distance
    assert walk_only.first_boarding is None
    assert walk_only.transit_duration_seconds is None
    assert walk_only.fingerprint().spine_key == ""


# ── OTP ────────────────────────────────────────────────────────────────────────────────


def test_otp_times_from_epoch_milliseconds_are_utc() -> None:
    journey = otp_adapter.journeys_from_plan(fx.OTP_PLAN)[0]
    assert journey.departure.timetabled == datetime(2026, 5, 18, 8, 31, tzinfo=UTC)
    assert journey.legs[1].departure.timetabled == datetime(2026, 5, 18, 8, 34, tzinfo=UTC)


def test_otp_stops_service_and_kinds() -> None:
    direct, change = otp_adapter.journeys_from_plan(fx.OTP_PLAN, session_id="nap-ch-rail")
    bern = direct.legs[1].origin.stop_place
    assert (bern.ref, bern.source, bern.uic) == ("SBB:8507000:0:7", "otp:SBB", "8507000")
    ir15 = direct.legs[1].service
    assert (ir15.line, ir15.feed, ir15.operator.ref) == ("IR15", "SBB", "SBB:11")
    assert direct.legs[0].kind == "continuous"
    assert direct.legs[0].distance_meters == pytest.approx(212.4)
    assert [leg.kind for leg in change.legs] == ["timed", "transfer", "timed"]
    assert change.source.session_id == "nap-ch-rail"
    assert change.transfer_count == 1


# ── HAFAS ──────────────────────────────────────────────────────────────────────────────


def _hafas() -> list[CanonicalJourney]:
    return hafas_adapter.journeys_from_trip_search(fx.HAFAS_TRIP_SEARCH)


def test_hafas_vienna_local_times_become_utc_once() -> None:
    rj, s7, night = _hafas()
    assert rj.departure.timetabled == datetime(2026, 6, 28, 6, 0, tzinfo=UTC)  # CEST
    assert s7.legs[1].departure.timetabled == datetime(2026, 11, 3, 8, 14, tzinfo=UTC)  # CET
    # Day-roll prefix: 02:00 Vienna on the 4th = 01:00 UTC.
    assert night.arrival.timetabled == datetime(2026, 11, 4, 1, 0, tzinfo=UTC)


def test_hafas_stop_number_from_ext_id_never_from_the_lid_coordinates() -> None:
    """The number is ÖBB's `extId`, never a coordinate of the lid. It is not a UIC: these stops'
    `gidL` state none (Graz Hbf's EVA 8100173; its MERITS code is 8103171), so they are placed by
    the station module or by position (`test_oebb_stop_numbers.py`)."""
    rj, s7, night = _hafas()
    wien = rj.legs[0].origin.stop_place
    assert (wien.uic, wien.codes) == (None, {"OEBB_EXT": "8103000"})
    graz = s7.legs[1].origin.stop_place
    assert (graz.uic, graz.codes) == (None, {"OEBB_EXT": "8100173"})
    terminal = night.legs[0].origin.stop_place
    assert terminal.uic is None
    assert terminal.unresolved_token == "OEBB:904050"


def test_hafas_service_keeps_label_line_category_and_train_number_apart() -> None:
    rj = _hafas()[0].legs[0].service
    assert (rj.published_name, rj.line, rj.train_number) == ("RJ 1141", "RJ", "1141")
    assert rj.product_category.code == "RJ"
    assert rj.operator.name == "ÖBB-Personenverkehr AG"
    s7 = _hafas()[1].legs[1].service
    assert (s7.published_name, s7.line, s7.train_number) == ("S 7", "S 7", "4512")
    assert s7.mode is TransportMode.RAIL
    assert s7.destination_text == "Köflach Bahnhof"
    bus = _hafas()[2].legs[0].service
    assert bus.mode is TransportMode.BUS
    assert bus.train_number is None


def test_hafas_sections_walk_transfer_unknown_and_dropped_connections() -> None:
    journeys = _hafas()
    assert len(journeys) == 3  # the connection without a date is dropped
    s7 = journeys[1]
    assert [leg.kind for leg in s7.legs] == ["continuous", "timed", "continuous"]
    assert s7.legs[0].distance_meters == 410.0
    assert s7.legs[0].duration_seconds == 240
    unknown = s7.legs[2]
    assert (unknown.source_mode, unknown.continuous_mode) == (None, None)
    assert [leg.kind for leg in journeys[2].legs] == ["timed", "transfer", "timed"]
    assert journeys[2].source_transfer_count == 1
    assert all(j.source.role == "reference" for j in journeys)


def test_hafas_numeric_product_category_does_not_break_the_adapter() -> None:
    payload = copy.deepcopy(fx.HAFAS_TRIP_SEARCH)
    payload["svcResL"][0]["res"]["common"]["prodL"][0]["prodCtx"]["catOut"] = 7
    leg = hafas_adapter.journeys_from_trip_search(payload)[0].legs[0]
    assert leg.source_mode == "7"
    assert leg.service.mode is TransportMode.OTHER


def test_hafas_adapter_gives_coverage_what_its_own_parser_gave() -> None:
    """One HAFAS adapter for /journey and coverage (design §5.3). Since #303 PR 4a the coverage
    check reads ÖBB's answer through it (`oebb_journeys`); the values below are what the
    check's own parser (deleted) gave for this answer, read off it before it went, with its two
    differences: a connection without a date is dropped (it was kept as an empty itinerary),
    and a time past midnight is the next day's (`01020000` was read as 01:02 on the same day).
    """
    vienna = ZoneInfo("Europe/Vienna")

    def wall_clock(instant: str) -> str:
        # The old parser kept Vienna wall clock; the scorer now reads UTC instants.
        return datetime.fromisoformat(instant).astimezone(vienna).strftime("%Y-%m-%dT%H:%M")

    journeys = _hafas()
    scored = [oebb_journeys.scoring_legs(journey) for journey in journeys]
    assert [
        [
            (
                leg["mode"],
                leg["from_stop_id"],
                leg["to_stop_id"],
                wall_clock(leg["departure"]),
                wall_clock(leg["arrival"]),
                leg["route_short_name"],
            )
            for leg in legs
        ]
        for legs in scored
    ] == [
        [("RAIL", "UIC:8103000", "UIC:8100002", "2026-06-28T08:00", "2026-06-28T10:45", "RJ 1141")],
        [
            ("WALK", "UIC:8100174", "UIC:8100173", "2026-11-03T09:10", "2026-11-03T09:14", None),
            ("RAIL", "UIC:8100173", "UIC:8101134", "2026-11-03T09:14", "2026-11-03T10:11", "S 7"),
            # Coverage calls an unknown section TRANSIT (the canonical leg has no mode).
            ("TRANSIT", "UIC:8101134", "UIC:8101134", "2026-11-03T10:11", "2026-11-03T10:11", None),
        ],
        [
            (
                "BUS",
                "OEBB:904050",
                "UIC:8103000",
                "2026-11-03T23:30",
                "2026-11-03T23:45",
                "Bus 34E",
            ),
            ("WALK", "UIC:8103000", "UIC:8103000", "2026-11-03T23:45", "2026-11-03T23:50", None),
            # The old parser: arrival "2026-11-03T01:02".
            (
                "RAIL",
                "UIC:8103000",
                "UIC:8100002",
                "2026-11-03T23:50",
                "2026-11-04T02:00",
                "RJ 1141",
            ),
        ],
    ]
    # The scorer's instants are the canonical legs' own.
    for journey, legs in zip(journeys, scored, strict=True):
        for leg, scored_leg in zip(journey.legs, legs, strict=True):
            assert leg.departure is not None
            assert datetime.fromisoformat(scored_leg["departure"]) == leg.departure.timetabled


def test_hafas_empty_or_malformed_payloads_give_no_journey() -> None:
    assert hafas_adapter.journeys_from_trip_search({}) == []
    assert hafas_adapter.journeys_from_trip_search({"svcResL": [{"res": {}}]}) == []


# ── OJP ────────────────────────────────────────────────────────────────────────────────


def _ojp() -> list[CanonicalJourney]:
    return ojp_adapter.journeys_from_trip_delivery(fx.OJP_TRIP_DELIVERY)


def test_ojp_sloid_and_bare_numbers_give_uics() -> None:
    first, aarau, ir15 = _ojp()
    bern = first.legs[1].origin.stop_place
    assert (bern.uic, bern.codes) == ("8507000", {"SLOID": "ch:1:sloid:7000:4:8"})
    assert aarau.legs[0].origin.stop_place.uic == "8502113"
    assert ir15.legs[0].destination.stop_place.uic == "8501008"


def test_ojp_leg_kinds_follow_the_elements() -> None:
    first, aarau, _ = _ojp()
    assert [leg.kind for leg in first.legs] == ["continuous", "timed", "continuous"]
    assert first.legs[0].departure is None  # OJP gives no time on its walk legs
    assert first.legs[0].distance_meters == 221.0
    assert first.legs[0].origin.kind == "coordinate"
    assert aarau.legs[0].kind == "transfer"


def test_ojp_service_fields() -> None:
    ic1 = _ojp()[0].legs[1].service
    assert (ic1.line, ic1.published_name, ic1.train_number) == ("IC1", "IC1", None)
    assert ic1.product_category.name == "InterCity"
    assert ic1.product_category.code == "IC"  # from Mode/ShortName
    assert ic1.operator.ref == "11"
    ir15 = _ojp()[2].legs[0].service
    assert (ir15.line, ir15.published_name, ir15.train_number) == ("IR15", "IR 15", "2515")
    assert ir15.product_category.code == "IR"


def test_ojp_unsafe_or_broken_xml_gives_no_journey() -> None:
    assert ojp_adapter.journeys_from_trip_delivery("<not-xml") == []
    entity = '<!DOCTYPE x [<!ENTITY e "boom">]><OJP xmlns="http://www.vdv.de/ojp">&e;</OJP>'
    assert ojp_adapter.journeys_from_trip_delivery(entity) == []


# ── modes ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("source_mode", "family"),
    [
        ("RAIL", TransportMode.RAIL),
        ("HIGHSPEED_RAIL", TransportMode.RAIL),
        ("REGIONAL_FAST_RAIL", TransportMode.RAIL),
        ("LONG_DISTANCE", TransportMode.RAIL),
        ("SUBURBAN", TransportMode.RAIL),
        ("urbanRail", TransportMode.RAIL),
        ("TROLLEYBUS", TransportMode.BUS),
        ("coach", TransportMode.COACH),
        ("STREETCAR", TransportMode.TRAM),
        ("METRO", TransportMode.SUBWAY),
        ("UNDERGROUND", TransportMode.SUBWAY),
        ("WATER", TransportMode.FERRY),
        ("GONDOLA", TransportMode.CABLEWAY),
        ("AERIAL_LIFT", TransportMode.CABLEWAY),
        ("FUNICULAR", TransportMode.FUNICULAR),
        ("AIRPLANE", TransportMode.AIR),
        ("TRANSIT", TransportMode.OTHER),
        ("", TransportMode.OTHER),
        (None, TransportMode.OTHER),
    ],
)
def test_mode_family(source_mode: str | None, family: TransportMode) -> None:
    assert mode_family(source_mode) is family
