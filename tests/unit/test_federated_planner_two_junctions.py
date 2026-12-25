"""The federated planner through a third session (step 6 of
docs/multimodal-sessions-design.md): France -> Switzerland -> Italy, when the
French and Italian sessions share no station."""

from __future__ import annotations

import types
from datetime import UTC, datetime
from typing import Any

import pytest

from app.journey import federated_planner as fp
from app.journey import motis_client
from tests.unit.canonical_fixtures import journey_from_legs

PARIS, BASEL, GENEVA, CHIASSO, DOMO, MILAN = (
    "8768600",
    "8500010",
    "8501008",
    "8505307",
    "8300025",
    "8301700",
)
WHEN = datetime(2026, 5, 22, 6, 0, tzinfo=UTC)

SERVED = {
    "fr": {PARIS, BASEL, GENEVA},
    "ch": {BASEL, GENEVA, CHIASSO, DOMO},
    "it": {CHIASSO, DOMO, MILAN},
}
POSITIONS = {
    PARIS: (48.84, 2.37),
    BASEL: (47.55, 7.59),
    GENEVA: (46.21, 6.14),
    CHIASSO: (45.83, 9.03),
    DOMO: (46.11, 8.29),
    MILAN: (45.49, 9.20),
}


class _Query:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def filter(self, *_a: Any, **_k: Any) -> _Query:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    def query(self, _model: Any) -> _Query:
        return _Query(
            [
                types.SimpleNamespace(uic=uic, latitude=lat, longitude=lon)
                for uic, (lat, lon) in POSITIONS.items()
            ]
        )


def _session(sid: str) -> Any:
    return types.SimpleNamespace(id=sid, engine="motis", config={})


def _ride(dep: str, arr: str) -> Any:
    leg = {
        "mode": "RAIL",
        "from_stop_id": "a",
        "to_stop_id": "b",
        "from_lat": 0.0,
        "from_lon": 0.0,
        "to_lat": 0.0,
        "to_lon": 0.0,
        "route_short_name": "R",
        "departure": dep,
        "arrival": arr,
    }
    return journey_from_legs([leg], departure_at=dep, arrival_at=arr, transfers=0)


