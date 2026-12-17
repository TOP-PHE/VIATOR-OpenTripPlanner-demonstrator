"""A copy of a zip whose index MOTIS's zip reader can open (app/zip_offsets.py).

On 16 Dec 2026 DB's NeTEx export (2.09 GiB) gave its members' positions past 2 GiB as
ZIP64 placeholders, and MOTIS ended every eu19 rebuild `unable to open zip … db.zip`.
The zips here are small: `zip64_fixtures` writes the same index without the 2 GiB.
"""

from __future__ import annotations

import shutil
import struct
import zipfile
from pathlib import Path

import pytest

from app import zip_offsets
from tests.unit import zip64_fixtures as z64

_MEMBERS = {
    "stops.xml": b"<stops/>" * 400,
    "line-1.xml": b"<line id='1'/>" * 300,
    "line-2.xml": b"<line id='2'/>",
    "notes.txt": b"",
}


def _plain_zip(path: Path, *, comment: bytes = b"") -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for i, (name, body) in enumerate(_MEMBERS.items()):
            z.writestr(name, body, zipfile.ZIP_DEFLATED if i % 2 else zipfile.ZIP_STORED)
        z.comment = comment
    return path


def _members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as z:
        assert z.testzip() is None
        return {name: z.read(name) for name in z.namelist()}


def _db_like(
    tmp_path: Path,
    *,
    comment: bytes = b"",
    sizes: frozenset[str] = frozenset(),
    offset_values: dict[str, int] | None = None,
) -> Path:
    """Two members' positions as placeholders, as past 2 GiB."""
    src = _plain_zip(tmp_path / "plain.zip", comment=comment)
    dest = tmp_path / "db.zip"
    z64.with_zip64_placeholders(
        src, dest, offsets={"line-1.xml", "line-2.xml"}, sizes=sizes, offset_values=offset_values
    )
    return dest


def test_the_fixture_is_a_valid_zip_that_motis_refuses(tmp_path: Path) -> None:
    src = _db_like(tmp_path)
    assert _members(src) == _MEMBERS  # Python's zipfile reads the ZIP64 fields
    assert z64.miniz_refusals(src) == 2


def test_a_zip_without_placeholders_has_no_problem(tmp_path: Path) -> None:
    assert zip_offsets.index_problem(_plain_zip(tmp_path / "a.zip")) is None
    assert zip_offsets.write_readable_copy(_plain_zip(tmp_path / "b.zip"), tmp_path / "c") is None
    assert not (tmp_path / "c").exists()


def test_index_problem_counts_the_members_with_placeholders(tmp_path: Path) -> None:
    problem = zip_offsets.index_problem(_db_like(tmp_path))
    assert problem == zip_offsets.Problem(members=4, placeholders=2, fixable=True)
    assert problem.summary() == "2 of 4 members' ZIP64 positions written as 32-bit values"


def test_the_copy_opens_in_motis_and_keeps_every_member(tmp_path: Path) -> None:
    src = _db_like(tmp_path, comment=b"export 202612160820")
    dest = tmp_path / "copy" / "db.zip"
    assert zip_offsets.write_readable_copy(src, dest) == zip_offsets.Problem(4, 2, True)
    assert z64.miniz_refusals(dest) == 0
    assert _members(dest) == _MEMBERS
    for name, fields, extra in z64.central_directory(dest):
        assert 0xFFFFFFFF not in (fields[7], fields[8], fields[15]), name
        assert b"\x01\x00" not in extra[:2], name  # the ZIP64 field is gone
    with zipfile.ZipFile(src) as z:
        members_end = z.start_dir
    with zipfile.ZipFile(dest) as z:
        assert z.start_dir == members_end
    assert dest.read_bytes()[:members_end] == src.read_bytes()[:members_end]  # bytes as published
    with zipfile.ZipFile(dest) as z:
        assert z.comment == b"export 202612160820"
    assert not dest.read_bytes().count(b"PK\x06\x06")  # a plain end record suffices
    assert sorted(p.name for p in dest.parent.iterdir()) == ["db.zip"]  # no temp file left


def test_size_placeholders_are_read_in_their_order(tmp_path: Path) -> None:
    src = _db_like(tmp_path, sizes=frozenset({"line-1.xml", "stops.xml"}))
    assert _members(src) == _MEMBERS
    dest = tmp_path / "out.zip"
    assert zip_offsets.write_readable_copy(src, dest) == zip_offsets.Problem(4, 3, True)
    assert _members(dest) == _MEMBERS
    assert z64.miniz_refusals(dest) == 0
    sizes = {name: (fields[7], fields[8]) for name, fields, _ in z64.central_directory(dest)}
    with zipfile.ZipFile(_plain_zip(tmp_path / "ref.zip")) as z:
        assert sizes == {i.filename: (i.compress_size, i.file_size) for i in z.infolist()}


