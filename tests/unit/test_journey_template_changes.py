"""The time to change between two vehicles, on the search page: the "Change"
line of the leg list and the "tight change" note of the card."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.journey.canonical_adapters._common import _CONTINUOUS_MODES

TEMPLATE = Path(__file__).resolve().parents[2] / "app" / "templates" / "journey.html"


def _leg(mode: str, departure: str, arrival: str, origin: str = "A", to: str = "B") -> dict:
    def minutes(clock: str) -> int:
        hours, mins = clock.split(":")
        return int(hours) * 60 + int(mins)

    return {
        "mode": mode,
        "departure": f"2027-01-04T{departure}:00+01:00",
        "arrival": f"2027-01-04T{arrival}:00+01:00",
        "duration_seconds": (minutes(arrival) - minutes(departure)) * 60,
        "from_name": origin,
        "to_name": to,
    }


# Rue Suzanne Noël to the SBB offices in Bern, as eu19 gave it on 28 Dec 2026.
SEEN = [
    _leg("WALK", "08:27", "08:32", "START", "Cognehors"),
    _leg("BUS", "08:32", "08:41", "Cognehors", "Gare La Rochelle - De Gaulle"),
    _leg("WALK", "08:46", "08:48", "Gare La Rochelle - De Gaulle", "La Rochelle"),
    _leg("RAIL", "08:48", "11:37", "La Rochelle", "Paris Montparnasse Hall 1 - 2"),
    _leg("WALK", "11:37", "11:51", "Paris Montparnasse Hall 1 - 2", "Sèvres-Lecourbe"),
    _leg("SUBWAY", "11:51", "12:07", "Sèvres-Lecourbe", "Bercy"),
    _leg("WALK", "12:13", "12:22", "Bercy", "Paris Gare de Lyon"),
    _leg("RAIL", "12:22", "15:26", "Paris Gare de Lyon", "Basel SBB"),
    _leg("WALK", "15:28", "15:30", "Basel SBB", "Basel SBB"),
    _leg("RAIL", "15:30", "16:26", "Basel SBB", "Bern"),
    _leg("WALK", "16:26", "16:28", "Bern", "Bern"),
    _leg("RAIL", "16:30", "16:33", "Bern", "Bern Wankdorf"),
    _leg("WALK", "16:33", "16:38", "Bern Wankdorf", "END"),
]


@pytest.fixture(scope="module")
def script() -> str:
    """The page's own code for the changes, and what it calls."""
    text = TEMPLATE.read_text(encoding="utf-8")
    constants = re.findall(r"^const (?:NOT_A_VEHICLE|TIGHT_CHANGE_S) = .*;$", text, re.M)
    assert len(constants) == 2
    functions = []
    names = "dur _walkNeeded _changes _spareText _isTight _publishedChangeText _changeRowHtml"
    for name in [*names.split(), "tightChangesHtml"]:
        match = re.search(rf"^function {name}\(.*?^}}$", text, re.S | re.M)
        assert match, f"{name} not found in journey.html"
        functions.append(match.group(0))
    escape = re.search(r"^function escHTML\(.*}$", text, re.M)
    assert escape
    return "\n".join([*constants, *functions, escape.group(0)])


def _run(script: str, expression: str) -> object:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    program = f"{script}\nprocess.stdout.write(JSON.stringify({expression}));"
    result = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, check=False, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _changes(script: str, legs: list[dict]) -> object:
    """(leg boarded, minutes between the vehicles, minutes walked, minutes left)"""
    return _run(
        script,
        f"_changes({json.dumps(legs)}).map(c => [c.at, c.total / 60, c.walk / 60, c.spare / 60])",
    )


def test_the_margins_of_the_journey_seen_on_the_live_instance(script: str) -> None:
    """The walk to the 08:48 train ends at 08:48, yet five minutes are left: the
    bus was there at 08:41. The metro at Sèvres-Lecourbe is the one without any."""
    assert _changes(script, SEEN) == [
        [3, 7, 2, 5],
        [5, 14, 14, 0],
        [7, 15, 9, 6],
        [9, 4, 2, 2],
        [11, 4, 2, 2],
    ]


