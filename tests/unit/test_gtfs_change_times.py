"""A time to change where a GTFS feed publishes none (app/gtfs_change_times.py), in the
copy made for MOTIS (`gtfs_motis_clean.clean_zip`): never where the provider set one."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import pytest

from app import gtfs_change_times as ct
from app import gtfs_motis_clean as gc

HEADER = "from_stop_id,to_stop_id,transfer_type,min_transfer_time\n"
STOPS = "stop_id,stop_name,location_type\nA,Alpha,\nB,Beta,0\n"


def _copy(tmp_path: Path, members: dict[str, str]) -> tuple[gc.CleanStats | None, Path]:
    src, dest = tmp_path / "in.zip", tmp_path / "out.zip"
    with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in members.items():
            z.writestr(name, body)
    return gc.clean_zip(src, dest), dest


def _transfers(dest: Path) -> list[tuple[str, str, str, str]]:
    with zipfile.ZipFile(dest) as z:
        assert len(set(z.namelist())) == len(z.namelist())
        assert z.testzip() is None
        rows = csv.DictReader(io.StringIO(z.read("transfers.txt").decode()))
        return [
            (r["from_stop_id"], r["to_stop_id"], r["transfer_type"], r["min_transfer_time"])
            for r in rows
        ]


def test_a_feed_without_transfers_gets_four_minutes_at_every_stop(tmp_path):
    stats, dest = _copy(tmp_path, {"stops.txt": STOPS, "trips.txt": "trip_id\nT\n"})
    assert _transfers(dest) == [("A", "A", "2", "240"), ("B", "B", "2", "240")]
    assert stats.summary() == "4 min to change where none is published: 2 stops"
    with zipfile.ZipFile(dest) as z:
        assert z.read("trips.txt") == b"trip_id\nT\n"
        assert z.read("stops.txt").decode() == STOPS


@pytest.mark.parametrize("empty", ["", HEADER, "from_stop_id,to_stop_id\n"])
def test_an_empty_transfers_file_is_no_publication(tmp_path, empty):
    """SNCF's TGV, Intercités and TER feed: the header, no row."""
    _stats, dest = _copy(tmp_path, {"stops.txt": STOPS, "transfers.txt": empty})
    assert _transfers(dest) == [("A", "A", "2", "240"), ("B", "B", "2", "240")]


@pytest.mark.parametrize("seconds", ["0", "60", "120", "300", "420", "300.0"])
def test_a_published_time_stays_as_it_is(tmp_path, seconds):
    published = f"{HEADER}A,A,2,{seconds}\n"
    _stats, dest = _copy(tmp_path, {"stops.txt": STOPS, "transfers.txt": published})
    assert _transfers(dest) == [("A", "A", "2", seconds), ("B", "B", "2", "240")]


def test_a_feed_that_publishes_everything_is_not_copied(tmp_path):
    published = f"{HEADER}A,A,2,300\nB,B,2,120\nA,B,3,\n"
    stats, dest = _copy(tmp_path, {"stops.txt": STOPS, "transfers.txt": published})
    assert stats is None
    assert not dest.exists()


@pytest.mark.parametrize(
    ("between", "own"),
    [("60", []), ("120", []), ("180", ["180"]), ("240", ["240"]), ("600", ["240"])],
)
def test_a_stops_new_time_never_lengthens_one_published_to_another_stop(tmp_path, between, own):
    """MOTIS takes the longest of the walk and of both stops' own times."""
    published = f"{HEADER}A,B,2,{between}\n"
    stats, dest = _copy(tmp_path, {"stops.txt": STOPS, "transfers.txt": published})
    if not own:
        assert stats is None
        return
    assert _transfers(dest) == [
        ("A", "B", "2", between),
        ("A", "A", "2", own[0]),
        ("B", "B", "2", own[0]),
    ]


