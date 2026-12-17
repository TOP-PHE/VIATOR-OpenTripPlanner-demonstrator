"""A copy of a zip whose file index MOTIS's zip reader can open.

On 16 Dec 2026 DB's NeTEx export grew to 2.09 GiB (1.99 GB on 25 Nov) and
every eu19 rebuild ended `unable to open zip at …/netex/db.zip, error=0`
(exit 1). The zip is valid: past 2 GiB its writer gives a member's position
in the central directory as ZIP64's placeholder 0xFFFFFFFF, with the real
position in the member's ZIP64 extra field (Python's zipfile does it from
`ZIP64_LIMIT`, 2**31 - 1). MOTIS reads zips with nigiri's copy of miniz
(motis-project/miniz e857234, the same in MOTIS 2.11.2 and later), whose
`mz_zip_reader_read_central_dir` checks `position + 30 + compressed size <=
archive size` on the raw 32-bit field (miniz_zip.c 821-825): it reads the
placeholder as 4.29 GB and calls the archive corrupt. Upstream miniz skips
that check for a placeholder; nigiri's copy reverted that merge.

`index_problem` reads only the end records and the central directory and
says whether a zip has such a placeholder. `write_readable_copy` copies the
members' bytes as they are and writes a new central directory in which each
placeholder is replaced by its value from the ZIP64 extra field (dropped once
empty). That works while every position and size is under 4 GiB, which is the
case between 2 and 4 GiB; past that MOTIS cannot read the zip at all, and the
copy is not made (`Problem.fixable` False).

Nothing here decompresses anything. Only the MOTIS build uses the copy
(`worker._motis_timetable_path`); the inbox keeps the published file.
"""

from __future__ import annotations

import os
import shutil
import struct
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

# Bumped whenever the output changes, so cached copies are redone.
REWRITER_VERSION = 1

_U16_MAX = 0xFFFF
_U32_MAX = 0xFFFFFFFF
_ZIP64_EXTRA_ID = 0x0001

_EOCD = struct.Struct(
    "<4s4H2LH"
)  # signature, disk, cd disk, entries here, entries, size, offset, comment
_LOCATOR = struct.Struct("<4sLQL")  # signature, disk of the ZIP64 record, its offset, disks
_EOCD64 = struct.Struct(
    "<4sQ2H2L4Q"
)  # signature, size, made by, needed, disk, cd disk, 2 counts, size, offset
_CDH = struct.Struct("<4s6H3L5H2L")  # central directory header, 46 bytes
_EOCD_SIG = b"PK\x05\x06"
_LOCATOR_SIG = b"PK\x06\x07"
_EOCD64_SIG = b"PK\x06\x06"
_CDH_SIG = b"PK\x01\x02"

# The end record is in the last 22 bytes + a comment of at most 64 KiB.
_TAIL_BYTES = _EOCD.size + _U16_MAX
# DB's 30 943 members take 4.4 MB; anything this large is not a timetable.
_MAX_CENTRAL_DIRECTORY = 256 * 1024 * 1024


class IndexUnreadable(ValueError):
    """The end records or the central directory are not what this module
    reads (several disks, truncated, …): the zip is left as it is."""


@dataclass(frozen=True)
class Problem:
    members: int  # members in the zip
    placeholders: int  # members with a 0xFFFFFFFF position, size or disk
    fixable: bool  # every such value fits in 32 bits

    def summary(self) -> str:
        return (
            f"{self.placeholders} of {self.members} members' ZIP64 positions "
            "written as 32-bit values"
        )


@dataclass
class _Entry:
    fields: list[int]  # the 46-byte header's fields after the signature
    name: bytes
    extra: bytes
    comment: bytes


@dataclass
class _Index:
    size: int  # the archive's size
    cd_offset: int
    entries: list[_Entry]
    comment: bytes


# Positions of the fields in `_Entry.fields` (after the signature).
_F_COMP, _F_UNCOMP = 7, 8
_F_NAME_LEN, _F_EXTRA_LEN, _F_COMMENT_LEN, _F_DISK = 9, 10, 11, 12
_F_OFFSET = 15


