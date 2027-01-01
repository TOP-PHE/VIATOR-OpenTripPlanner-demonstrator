"""scripts/measure_double_trips.py: what it counts as a double, and why MOTIS kept it."""

from __future__ import annotations

import importlib.util
import random
import sys
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "measure_double_trips.py"
_SPEC = importlib.util.spec_from_file_location("measure_double_trips", _PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
m = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = m
_SPEC.loader.exec_module(m)


def _stop(lat: float, arrival: str | None = None, leaves: str | None = None) -> dict[str, Any]:
    stop: dict[str, Any] = {"name": "S", "lat": lat, "lon": 2.0}
    if arrival:
        stop["scheduledArrival"] = f"2027-01-12T{arrival}:00Z"
    if leaves:
        stop["scheduledDeparture"] = f"2027-01-12T{leaves}:00Z"
    return stop


def _departure(feed: str, trip: str, leaves: str, to: float = 48.5) -> dict[str, Any]:
    return {
        "tripId": f"20270112_07:00_{feed}_{trip}",
        "place": _stop(48.0, leaves=leaves),
        "tripTo": _stop(to),
        "routeShortName": "1",
        "agencyName": feed,
    }


def _sizes(*events: dict[str, Any]) -> list[int]:
    return sorted(len(c) for c in m.group_doubles(events))


def test_the_same_departure_in_two_feeds_is_one_double() -> None:
    assert _sizes(_departure("a", "1", "06:10"), _departure("b", "9", "06:11")) == [2]


@pytest.mark.parametrize(
    "other",
    [
        _departure("a", "2", "06:10"),  # the same feed: two vehicles
        _departure("b", "9", "06:12"),  # two minutes later
        _departure("b", "9", "06:10", to=48.6),  # to another place
    ],
)
def test_what_is_not_a_double(other: dict[str, Any]) -> None:
    assert _sizes(_departure("a", "1", "06:10"), other) == [1, 1]


def test_a_trip_listed_at_two_stops_counts_once() -> None:
    event = _departure("a", "1", "06:10")
    assert _sizes(event, dict(event)) == [1]


def _trip(middle: float = 48.1, first: str = "06:00", arrives: str = "06:10") -> list[dict]:
    return [_stop(48.0, leaves=first), _stop(middle, arrives, "06:11"), _stop(48.2, "06:20")]


@pytest.mark.parametrize(
    ("other", "reason"),
    [
        (_trip(), "none: every condition is met"),
        (_trip()[:2], "not the same number of stops"),
        (_trip(middle=48.1015), "a stop placed 100 to 300 m apart"),
        (_trip(middle=48.11), "a stop placed more than 300 m apart"),
        (_trip(first="06:01"), "first departure not the same minute"),
        (_trip(arrives="06:07"), "times differ along the way"),
    ],
)
def test_why_motis_kept_both(other: list[dict[str, Any]], reason: str) -> None:
    assert m.why_kept(_trip(), other) == reason


def _leg(feed: str, leaves: str, arrives: str) -> dict[str, Any]:
    return {
        "tripId": f"20270112_07:00_{feed}_{leaves}",
        "startTime": f"2027-01-12T{leaves}:00Z",
        "endTime": f"2027-01-12T{arrives}:00Z",
    }


def test_a_journey_repeated_with_another_feed_is_a_copy() -> None:
    walk = {"mode": "WALK"}
    first = {"legs": [walk, _leg("a", "06:10", "06:20"), _leg("c", "06:30", "06:40")]}
    copy = {"legs": [walk, _leg("b", "06:11", "06:20"), _leg("c", "06:30", "06:40")]}
    later = {"legs": [walk, _leg("a", "06:40", "06:50"), _leg("c", "07:00", "07:10")]}
    on_foot = {"legs": [walk]}
    assert m.copies([first, copy, later, on_foot]) == (3, 1)


def test_stops_are_read_by_group_without_stations(tmp_path: Path) -> None:
    rows = (
        "stop_id,stop_lat,stop_lon,location_type\na,48.0,2.0,\nb,48.1,2.0,0\nc,48.2,2.0,1\nd,,,\n"
    )
    for name, inner in (("tdg81559", "stops.txt"), ("tdg1", "folder/stops.txt")):
        with zipfile.ZipFile(tmp_path / f"{name}.zip", "w") as z:
            z.writestr(inner, rows)
    (tmp_path / "degtfs.zip").write_bytes(b"not a zip")
    groups = m.read_stops(tmp_path, random.Random(1))
    assert {g: len(v) for g, v in groups.items()} == {
        "regional aggregates": 2,
        "other French feeds": 2,
        "Switzerland": 0,
        "Germany": 0,
    }


def test_the_whole_measure_on_a_known_engine(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def answer(self: Any, path: str, **query: Any) -> dict[str, Any]:
        if path == "stoptimes":
            assert query["time"] == "2027-01-12T07:00:00+01:00"
            return {
                "stopTimes": [
                    _departure("tdg81559", "1", "06:10"),
                    _departure("tdg1", "2", "06:10"),
                    _departure("tdg1", "3", "06:40"),
                    _departure("tdg1", "4", "08:30"),  # after the two hours
                ]
            }
        if path == "trip":
            a, b, c = _trip()
            return {"legs": [{"from": a, "intermediateStops": [b], "to": c}]}
        return {"itineraries": [{"legs": [_leg("a", "06:10", "06:20")]}]}

    monkeypatch.setattr(m.Engine, "get", answer)
    places = [(48.0, 2.0), (48.04, 2.0)]
    groups = {g: places if g == "regional aggregates" else [] for g in m.GROUPS}
    engine = m.Engine("http://engine", date(2027, 1, 12), 5)
    m.measure(engine, groups, 12, random.Random(1))
    out = capsys.readouterr().out
    first = next(line for line in out.splitlines() if line.startswith("regional aggregates"))
    assert first.split()[2:] == ["2", "2", "4", "2", "50.0", "%"]
    assert "same line name in both feeds: 2, another name: 0" in out
    assert "    2 none: every condition is met" in out
    assert "2 journeys, 0 a copy of another one" in out
