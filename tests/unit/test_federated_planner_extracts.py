"""The federated planner between sessions whose stations are not in a GTFS `stops.txt`
(step 6 of docs/multimodal-sessions-design.md): the served stations also come from the
sessions' stop extracts, which cover NeTEx feeds, a hub only the feeds place can be used,
and two MOTIS sessions are stitched like two OTP ones."""

from __future__ import annotations

import csv
import gzip
import io
import types
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.journey import federated_planner as fp
from app.journey import motis_client
from tests.unit.canonical_fixtures import journey_from_legs

# The columns of a stop extract this module reads (app/station_extract.py COLUMNS).
_READ = ("stop_key", "lat", "lon")
_HEADER = ("format_version", "feed_key", "stop_key", "stop_name", "lat", "lon", "modes")

PARIS, BASEL, FRIBOURG = "8768600", "8500010", "8504200"


@pytest.fixture(autouse=True)
def _fresh_caches() -> Any:
    fp.invalidate_served_uics_cache()
    yield
    fp.invalidate_served_uics_cache()


def _write_extract(folder: Path, name: str, rows: list[tuple[str, str, str]]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(_HEADER)
        for key, lat, lon in rows:
            writer.writerow(["1", "url:x", key, f"Station {key}", lat, lon, "rail"])
    return path


def _write_gtfs(folder: Path, stop_ids: list[str]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "stops.txt",
            "stop_id,stop_name,stop_lat,stop_lon\n"
            + "".join(f"{s},Stop,47.0,7.0\n" for s in stop_ids),
        )
    (folder / "feed.zip").write_bytes(buf.getvalue())


# ── positions ────────────────────────────────────────────────────────


def test_a_position_is_kept_per_code_the_first_one_seen():
    rows = [
        ("ch:1:sloid:4200", 46.803, 7.151),
        ("SBB:8500010:0:3", 1.0, 1.0),
        ("DE::StopPlace:8000261_x", 48.14, 11.558),
        ("IDFM:no-code", 48.8, 2.3),
    ]
    assert fp.served_positions(rows) == {
        "8504200": (46.803, 7.151),
        "8500010": (1.0, 1.0),
        "8000261": (48.14, 11.558),
    }


def test_a_swiss_id_shorter_than_four_digits_is_not_read_as_a_code():
    """Known limit of the shared parser (`signature._uic_from_stop_id`): Basel SBB's
    `ch:1:sloid:10` gives no code, so such a key cannot make a station a hub."""
    assert fp.served_positions([("ch:1:sloid:10", 47.547, 7.589)]) == {}


@pytest.mark.parametrize(
    ("lat", "lon"),
    [(None, 7.0), (47.0, None), (0.0, 0.0), (91.0, 7.0), (47.0, 181.0), (float("nan"), 7.0)],
)
def test_a_position_that_cannot_be_one_is_not_kept(lat, lon):
    assert fp.served_positions([("8500010", lat, lon)]) == {}


def test_an_unusable_position_does_not_hide_a_later_good_one():
    rows = [("8500010", None, None), ("8500010", 47.5, 7.6)]
    assert fp.served_positions(rows) == {"8500010": (47.5, 7.6)}


# ── reading the extracts ─────────────────────────────────────────────


def test_the_stations_of_every_extract_of_the_session_are_read(tmp_path: Path):
    folder = tmp_path / "_extracts"
    _write_extract(folder, "sbb.aaa.0123.csv.gz", [("CH::StopPlace:8500010", "47.547", "7.589")])
    _write_extract(folder, "db.bbb.4567.csv.gz", [("DE::StopPlace:8000261", "48.14", "11.558")])
    assert fp._read_extract_stops(folder) == [
        ("DE::StopPlace:8000261", 48.14, 11.558),
        ("CH::StopPlace:8500010", 47.547, 7.589),
    ]


def test_no_folder_and_unreadable_files_give_nothing(tmp_path: Path):
    assert fp._read_extract_stops(tmp_path / "absent") == []
    folder = tmp_path / "_extracts"
    folder.mkdir()
    (folder / "broken.csv.gz").write_bytes(b"this is not gzip")
    (folder / "sbb.aaa.0123.csv.gz.failed").write_text("cpu_limit", encoding="utf-8")
    assert fp._read_extract_stops(folder) == []


def test_a_row_without_a_usable_number_keeps_its_station_without_a_position(tmp_path: Path):
    folder = tmp_path / "_extracts"
    _write_extract(folder, "x.a.b.csv.gz", [("8500010", "", "abc"), ("", "47", "7")])
    assert fp._read_extract_stops(folder) == [("8500010", None, None)]


def test_a_file_is_read_up_to_the_row_limit(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(fp, "_EXTRACT_ROWS_MAX", 2)
    folder = tmp_path / "_extracts"
    _write_extract(folder, "x.a.b.csv.gz", [(f"850000{i}", "47", "7") for i in range(5)])
    assert len(fp._read_extract_stops(folder)) == 2


def test_the_columns_read_are_columns_of_the_extract():
    pytest.importorskip("fcntl")  # the extractor does not import on Windows
    from app import station_extract
    from app.settings import settings

    assert set(_READ) <= set(station_extract.COLUMNS)
    assert station_extract.extracts_dir("zz") == settings.inbox_dir / "zz" / "_extracts"


# ── the served stations of a session ─────────────────────────────────


def test_a_netex_session_serves_the_stations_of_its_extracts(tmp_path: Path, monkeypatch):
    from app.settings import settings

    monkeypatch.setattr(settings, "inbox_dir", tmp_path)
    _write_extract(
        tmp_path / "ch-netex" / "_extracts",
        "sbb.aaa.0123.csv.gz",
        [("CH::StopPlace:8500010", "47.547", "7.589"), ("ch:1:sloid:4200", "46.803", "7.151")],
    )
    session = types.SimpleNamespace(id="ch-netex")
    assert fp._session_served_uics(session) == {BASEL, FRIBOURG}
    assert fp._extract_positions([session]) == {
        BASEL: (47.547, 7.589),
        FRIBOURG: (46.803, 7.151),
    }


def test_gtfs_stops_and_extract_stations_are_added_together(tmp_path: Path, monkeypatch):
    from app.settings import settings

    monkeypatch.setattr(settings, "inbox_dir", tmp_path)
    _write_gtfs(tmp_path / "mixed" / "gtfs", [PARIS + "6", "IDFM:no-code"])
    _write_extract(tmp_path / "mixed" / "_extracts", "x.a.b.csv.gz", [(BASEL, "47.5", "7.6")])
    assert fp._session_served_uics(types.SimpleNamespace(id="mixed")) == {PARIS, BASEL}


def test_a_rebuilt_session_is_read_again(tmp_path: Path, monkeypatch):
    from app.settings import settings

    monkeypatch.setattr(settings, "inbox_dir", tmp_path)
    folder = tmp_path / "ch-netex" / "_extracts"
    path = _write_extract(folder, "x.a.b.csv.gz", [(BASEL, "47.5", "7.6")])
    session = types.SimpleNamespace(id="ch-netex")
    assert fp._session_served_uics(session) == {BASEL}
    path.unlink()
    assert fp._session_served_uics(session) == {BASEL}
    fp.invalidate_served_uics_cache("ch-netex")
    assert fp._session_served_uics(session) == set()
    assert fp._extract_positions([session]) == {}


# ── positions for the codes master_stations does not place ───────────


def test_only_the_missing_codes_are_placed_from_the_extracts():
    fp._EXTRACT_POSITIONS_CACHE["a"] = {BASEL: (47.5, 7.6), PARIS: (1.0, 1.0)}
    fp._EXTRACT_POSITIONS_CACHE["b"] = {BASEL: (9.0, 9.0), FRIBOURG: (46.8, 7.15)}
    sessions = [types.SimpleNamespace(id="a"), types.SimpleNamespace(id="b")]
    coords = {PARIS: (48.84, 2.37)}
    placed = fp._fill_positions_from_extracts(coords, {PARIS, BASEL, FRIBOURG, "8599999"}, sessions)
    assert placed == 2
    assert coords == {PARIS: (48.84, 2.37), BASEL: (47.5, 7.6), FRIBOURG: (46.8, 7.15)}


def test_nothing_is_read_when_every_code_has_a_position(monkeypatch):
    def never(_sessions: Any) -> dict[str, tuple[float, float]]:
        raise AssertionError("no code is missing")

    monkeypatch.setattr(fp, "_extract_positions", never)
    assert fp._fill_positions_from_extracts({BASEL: (47.5, 7.6)}, {BASEL}, []) == 0


# ── two MOTIS sessions ───────────────────────────────────────────────


class _Query:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def filter(self, *_a: Any, **_k: Any) -> _Query:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def query(self, _model: Any) -> _Query:
        return _Query(self._rows)


def _row(uic: str, lat: float, lon: float) -> Any:
    return types.SimpleNamespace(uic=uic, latitude=lat, longitude=lon)


def _ride(frm: str, to: str, route: str, dep: str, arr: str) -> Any:
    leg = {
        "mode": "RAIL",
        "from_stop_id": f"sncf_{frm}",
        "to_stop_id": f"sncf_{to}",
        "from_lat": 0.0,
        "from_lon": 0.0,
        "to_lat": 0.0,
        "to_lon": 0.0,
        "route_short_name": route,
        "departure": dep,
        "arrival": arr,
    }
    return journey_from_legs([leg], departure_at=dep, arrival_at=arr, transfers=0)


def _two_motis_sessions(tmp_path: Path, monkeypatch) -> tuple[Any, Any, list[dict[str, Any]]]:
    """France (GTFS) and Switzerland (NeTEx: an extract only), both MOTIS, and a fake MOTIS
    that answers Paris→Basel in the first and Basel→Fribourg in the second."""
    from app.settings import settings

    monkeypatch.setattr(settings, "inbox_dir", tmp_path)
    _write_gtfs(tmp_path / "fr-all-motis" / "gtfs", [f"StopPoint:OCETrain-{PARIS}6", BASEL])
    _write_extract(
        tmp_path / "ch-all-motis" / "_extracts",
        "sbb.aaa.0123.csv.gz",
        [("CH::StopPlace:8500010", "47.547", "7.589"), ("ch:1:sloid:4200", "46.803", "7.151")],
    )
    fr = types.SimpleNamespace(id="fr-all-motis", engine="motis", config={})
    ch = types.SimpleNamespace(id="ch-all-motis", engine="motis", config={})
    asked: list[dict[str, Any]] = []

    async def fetch_journeys(**kw: Any) -> tuple[dict[str, Any], list[Any]]:
        asked.append(kw)
        if kw["session_id"] == "fr-all-motis":
            return {}, [_ride(PARIS, BASEL, "TGV", "2026-05-22T08:00:00Z", "2026-05-22T11:00:00Z")]
        return {}, [_ride(BASEL, FRIBOURG, "IC", "2026-05-22T11:15:00Z", "2026-05-22T12:00:00Z")]

    monkeypatch.setattr(motis_client, "fetch_journeys", fetch_journeys)
    return fr, ch, asked


async def test_two_motis_sessions_are_stitched_at_the_station_they_share(tmp_path, monkeypatch):
    fr, ch, asked = _two_motis_sessions(tmp_path, monkeypatch)
    rows = [_row(PARIS, 48.84, 2.37), _row(BASEL, 47.55, 7.59), _row(FRIBOURG, 46.80, 7.15)]
    out = await fp.plan_federated(
        _Db(rows),
        origin_uic=PARIS,
        dest_uic=FRIBOURG,
        when=datetime(2026, 5, 22, 8, 0, tzinfo=UTC),
        sessions=[fr, ch],
        timeout_ms=5000,
        extra_change_minutes=2,
    )
    assert len(out) == 1
    stitch = out[0]
    assert stitch.source.via_hubs == [BASEL]
    assert stitch.source.stitched_from_sessions == ["fr-all-motis", "ch-all-motis"]
    assert len(stitch.legs) == 2
    assert [a["session_id"] for a in asked] == ["fr-all-motis", "ch-all-motis"]
    assert [a["extra_change_minutes"] for a in asked] == [2, 2]
    # The second session is asked from the hub, ten minutes after the first arrives there.
    assert (asked[1]["from_lat"], asked[1]["from_lon"]) == (47.55, 7.59)
    assert asked[1]["when"] == datetime(2026, 5, 22, 11, 10, tzinfo=UTC)


async def test_a_hub_only_the_feeds_place_is_used(tmp_path, monkeypatch):
    """Basel has no `master_stations` row here: its position comes from the Swiss extract."""
    fr, ch, asked = _two_motis_sessions(tmp_path, monkeypatch)
    rows = [_row(PARIS, 48.84, 2.37), _row(FRIBOURG, 46.80, 7.15)]
    out = await fp.plan_federated(
        _Db(rows),
        origin_uic=PARIS,
        dest_uic=FRIBOURG,
        when=datetime(2026, 5, 22, 8, 0, tzinfo=UTC),
        sessions=[fr, ch],
        timeout_ms=5000,
    )
    assert len(out) == 1
    assert (asked[0]["to_lat"], asked[0]["to_lon"]) == (47.547, 7.589)


async def test_a_destination_only_the_feeds_place_is_planned(tmp_path, monkeypatch):
    """Fribourg has neither a `master_stations` row nor a request position."""
    fr, ch, asked = _two_motis_sessions(tmp_path, monkeypatch)
    rows = [_row(PARIS, 48.84, 2.37), _row(BASEL, 47.55, 7.59)]
    out = await fp.plan_federated(
        _Db(rows),
        origin_uic=PARIS,
        dest_uic=FRIBOURG,
        when=datetime(2026, 5, 22, 8, 0, tzinfo=UTC),
        sessions=[fr, ch],
        timeout_ms=5000,
    )
    assert len(out) == 1
    assert (asked[1]["to_lat"], asked[1]["to_lon"]) == (46.803, 7.151)


async def test_a_position_master_stations_gives_is_never_replaced(tmp_path, monkeypatch):
    fr, ch, asked = _two_motis_sessions(tmp_path, monkeypatch)
    rows = [_row(PARIS, 48.84, 2.37), _row(BASEL, 47.0, 7.0), _row(FRIBOURG, 46.80, 7.15)]
    await fp.plan_federated(
        _Db(rows),
        origin_uic=PARIS,
        dest_uic=FRIBOURG,
        when=datetime(2026, 5, 22, 8, 0, tzinfo=UTC),
        sessions=[fr, ch],
        timeout_ms=5000,
    )
    assert (asked[0]["to_lat"], asked[0]["to_lon"]) == (47.0, 7.0)
