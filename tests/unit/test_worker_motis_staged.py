"""`worker.run_build_motis` with the session's "build in stages" option
(app/motis_build.py): one import container per task, the stages' lines at the
end of the job log, a failed stage named, and the one-container import
untouched when the option is off."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import motis_build, worker

_SID = "fr-ch-all-motis"


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    staged: bool,
    answers: dict[str, _Proc] | None = None,
) -> tuple[Path, list[list[str]]]:
    """A session with one OSM file and one GTFS feed, and a fake docker: the
    `config` container writes config.yml, the `tt` stage (or the one-container
    import) writes tt.bin, `answers` replaces a stage's result."""
    inbox = tmp_path / "inbox"
    graphs = tmp_path / "graphs"
    from app.settings import settings

    monkeypatch.setattr(settings, "inbox_dir", inbox)
    monkeypatch.setattr(settings, "graph_dir", graphs)
    (inbox / _SID / "osm").mkdir(parents=True)
    (inbox / _SID / "osm" / "osm.pbf").write_bytes(b"dummy")
    (inbox / _SID / "gtfs").mkdir(parents=True)
    (inbox / _SID / "gtfs" / "sncf.zip").write_bytes(b"dummy")
    monkeypatch.setattr(worker, "_motis_staged_build", lambda _sid: staged)
    monkeypatch.setattr(worker, "_motis_dataset_timezones", lambda _sid: {})

    seen: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _Proc:
        if "stats" in cmd:
            return _Proc(stdout="3GiB / 47GiB\n")
        seen.append(list(cmd))
        staging = graphs / cmd[cmd.index("-w") + 1].partition("/graphs/")[2]
        if "config" in cmd:
            staging.joinpath("config.yml").write_text("osm: x\ntimetable:\n  first_day: TODAY\n")
            return _Proc(stdout="config written\n")
        stage = cmd[cmd.index("--filter") + 1] if "--filter" in cmd else motis_build.REMAINING
        if answers and stage in answers:
            return answers[stage]
        if stage == "tt" or (stage == motis_build.REMAINING and not staged):
            staging.joinpath("tt.bin").write_bytes(b"dummy")
        return _Proc(stdout=f"running tasks: [{stage}]\n")

    monkeypatch.setattr(worker.subprocess, "run", _fake_run)
    return graphs / "motis" / _SID, seen


def _filters(seen: list[list[str]]) -> list[str]:
    imports = [cmd for cmd in seen if "import" in cmd]
    return [cmd[cmd.index("--filter") + 1] if "--filter" in cmd else "" for cmd in imports]


def test_without_the_option_the_import_is_one_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, seen = _setup(tmp_path, monkeypatch, staged=False)
    log, ok, _ = worker.run_build_motis(session_id=_SID)
    assert ok, log
    assert _filters(seen) == [""]
    assert "motis stage" not in log


def test_with_the_option_each_task_is_its_own_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, seen = _setup(tmp_path, monkeypatch, staged=True)
    log, ok, path = worker.run_build_motis(session_id=_SID, container_name="viator-build-1")
    assert ok, log
    assert _filters(seen) == [*motis_build.STAGES, ""]
    # Every import container is the same command but for its filter.
    imports = [cmd for cmd in seen if "import" in cmd]
    assert {tuple(cmd[: cmd.index("import") + 3]) for cmd in imports} == {tuple(imports[-1])}
    assert "viator-build-1" in imports[0]
    assert (root / "current").resolve() == Path(path).resolve()
    # The stages' lines close the log, where the job keeps them.
    tail = log.strip().splitlines()[-(len(motis_build.STAGES) + 2) :]
    assert tail[0].startswith("[viator] motis stage osr: done in ")
    assert "most memory held" in tail[1] or "done in" in tail[1]
    assert tail[-1].startswith("[viator] motis stages: ")


