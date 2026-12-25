"""Engines started on demand (step 5 of docs/multimodal-sessions-design.md): the record of
use, the rule that picks the engines kept running, the worker's loop and the wait of a caller."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app import engine_demand
from app.engine_demand import DemandLoop, Engine, NotReady, decide

# ── the setting ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, False),
        ({}, False),
        ({"engine_on_demand": False}, False),
        ({"engine_on_demand": "true"}, False),
        ({"engine_on_demand": 1}, False),
        ({"engine_on_demand": True}, True),
    ],
)
def test_only_a_true_setting_makes_a_session_on_demand(config, expected):
    assert engine_demand.wants_on_demand(config) is expected


# ── the record of use ────────────────────────────────────────────────


def test_a_use_is_recorded_as_the_time_of_a_file(tmp_path: Path):
    assert engine_demand.mark_used("fr-ch", tmp_path, now=1000.0)
    assert engine_demand.mark_used("eu19", tmp_path, now=2000.0)
    assert engine_demand.last_used(tmp_path) == {"fr-ch": 1000.0, "eu19": 2000.0}


def test_a_later_use_replaces_the_earlier_one(tmp_path: Path):
    engine_demand.mark_used("fr-ch", tmp_path, now=1000.0)
    engine_demand.mark_used("fr-ch", tmp_path, now=3000.0)
    assert engine_demand.last_used(tmp_path) == {"fr-ch": 3000.0}


def test_the_state_folder_is_made_when_missing(tmp_path: Path):
    folder = tmp_path / "generated" / "engine-demand"
    assert engine_demand.mark_used("fr-ch", folder, now=5.0)
    assert engine_demand.last_used(folder) == {"fr-ch": 5.0}


@pytest.mark.parametrize("bad", ["", "../escape", "a/b", "a\\b", ".hidden", "x" * 65, "a b"])
def test_an_id_that_is_not_a_plain_name_writes_nothing(tmp_path: Path, bad: str):
    folder = tmp_path / "state"
    assert engine_demand.mark_used(bad, folder, now=1.0) is False
    assert not folder.exists()
    assert engine_demand.last_used(folder) == {}


def test_no_folder_reads_as_no_use(tmp_path: Path):
    assert engine_demand.last_used(tmp_path / "absent") == {}


def test_other_files_in_the_folder_are_not_uses(tmp_path: Path):
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    (tmp_path / "bad name.used").write_text("", encoding="utf-8")
    engine_demand.mark_used("fr-ch", tmp_path, now=7.0)
    assert engine_demand.last_used(tmp_path) == {"fr-ch": 7.0}


def test_a_use_that_cannot_be_written_is_reported_not_raised(tmp_path: Path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    assert engine_demand.mark_used("fr-ch", blocker / "sub", now=1.0) is False


def test_forgetting_a_session_drops_its_use(tmp_path: Path):
    engine_demand.mark_used("fr-ch", tmp_path, now=1.0)
    engine_demand.forget("fr-ch", tmp_path)
    engine_demand.forget("never-there", tmp_path)
    assert engine_demand.last_used(tmp_path) == {}


# ── the rule ─────────────────────────────────────────────────────────


def test_the_most_recently_used_engine_is_the_one_kept():
    d = decide(["a", "b", "c"], running={"a"}, used={"a": 1, "b": 3, "c": 2}, max_running=1)
    assert d.keep == ("b",)
    assert d.start == ("b",)
    assert d.stop == ("a",)


def test_two_places_keep_the_two_most_recent():
    d = decide(["a", "b", "c"], running={"a", "b"}, used={"a": 1, "b": 3, "c": 2}, max_running=2)
    assert d.keep == ("b", "c")
    assert d.start == ("c",)
    assert d.stop == ("a",)


def test_an_engine_never_used_is_not_kept_running():
    d = decide(["a", "b"], running={"a", "b"}, used={}, max_running=2)
    assert d.keep == ()
    assert d.stop == ("a", "b")
    assert d.start == ()


def test_nothing_to_do_when_the_right_engine_already_runs():
    d = decide(["a", "b"], running={"b"}, used={"a": 1, "b": 2}, max_running=1)
    assert not d
    assert d.keep == ("b",)


def test_an_engine_a_coverage_run_asks_is_never_stopped_for_a_newer_search():
    d = decide(["a", "b"], running={"a"}, used={"a": 1, "b": 9}, pinned={"a"}, max_running=1)
    assert d.keep == ("a",)
    assert d.stop == ()
    assert d.start == ()


def test_a_pinned_engine_is_started_even_when_never_used():
    d = decide(["a", "b"], running=set(), used={}, pinned={"b"}, max_running=1)
    assert d.start == ("b",)


def test_every_pinned_engine_is_kept_even_past_the_maximum():
    d = decide(["a", "b", "c"], running=set(), used={"c": 5}, pinned={"a", "b"}, max_running=1)
    assert d.keep == ("a", "b")
    assert d.start == ("a", "b")


def test_a_pinned_engine_takes_one_of_the_places():
    d = decide(["a", "b", "c"], running=set(), used={"b": 5, "c": 6}, pinned={"a"}, max_running=2)
    assert d.keep == ("a", "c")


def test_a_session_that_is_not_on_demand_is_in_neither_list():
    d = decide(["a"], running={"a", "eu19"}, used={"eu19": 9, "a": 1}, pinned={"eu19"})
    assert d.keep == ("a",)
    assert "eu19" not in d.start + d.stop + d.keep


def test_equal_times_are_settled_by_name_so_the_choice_does_not_flip():
    first = decide(["b", "a"], running=set(), used={"a": 1, "b": 1}, max_running=1)
    again = decide(["a", "b"], running=set(), used={"b": 1, "a": 1}, max_running=1)
    assert first.keep == again.keep == ("a",)


def test_a_maximum_of_zero_keeps_only_the_pinned():
    d = decide(["a", "b"], running={"a"}, used={"a": 2}, pinned={"b"}, max_running=0)
    assert d.keep == ("b",)
    assert d.stop == ("a",)


# ── the loop ─────────────────────────────────────────────────────────


class _Docker:
    """What the worker gives the loop, recorded."""

    def __init__(self, up: list[str], *, answers: bool = True):
        self.up = set(up)
        self.answers = answers
        self.calls: list[tuple[str, list[str]]] = []

    def running(self, services: list[str]) -> list[str] | None:
        if not self.answers:
            return None
        return [s for s in services if s in self.up]

    def start(self, services: list[str]) -> None:
        self.calls.append(("start", services))
        self.up |= set(services)

    def stop(self, services: list[str]) -> None:
        self.calls.append(("stop", services))
        self.up -= set(services)


def _loop(docker: _Docker, tmp_path: Path, listed: list[Engine], **more) -> DemandLoop:
    settings = {
        "engines": lambda: list(listed),
        "pinned": set,
        "max_running": lambda: 1,
        "running": docker.running,
        "start": docker.start,
        "stop": docker.stop,
        "state_dir": tmp_path,
    }
    settings.update(more)
    return DemandLoop(**settings)


_A = Engine("a", "motis-a")
_B = Engine("b", "otp-b")


def test_the_loop_stops_the_old_engine_before_it_starts_the_wanted_one(tmp_path: Path):
    engine_demand.mark_used("a", tmp_path, now=1.0)
    engine_demand.mark_used("b", tmp_path, now=2.0)
    docker = _Docker(["motis-a"])
    _loop(docker, tmp_path, [_A, _B]).tick()
    assert docker.calls == [("stop", ["motis-a"]), ("start", ["otp-b"])]


def test_the_loop_does_nothing_when_no_session_is_on_demand(tmp_path: Path):
    docker = _Docker(["motis-eu19"])
    assert _loop(docker, tmp_path, []).tick() is None
    assert docker.calls == []


def test_the_loop_does_nothing_twice(tmp_path: Path):
    engine_demand.mark_used("a", tmp_path, now=1.0)
    docker = _Docker([])
    loop = _loop(docker, tmp_path, [_A, _B])
    loop.tick()
    loop.tick()
    assert docker.calls == [("start", ["motis-a"])]


def test_the_loop_waits_while_a_max_memory_rebuild_holds_the_engines_down(tmp_path: Path):
    engine_demand.mark_used("a", tmp_path, now=1.0)
    docker = _Docker([])
    assert _loop(docker, tmp_path, [_A], paused=lambda: True).tick() is None
    assert docker.calls == []


def test_the_loop_decides_nothing_when_docker_cannot_be_asked(tmp_path: Path):
    engine_demand.mark_used("a", tmp_path, now=1.0)
    docker = _Docker([], answers=False)
    assert _loop(docker, tmp_path, [_A]).tick() is None
    assert docker.calls == []


def test_the_loop_keeps_the_engine_of_a_running_coverage_run(tmp_path: Path):
    engine_demand.mark_used("b", tmp_path, now=9.0)
    docker = _Docker(["motis-a"])
    _loop(docker, tmp_path, [_A, _B], pinned=lambda: {"a"}).tick()
    assert docker.calls == []


def test_the_loop_reads_the_maximum_at_each_pass(tmp_path: Path):
    engine_demand.mark_used("a", tmp_path, now=1.0)
    engine_demand.mark_used("b", tmp_path, now=2.0)
    docker = _Docker([])
    limit = [1]
    loop = _loop(docker, tmp_path, [_A, _B], max_running=lambda: limit[0])
    loop.tick()
    limit[0] = 2
    loop.tick()
    assert docker.calls == [("start", ["otp-b"]), ("start", ["motis-a"])]


def test_a_session_taken_off_demand_gets_its_engine_back(tmp_path: Path):
    docker = _Docker([])
    engines = [_A, _B]
    loop = _loop(docker, tmp_path, engines, always_on=lambda: ["motis-a", "motis-eu19"])
    loop.tick()
    engines.remove(_A)
    loop.tick()
    assert ("start", ["motis-a"]) in docker.calls


def test_a_session_deleted_while_on_demand_is_not_started(tmp_path: Path):
    docker = _Docker([])
    engines = [_A]
    loop = _loop(docker, tmp_path, engines, always_on=lambda: ["motis-eu19"])
    loop.tick()
    engines.clear()
    loop.tick()
    assert docker.calls == []


def test_one_failed_pass_does_not_end_the_loop(tmp_path: Path):
    passes: list[int] = []

    class _Stop(BaseException):
        pass

    def engines() -> list[Engine]:
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("database away")
        return []

    def sleep(_seconds: float) -> None:
        if len(passes) >= 2:
            raise _Stop

    loop = _loop(_Docker([]), tmp_path, [], engines=engines, sleep=sleep)
    with pytest.raises(_Stop):
        loop.serve_forever()
    assert len(passes) == 2


# ── waiting for an engine ────────────────────────────────────────────


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


def _probe(answers_from: float, clock: _Clock, asked: list[str]):
    async def probe(url: str) -> bool:
        asked.append(url)
        return clock.now >= answers_from

    return probe


def _ready(tmp_path: Path, clock: _Clock, probe, **more):
    return asyncio.run(
        engine_demand.ready(
            "fr-ch",
            "http://motis-fr-ch:8080/",
            probe=probe,
            state_dir=tmp_path,
            sleep=clock.sleep,
            clock=clock,
            **more,
        )
    )


def test_an_engine_that_answers_is_ready_at_once_and_its_use_recorded(tmp_path: Path):
    clock, asked = _Clock(), []
    assert _ready(tmp_path, clock, _probe(0, clock, asked), wait_s=300) is None
    assert asked == ["http://motis-fr-ch:8080/"]
    assert "fr-ch" in engine_demand.last_used(tmp_path)


def test_a_stopped_engine_is_asked_for_and_waited_until_it_answers(tmp_path: Path):
    clock, asked = _Clock(), []
    assert _ready(tmp_path, clock, _probe(9, clock, asked), wait_s=300) is None
    assert clock.now == 9
    assert len(asked) == 4
    assert "fr-ch" in engine_demand.last_used(tmp_path)


def test_the_wait_ends_with_a_reason_when_the_engine_never_answers(tmp_path: Path):
    clock, asked = _Clock(), []
    result = _ready(tmp_path, clock, _probe(10_000, clock, asked), wait_s=10)
    assert isinstance(result, NotReady)
    assert result.starting is True
    assert clock.now <= 10
    assert "still starting" in result.detail()


def test_no_wait_means_one_question(tmp_path: Path):
    clock, asked = _Clock(), []
    result = _ready(tmp_path, clock, _probe(10_000, clock, asked), wait_s=0)
    assert isinstance(result, NotReady)
    assert len(asked) == 1


def test_a_fan_out_does_not_start_a_stopped_engine(tmp_path: Path):
    clock, asked = _Clock(), []
    result = _ready(tmp_path, clock, _probe(10_000, clock, asked), wait_s=300, start=False)
    assert result == NotReady(starting=False, waited_s=0)
    assert len(asked) == 1
    assert engine_demand.last_used(tmp_path) == {}
    assert "search this session alone" in result.detail()


def test_a_fan_out_records_the_use_of_an_engine_that_runs(tmp_path: Path):
    clock, asked = _Clock(), []
    assert _ready(tmp_path, clock, _probe(0, clock, asked), wait_s=300, start=False) is None
    assert "fr-ch" in engine_demand.last_used(tmp_path)
