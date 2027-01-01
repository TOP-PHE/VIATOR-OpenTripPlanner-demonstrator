"""SNCF's own times to change (app/sncf_change_times.py): read from its file, given to
MOTIS in the copy of its feed, and compared with each change on the search page."""

from __future__ import annotations

import csv
import io
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import gtfs_change_times as ct
from app import gtfs_motis_clean as gc
from app import sncf_change_times as sncf
from app.api.journey import _change_minimums

COLUMNS = (
    "ARRIVAL_MODE;DEPARTURE_MODE;ARRIVAL_RICS;DEPARTURE_RICS;ARRIVAL_CONNECTION_TYPE;"
    "DEPARTURE_CONNECTION_TYPE;MIN_DELAY;ARRIVAL_STATION_UIC;DEPARTURE_STATION_UIC;TYPE"
)
LYON, SMALL, DIEU, EUROPE, FLANDRES = "8768600", "8700001", "8772319", "8722326", "8728600"


def _by_mode(station: str, to: str = "", **minutes: int) -> list[str]:
    kind = "INTER_STATION_IN_LOCALITY" if to else "INTRA_STATION"
    return [f"{m[0]};{m[1]};;;;;{t};{station};{to or station};{kind}" for m, t in minutes.items()]


# As published on 31 December 2026: Paris Gare de Lyon, an ordinary station, Lyon Part-Dieu
# (TER to TGV), a station where no change is allowed, two stations of Lille.
ROWS = [
    *_by_mode(LYON, FF=15, FR=5, RF=10, RR=5),
    *_by_mode(SMALL, FF=5, FR=5, RF=10, RR=5),
    *_by_mode(DIEU, FF=10, FR=10, RF=10, RR=10),
    f";;;;TER;TGV;14;{DIEU};{DIEU};INTRA_STATION",
    f";;;;ALL;OUIGO;25;{DIEU};{DIEU};INTRA_STATION",
    f";;1187;ALL;;;30;{DIEU};{DIEU};INTRA_STATION",
    *_by_mode("8747338", FF=-1, FR=5, RF=5, RR=5),
    *_by_mode(EUROPE, FLANDRES, FF=15),
]


def _file(folder: Path, rows: list[str] | None = None, name: str = "latest.zip") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    body = "\n".join([COLUMNS, *(ROWS if rows is None else rows)]) + "\n"
    path = folder / name
    if path.suffix == ".csv":
        path.write_text(body, encoding="utf-8-sig")
        return path
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Export_STATIONS.csv", "CODE_UIC;DESCRIPTION;LOCALITY_UIC\n")
        z.writestr("Export_TRAIN_CONNECTION_TIMES.csv", "ARRIVAL_TRAIN;MIN_DELAY\n")
        z.writestr("Export_CONNECTION_TIMES.csv", "\ufeff" + body)
    return path


@pytest.fixture
def times(tmp_path: Path) -> sncf.SncfTimes:
    return sncf.read(_file(tmp_path / "sncf"))


def _stop(product: str, station: str) -> str:
    return f"StopPoint:OCE{product}-{station}0"


def _parsed(product: str, station: str) -> sncf.SncfStop:
    stop = sncf.stop_of(_stop(product, station))
    assert stop is not None
    return stop


# ── the file ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("stop_id", "expected"),
    [
        ("StopPoint:OCETGV INOUI-87686006", ("8768600", "TGV INOUI", "F")),
        ("tdg83582_StopPoint:OCECar TER-87686006", ("8768600", "Car TER", "R")),
        ("SNCF:StopPoint:OCETrain TER-87686006", ("8768600", "Train TER", "F")),
        ("StopPoint:OCECar à réservation-87686006", ("8768600", "Car à réservation", "R")),
        ("StopArea:OCE87686006", None),
        ("IDFM:22166", None),
        ("StopPoint:OCETrain TER-8768600", None),
        ("", None),
    ],
)
def test_the_stops_of_sncf_are_known_by_their_id(stop_id: str, expected: tuple | None) -> None:
    stop = sncf.stop_of(stop_id)
    assert (stop and (stop.station, stop.product, stop.mode)) == expected