def test_the_card_names_the_station_of_a_tight_change(script: str) -> None:
    note = _run(script, f"tightChangesHtml({json.dumps(SEEN)})")
    assert note == '<span class="change-tight">tight change: Sèvres-Lecourbe</span> · '


def test_two_tight_changes_are_both_named_and_escaped(script: str) -> None:
    legs = [
        _leg("BUS", "08:00", "08:10"),
        _leg("WALK", "08:10", "08:12"),
        _leg("RAIL", "08:12", "09:00", "<b>X</b>"),
        _leg("TRAM", "09:01", "09:30", "Y"),
    ]
    note = _run(script, f"tightChangesHtml({json.dumps(legs)})")
    assert isinstance(note, str)
    assert "tight changes: &lt;b&gt;X&lt;/b&gt;, Y<" in note


def test_a_journey_with_time_at_each_change_has_no_note(script: str) -> None:
    legs = [_leg("RAIL", "08:00", "09:00"), _leg("RAIL", "09:02", "10:00")]
    assert _run(script, f"tightChangesHtml({json.dumps(legs)})") == ""


@pytest.mark.parametrize(
    ("legs", "why"),
    [
        ([], "no leg"),
        ([_leg("WALK", "08:00", "08:20")], "a walk only"),
        ([_leg("WALK", "08:00", "08:05"), _leg("RAIL", "08:05", "09:00")], "a first walk"),
        ([_leg("RAIL", "08:00", "09:00"), _leg("WALK", "09:00", "09:05")], "a last walk"),
        ([_leg("RAIL", "08:00", "09:00"), _leg("RAIL", "09:00", "10:00")], "stays on board"),
        ([_leg("RAIL", "08:00", "09:00"), {"mode": "RAIL", "departure": ""}], "no time given"),
    ],
)
def test_what_is_no_change(script: str, legs: list[dict], why: str) -> None:
    assert _changes(script, legs) == [], why


def _at(leg: dict, end: str, lat: float, lon: float) -> dict:
    return {**leg, f"{end}_lat": lat, f"{end}_lon": lon}


def _change_of(minutes: int, counted: int, metres: float) -> list[dict]:
    """Two trains `minutes` apart, their stops `metres` apart, the engine counting `counted`."""
    return [
        _at(_leg("RAIL", "08:00", "09:00"), "to", 47.378, 8.54),
        _leg("WALK", "09:00", f"09:{counted:02}"),
        _at(
            _leg("RAIL", f"09:{minutes:02}", "10:00", "Zürich HB"),
            "from",
            47.378 + metres / 111320,
            8.54,
        ),
    ]


@pytest.mark.parametrize(
    ("minutes", "counted", "metres", "text", "tight"),
    [
        (7, 7, 80, "Change: 7m — the minimum time to change here", False),  # published
        (4, 4, 0, "Change: 4m — the minimum time to change here", False),  # given by the build
        (10, 7, 80, "Change: 10m — 7m minimum, 3m to spare", False),
        (5, 7, 80, "Change: 5m — 7m minimum, 2m too short", True),
        (14, 14, 970, "Change: 14m — 14m to walk, no time to spare", True),  # Sèvres-Lecourbe
        (4, 4, 200, "Change: 4m — 4m to walk, no time to spare", True),
        (2, 2, 0, "Change: 2m — 2m to walk, no time to spare", True),  # MOTIS's own two minutes
    ],
)
def test_a_minimum_time_kept_is_not_a_tight_change(
    script: str, minutes: int, counted: int, metres: float, text: str, tight: bool
) -> None:
    """What the engine counts is far more than the walk: the margin is in it."""
    legs = json.dumps(_change_of(minutes, counted, metres))
    html = _run(script, f"_changes({legs}).map(_changeRowHtml).join('')")
    assert isinstance(html, str)
    assert re.sub(r"<[^>]+>", "", html) == text
    note = _run(script, f"tightChangesHtml({legs})")
    assert ("Zürich HB" in str(note)) is tight


