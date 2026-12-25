"""A coverage run wakes the engines started on demand before it checks its engines
(`runner._wake_on_demand_engines`, step 5 of docs/multimodal-sessions-design.md)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app import engine_demand
from app.network_coverage import runner
from app.network_coverage.hubs import Hub

_A = Hub(id="zz-a", name="ZZ A", short="ZZA", region="", lat=45.99, lon=9.99)
_B = Hub(id="zz-b", name="ZZ B", short="ZZB", region="", lat=46.99, lon=10.99)
_RUN = uuid.uuid4()


def _snapshot(
    fanout: dict[str, str] | None = None,
    *,
    on_demand: tuple[str, ...] = (),
    wait_s: float = 0.0,
) -> runner._Phase1Snapshot:
    return runner._Phase1Snapshot(
        run_mode=runner.MODE_FANOUT if fanout else runner.MODE_SINGLE_SESSION,
        session_id_for_pairs=None if fanout else "fr-ch",
        engine_for_pairs="motis",
        fanout_session_ids=list(fanout or {}),
        engine_by_session=dict(fanout or {}),
        depart_at_for_pairs=datetime(2099, 9, 9, 9, 0, tzinfo=UTC),
        pairs=[(_A, _B)],
        cfg=runner.CoverageConfig(),
        window=None,  # type: ignore[arg-type]
        todo_pairs=None,
        on_demand_sessions=on_demand,
        engine_wait_s=wait_s,
    )


@pytest.fixture
def woken(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """`engine_demand.ready`, recorded."""
    calls: list[dict[str, Any]] = []

    async def fake_ready(session_id: str, url: str, **kwargs: Any) -> None:
        calls.append({"sid": session_id, "url": url, **kwargs})

    monkeypatch.setattr(engine_demand, "ready", fake_ready)
    return calls


def test_an_on_demand_engine_is_asked_for_and_awaited(woken):
    snap = _snapshot(on_demand=("fr-ch",), wait_s=120.0)
    asyncio.run(runner._wake_on_demand_engines(_RUN, snap))
    assert [(c["sid"], c["url"], c["wait_s"]) for c in woken] == [
        ("fr-ch", "http://motis-fr-ch:8080/", 120.0)
    ]
    assert woken[0]["probe"] is runner._on_demand_probe


def test_a_session_whose_engine_runs_all_the_time_is_not_touched(woken):
    asyncio.run(runner._wake_on_demand_engines(_RUN, _snapshot()))
    assert woken == []


def test_a_fan_out_run_wakes_each_on_demand_session_with_its_own_engine(woken):
    snap = _snapshot(
        {"a-motis": "motis", "b-otp": "otp", "always": "motis"},
        on_demand=("a-motis", "b-otp"),
        wait_s=60.0,
    )
    asyncio.run(runner._wake_on_demand_engines(_RUN, snap))
    assert {c["sid"]: c["url"] for c in woken} == {
        "a-motis": "http://motis-a-motis:8080/",
        "b-otp": "http://otp-b-otp:8080/otp/",
    }


def test_an_on_demand_session_the_run_does_not_ask_is_left_alone(woken):
    snap = _snapshot(on_demand=("another-session",), wait_s=60.0)
    asyncio.run(runner._wake_on_demand_engines(_RUN, snap))
    assert woken == []


class _Rows:
    def __init__(self, rows: list[tuple[str, Any]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, Any]]:
        return self._rows


class _Db:
    def __init__(self, rows: list[tuple[str, Any]]) -> None:
        self.rows = rows
        self.statements = 0

    def execute(self, _statement: Any) -> _Rows:
        self.statements += 1
        return _Rows(self.rows)


def test_the_run_reads_which_of_its_sessions_start_on_demand(monkeypatch):
    monkeypatch.setattr(
        runner.config_service, "get_all", lambda _db: {"ENGINE_ON_DEMAND_WAIT_S": 240}
    )
    db = _Db([("eu19", None), ("fr-ch", {"engine_on_demand": True}), ("b", {"x": 1})])
    assert runner._on_demand_targets(db, ["eu19", "fr-ch", "b"]) == (("fr-ch",), 240.0)  # type: ignore[arg-type]


def test_a_run_with_no_on_demand_session_reads_no_setting(monkeypatch):
    def never(_db: Any) -> dict[str, Any]:
        raise AssertionError("the setting is not needed")

    monkeypatch.setattr(runner.config_service, "get_all", never)
    db = _Db([("eu19", {})])
    assert runner._on_demand_targets(db, ["eu19"]) == ((), 0.0)  # type: ignore[arg-type]
    empty = _Db([])
    assert runner._on_demand_targets(empty, []) == ((), 0.0)  # type: ignore[arg-type]
    assert empty.statements == 0


def test_the_check_before_the_pairs_wakes_the_engines_first(monkeypatch):
    order: list[str] = []

    async def wake(_run_id: uuid.UUID, _snap: Any) -> None:
        order.append("wake")

    async def none_down(_run_id: uuid.UUID, _snap: Any) -> list[tuple[str, str]]:
        order.append("check")
        return []

    monkeypatch.setattr(runner, "_wake_on_demand_engines", wake)
    monkeypatch.setattr(runner, "_engines_not_answering", none_down)
    assert asyncio.run(runner._check_engines_before_pairs(_RUN, _snapshot(), None)) is True
    assert order == ["wake", "check"]


def test_the_probe_reads_any_http_answer_as_up_and_a_refusal_as_down(monkeypatch):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "motis-up":
            return httpx.Response(400)
        raise httpx.ConnectError("refused")

    real = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(runner.httpx, "AsyncClient", client)
    assert asyncio.run(runner._on_demand_probe("http://motis-up:8080/")) is True
    assert asyncio.run(runner._on_demand_probe("http://motis-down:8080/")) is False