@pytest.mark.parametrize(
    ("arrival", "departure", "minutes"),
    [
        (("TGV INOUI", LYON), ("Train TER", LYON), 15),
        (("Train TER", SMALL), ("Car TER", SMALL), 5),
        (("Car TER", SMALL), ("Train TER", SMALL), 10),
        (("Train TER", DIEU), ("TGV INOUI", DIEU), 14),  # the train type wins
        (("TGV INOUI", DIEU), ("Train TER", DIEU), 10),
        (("INTERCITES", DIEU), ("OUIGO", DIEU), 25),  # ALL
        (("Train TER", "8747338"), ("Train TER", "8747338"), sncf.FORBIDDEN),
        (("Train TER", "8799999"), ("Train TER", "8799999"), 5),  # SNCF's default
        (("TGV INOUI", EUROPE), ("Train TER", FLANDRES), 15),
        (("TGV INOUI", FLANDRES), ("Train TER", EUROPE), None),  # no row this way
        (("TGV INOUI", LYON), ("Train TER", DIEU), None),
    ],
)
def test_the_time_of_a_change(times, arrival, departure, minutes) -> None:
    assert times.minutes(_parsed(*arrival), _parsed(*departure)) == minutes


def test_the_csv_alone_is_read_too(tmp_path: Path) -> None:
    times = sncf.read(_file(tmp_path, name="latest.csv"))
    assert times.minutes(_parsed("OUIGO", LYON), _parsed("OUIGO", LYON)) == 15


def test_a_row_without_a_number_is_skipped(tmp_path: Path) -> None:
    times = sncf.read(_file(tmp_path, [*_by_mode(LYON, FF=15), f"F;R;;;;;;{LYON};{LYON};X"]))
    assert times.by_mode == {(LYON, LYON): {("F", "F"): 15}}


# ── what MOTIS is given ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("product", "station", "minutes"),
    [
        ("TGV INOUI", LYON, 5),  # not 15: the walk to the metro would take as long
        ("Train TER", DIEU, 10),
        ("Train TER", "8747338", 5),  # a change SNCF forbids cannot be told to MOTIS
        ("Train TER", "8799999", 5),
    ],
)
def test_a_stop_gets_the_smallest_time_of_its_station(times, product, station, minutes) -> None:
    assert times.own_minutes(_parsed(product, station)) == minutes


def test_a_long_time_is_cut_to_what_motis_keeps(tmp_path: Path) -> None:
    """MOTIS drops a walk of 15 minutes or more: every change of the stop would go."""
    times = sncf.read(_file(tmp_path, _by_mode(LYON, FF=15, FR=30, RF=30, RR=15)))
    assert times.own_minutes(_parsed("TGV INOUI", LYON)) == 10
    assert times.pair_minutes(_parsed("TGV INOUI", LYON), _parsed("Car TER", LYON)) == 14


def _gtfs(path: Path, stops: list[str], transfers: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f'"{s}",Gare,{"1" if "StopArea" in s else "0"},\n' for s in stops)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("stops.txt", "stop_id,stop_name,location_type,parent_station\n" + rows)
        header = "from_stop_id,to_stop_id,transfer_type,min_transfer_time\n"
        z.writestr("transfers.txt", header + transfers)
    return path


def _transfers(path: Path) -> dict[tuple[str, str], int]:
    with zipfile.ZipFile(path) as z:
        rows = list(csv.DictReader(io.StringIO(z.read("transfers.txt").decode())))
    found = {(r["from_stop_id"], r["to_stop_id"]): int(r["min_transfer_time"]) for r in rows}
    assert len(found) == len(rows)
    return found


def test_the_copy_gives_sncf_its_own_times(tmp_path: Path, times: sncf.SncfTimes) -> None:
    train, coach = _stop("Train TER", SMALL), _stop("Car TER", SMALL)
    src = _gtfs(tmp_path / "in.zip", [train, coach, "StopArea:OCE87000010", "OTHER"])
    stats = gc.clean_zip(src, tmp_path / "out.zip", times)
    assert _transfers(tmp_path / "out.zip") == {
        (train, train): 300,
        (coach, coach): 300,
        ("OTHER", "OTHER"): 240,
        (train, coach): 600,
        (coach, train): 600,
    }
    assert stats is not None
    assert stats.asks_sncf
    assert stats.summary() == (
        "4 min to change where none is published: 1 stops; "
        "SNCF's own times at 2 stops and between 1 pairs of stops"
    )


