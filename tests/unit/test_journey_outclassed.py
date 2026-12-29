"""Which journeys the search page folds away (app/journey/outclassed.py), and
the page's part: the list in time order, the folded journeys under it."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from app.journey.canonical import CanonicalJourney
from app.journey.outclassed import is_outclassed, outclassed_slots
from tests.unit.matching_journeys import at, journey, ride

TEMPLATE = Path(__file__).resolve().parents[2] / "app" / "templates" / "journey.html"


def _trip(name: str, departure: str, arrival: str, changes: int) -> CanonicalJourney:
    """A journey of `changes` + 1 rides, one minute each but the last."""
    legs = []
    start = at(departure)
    for n in range(changes):
        minute = start + timedelta(minutes=n)
        legs.append((minute, minute + timedelta(minutes=1)))
    legs.append((start + timedelta(minutes=changes), at(arrival)))

    def clock(moment) -> str:
        minutes = int((moment - at("00:00")).total_seconds()) // 60
        return f"{minutes // 60}:{minutes % 60:02d}"

    return journey(
        name,
        *(ride(f"S{n}", f"S{n + 1}", clock(a), clock(b)) for n, (a, b) in enumerate(legs)),
    )


def _folded(*trips: CanonicalJourney) -> list[str]:
    marks = outclassed_slots([{"one": trip} for trip in trips])
    return [trip.id for trip, mark in zip(trips, marks, strict=True) if mark]


def test_the_search_seen_on_the_live_instance() -> None:
    """La Rochelle to Bern on fr-ch-all-motis, 28 Dec 2026: hours past 24 are
    the next day. The 19 h 47 and the 15 h 11 journeys save changes only."""
    assert _folded(
        _trip("10:26-19:08", "10:26", "19:08", 5),
        _trip("13:01-08:48", "13:01", "32:48", 4),
        _trip("13:01-22:40", "13:01", "22:40", 5),
        _trip("13:01-22:08", "13:01", "22:08", 6),
        _trip("16:37-07:48", "16:37", "31:48", 5),
        _trip("16:37-06:08", "16:37", "30:08", 6),
        _trip("19:01-08:24", "19:01", "32:24", 7),
    ) == ["13:01-08:48", "16:37-07:48"]


def test_a_saved_change_is_worth_one_hour() -> None:
    fast = _trip("fast", "08:00", "12:00", 3)
    assert not is_outclassed(_trip("one saved, 60 min", "08:00", "13:00", 2), [fast])
    assert is_outclassed(_trip("one saved, 61 min", "08:00", "13:01", 2), [fast])
    assert not is_outclassed(_trip("two saved, 61 min", "08:00", "13:01", 1), [fast])


def test_a_slower_journey_that_saves_nothing_is_outclassed() -> None:
    fast = _trip("fast", "08:00", "12:00", 2)
    assert is_outclassed(_trip("as many changes", "07:55", "12:00", 2), [fast])


def test_a_journey_at_other_times_is_kept() -> None:
    fast = _trip("fast", "08:00", "12:00", 2)
    assert not is_outclassed(_trip("leaves later", "08:01", "20:00", 2), [fast])
    assert not is_outclassed(_trip("arrives earlier", "01:00", "11:59", 2), [fast])


def test_two_equal_journeys_are_both_kept() -> None:
    assert _folded(_trip("a", "08:00", "12:00", 2), _trip("b", "08:00", "12:00", 2)) == []


def test_a_journey_without_a_change_is_kept() -> None:
    fast = _trip("fast", "08:00", "10:00", 1)
    assert not is_outclassed(_trip("direct", "07:00", "14:00", 0), [fast])


def test_a_night_train_is_kept() -> None:
    slow = _trip("night", "20:00", "33:00", 1)
    fast = _trip("fast", "28:00", "32:30", 2)
    assert is_outclassed(slow, [fast])
    legs = [leg.model_copy(update={"source_mode": "NIGHT_RAIL"}) for leg in slow.legs]
    assert not is_outclassed(slow.model_copy(update={"legs": legs}), [fast])


def test_a_journey_without_a_time_is_neither_folded_nor_folds() -> None:
    fast = _trip("fast", "08:00", "12:00", 2)
    untimed = _trip("untimed", "07:00", "20:00", 2).model_copy(update={"arrival": None})
    assert not is_outclassed(untimed, [fast])
    assert not is_outclassed(_trip("slow", "07:00", "20:00", 2), [untimed])


def test_one_session_s_answer_never_folds_another_s() -> None:
    slow = _trip("slow", "08:00", "20:00", 2)
    fast = _trip("fast", "08:00", "12:00", 2)
    assert outclassed_slots([{"eu19": slow}, {"fr-ch": fast}]) == [False, False]
    assert outclassed_slots([{"eu19": slow}, {"eu19": fast}]) == [True, False]
    # Found by both, beaten in one of them only: kept.
    assert outclassed_slots([{"eu19": slow, "fr-ch": slow}, {"eu19": fast}]) == [False, False]


# ─────────────────────────────── the page ───────────────────────────────


@pytest.fixture(scope="module")
def template_text() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def _function(text: str, name: str) -> str:
    match = re.search(rf"^function {name}\(.*?^}}$", text, re.S | re.M)
    assert match, f"{name} not found in journey.html"
    return match.group(0)


def _run(program: str) -> object:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, check=False, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_the_list_is_in_time_order_with_the_folded_journeys_under_it(template_text: str) -> None:
    """Each card keeps its place in `payload.trips`, which the {} button reads."""
    trips = [
        {"best": {"departure_at": "2027-01-04T12:01Z", "arrival_at": "b"}, "outclassed": False},
        {"best": {"departure_at": "2027-01-04T12:01Z", "arrival_at": "c"}, "outclassed": True},
        {"best": {"departure_at": "2027-01-04T12:01Z", "arrival_at": "a"}, "outclassed": False},
        {"best": {"departure_at": "2027-01-04T09:26Z", "arrival_at": "a"}, "outclassed": False},
    ]
    html = _run(
        _function(template_text, "_foldedHtml")
        + _function(template_text, "_tripListHtml")
        + f"\nprocess.stdout.write(JSON.stringify(_tripListHtml({json.dumps(trips)},"
        " (t, i) => `[${i}]`)));"
    )
    assert isinstance(html, str)
    listed, folded = html.split("<details", 1)
    assert listed == "[3][2][0]"
    assert "1 much slower journey <" in folded
    assert re.findall(r"\[\d\]", folded) == ["[1]"]


def test_nothing_to_fold_adds_nothing(template_text: str) -> None:
    program = _function(template_text, "_foldedHtml")
    assert _run(program + "\nprocess.stdout.write(JSON.stringify(_foldedHtml(0, 'x')));") == ""


def test_a_row_of_the_engine_grid_is_folded_when_all_it_shows_is(template_text: str) -> None:
    program = (
        _function(template_text, "_rowIsOutclassed")
        + """
const trips = [{outclassed: true}, {outclassed: false}];
process.stdout.write(JSON.stringify([
  _rowIsOutclassed(trips, {otp: null, motis: 0}),
  _rowIsOutclassed(trips, {otp: 0, motis: 0}),
  _rowIsOutclassed(trips, {otp: 1, motis: 0}),
]));"""
    )
    assert _run(program) == [True, True, False]