@pytest.fixture
def asked(monkeypatch) -> list[dict[str, Any]]:
    """Every session answers any leg with one ride of an hour, leaving 20 minutes
    after the time asked."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(fp, "_session_served_uics", lambda s: SERVED[s.id])

    async def fetch_journeys(**kw: Any) -> tuple[dict[str, Any], list[Any]]:
        calls.append(kw)
        dep = kw["when"].replace(minute=(kw["when"].minute + 20) % 60)
        if dep < kw["when"]:
            dep = dep.replace(hour=dep.hour + 1)
        arr = dep.replace(hour=dep.hour + 1)
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        return {}, [_ride(dep.strftime(fmt), arr.strftime(fmt))]

    monkeypatch.setattr(motis_client, "fetch_journeys", fetch_journeys)
    return calls


def _sessions() -> list[Any]:
    return [_session("fr"), _session("ch"), _session("it")]


# ── the routes through a third session ───────────────────────────────


def test_a_route_goes_through_the_session_that_shares_stations_with_both_ends():
    fr, ch, it = _sessions()
    routes = fp._via_routes([fr], [it], [fr, ch, it], SERVED)
    assert [(r.origin.id, r.middle.id, r.dest.id) for r in routes] == [("fr", "ch", "it")]
    assert routes[0].first_hubs == {BASEL, GENEVA}
    assert routes[0].second_hubs == {CHIASSO, DOMO}


def test_end_sessions_that_share_a_station_get_no_route_through_a_third():
    fr, ch, it = _sessions()
    served = {**SERVED, "it": SERVED["it"] | {GENEVA}}
    assert fp._via_routes([fr], [it], [fr, ch, it], served) == []


def test_a_third_session_that_misses_one_side_is_no_route():
    fr, ch, it = _sessions()
    served = {**SERVED, "ch": {BASEL, GENEVA}}
    assert fp._via_routes([fr], [it], [fr, ch, it], served) == []


def test_one_session_at_both_ends_is_no_route():
    fr, ch, it = _sessions()
    assert fp._via_routes([fr], [fr], [fr, ch, it], SERVED) == []


# ── the stitched journey ─────────────────────────────────────────────


async def test_paris_milan_is_stitched_through_switzerland(asked):
    out = await fp.plan_federated(
        _Db(),
        origin_uic=PARIS,
        dest_uic=MILAN,
        when=WHEN,
        sessions=_sessions(),
        timeout_ms=5000,
    )
    assert out
    best = out[0]
    assert best.source.stitched_from_sessions == ["fr", "ch", "it"]
    assert len(best.source.via_hubs) == 2
    assert best.source.via_hubs[0] in {BASEL, GENEVA}
    assert best.source.via_hubs[1] in {CHIASSO, DOMO}
    assert len(best.legs) == 3
    assert best.source_transfer_count == 2
    assert best.id.startswith("federated:")


async def test_each_leg_leaves_after_the_one_before_plus_the_connection_time(asked):
    await fp.plan_federated(
        _Db(),
        origin_uic=PARIS,
        dest_uic=MILAN,
        when=WHEN,
        sessions=_sessions(),
        timeout_ms=5000,
    )
    first, second, third = asked[0], asked[1], asked[2]
    assert [c["session_id"] for c in (first, second, third)] == ["fr", "ch", "it"]
    assert first["when"] == WHEN
    # 06:00 asked -> 06:20-07:20, +10 min -> 07:30 asked -> 07:50-08:50, +10 min -> 09:00.
    assert second["when"] == datetime(2026, 5, 22, 7, 30, tzinfo=UTC)
    assert third["when"] == datetime(2026, 5, 22, 9, 0, tzinfo=UTC)
    # The middle leg runs from the first hub to the second, by position.
    assert (second["from_lat"], second["from_lon"]) == (first["to_lat"], first["to_lon"])
    assert (third["from_lat"], third["from_lon"]) == (second["to_lat"], second["to_lon"])


async def test_the_number_of_engine_calls_is_bounded(asked):
    await fp.plan_federated(
        _Db(),
        origin_uic=PARIS,
        dest_uic=MILAN,
        when=WHEN,
        sessions=_sessions(),
        timeout_ms=5000,
    )
    hubs = fp.MAX_VIA_HUBS
    assert len(asked) <= hubs * (1 + 2 * hubs)


async def test_no_second_junction_is_tried_when_one_junction_answers(asked):
    out = await fp.plan_federated(
        _Db(),
        origin_uic=PARIS,
        dest_uic=CHIASSO,
        when=WHEN,
        sessions=_sessions(),
        timeout_ms=5000,
    )
    assert out
    assert all(len(j.source.via_hubs) == 1 for j in out)
    assert {c["session_id"] for c in asked} <= {"fr", "ch", "it"}


async def test_a_middle_session_without_an_answer_gives_no_journey(asked, monkeypatch):
    async def fetch_journeys(**kw: Any) -> tuple[dict[str, Any], list[Any]]:
        if kw["session_id"] == "ch":
            return {}, []
        return {}, [_ride("2026-05-22T06:20:00Z", "2026-05-22T07:20:00Z")]

    monkeypatch.setattr(motis_client, "fetch_journeys", fetch_journeys)
    out = await fp.plan_federated(
        _Db(),
        origin_uic=PARIS,
        dest_uic=MILAN,
        when=WHEN,
        sessions=_sessions(),
        timeout_ms=5000,
    )
    assert out == []


async def test_no_session_in_between_still_ends_as_no_shared_station(asked):
    fr, _ch, it = _sessions()
    out = await fp.plan_federated(
        _Db(), origin_uic=PARIS, dest_uic=MILAN, when=WHEN, sessions=[fr, it], timeout_ms=5000
    )
    assert out == []
    assert asked == []
