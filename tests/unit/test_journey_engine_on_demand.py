"""The journey API and an engine started on demand (app/engine_demand.py): a session whose
engine runs all the time is asked as before; an on-demand one is awaited, or left stopped
by a fan-out over several sessions, and a search then says why it has no journeys."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app import engine_demand
from app.api import journey
from app.journey import timetable_window


def _session(config: dict[str, Any] | None, engine: str = "motis") -> Any:
    return SimpleNamespace(id="fr-ch", engine=engine, config=config)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_ready(session_id: str, url: str, **kwargs: Any) -> Any:
        calls.append({"sid": session_id, "url": url, **kwargs})
        return engine_demand.NotReady(starting=kwargs["start"], waited_s=7)

    monkeypatch.setattr(engine_demand, "ready", fake_ready)
    return calls


def test_a_session_whose_engine_runs_all_the_time_is_not_asked_first(asked):
    for config in (None, {}, {"engine_on_demand": False}):
        result = asyncio.run(journey._engine_not_ready(_session(config), start=True, wait_s=300))
        assert result is None
    assert asked == []


def test_an_on_demand_engine_is_awaited_at_its_health_address(asked):
    result = asyncio.run(
        journey._engine_not_ready(_session({"engine_on_demand": True}), start=True, wait_s=120)
    )
    assert result == engine_demand.NotReady(starting=True, waited_s=7)
    assert asked == [
        {
            "sid": "fr-ch",
            "url": "http://motis-fr-ch:8080/",
            "wait_s": 120,
            "probe": journey._engine_probe,
            "start": True,
        }
    ]


def test_an_otp_session_is_asked_at_otp_s_address(asked):
    asyncio.run(
        journey._engine_not_ready(
            _session({"engine_on_demand": True}, engine="otp"), start=False, wait_s=0
        )
    )
    assert asked[0]["url"] == "http://otp-fr-ch:8080/otp/"
    assert asked[0]["start"] is False


def test_a_search_of_an_engine_that_is_not_ready_ends_as_an_error_with_the_reason(asked):
    result = asyncio.run(
        journey._query_session(
            None,  # type: ignore[arg-type]
            _session({"engine_on_demand": True}),
            None,  # type: ignore[arg-type]
            8000,
            num_itineraries=3,
            search_window_seconds=3600,
            engine_wait_s=5,
        )
    )
    status, raw, trips, _ms, refusal = result
    assert (status, raw, trips) == ("error", {}, [])
    assert isinstance(refusal, engine_demand.NotReady)


def test_the_page_gets_the_reason_and_a_fixed_sentence():
    waited = journey._refusal_fields(engine_demand.NotReady(starting=True, waited_s=300))
    assert waited["reason"] == "engine_not_ready"
    assert "still starting after 300 s" in waited["detail"]
    left = journey._refusal_fields(engine_demand.NotReady(starting=False))
    assert left == {
        "reason": "engine_not_ready",
        "detail": "engine stopped (started on demand): search this session alone to start it",
    }


def test_a_date_outside_the_timetable_keeps_its_own_reason():
    fields = journey._refusal_fields(timetable_window.OutsideTimetable())
    assert fields["reason"] == timetable_window.OUTSIDE_TIMETABLE
    assert journey._refusal_fields(None) == {}