def test_every_mode_the_server_calls_no_ride_is_no_vehicle_here(script: str) -> None:
    modes = ["", *_CONTINUOUS_MODES]
    assert _run(script, f"{json.dumps(modes)}.filter(m => !NOT_A_VEHICLE.test(m))") == []
    rides = ["RAIL", "BUS", "TRAM", "SUBWAY", "COACH", "CABLE_CAR", "FERRY"]
    assert _run(script, f"{json.dumps(rides)}.filter(m => NOT_A_VEHICLE.test(m))") == []


@pytest.mark.parametrize(
    ("change", "text", "tight"),
    [
        ({"total": 420, "walk": 120, "spare": 300}, "Change: 7m — 2m to walk, 5m to spare", False),
        ({"total": 240, "walk": 0, "spare": 240}, "Change: 4m — 4m to spare", False),
        (
            {"total": 840, "walk": 840, "spare": 0},
            "Change: 14m — 14m to walk, no time to spare",
            True,
        ),
        ({"total": 60, "walk": 180, "spare": -120}, "Change: 1m — 3m to walk, 2m too short", True),
    ],
)
def test_the_change_line(script: str, change: dict, text: str, tight: bool) -> None:
    html = _run(script, f"_changeRowHtml({json.dumps(change)})")
    assert isinstance(html, str)
    assert re.sub(r"<[^>]+>", "", html) == text
    assert ("change-tight" in html) is tight


def test_the_line_stands_above_the_vehicle_it_leads_to() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "`${changes.get(i) || ''}<div class=\"leg-row\">" in text
    # Every card that offers the leg list carries the note.
    assert text.count("${tightChangesHtml(") == text.count("▸ click for leg detail</span>")


@pytest.mark.parametrize(
    ("minutes", "boards", "text", "tight"),
    [
        (15, "09:08", '15m asked by SNCF, <span class="change-tight">7m too short</span>', True),
        (15, "09:15", "15m asked by SNCF", False),
        (5, "09:08", "5m asked by SNCF, 3m to spare", False),
        (0, "09:08", "no minimum for SNCF, 8m to spare", False),
        (None, "09:30", '<span class="change-tight">not allowed by SNCF</span>', True),
    ],
)
def test_a_time_the_railway_publishes_decides(
    script: str, minutes: int | None, boards: str, text: str, tight: bool
) -> None:
    """MOTIS can plan with less than SNCF asks (app/sncf_change_times.py): Paris Gare de
    Lyon, 15 minutes from one TGV to another, 5 in the engine."""
    legs = [
        _leg("RAIL", "08:00", "09:00"),
        _leg("WALK", "09:00", "09:05"),
        {
            **_leg("RAIL", boards, "10:00", "Paris Gare de Lyon"),
            "change_minimum": {"minutes": minutes, "by": "SNCF"},
        },
    ]
    row = _run(script, f"_changes({json.dumps(legs)}).map(_changeRowHtml)[0]")
    assert isinstance(row, str)
    assert row.endswith(f" — {text}</div>")
    note = _run(script, f"tightChangesHtml({json.dumps(legs)})")
    assert ("Paris Gare de Lyon" in str(note)) is tight


def test_the_view_gives_each_ride_the_published_time_of_its_change() -> None:
    view = TEMPLATE.parents[1] / "static" / "js" / "canonical_view.js"
    journey = {"id": "j1", "legs": [{"kind": "timed"}, {"kind": "transfer"}, {"kind": "timed"}]}
    known = {"j1": {"2": {"minutes": 10, "by": "SNCF"}, "9": {"minutes": 1, "by": "SNCF"}}}
    for payload, read in (
        ({"trips": [{"best": journey}]}, "trips[0].best"),
        ({"federated_trips": [journey]}, "federated_trips[0]"),
    ):
        answer = json.dumps({**payload, "change_minimums": known})
        found = _run(
            view.read_text(encoding="utf-8"),
            f"CanonicalView.fromFanout({answer}).{read}.legs.map(l => l.change_minimum || null)",
        )
        assert found == [None, None, {"minutes": 10, "by": "SNCF"}]
