"""`worker.run_build_motis` with a NeTEx provider and its GTFS backup
(app/timetable_backup.py): which of the two files MOTIS is given, a NeTEx file
tried alone before the import, the backup put in place of a refused file, the
verdicts kept from one build to the next, and four minutes at a NeTEx stop.

MOTIS is a fake `docker run`: it writes `config.yml` as `motis config` does,
and answers a trial or an import as the test says."""

from __future__ import annotations

import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app import feed_fetch, ingestion, timetable_backup, worker

_SID = "fr-ch-all-motis"
_NETEX = f"/inbox/{_SID}/netex/tdg2.zip"
_GTFS = f"/inbox/{_SID}/gtfs/tdg1.zip"


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _refused(path: str, why: str = "no line found") -> _Proc:
    return _Proc(1, f"unable to import: failed to load {path}: {why}\n")


def _providers(*, backup: bool = True) -> list[dict[str, Any]]:
    listed: list[dict[str, Any]] = [
        {
            "id": "TDG2",
            "label": "Tango (NeTEx)",
            "country_iso": "FR",
            "timetable": {"format": "netex_fr", "url": "https://example.org/n.zip"},
        },
        {
            "id": "TDG1",
            "label": "Tango",
            "country_iso": "FR",
            "timetable": {"format": "gtfs", "url": "https://example.org/g.zip"},
            **({ingestion.BACKUP_FOR: "TDG2"} if backup else {}),
        },
    ]
    return ingestion.normalize_providers({"sources": {"providers": listed}})


class _Motis:
    """The fake docker. `trial(file name)` answers a file imported alone;
    `imports` are the answers of the session's import, in order (then success)."""

    def __init__(self, graphs: Path) -> None:
        self.graphs = graphs
        self.trial: Callable[[str], _Proc] = lambda _name: _Proc()
        self.imports: list[_Proc] = []
        self.tried: list[str] = []  # the files imported alone
        self.configs: list[str] = []  # config.yml at each import of the session
        self._trial_file = ""

    def run(self, cmd: list[str], **_kwargs: Any) -> _Proc:
        if "stats" in cmd:
            return _Proc(stdout="3GiB / 47GiB\n")
        workdir = cmd[cmd.index("-w") + 1]
        folder = self.graphs / workdir.partition("/graphs/")[2]
        alone = workdir.endswith(f"/{timetable_backup.TRIAL_DIR}/run")
        if "config" in cmd:
            files = [a for a in cmd[cmd.index("config") + 1 :] if a.endswith(".zip")]
            datasets = "".join(
                f"    {Path(f).stem}:\n      path: {f}\n      extend_calendar: false\n"
                for f in files
            )
            osm = "" if alone else "osm: x\n"
            folder.joinpath("config.yml").write_text(
                f"{osm}timetable:\n  first_day: TODAY\n  datasets:\n{datasets}", encoding="utf-8"
            )
            if alone:
                assert len(files) == 1
                self._trial_file = Path(files[0]).name
            return _Proc(stdout="config written\n")
        if alone:
            assert "--data" in cmd
            self.tried.append(self._trial_file)
            return self.trial(self._trial_file)
        self.configs.append(folder.joinpath("config.yml").read_text(encoding="utf-8"))
        if self.imports:
            answer = self.imports.pop(0)
            if answer.returncode != 0:
                return answer
        folder.joinpath("tt.bin").write_bytes(b"dummy")
        return _Proc(stdout="import done\n")


def _setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    providers: list[dict[str, Any]] | None = None,
    netex: bool = True,
) -> _Motis:
    inbox = tmp_path / "inbox"
    graphs = tmp_path / "graphs"
    from app.settings import settings

    monkeypatch.setattr(settings, "inbox_dir", inbox)
    monkeypatch.setattr(settings, "graph_dir", graphs)
    for subdir, name in (("osm", "osm.pbf"), ("gtfs", "tdg1.zip")):
        (inbox / _SID / subdir).mkdir(parents=True)
        (inbox / _SID / subdir / name).write_bytes(b"dummy")
    if netex:
        (inbox / _SID / "netex").mkdir(parents=True)
        (inbox / _SID / "netex" / "tdg2.zip").write_bytes(b"dummy")
    listed = _providers() if providers is None else providers
    monkeypatch.setattr(worker, "_session_providers", lambda _sid: listed)
    monkeypatch.setattr(worker, "_motis_staged_build", lambda _sid: False)
    monkeypatch.setattr(worker, "_motis_dataset_timezones", lambda _sid: {})
    monkeypatch.setattr(worker.netex_calendar, "convert_zip", lambda _src, _dest: None)
    motis = _Motis(graphs)
    monkeypatch.setattr(worker.subprocess, "run", motis.run)
    return motis


