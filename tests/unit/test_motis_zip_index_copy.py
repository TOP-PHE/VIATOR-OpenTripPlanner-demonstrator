"""The MOTIS build gives MOTIS a copy of a zip whose index its zip reader refuses
(`worker._motis_zip_index_copy`, app/zip_offsets.py).

16 Dec 2026: DB's 2.09 GiB NeTEx export gave its members' positions past 2 GiB as ZIP64
placeholders and every eu19 rebuild ended `unable to open zip at …/netex/db.zip`.
"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

import pytest

from tests.unit import zip64_fixtures as z64

_NOTE = (
    "zip for MOTIS: {name} copied with an index MOTIS can open "
    "(2 of 3 members' index entries rewritten)"
)


def _dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    from app import worker

    graphs = tmp_path / "graphs"
    monkeypatch.setattr(worker.settings, "graph_dir", graphs)
    inbox = tmp_path / "inbox" / "eu19"
    for sub in ("gtfs", "netex"):
        (inbox / sub).mkdir(parents=True)
    return graphs / "motis" / "eu19", inbox


def _zip(path: Path, members: dict[str, bytes], *, placeholders: bool = True) -> Path:
    plain = path.with_name(f"plain-{path.name}")
    with zipfile.ZipFile(plain, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in members.items():
            z.writestr(name, body)
    if placeholders:
        z64.with_zip64_placeholders(plain, path, offsets=set(list(members)[1:]))
        plain.unlink()
    else:
        plain.replace(path)
    return path


_GTFS = {
    "agency.txt": b"agency_id,agency_name\nA,Zou\n",
    # A station alone: no time to change to give it (app/gtfs_change_times.py).
    "stops.txt": b"stop_id,stop_name,location_type\nS1,Nice,1\n",
    "routes.txt": b"route_id,agency_id\nR1,A\n",
}
_NETEX = {
    "_common.xml": b"<PublicationDelivery/>",
    "line-1.xml": b"<PublicationDelivery><Line/></PublicationDelivery>",
    "line-2.xml": b"<PublicationDelivery><Line/></PublicationDelivery>",
}


def test_a_gtfs_zip_motis_refuses_is_read_from_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import worker

    motis_root, inbox = _dirs(tmp_path, monkeypatch)
    src = _zip(inbox / "gtfs" / "zou.zip", _GTFS)
    notes: list[str] = []
    path = worker._motis_timetable_path("eu19", src, motis_root, notes)
    assert path == "/graphs/motis/eu19/_zipindex/gtfs/zou.zip"
    assert notes == [_NOTE.format(name="zou.zip")]
    copy = motis_root / "_zipindex" / "gtfs" / "zou.zip"
    assert z64.miniz_refusals(src) == 2
    assert z64.miniz_refusals(copy) == 0
    with zipfile.ZipFile(copy) as z:
        assert {n: z.read(n) for n in z.namelist()} == _GTFS

    def no_second_copy(_s: Path, _d: Path) -> None:
        raise AssertionError("copied again")

    monkeypatch.setattr(worker.zip_offsets, "write_readable_copy", no_second_copy)
    again: list[str] = []
    assert worker._motis_timetable_path("eu19", src, motis_root, again) == path
    assert again == [_NOTE.format(name="zou.zip")]  # the log still says MOTIS reads a copy


def test_a_netex_copy_keeps_its_folder_name_for_the_time_zones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import motis_timezones, worker

    motis_root, inbox = _dirs(tmp_path, monkeypatch)
    monkeypatch.setattr(worker.netex_calendar, "convert_zip", lambda _s, _d: None)
    src = _zip(inbox / "netex" / "db.zip", _NETEX)
    notes: list[str] = []
    path = worker._motis_timetable_path("eu19", src, motis_root, notes)
    assert path == "/graphs/motis/eu19/_zipindex/netex/db.zip"
    assert notes == [_NOTE.format(name="db.zip")]
    # MOTIS names the dataset after the file, and the time zone step finds a NeTEx
    # dataset by the folder its file is in: `db` still gets Europe/Berlin.
    assert motis_timezones._netex_file(path) == "db.zip"
    gtfs = _zip(inbox / "gtfs" / "db.zip", _GTFS)  # a GTFS slot of the same name
    gtfs_path = worker._motis_timetable_path("eu19", gtfs, motis_root, [])
    assert gtfs_path == "/graphs/motis/eu19/_zipindex/gtfs/db.zip"
    assert motis_timezones._netex_file(gtfs_path) is None


class _Stats:
    def summary(self) -> str:
        return "1 line given its operator"


def test_the_converted_copy_is_the_one_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import worker

    motis_root, inbox = _dirs(tmp_path, monkeypatch)
    src = _zip(inbox / "netex" / "obb.zip", _NETEX, placeholders=False)

    def convert(_s: Path, dest: Path) -> _Stats:
        _zip(dest, _NETEX)  # the converter's own copy has the placeholders
        return _Stats()

    monkeypatch.setattr(worker.netex_calendar, "convert_zip", convert)
    notes: list[str] = []
    path = worker._motis_timetable_path("eu19", src, motis_root, notes)
    assert path == "/graphs/motis/eu19/_zipindex/netex/obb.zip"
    assert notes == [
        "netex for MOTIS: obb.zip rewritten (1 line given its operator)",
        _NOTE.format(name="obb.zip"),
    ]
    marker = motis_root / "_zipindex" / "netex" / "obb.zip.source"
    converted = motis_root / "_netex" / "obb.zip"
    assert marker.read_text(encoding="utf-8").split("\n")[1] == str(converted)


def test_a_new_version_without_placeholders_drops_the_old_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import worker

    motis_root, inbox = _dirs(tmp_path, monkeypatch)
    src = _zip(inbox / "gtfs" / "zou.zip", _GTFS)
    worker._motis_timetable_path("eu19", src, motis_root, [])
    copy = motis_root / "_zipindex" / "gtfs" / "zou.zip"
    assert copy.exists()
    _zip(src, _GTFS, placeholders=False)
    notes: list[str] = []
    assert worker._motis_timetable_path("eu19", src, motis_root, notes) == (
        "/inbox/eu19/gtfs/zou.zip"
    )
    assert notes == []
    assert not copy.exists()
    assert not copy.with_name("zou.zip.source").exists()


def test_a_changed_source_is_copied_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import worker

    motis_root, inbox = _dirs(tmp_path, monkeypatch)
    src = _zip(inbox / "gtfs" / "zou.zip", _GTFS)
    worker._motis_timetable_path("eu19", src, motis_root, [])
    newer = dict(_GTFS, **{"trips.txt": b"route_id,service_id,trip_id\nR1,S,T1\n"})
    _zip(src, newer)
    st = src.stat()
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    worker._motis_timetable_path("eu19", src, motis_root, [])
    with zipfile.ZipFile(motis_root / "_zipindex" / "gtfs" / "zou.zip") as z:
        assert sorted(z.namelist()) == sorted(newer)


def test_a_zip_past_4_gib_is_left_to_motis_with_a_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import worker

    motis_root, inbox = _dirs(tmp_path, monkeypatch)
    monkeypatch.setattr(worker.netex_calendar, "convert_zip", lambda _s, _d: None)
    plain = _zip(inbox / "netex" / "plain.zip", _NETEX, placeholders=False)
    src = inbox / "netex" / "big.zip"
    z64.with_zip64_placeholders(
        plain, src, offsets={"line-1.xml"}, offset_values={"line-1.xml": 5 * 2**30}
    )
    plain.unlink()
    notes: list[str] = []
    assert worker._motis_timetable_path("eu19", src, motis_root, notes) == (
        "/inbox/eu19/netex/big.zip"
    )
    assert notes == [
        "zip for MOTIS: big.zip not copied: some of its file positions are past 4 GiB, "
        "which MOTIS's zip reader cannot read"
    ]


def test_a_failed_copy_never_fails_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import worker

    motis_root, inbox = _dirs(tmp_path, monkeypatch)
    src = _zip(inbox / "gtfs" / "zou.zip", _GTFS)

    def disk_full(_s: Path, _d: Path) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(worker.zip_offsets, "write_readable_copy", disk_full)
    notes: list[str] = []
    assert worker._motis_timetable_path("eu19", src, motis_root, notes) == (
        "/inbox/eu19/gtfs/zou.zip"
    )
    assert notes == ["zip for MOTIS: zou.zip not copied (failed): MOTIS may not open it"]


def test_what_is_not_a_zip_is_left_to_motis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import worker

    motis_root, inbox = _dirs(tmp_path, monkeypatch)
    src = inbox / "gtfs" / "zou.zip"
    src.write_bytes(b"<html>not a zip</html>")
    notes: list[str] = []
    assert worker._motis_timetable_path("eu19", src, motis_root, notes) == (
        "/inbox/eu19/gtfs/zou.zip"
    )
    assert notes == ["gtfs for MOTIS: zou.zip not rewritten (failed), original used"]