def test_a_time_the_feed_publishes_wins_over_the_file(tmp_path, times) -> None:
    train, coach = _stop("Train TER", SMALL), _stop("Car TER", SMALL)
    published = f'"{train}","{train}",2,120\n"{coach}","{train}",2,180\n'
    src = _gtfs(tmp_path / "in.zip", [train, coach], published)
    gc.clean_zip(src, tmp_path / "out.zip", times)
    assert _transfers(tmp_path / "out.zip") == {
        (train, train): 120,
        (coach, train): 180,
        (coach, coach): 180,  # never more than the 3 minutes published to the train
    }


def test_a_pair_the_stops_own_times_cover_gets_no_row(tmp_path, times) -> None:
    stops = [_stop("Train TER", DIEU), _stop("INTERCITES", DIEU)]
    with zipfile.ZipFile(_gtfs(tmp_path / "in.zip", stops)) as z:
        plan = ct.plan(z, "", times)
    assert plan is not None
    assert plan.between == {}
    assert plan.own == dict.fromkeys(stops, 10)


def test_without_the_file_sncf_stops_get_four_minutes(tmp_path: Path) -> None:
    train = _stop("Train TER", SMALL)
    stats = gc.clean_zip(_gtfs(tmp_path / "in.zip", [train]), tmp_path / "out.zip")
    assert _transfers(tmp_path / "out.zip") == {(train, train): 240}
    assert stats is not None
    assert stats.asks_sncf  # so that the file, once there, redoes the copy
    assert "SNCF" not in stats.summary()


def test_the_log_keeps_the_line_of_sncf_apart() -> None:
    notes = [
        "gtfs for MOTIS: a.zip rewritten (4 min to change where none is published: 10 stops)",
        "gtfs for MOTIS: b.zip rewritten (4 min to change where none is published: 5 stops)",
        "gtfs for MOTIS: tdg83582.zip rewritten (4 min to change where none is published: "
        "0 stops; SNCF's own times at 5000 stops and between 1300 pairs of stops)",
    ]
    assert gc.short_notes(notes)[0] == notes[2]


# ── the session's file ─────────────────────────────────────────────


def test_a_session_without_the_file_or_with_a_broken_one(tmp_path: Path) -> None:
    assert sncf.times_of(tmp_path) is None
    assert sncf.fingerprint(tmp_path) == "none"
    assert sncf.build_notes(tmp_path) == []
    folder = tmp_path / "runtime" / sncf.KIND
    folder.mkdir(parents=True)
    (folder / "latest.zip").write_bytes(b"not a zip")
    assert sncf.times_of(tmp_path) is None
    assert sncf.build_notes(tmp_path) == [
        "SNCF's times to change cannot be read: its stops get the time of any other stop"
    ]


@pytest.mark.parametrize("body", ["", "A;B\n1;2\n", COLUMNS + "\n"])
def test_a_csv_of_something_else_is_refused(tmp_path: Path, body: str) -> None:
    (tmp_path / "latest.csv").write_text(body, encoding="utf-8")
    with pytest.raises(ValueError):
        sncf.read(tmp_path / "latest.csv")


def test_the_last_file_stored_is_the_one_read(tmp_path: Path) -> None:
    folder = tmp_path / "runtime" / sncf.KIND
    old = _file(folder, _by_mode(LYON, FF=7))
    new = _file(folder, _by_mode(LYON, FF=9), "latest.csv")
    os.utime(old, ns=(1, 1))
    assert sncf.published_file(tmp_path) == new
    found = sncf.times_of(tmp_path)
    assert found is not None
    assert found.by_mode[LYON, LYON] == {("F", "F"): 9}