def _read_index(path: Path) -> _Index:
    size = path.stat().st_size
    with path.open("rb") as f:
        tail_start = max(0, size - _TAIL_BYTES)
        f.seek(tail_start)
        tail = f.read()
        at = _end_record_at(tail, tail_start, size)
        (_sig, disk, cd_disk, here, entries, cd_size, cd_offset, clen) = _EOCD.unpack_from(tail, at)
        comment = tail[at + _EOCD.size : at + _EOCD.size + clen]
        locator_at = at - _LOCATOR.size
        if locator_at >= 0 and tail[locator_at : locator_at + 4] == _LOCATOR_SIG:
            _s, _d, record_at, disks = _LOCATOR.unpack_from(tail, locator_at)
            if disks != 1 or record_at + _EOCD64.size > size:
                raise IndexUnreadable("ZIP64 locator")
            f.seek(record_at)
            record = f.read(_EOCD64.size)
            if record[:4] != _EOCD64_SIG:
                raise IndexUnreadable("ZIP64 end record")
            (_s, _n, _m, _v, disk, cd_disk, here, entries, cd_size, cd_offset) = _EOCD64.unpack(
                record
            )
        if disk or cd_disk or here != entries:
            raise IndexUnreadable("several disks")
        if cd_size > _MAX_CENTRAL_DIRECTORY or cd_offset + cd_size > size:
            raise IndexUnreadable("central directory size")
        f.seek(cd_offset)
        cd = f.read(cd_size)
    return _Index(size, cd_offset, _parse_entries(cd, entries), comment)


def _end_record_at(tail: bytes, tail_start: int, size: int) -> int:
    """The last end record whose comment runs exactly to the end of the file
    (a comment may itself hold the signature's bytes)."""
    at = len(tail)
    while (at := tail.rfind(_EOCD_SIG, 0, at)) >= 0:
        if at + _EOCD.size <= len(tail):
            clen = _EOCD.unpack_from(tail, at)[-1]
            if tail_start + at + _EOCD.size + clen == size:
                return at
    raise IndexUnreadable("no end record")


def _parse_entries(cd: bytes, count: int) -> list[_Entry]:
    entries: list[_Entry] = []
    pos = 0
    for _ in range(count):
        if pos + _CDH.size > len(cd) or cd[pos : pos + 4] != _CDH_SIG:
            raise IndexUnreadable("central directory header")
        fields = list(_CDH.unpack_from(cd, pos)[1:])
        start = pos + _CDH.size
        name_end = start + fields[_F_NAME_LEN]
        extra_end = name_end + fields[_F_EXTRA_LEN]
        end = extra_end + fields[_F_COMMENT_LEN]
        if end > len(cd):
            raise IndexUnreadable("central directory header")
        entries.append(
            _Entry(fields, cd[start:name_end], cd[name_end:extra_end], cd[extra_end:end])
        )
        pos = end
    return entries


def _placeholders(entry: _Entry) -> list[int]:
    """The fields of `entry` that hold a ZIP64 placeholder, in the order their
    values follow one another in the ZIP64 extra field."""
    f = entry.fields
    order = [(_F_UNCOMP, _U32_MAX), (_F_COMP, _U32_MAX), (_F_OFFSET, _U32_MAX), (_F_DISK, _U16_MAX)]
    return [i for i, top in order if f[i] == top]


def _split_extra(extra: bytes) -> tuple[bytes, bytes]:
    """(the ZIP64 field's data, the other extra fields as they were)."""
    zip64, others, pos = b"", b"", 0
    while pos + 4 <= len(extra):
        field_id, length = struct.unpack_from("<HH", extra, pos)
        block = extra[pos : pos + 4 + length]
        if field_id == _ZIP64_EXTRA_ID and not zip64:
            zip64 = block[4:]
        else:
            others += block
        pos += 4 + length
    return zip64, others + extra[pos:]