def test_a_guaranteed_connection_counts_as_published(tmp_path):
    """The provider holds the second vehicle: most Swiss ones leave the same minute."""
    published = (
        "from_stop_id,to_stop_id,from_trip_id,to_trip_id,transfer_type,min_transfer_time\n"
        "A,A,T1,T2,1,\n"
    )
    _stats, dest = _copy(tmp_path, {"stops.txt": STOPS, "transfers.txt": published})
    assert _transfers(dest) == [("A", "A", "1", ""), ("B", "B", "2", "240")]


def test_a_recommended_change_without_a_time_gets_one(tmp_path):
    """MOTIS reads the empty field as zero, and zero wins over the stop's other times."""
    published = f"{HEADER}A,A,0,\nA,B,0,\nB,B,2,300\nB,B,0,\nA,B,4,\n"
    stats, dest = _copy(tmp_path, {"stops.txt": STOPS, "transfers.txt": published})
    assert _transfers(dest) == [
        ("A", "A", "0", "240"),
        ("A", "B", "0", "240"),
        ("B", "B", "2", "300"),
        ("B", "B", "0", "300"),
        ("A", "B", "4", ""),
        ("A", "A", "2", "240"),
    ]
    assert stats.summary().endswith("1 stops, 3 rows without a time")


def test_the_way_back_of_a_published_change_gets_the_same_time(tmp_path):
    published = f"{HEADER}A,B,2,420\nB,A,0,\n"
    _stats, dest = _copy(tmp_path, {"stops.txt": STOPS, "transfers.txt": published})
    assert ("B", "A", "0", "420") in _transfers(dest)


def test_stations_and_entrances_get_none(tmp_path):
    stops = "stop_id,location_type,parent_station\nS,1,\nS:1,0,S\nS:gate,2,S\nS:node,3,S\n"
    _stats, dest = _copy(tmp_path, {"stops.txt": stops})
    assert _transfers(dest) == [("S:1", "S:1", "2", "240")]


@pytest.mark.parametrize(
    ("station", "between", "platforms"),
    [("420", "", ["420", "420"]), ("60", "", []), ("420", "300", ["300", "300"])],
)
def test_a_platform_takes_the_time_published_for_its_station(tmp_path, station, between, platforms):
    """GTFS applies a station's row to every platform; MOTIS keeps it at the station."""
    stops = "stop_id,location_type,parent_station\nS,1,\nS:1,0,S\nS:2,,S\n"
    published = f"{HEADER}S,S,2,{station}\n" + (f"S:1,S:2,2,{between}\n" if between else "")
    stats, dest = _copy(tmp_path, {"stops.txt": stops, "transfers.txt": published})
    if not platforms:
        assert stats is None
        return
    new = [r for r in _transfers(dest) if r[0] == r[1] != "S"]
    assert new == [(f"S:{i}", f"S:{i}", "2", t) for i, t in enumerate(platforms, 1)]
    assert stats.summary() == (
        "4 min to change where none is published: 0 stops, 2 platforms given their station's time"
    )


def test_a_padded_feed_kept_in_a_folder_gets_its_times_too(tmp_path):
    pad = " " * 20
    members = {
        "feed/stops.txt": f"stop_id,stop_name{pad}\nA,Alpha{pad}\nB,Beta{pad}\n",
        "feed/transfers.txt": f"from_stop_id,to_stop_id,transfer_type,min_transfer_time{pad}\nA,A,2,300{pad}\n",
    }
    stats, dest = _copy(tmp_path, members)
    assert _transfers(dest) == [("A", "A", "2", "300"), ("B", "B", "2", "240")]
    assert stats.members == ["feed/stops.txt"]
    with zipfile.ZipFile(dest) as z:
        assert sorted(z.namelist()) == ["stops.txt", "transfers.txt"]


def test_a_file_csv_cannot_read_is_left_as_published(tmp_path, monkeypatch):
    def refuse(_zin: zipfile.ZipFile, *_args: object) -> None:
        raise csv.Error("field larger than field limit (131072)")

    monkeypatch.setattr(ct, "plan", refuse)
    stats, dest = _copy(tmp_path, {"stops.txt": STOPS})
    assert stats is None
    assert not dest.exists()