@pytest.mark.parametrize("name", ["idh.zip", "idh.csv"])
def test_what_a_refresh_stores_is_what_is_read(tmp_path, monkeypatch, name) -> None:
    """Downloaded, checked, put in the session's inbox, then read back."""
    from app import detect, feed_fetch, ingestion
    from app.api.admin import sessions

    assert sessions._url_suffix(sncf.URL) == ".zip"
    monkeypatch.setattr(ingestion, "session_inbox", lambda sid: tmp_path / "inbox" / sid)
    raw = _file(tmp_path / "download", name=name)
    assert detect.detect(raw) == sncf.KIND
    stored = feed_fetch._validate(
        raw, sncf.KIND, base_name="sncf", suffix=raw.suffix, disposition=None
    )
    ingestion.dispatch(stored, sncf.KIND, "sncf", session_id="s1")
    found = sncf.times_of(tmp_path / "inbox" / "s1")
    assert found is not None
    assert (LYON, LYON) in found.by_mode


def test_a_zip_named_csv_is_read(tmp_path: Path) -> None:
    path = _file(tmp_path)
    assert sncf.read(path.rename(tmp_path / "latest.csv")).by_mode


def test_a_new_file_redoes_the_copy_of_sncf_only(tmp_path, monkeypatch) -> None:
    from app import worker

    monkeypatch.setattr(worker.settings, "graph_dir", tmp_path / "graphs")
    inbox, motis_root = tmp_path / "inbox" / "s1", tmp_path / "graphs" / "motis" / "s1"
    train = _stop("Train TER", LYON)
    feeds = [
        _gtfs(inbox / "gtfs" / "sncf.zip", [train]),
        _gtfs(inbox / "gtfs" / "bus.zip", ["OTHER"]),
    ]
    made: list[str] = []
    real = gc.clean_zip

    def clean(
        src: Path, dest: Path, table: sncf.SncfTimes | None, engine_default: int
    ) -> gc.CleanStats | None:
        made.append(src.name)
        return real(src, dest, table, engine_default)

    monkeypatch.setattr(worker.gtfs_motis_clean, "clean_zip", clean)

    def build() -> dict[tuple[str, str], int]:
        made.clear()
        for feed in feeds:
            worker._motis_timetable_path("s1", feed, motis_root, [])
        return _transfers(motis_root / "_gtfs" / "sncf.zip")

    assert build() == {(train, train): 240}
    assert made == ["sncf.zip", "bus.zip"]
    build()
    assert made == []
    _file(inbox / "runtime" / sncf.KIND)
    assert build() == {(train, train): 300}
    assert made == ["sncf.zip"]
    build()
    assert made == []


# ── what the page is told ──────────────────────────────────────────


def _journey(*changes: tuple[int, str | None, str | None]) -> SimpleNamespace:
    def place(ref: str | None) -> SimpleNamespace | None:
        return SimpleNamespace(ref=ref) if ref else None

    found = [
        SimpleNamespace(to_leg=leg, alight_at=place(a), board_at=place(b)) for leg, a, b in changes
    ]
    return SimpleNamespace(id="j1", transfers=found)


def test_the_answer_gives_the_time_sncf_publishes_for_each_change(tmp_path, monkeypatch) -> None:
    from app.api import journey as api

    monkeypatch.setattr(api.ingestion, "session_inbox", lambda sid: tmp_path / sid)
    _file(tmp_path / "s2" / "runtime" / sncf.KIND)
    tgv, ter = f"tdg83582_{_stop('TGV INOUI', LYON)}", f"tdg83582_{_stop('Train TER', LYON)}"
    shut = f"tdg83582_{_stop('Train TER', '8747338')}"
    journey = _journey(
        (2, tgv, ter), (4, ter, "IDFM:22166"), (6, None, ter), (8, shut, shut), (10, "a", "b")
    )
    assert _change_minimums(["s1", "s2"], [journey]) == {
        "j1": {"2": {"minutes": 15, "by": "SNCF"}, "8": {"minutes": None, "by": "SNCF"}}
    }
    assert _change_minimums(["s1"], [journey]) == {}
    assert _change_minimums(["s2"], [_journey((2, "a", "b"))]) == {}
