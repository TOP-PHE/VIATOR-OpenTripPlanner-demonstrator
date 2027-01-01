"""A MOTIS build takes from an earlier one what it has already done
(app/motis_reuse.py, called by `worker.run_build_motis`).

The fake MOTIS below follows the rule read in MOTIS 2.11.2's `src/import.cc`: a
task that ends writes `meta/<task>.json`, a hash of what it read, and an import
skips a task whose file still matches. Its `adr_extend` empties a file of the
places' folder before writing it, as the real one does.
"""

from __future__ import annotations

import hashlib
import json
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import disk_guard, motis_build, motis_reuse, worker
from app.storage import UNFINISHED_DIR

_SID = "fr-ch-all-motis"
_MAP_TASKS = ("osr", "adr")
_NOT_ENABLED = ("tbd", "route_shapes")
_Usage = namedtuple("_Usage", "total used free")


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


class _Clock(datetime):
    """One minute later at each call: two builds never share a folder name."""

    calls = 0

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        cls.calls += 1
        return datetime(2027, 1, 2, 8, 0, tzinfo=tz or UTC) + timedelta(minutes=cls.calls)


class _Motis:
    """The docker commands of a build, answered as MOTIS would."""

    def __init__(self, root: Path) -> None:
        self.inbox = root / "inbox"
        self.graphs = root / "graphs"
        self.fails_at: str | None = None
        self.refuses: str | None = None
        self.ran: list[str] = []

    def _file(self, in_container: str) -> Path:
        volume, _, rel = in_container.lstrip("/").partition("/")
        return {"inbox": self.inbox, "graphs": self.graphs}[volume] / rel

    def __call__(self, cmd: list[str], **_kwargs: Any) -> _Proc:
        if "stats" in cmd:
            return _Proc(stdout="3GiB / 47GiB\n")
        folder = self.graphs / cmd[cmd.index("-w") + 1].partition("/graphs/")[2]
        if "config" in cmd:
            return self._config(folder, cmd[cmd.index("config") + 1 :])
        if "--filter" in cmd:
            return self._tasks(folder, [cmd[cmd.index("--filter") + 1]])
        return self._tasks(folder, [t for t in motis_build.STAGES if t not in _NOT_ENABLED])

    def _config(self, folder: Path, files: list[str]) -> _Proc:
        osm, *timetables = files
        lines = [f"osm: {osm}", "timetable:", "  first_day: TODAY", "  datasets:"]
        for path in timetables:
            lines += [f"    {Path(path).stem}:", f"      path: {path}"]
        (folder / "config.yml").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return _Proc()

    def _reads(self, folder: Path, task: str) -> str:
        paths = [
            line.split(": ", 1)[1]
            for line in (folder / "config.yml").read_text(encoding="utf-8").splitlines()
            if line.startswith("osm: " if task in _MAP_TASKS else ("osm: ", "      path: "))
        ]
        return hashlib.sha256(b"|".join(self._file(p).read_bytes() for p in paths)).hexdigest()

    def _tasks(self, folder: Path, tasks: list[str]) -> _Proc:
        if tasks[0] in _NOT_ENABLED:
            return _Proc(1, f"unable to import: task {tasks[0]} not found or disabled\nconfig:\n")
        todo = []
        for task in tasks:
            meta = folder / "meta" / f"{task}.json"
            if not meta.exists() or json.loads(meta.read_text()) != self._reads(folder, task):
                todo.append(task)
        out = f"running tasks: [{', '.join(f'{t} ready' for t in todo)}]\n"
        for task in todo:
            self.ran.append(task)
            (folder / "logs").mkdir(exist_ok=True)
            (folder / "logs" / f"{task}.txt").write_text("busy\n")
            if task == "tt" and self.refuses and self.refuses in self._config_text(folder):
                path = f"/inbox/{_SID}/gtfs/{self.refuses}.zip"
                return _Proc(
                    1, f"{out}unable to import: failed to load {path}: bad\nconfig:\nosm: x\n"
                )
            if task == self.fails_at:
                return _Proc(137, out)
            self._write(folder, task)
            (folder / "meta").mkdir(exist_ok=True)
            (folder / "meta" / f"{task}.json").write_text(json.dumps(self._reads(folder, task)))
        return _Proc(0, out)

    def _config_text(self, folder: Path) -> str:
        return (folder / "config.yml").read_text(encoding="utf-8")

    def _write(self, folder: Path, task: str) -> None:
        if task in _MAP_TASKS:
            (folder / task).mkdir(exist_ok=True)
            (folder / task / "data.bin").write_text(f"{task} of {self._reads(folder, task)}")
        elif task == "adr_extend":
            # `w+`: emptied in place, then written.
            (folder / "adr" / "rtree_data.bin").write_text(f"stops of {folder.name}")
        else:
            (folder / f"{task}.bin").write_text(task)