def _build() -> str:
    log, ok, _ = worker.run_build_motis(session_id=_SID)
    assert ok, log
    return log


def _verdicts(tmp_path: Path) -> dict[str, Any]:
    trials = timetable_backup.Trials(tmp_path / "graphs" / "motis" / _SID)
    return {key.split("|")[2]: verdict for key, verdict in trials._verdicts.items()}


# ─────────────────────── one file of the two ───────────────────────


def test_motis_is_given_the_netex_file_and_not_its_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch)
    log = _build()

    assert motis.tried == ["tdg2.zip"]
    (config,) = motis.configs
    assert _NETEX in config
    assert _GTFS not in config
    assert "[viator] netex trial: 1 files tried alone in " in log
    assert "[viator] backups: 1 backup files not given to MOTIS, the file they back up is read" in (
        log
    )
    assert _verdicts(tmp_path)["tdg2.zip"].ok


def test_without_a_backup_link_both_files_are_given_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch, providers=_providers(backup=False))
    log = _build()
    (config,) = motis.configs
    assert _NETEX in config
    assert _GTFS in config
    assert "backups:" not in log


def test_the_backup_is_read_while_the_netex_provider_has_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch, netex=False)
    log = _build()
    (config,) = motis.configs
    assert _GTFS in config
    assert motis.tried == []
    assert "[viator] backup read: tdg1.zip, TDG2 has no file yet" in log


def test_a_netex_file_with_no_course_motis_reads_leaves_its_place_to_the_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Norway's profile: plain JourneyPatterns, which give MOTIS stations and no trip."""
    motis = _setup(tmp_path, monkeypatch)
    feed_fetch.save_state(
        tmp_path / "inbox" / _SID / "_fetch_state",
        "provider[TDG2].timetable(netex_fr)",
        {"structure": {"fingerprint": {"elements": {"ServiceJourney": 9, "JourneyPattern": 2}}}},
    )
    log = _build()

    (config,) = motis.configs
    assert _GTFS in config
    assert _NETEX not in config
    assert motis.tried == []  # a file the build does not read is not tried
    assert (
        "[viator] backup read: tdg1.zip in place of tdg2.zip "
        "(its courses follow plain JourneyPatterns, which MOTIS does not read)"
    ) in log


# ─────────────────────── a file MOTIS refuses ───────────────────────


def test_a_netex_file_refused_alone_is_replaced_by_its_backup_before_the_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch)
    motis.trial = lambda name: _refused(f"/inbox/{_SID}/netex/{name}")
    log = _build()

    assert len(motis.configs) == 1  # the session's import ran once
    assert _GTFS in motis.configs[0]
    assert _NETEX not in motis.configs[0]
    assert (
        "[viator] backup read: tdg1.zip in place of tdg2.zip (MOTIS refused it: no line found)"
        in log
    )
    assert "[viator] backups: 1 backup files read in place of the file they back up" in log
    verdict = _verdicts(tmp_path)["tdg2.zip"]
    assert (verdict.ok, verdict.reason) == (False, "no line found")

    # The next build knows: no trial, the backup at once.
    motis.tried.clear()
    motis.configs.clear()
    log = _build()
    assert motis.tried == []
    assert _NETEX not in motis.configs[0]
    assert "MOTIS refused it: no line found" in log


def test_a_refusal_is_tried_again_once_the_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch)
    motis.trial = lambda name: _refused(f"/inbox/{_SID}/netex/{name}")
    _build()
    (tmp_path / "inbox" / _SID / "netex" / "tdg2.zip").write_bytes(b"a new version")
    motis.trial = lambda _name: _Proc()
    motis.tried.clear()
    motis.configs.clear()
    _build()
    assert motis.tried == ["tdg2.zip"]
    assert _NETEX in motis.configs[0]
    # The refusal of the file that is gone is not kept.
    assert [v.ok for v in _verdicts(tmp_path).values()] == [True]


def test_a_netex_file_refused_alone_and_without_a_backup_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch, providers=_providers(backup=False))
    motis.trial = lambda name: _refused(f"/inbox/{_SID}/netex/{name}", "timezone not set")
    log = _build()
    (config,) = motis.configs
    assert _NETEX not in config
    assert _GTFS in config
    assert (
        "[viator] motis refused tdg2.zip: timezone not set. "
        "Left out of this build, it has no backup"
    ) in log


