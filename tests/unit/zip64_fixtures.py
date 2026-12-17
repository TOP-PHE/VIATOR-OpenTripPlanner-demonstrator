"""Zips whose central directory gives members' positions as ZIP64 placeholders, as a
zip writer does past 2 GiB, without writing 2 GiB, and a replay of the check MOTIS's
zip reader makes.

`with_zip64_placeholders` rewrites a small zip's central directory the way Python's
zipfile writes it past `ZIP64_LIMIT` (2**31 - 1): a chosen member's local header offset
(and, if asked, its sizes) becomes 0xFFFFFFFF with the real value in a ZIP64 extra field
(id 0x0001; uncompressed size, compressed size, offset, in that order), and the end
records gain a ZIP64 end record and its locator. Python's zipfile reads the result as
before, which the tests check.

`miniz_refusals` counts the members MOTIS 2.11's zip reader refuses: nigiri's copy of
miniz (motis-project/miniz e857234, `mz_zip_reader_read_central_dir`, miniz_zip.c
812-825) refuses a disk number other than 0 or 1 (0xFFFF included) and checks, for a
member whose compressed size is not the placeholder, `offset field + 30 + compressed
size <= archive size` on the raw 32-bit offset field.
"""

from __future__ import annotations

import struct
from pathlib import Path

_CDH = struct.Struct("<4s6H3L5H2L")
_EOCD = struct.Struct("<4s4H2LH")
_U32 = 0xFFFFFFFF


def _end_record_at(data: bytes) -> int:
    """The end record whose comment runs to the end (a comment may hold its signature)."""
    at = len(data)
    while (at := data.rfind(b"PK\x05\x06", 0, at)) >= 0:
        if at + _EOCD.size + _EOCD.unpack_from(data, at)[-1] == len(data):
            return at
    raise AssertionError("no end record")


def _end_record(data: bytes) -> tuple[int, int, int, bytes]:
    at = _end_record_at(data)
    (_s, _d, _cd, _h, entries, cd_size, cd_offset, clen) = _EOCD.unpack_from(data, at)
    return entries, cd_size, cd_offset, data[at + _EOCD.size : at + _EOCD.size + clen]


def with_zip64_placeholders(
    src: Path,
    dest: Path,
    *,
    offsets: set[str],
    sizes: frozenset[str] = frozenset(),
    uncompressed: frozenset[str] = frozenset(),
    disks: dict[str, int] | None = None,
    offset_values: dict[str, int] | None = None,
) -> None:
    """Writes `dest`: `src` with the offset of each member named in `offsets`, the
    sizes of each named in `sizes` and the uncompressed size alone of each named in
    `uncompressed`, given as ZIP64 placeholders; `disks` gives a member's disk
    number as the placeholder 0xFFFF with that value in the ZIP64 field. `offset_values`
    puts another value than the real one in a member's ZIP64 field (an offset past
    4 GiB, which no rewrite can fix)."""
    data = src.read_bytes()
    entries, cd_size, cd_offset, comment = _end_record(data)
    out_cd = b""
    pos = cd_offset
    for _ in range(entries):
        fields = list(_CDH.unpack_from(data, pos)[1:])
        name_len, extra_len, comment_len = fields[9], fields[10], fields[11]
        start = pos + _CDH.size
        name = data[start : start + name_len]
        extra = data[start + name_len : start + name_len + extra_len]
        member_comment = data[
            start + name_len + extra_len : start + name_len + extra_len + comment_len
        ]
        text = name.decode("utf-8")
        values = b""
        if text in sizes:
            values += struct.pack("<QQ", fields[8], fields[7])
            fields[8] = fields[7] = _U32
        elif text in uncompressed:
            values += struct.pack("<Q", fields[8])
            fields[8] = _U32
        if text in offsets:
            real = (offset_values or {}).get(text, fields[15])
            values += struct.pack("<Q", real)
            fields[15] = _U32
        if text in (disks or {}):
            values += struct.pack("<L", (disks or {})[text])
            fields[12] = 0xFFFF
        if values:
            extra = struct.pack("<HH", 1, len(values)) + values + extra
            fields[10] = len(extra)
            fields[1] = max(fields[1], 45)
        out_cd += _CDH.pack(b"PK\x01\x02", *fields) + name + extra + member_comment
        pos = start + name_len + extra_len + comment_len
    record_at = cd_offset + len(out_cd)
    zip64_end = struct.pack(
        "<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, entries, entries, len(out_cd), cd_offset
    )
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, record_at, 1)
    end = _EOCD.pack(b"PK\x05\x06", 0, 0, entries, entries, len(out_cd), cd_offset, len(comment))
    dest.write_bytes(data[:cd_offset] + out_cd + zip64_end + locator + end + comment)
    assert cd_size  # the source had a central directory


def central_directory(path: Path) -> list[tuple[str, list[int], bytes]]:
    """(name, the 46-byte header's fields after its signature, extra) of each member,
    read through the ZIP64 end record when there is one."""
    data = path.read_bytes()
    entries, _size, cd_offset, _comment = _end_record(data)
    at = _end_record_at(data)
    if data[at - 20 : at - 16] == b"PK\x06\x07":
        record_at = struct.unpack_from("<Q", data, at - 12)[0]
        entries, _s, cd_offset = struct.unpack_from("<QQQ", data, record_at + 32)
    out = []
    pos = cd_offset
    for _ in range(entries):
        fields = list(_CDH.unpack_from(data, pos)[1:])
        start = pos + _CDH.size
        name = data[start : start + fields[9]].decode("utf-8")
        extra = data[start + fields[9] : start + fields[9] + fields[10]]
        out.append((name, fields, extra))
        pos = start + fields[9] + fields[10] + fields[11]
    return out


def miniz_refusals(path: Path) -> int:
    """Members MOTIS 2.11's zip reader refuses (see the module docstring)."""
    size = path.stat().st_size
    return sum(
        1
        for _name, fields, _extra in central_directory(path)
        if fields[12] not in (0, 1) or (fields[7] != _U32 and fields[15] + 30 + fields[7] > size)
    )
