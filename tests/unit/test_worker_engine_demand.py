"""The worker's side of the engines started on demand (app/engine_demand.py): which
services a reload and a max-memory restart leave to the demand loop, the sessions a
coverage run pins, and the loop the worker builds."""

from __future__ import annotations

from typing import Any

import pytest

from app import engine_demand, worker
from app.engine_demand import Engine


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = "boom" if returncode else ""


@pytest.fixture
def on_demand(monkeypatch: pytest.MonkeyPatch) -> list[Engine]:
    engines = [Engine("fr-ch", "motis-fr-ch")]
    monkeypatch.setattr(worker, "_on_demand_engines", lambda: list(engines))
    return engines


def test_the_on_demand_engines_are_taken_out_of_a_list_in_its_order(on_demand):
    services = ["otp-nap-fr-rail", "motis-fr-ch", "motis-eu19"]
    assert worker._without_on_demand(services) == ["otp-nap-fr-rail", "motis-eu19"]


def test_sessions_that_cannot_be_read_leave_every_engine_always_on(monkeypatch):
    def broken() -> list[Engine]:
        raise RuntimeError("database away")

    monkeypatch.setattr(worker, "_on_demand_engines", broken)
    assert worker._on_demand_services() == set()
    assert worker._without_on_demand(["motis-fr-ch"]) == ["motis-fr-ch"]


def test_a_max_memory_restart_leaves_the_on_demand_engines_stopped(monkeypatch, on_demand):
    calls: list[tuple[str, ...]] = []

    def compose(*args: str) -> _Proc:
        calls.append(args)
        return _Proc()

    monkeypatch.setattr(worker, "_compose", compose)
    monkeypatch.setattr(worker, "_not_running", lambda _services: [])
    worker._start_services(["autoheal", "motis-fr-ch", "motis-eu19"])
    assert calls == [("start", "autoheal", "motis-eu19")]


def test_a_restart_of_on_demand_engines_only_calls_nothing(monkeypatch, on_demand):
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(worker, "_compose", lambda *args: calls.append(args) or _Proc())
    worker._start_services(["motis-fr-ch"])
    assert calls == []


def test_an_on_demand_engine_is_started_with_up_so_that_a_first_use_creates_it(monkeypatch):
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(worker, "_compose", lambda *args: calls.append(args) or _Proc())
    worker._start_on_demand(["motis-fr-ch"])
    worker._stop_on_demand(["motis-fr-ch"])
    assert calls == [("up", "-d", "--no-deps", "motis-fr-ch"), ("stop", "motis-fr-ch")]


def test_a_failed_docker_call_is_logged_not_raised(monkeypatch, caplog):
    monkeypatch.setattr(worker, "_compose", lambda *_args: _Proc(returncode=1))
    worker._start_on_demand(["motis-fr-ch"])
    worker._stop_on_demand(["motis-fr-ch"])
    assert "start of motis-fr-ch failed" in caplog.text
    assert "stop of motis-fr-ch failed" in caplog.text


def test_the_worker_gives_the_loop_its_own_reads_and_docker_calls(monkeypatch, tmp_path):
    marker = tmp_path / ".max-mem-stopped"
    monkeypatch.setattr(worker, "_MAXMEM_MARKER", marker)
    loop = worker._engine_demand_loop()
    assert isinstance(loop, engine_demand.DemandLoop)
    assert loop.engines is worker._on_demand_engines
    assert loop.pinned is worker._coverage_pinned_sessions
    assert loop.running is worker._running_services
    assert loop.start is worker._start_on_demand
    assert loop.stop is worker._stop_on_demand
    assert loop.always_on is worker._serving_session_services
    assert loop.paused() is False
    marker.write_text("motis-eu19", encoding="utf-8")
    assert loop.paused() is True


def test_the_loop_run_by_the_worker_starts_the_engine_in_use(monkeypatch, tmp_path, on_demand):
    calls: list[tuple[str, ...]] = []

    def compose(*args: str) -> _Proc:
        calls.append(args)
        return _Proc()

    monkeypatch.setattr(worker, "_compose", compose)
    monkeypatch.setattr(worker, "_MAXMEM_MARKER", tmp_path / ".max-mem-stopped")
    monkeypatch.setattr(worker, "_coverage_pinned_sessions", set)
    monkeypatch.setattr(worker, "_on_demand_max_running", lambda: 1)
    monkeypatch.setattr(worker, "_serving_session_services", lambda: ["motis-fr-ch"])
    engine_demand.mark_used("fr-ch", tmp_path, now=10.0)
    loop = worker._engine_demand_loop()
    loop.state_dir = tmp_path
    loop.tick()
    assert ("up", "-d", "--no-deps", "motis-fr-ch") in calls


def test_the_thread_is_a_daemon_named_for_what_it_does(monkeypatch):
    class _Loop:
        def serve_forever(self) -> None:
            return None

    monkeypatch.setattr(worker, "_engine_demand_loop", _Loop)
    thread: Any = worker._start_engine_demand()
    assert thread is not None
    assert thread.name == "engine-demand"
    assert thread.daemon is True
    thread.join(timeout=5)


def test_a_thread_that_cannot_start_does_not_stop_the_worker(monkeypatch):
    def broken() -> Any:
        raise RuntimeError("no loop")

    monkeypatch.setattr(worker, "_engine_demand_loop", broken)
    assert worker._start_engine_demand() is None


def test_a_reload_brings_up_only_the_engines_that_run_all_the_time(
    monkeypatch, tmp_path, on_demand
):
    trigger = tmp_path / ".reload-trigger"
    trigger.write_text("", encoding="utf-8")
    monkeypatch.setattr(worker, "_RELOAD_TRIGGER", trigger)
    monkeypatch.setattr(worker, "_serving_session_services", lambda: ["motis-eu19", "motis-fr-ch"])
    commands: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: Any) -> _Proc:
        commands.append(list(cmd))
        return _Proc()

    monkeypatch.setattr(worker.subprocess, "run", run)
    worker.handle_reload_trigger()
    ups = [c for c in commands if "up" in c]
    assert len(ups) == 1
    assert "motis-eu19" in ups[0]
    assert "motis-fr-ch" not in ups[0]


def test_a_reload_with_only_on_demand_sessions_brings_nothing_up(monkeypatch, tmp_path, on_demand):
    trigger = tmp_path / ".reload-trigger"
    trigger.write_text("", encoding="utf-8")
    monkeypatch.setattr(worker, "_RELOAD_TRIGGER", trigger)
    monkeypatch.setattr(worker, "_serving_session_services", lambda: ["motis-fr-ch"])
    commands: list[list[str]] = []

    def run(cmd: list[str], **_kwargs: Any) -> _Proc:
        commands.append(list(cmd))
        return _Proc()

    monkeypatch.setattr(worker.subprocess, "run", run)
    worker.handle_reload_trigger()
    assert [c for c in commands if "up" in c] == []