def test_a_file_too_large_for_a_trial_is_replaced_during_the_import_and_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(timetable_backup, "TRIAL_MAX_BYTES", 1)
    motis.imports = [_refused(_NETEX)]
    log = _build()

    assert motis.tried == []
    first, second = motis.configs
    assert _NETEX in first
    assert _GTFS not in first
    assert _GTFS in second
    assert _NETEX not in second
    assert (
        "[viator] motis refused tdg2.zip: no line found. "
        "Its backup tdg1.zip is read in its place; the import was run again"
    ) in log
    assert not _verdicts(tmp_path)["tdg2.zip"].ok

    # The next build does not meet the refusal again.
    motis.configs.clear()
    _build()
    (config,) = motis.configs
    assert _GTFS in config
    assert _NETEX not in config


@pytest.mark.parametrize(
    ("answer", "kept"),
    [
        (_Proc(137), False),  # killed: a cancel, the disk guard
        (_Proc(125, "docker: no such image"), False),  # docker's own failure
        (_Proc(1), False),  # no message: nothing says it is the file
        (_Proc(139), True),  # a crash is the file's doing
    ],
)
def test_a_trial_that_says_nothing_of_the_file_gives_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: _Proc, kept: bool
) -> None:
    motis = _setup(tmp_path, monkeypatch)
    motis.trial = lambda _name: answer
    log = _build()
    assert ("tdg2.zip" in _verdicts(tmp_path)) is kept
    (config,) = motis.configs
    assert (_NETEX in config) is not kept
    if answer.returncode == 137:
        assert "stopped before the end" in log


def test_the_trials_stop_once_their_time_is_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(timetable_backup, "TRIAL_BUDGET_SECONDS", -1)
    log = _build()
    assert motis.tried == []
    assert _NETEX in motis.configs[0]
    assert "netex trial" not in log


def test_the_build_goes_on_when_the_providers_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch)

    def _broken(_sid: str) -> list[dict[str, Any]]:
        raise RuntimeError("database away")

    monkeypatch.setattr(worker, "_session_providers", _broken)
    log = _build()
    (config,) = motis.configs
    assert _NETEX in config
    assert _GTFS in config
    assert "[viator] backups: not read (RuntimeError); every file is given to MOTIS" in log


# ─────────────────────── four minutes at a NeTEx stop ───────────────────────


def test_a_build_with_a_netex_file_sets_four_minutes_to_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch)
    log = _build()
    assert "  default_transfer_time: 4\n" in motis.configs[0]
    assert "[viator] motis: 4 min to change at a stop whose feed gives no time" in log


def test_a_build_without_a_netex_file_keeps_motis_s_own_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    motis = _setup(tmp_path, monkeypatch, netex=False, providers=_providers(backup=False)[1:])
    log = _build()
    assert "default_transfer_time" not in motis.configs[0]
    assert "min to change at a stop whose feed gives no time" not in log


def _gtfs(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("stops.txt", "stop_id,stop_name\nA,Alpha\nB,Beta\nC,Gamma\n")
        z.writestr(
            "transfers.txt",
            "from_stop_id,to_stop_id,transfer_type,min_transfer_time\nA,B,2,60\n",
        )
    return path


def test_the_gtfs_copy_is_made_again_when_a_netex_file_joins_the_session(tmp_path: Path) -> None:
    """Its stops left at two minutes need them in writing from then on."""
    inbox = tmp_path / "inbox" / _SID
    motis_root = tmp_path / "graphs" / "motis" / _SID
    feed = _gtfs(inbox / "gtfs" / "tdg1.zip")

    def _own_times() -> set[tuple[str, str]]:
        notes: list[str] = []
        copy = worker._motis_converted_copy(feed, motis_root, notes)
        assert copy is not None, notes
        with zipfile.ZipFile(copy) as z:
            rows = z.read("transfers.txt").decode().splitlines()[1:]
        return {
            (r.split(",")[0], r.split(",")[3]) for r in rows if r.split(",")[0] == r.split(",")[1]
        }

    assert _own_times() == {("C", "240")}
    (inbox / "netex").mkdir()
    (inbox / "netex" / "tdg2.zip").write_bytes(b"dummy")
    assert _own_times() == {("A", "120"), ("B", "120"), ("C", "240")}
    # And back, should the NeTEx file go.
    (inbox / "netex" / "tdg2.zip").unlink()
    assert _own_times() == {("C", "240")}
