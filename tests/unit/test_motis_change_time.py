"""The minutes a search asks MOTIS to add to every change (MOTIS_EXTRA_CHANGE_MINUTES):
asked by the Journey page's searches and their replay, not by a coverage run, and taken
off again from the walks shown."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.api import journey as journey_api
from app.config_schema import CONFIG_SCHEMA, coerce, default_for
from app.journey import motis_client
from app.journey.canonical_adapters import motis_adapter

KEY = "MOTIS_EXTRA_CHANGE_MINUTES"
WHEN = datetime(2027, 1, 4, 8, 15, tzinfo=UTC)


def _leg(mode: str, start: str, end: str, minutes: int) -> dict[str, Any]:
    place = {"name": "x", "lat": 47.5, "lon": 7.5}
    return {
        "mode": mode,
        "startTime": f"2027-01-04T{start}:00Z",
        "endTime": f"2027-01-04T{end}:00Z",
        "duration": minutes * 60,
        "from": place,
        "to": place,
    }


def _plan(change_walk_minutes: int = 4, change_walk_end: str = "09:04") -> dict[str, Any]:
    """A walk to the bus, the bus, a change on foot, the train, a walk from the station."""
    legs = [
        _leg("WALK", "08:00", "08:10", 10),
        _leg("BUS", "08:10", "09:00", 50),
        _leg("WALK", "09:00", change_walk_end, change_walk_minutes),
        _leg("RAIL", "09:10", "10:00", 50),
        _leg("WALK", "10:00", "10:05", 5),
    ]
    itinerary = {
        "startTime": "2027-01-04T08:00:00Z",
        "endTime": "2027-01-04T10:05:00Z",
        "duration": 7500,
        "transfers": 1,
        "legs": legs,
    }
    return {"itineraries": [itinerary]}


def _minutes(raw: dict[str, Any], extra: int) -> list[int]:
    [found] = motis_adapter.journeys_from_plan(raw, extra_change_minutes=extra)
    return [leg.duration_seconds // 60 for leg in found.legs]


# ── the walks shown ───────────────────────────────────────────────────────────


def test_the_extra_minutes_are_taken_off_the_walk_between_two_vehicles_only():
    assert _minutes(_plan(), 0) == [10, 50, 4, 50, 5]
    assert _minutes(_plan(), 2) == [10, 50, 2, 50, 5]


def test_the_shortened_walk_ends_earlier_and_the_vehicles_keep_their_times():
    [found] = motis_adapter.journeys_from_plan(_plan(), extra_change_minutes=2)
    walk, train = found.legs[2], found.legs[3]
    assert walk.departure.timetabled == datetime(2027, 1, 4, 9, 0, tzinfo=UTC)
    assert walk.arrival.timetabled == datetime(2027, 1, 4, 9, 2, tzinfo=UTC)
    assert train.departure.timetabled == datetime(2027, 1, 4, 9, 10, tzinfo=UTC)
    assert found.duration_seconds == 7500


def test_a_walk_shorter_than_the_extra_minutes_is_not_made_negative():
    assert _minutes(_plan(change_walk_minutes=1, change_walk_end="09:01"), 2)[2] == 0


# ── what MOTIS is asked ───────────────────────────────────────────────────────


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """The query parameters of every request the MOTIS client sends."""
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=_plan())

    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(motis_client.httpx, "AsyncClient", client)
    return seen


def _fetch(**more: Any) -> list[Any]:
    _raw, journeys = asyncio.run(
        motis_client.fetch_journeys(
            session_id="fr-ch",
            from_lat=46.17,
            from_lon=-1.15,
            to_lat=46.96,
            to_lon=7.46,
            when=WHEN,
            timeout_ms=5000,
            **more,
        )
    )
    return journeys


def test_the_client_asks_for_the_extra_minutes_and_gives_the_walks_without_them(asked):
    [found] = _fetch(extra_change_minutes=2)
    assert asked[0]["additionalTransferTime"] == "2"
    assert found.legs[2].duration_seconds == 120


@pytest.mark.parametrize("more", [{}, {"extra_change_minutes": 0}])
def test_without_them_motis_is_asked_as_before(asked, more):
    [found] = _fetch(**more)
    assert "additionalTransferTime" not in asked[0]
    assert found.legs[2].duration_seconds == 240


def test_a_search_passes_the_setting_to_the_engine(asked):
    body = SimpleNamespace(
        from_=SimpleNamespace(lat=46.17, lon=-1.15, uic=None),
        to=SimpleNamespace(lat=46.96, lon=7.46, uic=None),
        depart_at=WHEN,
        arrive_by=None,
    )
    session = SimpleNamespace(id="fr-ch", engine="motis", config={})
    status, _raw, trips, _ms, _refusal = asyncio.run(
        journey_api._query_session(
            None,  # type: ignore[arg-type]
            session,  # type: ignore[arg-type]
            body,  # type: ignore[arg-type]
            5000,
            num_itineraries=3,
            search_window_seconds=3600,
            extra_change_minutes=2,
        )
    )
    assert status == "ok"
    assert len(trips) == 1
    assert asked[0]["additionalTransferTime"] == "2"


# ── the setting ───────────────────────────────────────────────────────────────


def test_the_setting_is_off_by_default():
    """The build adds time where none is published; this one adds it everywhere."""
    assert default_for(KEY) == 0
    assert coerce(KEY, "2") == 2
    with pytest.raises(ValueError, match="above maximum"):
        coerce(KEY, 16)


def test_the_setting_is_on_the_config_page():
    page = Path("app/templates/admin/config.html").read_text(encoding="utf-8")
    assert f"'{KEY}'" in page


@pytest.mark.parametrize("module", ["app/api/journey.py", "app/api/admin/replay.py"])
def test_the_searches_and_their_replay_read_it(module):
    assert f'cfg["{KEY}"]' in Path(module).read_text(encoding="utf-8")


def test_a_coverage_run_does_not_ask_for_them():
    """Its results are compared from one run to the next."""
    runner = Path("app/network_coverage/runner.py").read_text(encoding="utf-8")
    assert KEY in CONFIG_SCHEMA
    assert "extra_change_minutes" not in runner