def _fixed(entry: _Entry) -> _Entry | None:
    """`entry` with its placeholders replaced by their values, its ZIP64 field
    dropped; None when one of the values needs 64 bits (or is missing)."""
    wanted = _placeholders(entry)
    data, others = _split_extra(entry.extra)
    fields = list(entry.fields)
    pos = 0
    for i in wanted:
        width = 4 if i == _F_DISK else 8
        if pos + width > len(data):
            return None
        value = int.from_bytes(data[pos : pos + width], "little")
        pos += width
        if value >= (_U16_MAX if i == _F_DISK else _U32_MAX):
            return None
        fields[i] = value
    fields[_F_EXTRA_LEN] = len(others)
    return _Entry(fields, entry.name, others, entry.comment)


def index_problem(path: Path) -> Problem | None:
    """None when no member of `path` has a ZIP64 placeholder in the central
    directory; raises `IndexUnreadable` (a `ValueError`) or `OSError`."""
    index = _read_index(path)
    marked = [e for e in index.entries if _placeholders(e)]
    if not marked:
        return None
    fixable = all(_fixed(e) is not None for e in marked)
    return Problem(len(index.entries), len(marked), fixable)


def _end_records(entries: int, cd_offset: int, cd_size: int, comment: bytes) -> bytes:
    if entries < _U16_MAX and cd_offset < _U32_MAX and cd_size < _U32_MAX:
        return _EOCD.pack(_EOCD_SIG, 0, 0, entries, entries, cd_size, cd_offset, len(comment)) + (
            comment
        )
    record_at = cd_offset + cd_size
    return (
        _EOCD64.pack(
            _EOCD64_SIG, _EOCD64.size - 12, 45, 45, 0, 0, entries, entries, cd_size, cd_offset
        )
        + _LOCATOR.pack(_LOCATOR_SIG, 0, record_at, 1)
        + _EOCD.pack(
            _EOCD_SIG,
            0,
            0,
            min(entries, _U16_MAX),
            min(entries, _U16_MAX),
            min(cd_size, _U32_MAX),
            min(cd_offset, _U32_MAX),
            len(comment),
        )
        + comment
    )


def write_readable_copy(src: Path, dest: Path) -> Problem | None:
    """Writes to `dest` a copy of `src` MOTIS can open and returns what was
    fixed; None, and no copy, when `src` needs none or cannot be fixed."""
    index = _read_index(src)
    marked = sum(1 for e in index.entries if _placeholders(e))
    if not marked:
        return None
    fixed = [_fixed(e) if _placeholders(e) else e for e in index.entries]
    if any(e is None for e in fixed):
        return None
    cd = b"".join(
        _CDH.pack(_CDH_SIG, *e.fields) + e.name + e.extra + e.comment
        for e in fixed
        if e is not None
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        shutil.copyfile(src, tmp)  # the members' bytes, as published
        with tmp.open("r+b") as out:
            out.seek(index.cd_offset)
            out.truncate()
            out.write(cd)
            out.write(_end_records(len(fixed), index.cd_offset, len(cd), index.comment))
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return Problem(len(fixed), marked, True)


def _verdict(path: Path) -> str:
    try:
        problem = index_problem(path)
    except (OSError, ValueError) as exc:
        return f"index not read ({type(exc).__name__})"
    if problem is None:
        return "MOTIS can open its index"
    if problem.fixable:
        return (
            f"MOTIS cannot open its index ({problem.placeholders} of {problem.members} "
            "members' positions as ZIP64 placeholders); a rebuild gives MOTIS a copy it can open"
        )
    return "MOTIS cannot open it (positions or sizes past 4 GiB)"


def main(argv: list[str] | None = None) -> int:
    """`python -m app.zip_offsets [<session id> …]`: whether MOTIS can open the
    index of each timetable zip (`gtfs/`, `netex/`) in the inbox, for every
    session or those named. Read only; run it in the worker. The zips are
    listed from the inbox, never named on the command line."""
    from .settings import settings

    wanted = set(sys.argv[1:] if argv is None else argv)
    inbox = Path(str(settings.inbox_dir))
    sessions = sorted(p for p in inbox.iterdir() if p.is_dir()) if inbox.is_dir() else []
    found = 0
    for session in sessions:
        if wanted and session.name not in wanted:
            continue
        for sub in ("gtfs", "netex"):
            for path in sorted((session / sub).glob("*.zip")):
                found += 1
                print(f"{session.name}/{sub}/{path.name}: {_verdict(path)}")
    if not found:
        print("no timetable zip found")
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
