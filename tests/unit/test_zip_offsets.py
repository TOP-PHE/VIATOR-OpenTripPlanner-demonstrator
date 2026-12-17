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


def test_index_problem_counts_the_members_motis_refuses(tmp_path: Path) -> None:
    problem = zip_offsets.index_problem(_db_like(tmp_path))
    assert problem == zip_offsets.Problem(members=4, refused=2, fixable=True)
    assert problem.summary() == "2 of 4 members' index entries rewritten"


@pytest.mark.parametrize("offsets", [set(), set(_MEMBERS)])
def test_sizes_as_placeholders_are_read_by_motis(tmp_path: Path, offsets: set[str]) -> None:
    # ÖBB, NMBS, SBB and Styria (17 Dec 2026) give both sizes of every member as
    # placeholders: miniz then skips its check and reads the ZIP64 field.
    src = tmp_path / "all-zip64.zip"
    z64.with_zip64_placeholders(
        _plain_zip(tmp_path / "plain.zip"), src, offsets=offsets, sizes=frozenset(_MEMBERS)
    )
    assert _members(src) == _MEMBERS
    assert z64.miniz_refusals(src) == 0
    assert zip_offsets.index_problem(src) is None
    assert zip_offsets.write_readable_copy(src, tmp_path / "out.zip") is None
    assert not (tmp_path / "out.zip").exists()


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


def test_only_the_members_motis_refuses_change(tmp_path: Path) -> None:
    # line-1: position and sizes as placeholders (read by MOTIS); line-2: position
    # only (refused); stops: sizes only (read).
    src = _db_like(tmp_path, sizes=frozenset({"line-1.xml", "stops.xml"}))
    assert z64.miniz_refusals(src) == 1
    dest = tmp_path / "out.zip"
    assert zip_offsets.write_readable_copy(src, dest) == zip_offsets.Problem(4, 1, True)
    assert _members(dest) == _MEMBERS
    assert z64.miniz_refusals(dest) == 0
    before = {name: (f, e) for name, f, e in z64.central_directory(src)}
    after = {name: (f, e) for name, f, e in z64.central_directory(dest)}
    for name in ("line-1.xml", "stops.xml", "notes.txt"):
        assert after[name] == before[name], name
    fields, extra = after["line-2.xml"]
    assert 0xFFFFFFFF not in (fields[7], fields[8], fields[15])
    assert extra == b""


def test_an_uncompressed_size_placeholder_stays_in_the_zip64_field(tmp_path: Path) -> None:
    # A member over 4 GiB unpacked but under 4 GiB packed: its compressed size is
    # real, so a placeholder position is refused; the copy keeps the size's field.
    src = tmp_path / "big-member.zip"
    z64.with_zip64_placeholders(
        _plain_zip(tmp_path / "plain.zip"),
        src,
        offsets={"line-1.xml"},
        uncompressed=frozenset({"line-1.xml"}),
    )
    assert z64.miniz_refusals(src) == 1
    dest = tmp_path / "out.zip"
    assert zip_offsets.write_readable_copy(src, dest) == zip_offsets.Problem(4, 1, True)
    assert _members(dest) == _MEMBERS
    assert z64.miniz_refusals(dest) == 0
    [(fields, extra)] = [(f, e) for n, f, e in z64.central_directory(dest) if n == "line-1.xml"]
    assert fields[8] == 0xFFFFFFFF
    assert extra == struct.pack("<HHQ", 1, 8, len(_MEMBERS["line-1.xml"]))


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


def test_a_disk_number_placeholder_is_rewritten(tmp_path: Path) -> None:
    src = tmp_path / "disk.zip"
    z64.with_zip64_placeholders(
        _plain_zip(tmp_path / "plain.zip"), src, offsets=set(), disks={"stops.xml": 0}
    )
    assert z64.miniz_refusals(src) == 1
    dest = tmp_path / "out.zip"
    assert zip_offsets.write_readable_copy(src, dest) == zip_offsets.Problem(4, 1, True)
    assert _members(dest) == _MEMBERS
    assert z64.miniz_refusals(dest) == 0
    [(fields, extra)] = [(f, e) for n, f, e in z64.central_directory(dest) if n == "stops.xml"]
    assert (fields[12], extra) == (0, b"")


def test_a_member_on_another_disk_is_unreadable(tmp_path: Path) -> None:
    src = tmp_path / "disk.zip"
    z64.with_zip64_placeholders(
        _plain_zip(tmp_path / "plain.zip"), src, offsets=set(), disks={"stops.xml": 2}
    )
    with pytest.raises(zip_offsets.IndexUnreadable, match="several disks"):
        zip_offsets.index_problem(src)


@pytest.mark.parametrize("position", [0, 7])
def test_a_zip64_position_pointing_elsewhere_is_unreadable(tmp_path: Path, position: int) -> None:
    # 0: stops.xml's header, another member; 7: no header at all.
    src = _db_like(tmp_path, offset_values={"line-2.xml": position})
    with pytest.raises(zip_offsets.IndexUnreadable, match=r"line-2\.xml: its ZIP64 position"):
        zip_offsets.index_problem(src)
    with pytest.raises(zip_offsets.IndexUnreadable):
        zip_offsets.write_readable_copy(src, tmp_path / "out" / "db.zip")
    assert not (tmp_path / "out").exists()


def test_a_position_past_the_members_is_unreadable(tmp_path: Path) -> None:
    src = _db_like(tmp_path, offset_values={"line-2.xml": 3 * 2**30})
    with pytest.raises(zip_offsets.IndexUnreadable, match="past the end of the members"):
        zip_offsets.index_problem(src)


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
        "eu19/netex/big.zip: MOTIS cannot open it: some of its file positions are past 4 GiB",
        "eu19/netex/db.zip: MOTIS cannot open it: its zip reader refuses 2 of 4 members' "
        "index entries; a rebuild gives MOTIS a copy it can open",
        "eu19/netex/html.zip: index not read (IndexUnreadable: no end record)",
    ]
    assert zip_offsets.main([]) == 0
    assert "other/gtfs/zou.zip: MOTIS can open its index" in capsys.readouterr().out
    assert zip_offsets.main(["nope"]) == 1
    assert capsys.readouterr().out == "no timetable zip found\n"