@pytest.fixture
def motis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Motis:
    from app.settings import settings

    fake = _Motis(tmp_path)
    monkeypatch.setattr(settings, "inbox_dir", fake.inbox)
    monkeypatch.setattr(settings, "graph_dir", fake.graphs)
    for folder in ("osm", "gtfs"):
        (fake.inbox / _SID / folder).mkdir(parents=True)
    (fake.inbox / _SID / "osm" / "osm.pbf").write_bytes(b"map of December")
    for name in ("sncf", "zou"):
        (fake.inbox / _SID / "gtfs" / f"{name}.zip").write_bytes(name.encode())
    monkeypatch.setattr(worker, "_motis_staged_build", lambda _sid: True)
    monkeypatch.setattr(worker, "_motis_import_settings", lambda _sid: {})
    monkeypatch.setattr(worker, "_motis_dataset_timezones", lambda _sid: {})
    monkeypatch.setattr(worker, "datetime", _Clock)
    monkeypatch.setattr(worker.subprocess, "run", fake)
    _free(monkeypatch, 500)
    return fake


def _free(monkeypatch: pytest.MonkeyPatch, gigabytes: int) -> None:
    usage = _Usage(0, 0, gigabytes * disk_guard.GB)
    monkeypatch.setattr(disk_guard.shutil, "disk_usage", lambda _p: usage)


def _build(motis: _Motis) -> tuple[str, bool, list[str]]:
    """One build: its log, whether it succeeded, the tasks MOTIS ran."""
    motis.ran = []
    log, ok, _ = worker.run_build_motis(session_id=_SID)
    return log, ok, motis.ran


def _root(motis: _Motis) -> Path:
    return motis.graphs / "motis" / _SID


def _builds(motis: _Motis) -> list[str]:
    return sorted(p.name for p in _root(motis).iterdir() if p.name[0].isdigit())


_ALL = ["osr", "tt", "matches", "osr_footpath", "adr", "adr_extend"]


# ── the streets and places of the same map ──


def test_a_rebuild_on_the_same_map_does_not_redo_the_streets_and_places(motis: _Motis) -> None:
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran == _ALL
    assert "already done" not in log
    first = (_root(motis) / "current").resolve()

    (motis.inbox / _SID / "gtfs" / "sncf.zip").write_bytes(b"new timetable")
    log, ok, ran = _build(motis)

    assert ok, log
    assert ran == ["tt", "matches", "osr_footpath", "adr_extend"]
    assert f"[viator] motis: streets (osr) and places (adr) copied from build {first.name}" in log
    assert "[viator] motis stage osr: already done, not run again" in log
    assert "[viator] motis stage adr: already done, not run again" in log
    second = (_root(motis) / "current").resolve()
    assert second != first
    assert (second / "osr" / "data.bin").read_text() == (first / "osr" / "data.bin").read_text()


def test_the_build_in_service_keeps_its_own_files(motis: _Motis) -> None:
    """`adr_extend` empties its files in place: shared with the engine in
    service (a hard link), they would be emptied under it."""
    _build(motis)
    first = (_root(motis) / "current").resolve()
    _build(motis)
    second = (_root(motis) / "current").resolve()
    assert (first / "adr" / "rtree_data.bin").read_text() == f"stops of {first.name}"
    assert (second / "adr" / "rtree_data.bin").read_text() == f"stops of {second.name}"


def test_a_new_map_is_read_again(motis: _Motis) -> None:
    _build(motis)
    (motis.inbox / _SID / "osm" / "osm.pbf").write_bytes(b"map of January, longer")
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran == _ALL
    assert "copied from build" not in log


def test_another_motis_reads_the_map_again(motis: _Motis, monkeypatch: pytest.MonkeyPatch) -> None:
    _build(motis)
    monkeypatch.setattr(worker, "_MOTIS_IMAGE", "ghcr.io/motis-project/motis:9.9.9")
    log, ok, _ = _build(motis)
    assert ok, log
    assert "copied from build" not in log


def test_a_build_made_before_this_gives_nothing(motis: _Motis) -> None:
    _build(motis)
    ((_root(motis) / "current").resolve() / motis_reuse.STATE_FILE).unlink()
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran == _ALL


def test_an_import_in_one_container_takes_them_too(
    motis: _Motis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "_motis_staged_build", lambda _sid: False)
    _build(motis)
    (motis.inbox / _SID / "gtfs" / "sncf.zip").write_bytes(b"new timetable")
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran == ["tt", "matches", "osr_footpath", "adr_extend"]
    assert "copied from build" in log