def test_the_log_tells_the_feeds_copied_only_for_their_times_in_one_line():
    notes = [
        "netex for MOTIS: sbb.zip rewritten (3 day types)",
        "gtfs for MOTIS: a.zip rewritten (4 min to change where none is published: 10 stops)",
        "gtfs for MOTIS: b.zip rewritten (2 padded fields trimmed in 1 files (agency.txt); "
        "4 min to change where none is published: 7 stops)",
        "gtfs for MOTIS: c.zip rewritten (4 min to change where none is published: 5 stops, "
        "3 rows without a time)",
    ]
    assert gc.short_notes(notes) == [
        notes[0],
        notes[2],
        "gtfs for MOTIS: 2 feeds rewritten only to give 4 min to change at the 15 stops "
        "where they publish no time",
    ]
    assert gc.short_notes(notes[:3]) == notes[:3]
    assert gc.short_notes([]) == []


# ─────────────────────── when MOTIS itself counts four minutes ───────────────────────
# A session with a NeTEx file sets MOTIS's own default to four minutes
# (`motis_config.change_minutes`): a stop a provider left at two minutes or
# less then needs its two minutes in writing, or the setting would lengthen it.

# A and B are one minute apart by the provider's own word: VIATOR leaves both
# at MOTIS's two minutes, so that this change is not lengthened. C has nothing.
_THREE_STOPS = "stop_id,stop_name,location_type\nA,Alpha,\nB,Beta,0\nC,Gamma,\n"
_SHORT = {"stops.txt": _THREE_STOPS, "transfers.txt": HEADER + "A,B,2,60\n"}


def _zip(tmp_path: Path, members: dict[str, str]) -> Path:
    src = tmp_path / "in.zip"
    with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in members.items():
            z.writestr(name, body)
    return src


def test_a_stop_left_at_two_minutes_gets_them_in_writing_when_motis_counts_four(tmp_path):
    with zipfile.ZipFile(_zip(tmp_path, _SHORT)) as zin:
        plain = ct.plan(zin)
        raised = ct.plan(zin, engine_default=ct.UNPUBLISHED_MINUTES)
    # MOTIS's own two minutes: A and B need no row, they already get them.
    assert plain.own == {"C": ct.UNPUBLISHED_MINUTES}
    assert plain.kept_short == 0
    # Four minutes in MOTIS: without a row, A and B would be lengthened to four.
    assert raised.own == {"A": 2, "B": 2, "C": ct.UNPUBLISHED_MINUTES}
    assert raised.kept_short == 2


def test_the_copy_writes_those_two_minutes(tmp_path):
    dest = tmp_path / "out.zip"
    stats = gc.clean_zip(_zip(tmp_path, _SHORT), dest, None, ct.UNPUBLISHED_MINUTES)
    assert stats is not None
    rows = _transfers(dest)
    assert ("A", "B", "2", "60") in rows  # the provider's own row stays
    assert {("A", "A", "2", "120"), ("B", "B", "2", "120"), ("C", "C", "2", "240")} <= set(rows)


def test_a_feed_that_publishes_everything_gets_no_copy_either_way(tmp_path):
    members = {"stops.txt": STOPS, "transfers.txt": HEADER + "A,A,2,60\nB,B,2,300\n"}
    for minutes in (ct.ENGINE_DEFAULT_MINUTES, ct.UNPUBLISHED_MINUTES):
        assert gc.clean_zip(_zip(tmp_path, members), tmp_path / "out.zip", None, minutes) is None


def test_the_note_of_such_a_copy_is_still_counted_in_the_job_log(tmp_path):
    stats = gc.clean_zip(_zip(tmp_path, _SHORT), tmp_path / "out.zip", None, ct.UNPUBLISHED_MINUTES)
    summary = stats.summary()
    assert summary == (
        "4 min to change where none is published: 1 stops, 2 stops kept at 2 min in writing"
    )
    notes = gc.short_notes([f"gtfs for MOTIS: in.zip rewritten ({summary})"] * 2)
    assert len(notes) == 1
    assert "2 feeds rewritten only to give 4 min to change" in notes[0]
