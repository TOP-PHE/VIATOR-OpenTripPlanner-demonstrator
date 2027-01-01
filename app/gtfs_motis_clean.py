"""A trimmed copy of a GTFS zip, for MOTIS.

Renfe Cercanías (`renfe-cerc`, measured 2026-10-29) pads every line of every
file with spaces to about 150 characters: calendar.txt's header ends in
`end_date` followed by spaces, routes.txt's ids read `10T0001C1  ` while
trips.txt names `10T0001C1`, and the last field of every file is padded.
MOTIS (nigiri's GTFS loader) matches column names and ids exactly and trims
nothing: no service had an end date, no trip found its route, and the feed
served no station, with no error in `logs/tt.txt`.

`clean_zip` writes a copy in which every field of a padded member is
stripped of the spaces and tabs around it. A member is padded when one of its
first `_PROBE_ROWS` rows has such a field; the other members are copied byte
for byte, and a zip with no padded member is not copied at all (None). The
csv module reads and writes the rows, so quoted fields keep their commas and
quotes; bytes that are not UTF-8 pass through unchanged (surrogateescape).

A GTFS-Flex `locations.geojson` that starts with a UTF-8 byte order mark is
the other defect repaired (TDG81648, measured 2026-12-26): MOTIS's JSON
reader refuses the mark with `syntax error [boost.json:1 ...]` and the whole
import stops on that one feed. The copy holds the member without its mark,
every other byte as published.

A zip that keeps its GTFS files in one folder (`bacs_alm_gtfs/stops.txt`,
TDG84018, measured 2026-12-27) is the third: MOTIS looks for them at the
zip's root, finds no loader for the file and stops the whole import (`no
loader for … found`). The copy holds that folder's files at the root. Only
when the zip has exactly one `stops.txt`, not at the root, and no two files
would then share a name: a zip of several feeds is left as published.

The fourth is not a defect but the owner's rule on changes: where the feed
publishes no time to change, the copy's `transfers.txt` gives one
(`gtfs_change_times`): SNCF's own at SNCF's stops, when the session has its file
(`sncf_change_times`), else four minutes. Most feeds need it, so most are copied.

Only the MOTIS build uses the copy (`worker._motis_timetable_path`); the
inbox keeps the published file, which OTP reads as it is.
"""

from __future__ import annotations

import csv
import io
import re
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from . import gtfs_change_times
from .sncf_change_times import SncfTimes

# Bumped whenever the output changes, so cached copies are redone.
CLEANER_VERSION = 5

_CHUNK = 8 * 1024 * 1024
_PROBE_ROWS = 20
_BLANKS = " \t"
_BOM = b"\xef\xbb\xbf"
_JSON_SUFFIXES = (".geojson", ".json")
_STOPS = gtfs_change_times.STOPS


@dataclass
class CleanStats:
    members: list[str] = field(default_factory=list)  # members trimmed
    fields: int = 0  # fields that lost spaces
    failed: list[str] = field(default_factory=list)  # padded, left as published
    unmarked: list[str] = field(default_factory=list)  # JSON members that lost their BOM
    folder: str = ""  # the folder whose files went to the root
    changes: gtfs_change_times.ChangePlan | None = None  # times to change given

    @property
    def asks_sncf(self) -> bool:
        """The copy depends on SNCF's file: a new file, a new copy."""
        return self.changes is not None and self.changes.asks_sncf

    def summary(self) -> str:
        parts = []
        if self.members or self.failed:
            names = ", ".join(self.members[:4]) + (", ..." if len(self.members) > 4 else "")
            text = f"{self.fields} padded fields trimmed in {len(self.members)} files ({names})"
            if self.failed:
                text += f"; {len(self.failed)} left as published ({', '.join(self.failed[:4])})"
            parts.append(text)
        if self.unmarked:
            parts.append(f"byte order mark removed from {', '.join(self.unmarked[:4])}")
        if self.folder:
            parts.append(f"files moved out of the folder {self.folder}")
        if self.changes:
            parts.append(self.changes.summary())
        return "; ".join(parts)