def test_a_copy_that_fails_leaves_the_whole_import_to_do(
    motis: _Motis, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build(motis)

    def _half_copy(_src: Path, dest: Path) -> None:
        dest.mkdir()
        (dest / "data.bin").write_text("half")
        raise OSError("no space left on device")

    monkeypatch.setattr(motis_reuse.shutil, "copytree", _half_copy)
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran == _ALL
    assert "copied from build" not in log
    assert "half" not in ((_root(motis) / "current" / "osr" / "data.bin").read_text())


# ── a build that failed ──


def test_a_rebuild_goes_on_from_the_stage_that_failed(motis: _Motis) -> None:
    motis.fails_at = "osr_footpath"
    log, ok, ran = _build(motis)
    assert ok is False
    assert ran == ["osr", "tt", "matches", "osr_footpath"]
    assert "[viator] motis: kept for the next build: matches, osr, tt (" in log
    assert log.rstrip().splitlines()[-1].startswith("[viator] motis import failed: exit 137")
    assert _builds(motis) == []
    kept = _root(motis) / UNFINISHED_DIR
    assert (kept / "tt.bin").exists()
    assert not (kept / "logs").exists()

    motis.fails_at = None
    log, ok, ran = _build(motis)

    assert ok, log
    assert ran == ["osr_footpath", "adr", "adr_extend"]
    assert "goes on from the build that failed, nothing it reads has changed" in log
    assert "[viator] motis stage tt: already done, not run again" in log
    assert not kept.exists()
    assert len(_builds(motis)) == 1


def test_a_second_failure_keeps_what_both_builds_finished(motis: _Motis) -> None:
    motis.fails_at = "osr_footpath"
    _build(motis)
    motis.fails_at = "adr_extend"
    log, ok, ran = _build(motis)
    assert ok is False
    assert ran == ["osr_footpath", "adr", "adr_extend"]
    assert "kept for the next build: adr, matches, osr, osr_footpath, tt (" in log
    motis.fails_at = None
    _, ok, ran = _build(motis)
    assert ok
    assert ran == ["adr_extend"]


def test_a_changed_timetable_leaves_only_the_streets_to_keep(motis: _Motis) -> None:
    motis.fails_at = "osr_footpath"
    _build(motis)
    motis.fails_at = None
    (motis.inbox / _SID / "gtfs" / "zou.zip").write_bytes(b"repaired")
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran == ["tt", "matches", "osr_footpath", "adr", "adr_extend"]
    assert "motis: streets (osr) kept from the build that failed, same map" in log
    assert not (_root(motis) / UNFINISHED_DIR).exists()


def test_a_build_stopped_while_reading_the_timetables_keeps_the_streets(motis: _Motis) -> None:
    motis.fails_at = "tt"
    log, _, _ = _build(motis)
    assert "kept for the next build: osr (" in log
    kept = _root(motis) / UNFINISHED_DIR
    assert sorted(p.name for p in kept.iterdir()) == ["meta", "osr", motis_reuse.STATE_FILE]
    motis.fails_at = None
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran == ["tt", "matches", "osr_footpath", "adr", "adr_extend"]


def test_a_timetable_read_days_ago_is_read_again(
    motis: _Motis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timetable starts on the day it was read (`first_day: TODAY`)."""
    motis.fails_at = "osr_footpath"
    _build(motis)
    motis.fails_at = None
    monkeypatch.setattr(motis_reuse, "RESUME_MAX_AGE_SECONDS", -1)
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran[0] == "tt"


def test_a_feed_left_out_stays_out_of_the_build_that_goes_on(motis: _Motis) -> None:
    motis.refuses = "zou"
    motis.fails_at = "osr_footpath"
    _build(motis)
    motis.fails_at = None
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran == ["osr_footpath", "adr", "adr_extend"]
    assert "motis refused zou.zip: bad" in log
    assert "1 feeds left out of this build, their trips are missing: zou.zip" in log


def test_nothing_is_kept_when_only_copied_streets_are_finished(motis: _Motis) -> None:
    """The build they were copied from still has them."""
    _build(motis)
    motis.fails_at = "tt"
    (motis.inbox / _SID / "gtfs" / "sncf.zip").write_bytes(b"new timetable")
    log, ok, _ = _build(motis)
    assert ok is False
    assert "kept for the next build" not in log
    assert not (_root(motis) / UNFINISHED_DIR).exists()
    assert len(_builds(motis)) == 1


def test_nothing_is_kept_on_a_disk_short_of_room(
    motis: _Motis, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis.fails_at = "osr_footpath"
    _free(monkeypatch, 59)  # twice BUILD_MIN_FREE_GB (30) is the least
    log, ok, _ = _build(motis)
    assert ok is False
    assert "kept for the next build" not in log
    assert not (_root(motis) / UNFINISHED_DIR).exists()
    assert _builds(motis) == []


def test_an_error_in_the_reuse_never_fails_the_build(
    motis: _Motis, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("bug")

    monkeypatch.setattr(motis_reuse, "begin", _broken)
    monkeypatch.setattr(motis_reuse, "set_aside", _broken)
    log, ok, ran = _build(motis)
    assert ok, log
    assert ran == _ALL
    assert "nothing taken from an earlier build (RuntimeError)" in log
    motis.fails_at = "tt"
    _, ok, _ = _build(motis)
    assert ok is False
    assert len(_builds(motis)) == 1