def test_other_extra_fields_are_kept(tmp_path: Path) -> None:
    src = tmp_path / "plain.zip"
    with zipfile.ZipFile(src, "w") as z:
        info = zipfile.ZipInfo("timed.xml")
        info.extra = struct.pack("<HHB", 0x5455, 1, 3)  # extended timestamp
        z.writestr(info, b"<x/>")
    marked = tmp_path / "marked.zip"
    z64.with_zip64_placeholders(src, marked, offsets={"timed.xml"})
    dest = tmp_path / "out.zip"
    zip_offsets.write_readable_copy(marked, dest)
    [(_name, _fields, extra)] = z64.central_directory(dest)
    assert extra == struct.pack("<HHB", 0x5455, 1, 3)


def test_a_position_past_4_gib_cannot_be_fixed(tmp_path: Path) -> None:
    src = _db_like(tmp_path, offset_values={"line-2.xml": 5 * 2**30})
    problem = zip_offsets.index_problem(src)
    assert problem == zip_offsets.Problem(4, 2, fixable=False)
    assert zip_offsets.write_readable_copy(src, tmp_path / "out.zip") is None
    assert not (tmp_path / "out.zip").exists()


def test_a_comment_holding_the_end_signature_is_skipped(tmp_path: Path) -> None:
    src = _db_like(tmp_path, comment=b"PK\x05\x06 not an end record")
    assert zip_offsets.index_problem(src) == zip_offsets.Problem(4, 2, True)


@pytest.mark.parametrize(
    "content",
    [b"not a zip at all", b"PK\x03\x04" + b"\x00" * 40],
)
def test_what_is_not_a_zip_is_unreadable(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "x.zip"
    path.write_bytes(content)
    with pytest.raises(zip_offsets.IndexUnreadable):
        zip_offsets.index_problem(path)


def test_a_zip_on_several_disks_is_unreadable(tmp_path: Path) -> None:
    path = _plain_zip(tmp_path / "x.zip")
    data = bytearray(path.read_bytes())
    at = data.rfind(b"PK\x05\x06")
    data[at + 4 : at + 6] = b"\x01\x00"  # this disk: 1
    path.write_bytes(bytes(data))
    with pytest.raises(zip_offsets.IndexUnreadable):
        zip_offsets.index_problem(path)


def test_a_failed_copy_leaves_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _db_like(tmp_path)
    out = tmp_path / "out"

    def broken(_s: Path, _d: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copyfile", broken)
    with pytest.raises(OSError):
        zip_offsets.write_readable_copy(src, out / "db.zip")
    assert list(out.iterdir()) == []


def test_many_members_get_zip64_end_records() -> None:
    records = zip_offsets._end_records(70_000, 100, 50, b"c")
    assert records[:4] == b"PK\x06\x06"
    entries, cd_size, cd_offset = struct.unpack_from("<QQQ", records, 32)
    assert (entries, cd_size, cd_offset) == (70_000, 50, 100)
    assert struct.unpack_from("<4sLQL", records, 56) == (b"PK\x06\x07", 0, 150, 1)
    eocd = struct.unpack_from("<4s4H2LH", records, 76)
    assert eocd == (b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 50, 100, 1)
    assert records.endswith(b"c")


def test_the_command_says_whether_motis_can_open_each_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.settings import settings

    inbox = tmp_path / "inbox"
    netex, gtfs = inbox / "eu19" / "netex", inbox / "eu19" / "gtfs"
    netex.mkdir(parents=True)
    gtfs.mkdir()
    (inbox / "other" / "gtfs").mkdir(parents=True)
    _plain_zip(inbox / "other" / "gtfs" / "zou.zip")
    _plain_zip(gtfs / "ok.zip")
    _db_like(tmp_path).replace(netex / "db.zip")
    z64.with_zip64_placeholders(
        _plain_zip(tmp_path / "plain-big.zip"),
        netex / "big.zip",
        offsets={"line-1.xml"},
        offset_values={"line-1.xml": 5 * 2**30},
    )
    (netex / "html.zip").write_bytes(b"<html>")
    monkeypatch.setattr(settings, "inbox_dir", inbox)
    assert zip_offsets.main(["eu19"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "eu19/gtfs/ok.zip: MOTIS can open its index",
        "eu19/netex/big.zip: MOTIS cannot open it (positions or sizes past 4 GiB)",
        "eu19/netex/db.zip: MOTIS cannot open its index (2 of 4 members' positions as ZIP64 "
        "placeholders); a rebuild gives MOTIS a copy it can open",
        "eu19/netex/html.zip: index not read (IndexUnreadable)",
    ]
    assert zip_offsets.main([]) == 0
    assert "other/gtfs/zou.zip: MOTIS can open its index" in capsys.readouterr().out
    assert zip_offsets.main(["nope"]) == 1
    assert capsys.readouterr().out == "no timetable zip found\n"
