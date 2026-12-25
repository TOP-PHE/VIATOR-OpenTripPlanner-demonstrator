"""`worker.run_build_motis` writes the session's own MOTIS settings
(app/motis_config.py) into config.yml between `motis config` and
`motis import`, says so in the job log, and never fails a build over them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import worker

_SID = "fr-ch-all-motis"
_WRITTEN = "osm: x\ntiles:\n  profile: p\ntimetable:\n  railviz: true\nstreet_routing: true\n"


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings_of: Any) -> dict[str, str]:
    """A session with one OSM file and one GTFS feed, and a fake docker whose
    import records the config.yml it was given."""
    inbox, graphs = tmp_path / "inbox", tmp_path / "graphs"
    from app.settings import settings

    monkeypatch.setattr(settings, "inbox_dir", inbox)
    monkeypatch.setattr(settings, "graph_dir", graphs)
    (inbox / _SID / "osm").mkdir(parents=True)
    (inbox / _SID / "osm" / "osm.pbf").write_bytes(b"dummy")
    (inbox / _SID / "gtfs").mkdir(parents=True)
    (inbox / _SID / "gtfs" / "sncf.zip").write_bytes(b"dummy")
    monkeypatch.setattr(worker, "_motis_staged_build", lambda _sid: False)
    monkeypatch.setattr(worker, "_motis_dataset_timezones", lambda _sid: {})
    monkeypatch.setattr(worker, "_motis_import_settings", settings_of)
    given: dict[str, str] = {}

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _Proc:
        staging = graphs / cmd[cmd.index("-w") + 1].partition("/graphs/")[2]
        if "config" in cmd:
            staging.joinpath("config.yml").write_text(_WRITTEN)
            return _Proc(stdout="config written\n")
        given["config"] = staging.joinpath("config.yml").read_text()
        staging.joinpath("tt.bin").write_bytes(b"dummy")
        return _Proc(stdout="imported\n")

    monkeypatch.setattr(worker.subprocess, "run", _fake_run)
    return given


def test_the_import_reads_the_session_s_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given = _setup(tmp_path, monkeypatch, lambda _sid: {"footpaths": True, "railviz": False})
    log, ok, _ = worker.run_build_motis(session_id=_SID)
    assert ok, log
    lines = given["config"].splitlines()
    assert "osr_footpath: true" in lines
    assert "  railviz: false" in lines
    assert "tiles:" not in lines
    assert "[viator] motis setting: walks between stops on the streets on (osr_footpath)" in log
    assert "[viator] motis setting: live map index off (timetable.railviz)" in log


def test_without_settings_the_import_reads_what_motis_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given = _setup(tmp_path, monkeypatch, lambda _sid: {})
    log, ok, _ = worker.run_build_motis(session_id=_SID)
    assert ok, log
    assert given["config"] == "osm: x\ntimetable:\n  railviz: true\nstreet_routing: true\n"
    assert "motis setting" not in log


def test_settings_that_cannot_be_written_do_not_fail_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given = _setup(tmp_path, monkeypatch, lambda _sid: {"footpaths": True})

    def _broken(*_args: Any) -> list[str]:
        raise OSError("disk")

    monkeypatch.setattr(worker.motis_config, "apply", _broken)
    log, ok, _ = worker.run_build_motis(session_id=_SID)
    assert ok, log
    assert "osr_footpath" not in given["config"]
    assert "[viator] motis setting: not written (OSError)" in log


def test_a_database_error_gives_motis_s_own_choices(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down() -> Any:
        raise RuntimeError("no database")

    monkeypatch.setattr(worker, "SessionLocal", _down)
    assert worker._motis_import_settings(_SID) == {}