def short_notes(notes: list[str]) -> list[str]:
    """The build log's notes, the feeds copied only for their times to change
    told in one line: there are hundreds of them in a multimodal session."""
    only = re.compile(
        r"gtfs for MOTIS: \S+ rewritten \(\d+ min to change [^;:]*: (\d+) stops[^;]*\)"
    )
    found = [(note, only.fullmatch(note)) for note in notes]
    stops = [int(match[1]) for _, match in found if match]
    if len(stops) < 2:
        return notes
    line = (
        f"gtfs for MOTIS: {len(stops)} feeds rewritten only to give "
        f"{gtfs_change_times.UNPUBLISHED_MINUTES} min to change at the {sum(stops)} stops "
        "where they publish no time"
    )
    return [*(note for note, match in found if not match), line]


def _text(raw: IO[bytes]) -> io.TextIOWrapper:
    return io.TextIOWrapper(raw, encoding="utf-8-sig", errors="surrogateescape", newline="")


def _padded(row: list[str]) -> bool:
    return any(f != f.strip(_BLANKS) for f in row)


def _is_padded(zin: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    """True when one of the member's first rows has a field with spaces around it."""
    with zin.open(info) as raw:
        try:
            for i, row in enumerate(csv.reader(_text(raw))):
                if _padded(row):
                    return True
                if i + 1 >= _PROBE_ROWS:
                    return False
        except csv.Error:  # unreadable as CSV: MOTIS's business, not ours
            return False
    return False


def _has_bom(zin: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    with zin.open(info) as raw:
        return raw.read(len(_BOM)) == _BOM


def _gtfs_folder(zin: zipfile.ZipFile) -> str:
    """The folder (`name/`) holding the zip's only `stops.txt`, "" when it is
    at the root, when there are several, or when moving the folder's files to
    the root would give two members one name."""
    names = [info.filename for info in zin.infolist() if not info.is_dir()]
    found = [n for n in names if n.lower() == _STOPS or n.lower().endswith("/" + _STOPS)]
    if len(found) != 1 or "/" not in found[0]:
        return ""
    folder = found[0][: -len(_STOPS)]
    moved = [_out_name(n, folder) for n in names]
    return folder if len(set(moved)) == len(moved) else ""


def _out_name(name: str, folder: str) -> str:
    return name[len(folder) :] if folder and name.startswith(folder) else name


def _trim(zin: zipfile.ZipFile, info: zipfile.ZipInfo, out: IO[bytes]) -> int:
    """Write the member to `out` with every field trimmed; how many changed.
    Raises csv.Error on a member the csv module cannot read."""
    changed = 0
    with zin.open(info) as raw:
        text_out = io.TextIOWrapper(out, encoding="utf-8", errors="surrogateescape", newline="")
        writer = csv.writer(text_out, lineterminator="\n")
        for row in csv.reader(_text(raw)):
            if not row:
                continue
            trimmed = [f.strip(_BLANKS) for f in row]
            changed += sum(a != b for a, b in zip(row, trimmed, strict=True))
            writer.writerow(trimmed)
        text_out.flush()
        text_out.detach()
    return changed


def _members(
    zin: zipfile.ZipFile,
    suffixes: str | tuple[str, ...],
    has: Callable[[zipfile.ZipFile, zipfile.ZipInfo], bool],
) -> set[str]:
    return {
        info.filename
        for info in zin.infolist()
        if info.filename.lower().endswith(suffixes) and has(zin, info)
    }


def clean_zip(
    src: Path,
    dest: Path,
    sncf: SncfTimes | None = None,
    engine_default: int = gtfs_change_times.ENGINE_DEFAULT_MINUTES,
) -> CleanStats | None:
    """Write a copy of the GTFS zip `src` to `dest` with its padded members
    trimmed; `sncf` holds the times SNCF publishes apart from its feed,
    `engine_default` what MOTIS counts at a stop without a time in this build.
    Returns None — and leaves `dest` absent — when no member is padded (or
    none could be trimmed), no JSON member starts with a byte order mark, the
    GTFS files are at the zip's root and the feed publishes a time to change
    wherever one is needed."""
    tmp = dest.with_name(dest.name + ".part")
    with zipfile.ZipFile(src) as zin:
        padded = _members(zin, ".txt", _is_padded)
        marked = _members(zin, _JSON_SUFFIXES, _has_bom)
        folder = _gtfs_folder(zin)
        changes = _change_plan(zin, folder, sncf, engine_default)
        stats = CleanStats(unmarked=sorted(marked), folder=folder, changes=changes)
        if padded or marked or folder:
            _rewrite(zin, tmp, padded, stats)
        elif changes:
            _with_new_transfers(src, tmp, changes)
        else:
            return None
    if not (stats.members or stats.unmarked or stats.folder or stats.changes):
        tmp.unlink(missing_ok=True)
        return None
    tmp.replace(dest)
    return stats


def _rewrite(zin: zipfile.ZipFile, tmp: Path, padded: set[str], stats: CleanStats) -> None:
    """Every member of `zin` in `tmp`, repaired as `stats` says; `stats` gets
    the members trimmed."""
    folder = stats.folder
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        if stats.changes:
            with zout.open(gtfs_change_times.TRANSFERS, "w", force_zip64=True) as fout:
                gtfs_change_times.write(zin, stats.changes, fout, folder)
        for info in zin.infolist():
            if folder and info.is_dir() and folder.startswith(info.filename):
                continue  # the folder itself: its files are at the root now
            name = _out_name(info.filename, folder)
            if stats.changes and name == gtfs_change_times.TRANSFERS:
                continue  # written above
            if info.filename in padded and _trimmed(zin, zout, info, name, stats, tmp.parent):
                continue
            with zin.open(info) as raw, zout.open(name, "w", force_zip64=True) as fout:
                if info.filename in stats.unmarked:
                    raw.read(len(_BOM))
                shutil.copyfileobj(raw, fout, _CHUNK)


def _with_new_transfers(src: Path, tmp: Path, changes: gtfs_change_times.ChangePlan) -> None:
    """`src` as `tmp` with another `transfers.txt`, nothing else compressed again: a
    national feed takes a minute and grows by half otherwise. The old member's bytes
    stay in the file, out of its index."""
    shutil.copyfile(src, tmp)
    with (
        zipfile.ZipFile(tmp, "a", zipfile.ZIP_DEFLATED) as z,
        tempfile.TemporaryFile(dir=tmp.parent) as spool,
    ):
        gtfs_change_times.write(z, changes, spool)
        spool.seek(0)
        z.filelist[:] = [i for i in z.filelist if i.filename != gtfs_change_times.TRANSFERS]
        z.NameToInfo.pop(gtfs_change_times.TRANSFERS, None)
        with z.open(gtfs_change_times.TRANSFERS, "w", force_zip64=True) as fout:
            shutil.copyfileobj(spool, fout, _CHUNK)


def _change_plan(
    zin: zipfile.ZipFile, folder: str, sncf: SncfTimes | None, engine_default: int
) -> gtfs_change_times.ChangePlan | None:
    try:
        return gtfs_change_times.plan(zin, folder, sncf, engine_default)
    except csv.Error:  # unreadable as CSV: MOTIS's business, not ours
        return None


def _trimmed(
    zin: zipfile.ZipFile,
    zout: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    name: str,
    stats: CleanStats,
    work: Path,
) -> bool:
    """Write the member trimmed, as `name`; False, writing nothing, when the csv module
    cannot read it (e.g. a field over its size limit): it is then copied as
    published. Trimmed into a temporary file first, so a failure halfway
    leaves no half member in the copy."""
    with tempfile.TemporaryFile(dir=work) as spool:
        try:
            changed = _trim(zin, info, spool)
        except csv.Error:
            stats.failed.append(info.filename)
            return False
        spool.seek(0)
        with zout.open(name, "w", force_zip64=True) as fout:
            shutil.copyfileobj(spool, fout, _CHUNK)
    stats.fields += changed
    stats.members.append(info.filename)
    return True
