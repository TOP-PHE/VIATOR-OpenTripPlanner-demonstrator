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

SNCF publishes its times in a file of their own (`sncf_change_times`). Given that file,
`plan` takes them for SNCF's stops where the feed itself says nothing, and adds a row
between two stops of one station (a coach and a train, a TER and a TGV) when SNCF asks
more there than at either stop.

MOTIS reads no time to change in a NeTEx feed at all: every NeTEx stop takes
its one default. A build that reads a NeTEx feed raises that default to four
minutes (`motis_config.change_minutes`), and the default is the whole
timetable's. `plan(engine_default=4)` then writes the two minutes of a GTFS
stop that was left without a row on purpose (a shorter time is published from
it), so that the raised default does not lengthen it.

Not covered: a walk longer than four minutes gets no time to spare, and the
times a NeTEx feed publishes, which MOTIS does not read.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import combinations
from typing import IO

from .sncf_change_times import SncfStop, SncfTimes, stop_of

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
    between: dict[Pair, int] = field(default_factory=dict)  # new rows between two stops
    sncf_stops: int = 0  # stops that take their time from SNCF's file
    asks_sncf: bool = False  # the feed has SNCF stops without a time: the file matters
    kept_short: int = 0  # stops of `own` written at MOTIS's usual two minutes

    def minutes(self, pair: Pair) -> int:
        """What a row without a time gets."""
        if pair in self.published:
            return self.published[pair]
        if pair in self.between:
            return self.between[pair]
        if pair[0] == pair[1]:
            return self.own.get(pair[0], ENGINE_DEFAULT_MINUTES)
        return self.published.get((pair[1], pair[0]), UNPUBLISHED_MINUTES)

    def summary(self) -> str:
        text = f"{UNPUBLISHED_MINUTES} min to change where none is published: "
        text += f"{len(self.own) - self.inherited - self.sncf_stops - self.kept_short} stops"
        if self.kept_short:
            text += f", {self.kept_short} stops kept at {ENGINE_DEFAULT_MINUTES} min in writing"
        if self.inherited:
            text += f", {self.inherited} platforms given their station's time"
        text += f", {self.blanks} rows without a time" if self.blanks else ""
        if self.sncf_stops:
            text += f"; SNCF's own times at {self.sncf_stops} stops"
            text += f" and between {len(self.between) // 2} pairs of stops"
        return text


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


def _between(stops: dict[str, SncfStop], found: ChangePlan, sncf: SncfTimes) -> dict[Pair, int]:
    """The rows to add between SNCF's stops of one station, both ways: where neither the
    feed nor the stops' own times ask as much."""
    stations: dict[str, list[str]] = {}
    for stop_id, stop in stops.items():
        stations.setdefault(stop.station, []).append(stop_id)
    rows: dict[Pair, int] = {}
    for stop_ids in stations.values():
        for one, other in combinations(stop_ids, 2):
            if (one, other) in found.published or (other, one) in found.published:
                continue
            minutes = sncf.pair_minutes(stops[one], stops[other])
            if minutes > max(found.own.get(s, ENGINE_DEFAULT_MINUTES) for s in (one, other)):
                rows[one, other] = rows[other, one] = minutes
    return rows


def _usual_minutes(of_station: int | None, stop: SncfStop | None, sncf: SncfTimes | None) -> int:
    """For a stop the feed gives no time: its station's, else SNCF's, else four minutes."""
    if of_station is not None:
        return of_station
    if stop is not None and sncf is not None:
        return sncf.own_minutes(stop)
    return UNPUBLISHED_MINUTES


def _write_down(
    found: ChangePlan,
    stop: str,
    minutes: int,
    engine_default: int,
    *,
    inherited: bool,
    from_sncf: bool,
) -> None:
    """What `stop` gets in the plan: its own time when over MOTIS's two
    minutes; else those two minutes, in writing only when the build's default
    is longer (the stop is left short on purpose)."""
    if minutes > ENGINE_DEFAULT_MINUTES:
        found.own[stop] = minutes
        found.inherited += inherited
        found.sncf_stops += from_sncf
    elif engine_default > ENGINE_DEFAULT_MINUTES:
        found.own[stop] = ENGINE_DEFAULT_MINUTES
        found.kept_short += 1


def plan(
    zin: zipfile.ZipFile,
    folder: str = "",
    sncf: SncfTimes | None = None,
    engine_default: int = ENGINE_DEFAULT_MINUTES,
) -> ChangePlan | None:
    """What to write in the feed's `transfers.txt`, None when nothing has to change.
    `folder` is where the zip keeps its GTFS files, `sncf` the times SNCF publishes
    apart, `engine_default` what MOTIS counts at a stop without a time in this build
    (raised for NeTEx feeds). Raises csv.Error on a file the csv module cannot read."""
    found, shortest = _read_published(zin, folder + TRANSFERS)
    of_sncf: dict[str, SncfStop] = {}
    for row in _records(zin, folder + STOPS):
        if not _needs_time(row, found.published):
            continue
        stop, station = row["stop_id"], row.get("parent_station", "")
        of_station = found.published.get((station, station)) if station else None
        sncf_stop = stop_of(stop) if of_station is None else None
        if sncf_stop is not None:
            of_sncf[stop] = sncf_stop
        minutes = _usual_minutes(of_station, sncf_stop, sncf)
        minutes = min(minutes, shortest.get(stop, minutes))
        _write_down(
            found,
            stop,
            minutes,
            engine_default,
            inherited=of_station is not None,
            from_sncf=sncf is not None and sncf_stop is not None,
        )
    found.asks_sncf = bool(of_sncf)
    if sncf is not None:
        found.between = _between(of_sncf, found, sncf)
    return found if found.own or found.blanks or found.between else None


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
    own = {(stop, stop): minutes for stop, minutes in change.own.items()}
    for (stop, other), minutes in (own | change.between).items():
        new = {_FROM: stop, _TO: other, _TYPE: _MINIMUM_TIME, _TIME: str(60 * minutes)}
        writer.writerow([new.get(c, "") for c in header])
    text.flush()
    text.detach()