def test_a_task_the_configuration_lacks_does_not_fail_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = "unable to import: task tbd not found or disabled\nconfig:\nosm: x\n"
    _, seen = _setup(tmp_path, monkeypatch, staged=True, answers={"tbd": _Proc(1, refusal)})
    log, ok, _ = worker.run_build_motis(session_id=_SID)
    assert ok, log
    assert _filters(seen) == [*motis_build.STAGES, ""]
    assert "[viator] motis stage tbd: not in this configuration" in log
    assert "motis stopped on an error" not in log


def test_a_failed_stage_fails_the_build_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, seen = _setup(
        tmp_path, monkeypatch, staged=True, answers={"matches": _Proc(137, "matches 40%\n")}
    )
    log, ok, path = worker.run_build_motis(session_id=_SID)
    assert ok is False
    assert path == ""
    assert _filters(seen) == ["osr", "tt", "tbd", "matches"]
    assert "[viator] motis import stopped in stage matches" in log
    assert "[viator] motis stage matches: failed in " in log
    assert "motis import failed" in log
    # As for any failed build, its folder is removed.
    assert not [p for p in root.iterdir() if p.name != "current" and not p.name.startswith("_")]


def test_motis_own_error_in_a_stage_is_kept_at_the_end_of_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = (
        "unable to import: unable to open zip at /inbox/x/netex/db.zip, error=0\nconfig:\nosm: x\n"
    )
    _, _ = _setup(tmp_path, monkeypatch, staged=True, answers={"tt": _Proc(1, out)})
    log, ok, _ = worker.run_build_motis(session_id=_SID)
    assert ok is False
    assert "[viator] motis stopped on an error: unable to open zip at" in log
    assert "[viator] motis import stopped in stage tt" in log


def test_the_option_is_off_when_the_database_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _broken() -> Any:
        raise RuntimeError("no database")

    monkeypatch.setattr(worker, "SessionLocal", _broken)
    assert worker._motis_staged_build(_SID) is False


def test_a_feed_motis_refuses_is_left_out_and_the_stage_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first France + Switzerland build (27 Dec 2026): one feed out of 489
    stopped stage tt. The build drops it from config.yml and runs tt again,
    without running osr a second time."""
    _, seen = _setup(tmp_path, monkeypatch, staged=True)
    graphs = tmp_path / "graphs"
    tt_runs = 0

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _Proc:
        nonlocal tt_runs
        if "stats" in cmd:
            return _Proc(stdout="3GiB / 47GiB\n")
        seen.append(list(cmd))
        staging = graphs / cmd[cmd.index("-w") + 1].partition("/graphs/")[2]
        if "config" in cmd:
            staging.joinpath("config.yml").write_text(
                "osm: x\ntimetable:\n  datasets:\n"
                f"    sncf:\n      path: /inbox/{_SID}/gtfs/sncf.zip\n      extend_calendar: false\n"
                f"    bad:\n      path: /inbox/{_SID}/gtfs/bad.zip\n      extend_calendar: false\n"
                "street_routing: true\n"
            )
            return _Proc(stdout="config written\n")
        stage = cmd[cmd.index("--filter") + 1] if "--filter" in cmd else motis_build.REMAINING
        if stage == "tt":
            tt_runs += 1
            if tt_runs == 1:
                return _Proc(
                    1, f"unable to import: no loader for /inbox/{_SID}/gtfs/bad.zip found\n"
                )
            assert "bad.zip" not in staging.joinpath("config.yml").read_text()
            staging.joinpath("tt.bin").write_bytes(b"dummy")
        return _Proc(stdout=f"running tasks: [{stage}]\n")

    monkeypatch.setattr(worker.subprocess, "run", _fake_run)
    log, ok, _ = worker.run_build_motis(session_id=_SID)

    assert ok, log
    assert _filters(seen)[:3] == ["osr", "tt", "tt"]
    assert _filters(seen).count("osr") == 1
    assert "[viator] motis refused bad.zip: not a timetable MOTIS can read." in log
    assert "[viator] motis: 1 feeds left out of this build, their trips are missing: bad.zip" in log
    assert "[viator] motis stage osr: done" in log
    assert "motis import stopped in stage" not in log
