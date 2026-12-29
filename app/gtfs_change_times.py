"""A time to change where a GTFS feed publishes none, in the copy made for MOTIS.

MOTIS counts two minutes for a change at a stop whose feed gives no time
(nigiri 0a08a1c, `loader/gtfs/stop.cc`), so it proposes changes with nothing to
spare. The owner's rule (2026-12-29): two more minutes there, and none where the
provider has set a time. MOTIS's answer does not say which case a change is, so
the rule is applied to the feed, before the import.

`plan` reads `stops.txt` and `transfers.txt`; `write` gives the new
`transfers.txt`:

- a published time stays as it is, whatever it is;
- a guaranteed connection (`transfer_type` 1) without a time counts as
  published: the provider holds the second vehicle, and in the Swiss feed most
  leave the very minute the first arrives (11,456 of 13,581, measured on the
  May 2026 file);
- a stop without a time of its own gets a row to itself: the time published for
  its station, which GTFS applies to every platform and MOTIS to none, else
  four minutes. MOTIS applies a stop's own time to every walk from or to it, as a minimum: the row
  gives less, or is left out, when a time published between this stop and
  another is shorter, so that this one is never lengthened;
- a row without a time (`transfer_type` 0, "recommended") gets four minutes
  too: MOTIS reads the empty field as zero, and a zero wins over the stop's
  other times.

Not covered: a walk longer than four minutes gets no time to spare, and NeTEx
feeds, whose times MOTIS does not read at all.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import IO

STOPS = "stops.txt"
TRANSFERS = "transfers.txt"

# What MOTIS counts at a stop with no time, and what VIATOR writes there.
ENGINE_DEFAULT_MINUTES = 2
UNPUBLISHED_MINUTES = 4

_FROM, _TO, _TYPE, _TIME = "from_stop_id", "to_stop_id", "transfer_type", "min_transfer_time"
_COLUMNS = (_FROM, _TO, _TYPE, _TIME)
_GUARANTEED = "1"
_MINIMUM_TIME = "2"
_NOT_A_CHANGE = ("3", "4")  # forbidden, stay seated: MOTIS takes no time from them
_NOT_A_STOP = ("1", "2", "3")  # station, entrance, node: no vehicle calls there

Pair = tuple[str, str]


@dataclass
class ChangePlan:
    own: dict[str, int] = field(default_factory=dict)  # stop -> minutes of its new row
    published: dict[Pair, int] = field(default_factory=dict)  # minutes
    inherited: int = 0  # stops of `own` that take their station's published time
    blanks: int = 0  # rows without a time

    def minutes(self, pair: Pair) -> int:
        """What a row without a time gets."""
        if pair in self.published:
            return self.published[pair]
        if pair[0] == pair[1]:
            return self.own.get(pair[0], ENGINE_DEFAULT_MINUTES)
        return self.published.get((pair[1], pair[0]), UNPUBLISHED_MINUTES)

    def summary(self) -> str:
        text = f"{UNPUBLISHED_MINUTES} min to change where none is published: "
        text += f"{len(self.own) - self.inherited} stops"
        if self.inherited:
            text += f", {self.inherited} platforms given their station's time"
        return text + (f", {self.blanks} rows without a time" if self.blanks else "")


def _rows(raw: IO[bytes]) -> Iterator[list[str]]:
    text = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="surrogateescape", newline="")
    for row in csv.reader(text):
        if row:
            yield [f.strip() for f in row]


def _records(zin: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    """The member's rows by column name; nothing when the zip has no such member."""
    if name not in zin.namelist():
        return
    with zin.open(name) as raw:
        rows = _rows(raw)
        header = next(rows, [])
        for row in rows:
            yield dict(zip(header, row, strict=False))


def _published_minutes(kind: str, text: str) -> int | None:
    """The row's time in whole minutes, as MOTIS cuts it; None when it gives none."""
    if not text:
        return 0 if kind == _GUARANTEED else None
    try:
        minutes = int(float(text)) // 60
    except (ValueError, OverflowError):
        return None
    return minutes if minutes > 0 or kind not in ("", "0") else None


def _read_published(zin: zipfile.ZipFile, name: str) -> tuple[ChangePlan, dict[str, int]]:
    """The times the feed's transfers give, and for each stop the shortest one
    published to another stop."""
    found = ChangePlan()
    shortest: dict[str, int] = {}
    for row in _records(zin, name):
        kind = row.get(_TYPE, "")
        if kind in _NOT_A_CHANGE:
            continue
        minutes = _published_minutes(kind, row.get(_TIME, ""))
        if minutes is None:
            found.blanks += 1
            continue
        pair = (row.get(_FROM, ""), row.get(_TO, ""))
        found.published[pair] = min(minutes, found.published.get(pair, minutes))
        if pair[0] != pair[1]:
            for stop in pair:
                shortest[stop] = min(minutes, shortest.get(stop, minutes))
    return found, shortest


def _needs_time(row: dict[str, str], published: dict[Pair, int]) -> bool:
    """A stop a vehicle calls at, without a time of its own."""
    stop = row.get("stop_id", "")
    is_stop = bool(stop) and row.get("location_type", "") not in _NOT_A_STOP
    return is_stop and (stop, stop) not in published


def plan(zin: zipfile.ZipFile, folder: str = "") -> ChangePlan | None:
    """What to write in the feed's `transfers.txt`, None when nothing has to change.
    `folder` is where the zip keeps its GTFS files. Raises csv.Error on a file the
    csv module cannot read."""
    found, shortest = _read_published(zin, folder + TRANSFERS)
    for row in _records(zin, folder + STOPS):
        if not _needs_time(row, found.published):
            continue
        stop, station = row["stop_id"], row.get("parent_station", "")
        of_station = found.published.get((station, station)) if station else None
        minutes = UNPUBLISHED_MINUTES if of_station is None else of_station
        minutes = min(minutes, shortest.get(stop, minutes))
        if minutes > ENGINE_DEFAULT_MINUTES:
            found.own[stop] = minutes
            found.inherited += of_station is not None
    return found if found.own or found.blanks else None


def write(zin: zipfile.ZipFile, change: ChangePlan, out: IO[bytes], folder: str = "") -> None:
    """The feed's `transfers.txt` with `change` applied, written to `out`."""
    text = io.TextIOWrapper(out, encoding="utf-8", errors="surrogateescape", newline="")
    writer = csv.writer(text, lineterminator="\n")
    header = list(_COLUMNS)
    if folder + TRANSFERS in zin.namelist():
        with zin.open(folder + TRANSFERS) as raw:
            rows = _rows(raw)
            header = next(rows, [])
            header += [c for c in _COLUMNS if c not in header]
            at = {c: header.index(c) for c in _COLUMNS}
            writer.writerow(header)
            for row in rows:
                row += [""] * (len(header) - len(row))
                if (
                    row[at[_TYPE]] not in _NOT_A_CHANGE
                    and _published_minutes(row[at[_TYPE]], row[at[_TIME]]) is None
                ):
                    row[at[_TIME]] = str(60 * change.minutes((row[at[_FROM]], row[at[_TO]])))
                writer.writerow(row)
    else:
        writer.writerow(header)
    for stop, minutes in change.own.items():
        new = {_FROM: stop, _TO: stop, _TYPE: _MINIMUM_TIME, _TIME: str(60 * minutes)}
        writer.writerow([new.get(c, "") for c in header])
    text.flush()
    text.detach()
