"""SNCF's own minimum times to change, from the file it publishes apart from its GTFS.

SNCF's TGV, Intercités and TER feed has an empty `transfers.txt`. The times are in
another data set, "Temps de correspondance minimaux", regenerated every day
(https://ressources.data.sncf.com/explore/dataset/temps-correspondance-minimaux).
A provider's `mct_url` points at it, and a refresh stores it in the session's inbox
as `runtime/SNCF-MCT/latest.zip`.

`Export_CONNECTION_TIMES.csv` (measured 2026-12-31: 220,623 rows) gives minutes between
two stations by UIC code of 7 digits, nearly always the same one, else two of one town
(Lille Europe and Lille Flandres). Three kinds of rows:

- by mode, `F` (rail) or `R` (road, SNCF's coaches): every station has them;
- by train type (`TGV`, `TER`, `OUIGO`, `ALL`), at 74 stations: nearly all are the time
  to board a OUIGO. They win over the times by mode;
- by carrier (RICS code), 188 rows, nearly all abroad: not read.

`-1` is a change SNCF does not allow, and a station without a row has SNCF's default of
five minutes. `Export_TRAIN_CONNECTION_TIMES.csv` (168 pairs of trains, with dates) is
not read either.

Two readers. The search page (`minimums_of`) compares each change with the exact time.
The MOTIS build (`own_minutes`, `pair_minutes`, through `gtfs_change_times`) can give the
engine less than that, because MOTIS keeps one time per stop and drops long walks
(nigiri 0a08a1c, `build_footpaths.cc`):

- a stop's own time is also the least any walk from or to it takes, the one to the metro
  included. So a stop gets the *smallest* of SNCF's times there, rail to coach among
  them: at Paris Gare de Lyon 5 minutes, not the 15 from one TGV to another;
- a walk of 15 minutes or more is dropped (`max_footpath_length`). A stop held at 15
  would lose every change to another stop. `_LONGEST_OWN` leaves room for one more walk
  of four minutes;
- the time between two stops is the same both ways: the longer of SNCF's two, since
  VIATOR never shortens a published time.

On one day of the September 2026 feed, changes MOTIS would propose under SNCF's time go
from 9.1 % (four minutes everywhere) to 1.5 %; the page points at those left.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import IO, NamedTuple

from .journey.canonical import CanonicalJourney

log = logging.getLogger(__name__)

PUBLISHER = "SNCF"
KIND = "SNCF-MCT"  # `app/detect.py`, `app/ingestion.py`
# The data set's file, and the French NAP's data set it belongs to.
URL = "https://eu.ftp.opendatasoft.com/sncf/prr/temps_correspondance/INFOTRAINS_Export_IDH.zip"
TIMETABLE_DATASET = "horaires-sncf"

FORBIDDEN = -1
DEFAULT_MINUTES = 5

# MOTIS keeps a walk under 15 minutes.
_LONGEST_WALK = 14
_LONGEST_OWN = _LONGEST_WALK - 4

# `StopPoint:OCETGV INOUI-87686006`, as published or behind an engine's feed id.
_STOP = re.compile(r"(?:^|[_:])StopPoint:OCE(.+)-(\d{7})\d$")
_COACH = "Car"  # "Car TER", "Car à réservation"
_TRAIN_TYPES = {"TGV INOUI": "TGV", "Train TER": "TER", "OUIGO": "OUIGO"}
_ANY = "ALL"

_COLUMNS = (
    "ARRIVAL_STATION_UIC",
    "DEPARTURE_STATION_UIC",
    "ARRIVAL_MODE",
    "DEPARTURE_MODE",
    "ARRIVAL_CONNECTION_TYPE",
    "DEPARTURE_CONNECTION_TYPE",
    "MIN_DELAY",
)

Pair = tuple[str, str]


class SncfStop(NamedTuple):
    station: str  # UIC code, 7 digits
    product: str  # "TGV INOUI", "Car TER"

    @property
    def mode(self) -> str:
        return "R" if self.product.startswith(_COACH) else "F"


def stop_of(stop_id: str) -> SncfStop | None:
    """The station and product of one of SNCF's stops, None for any other stop."""
    match = _STOP.search(stop_id)
    return SncfStop(match[2], match[1]) if match else None


@dataclass
class SncfTimes:
    """Minutes by pair of stations, then by pair of modes or of train types."""

    by_mode: dict[Pair, dict[Pair, int]] = field(default_factory=dict)
    by_type: dict[Pair, dict[Pair, int]] = field(default_factory=dict)

    def minutes(self, arrival: SncfStop, departure: SncfStop) -> int | None:
        """SNCF's time from one stop to the other, `FORBIDDEN` when it allows no change,
        None when it says nothing: two stations it does not link."""
        stations = (arrival.station, departure.station)
        of_type = self.by_type.get(stations)
        if of_type:
            before = _TRAIN_TYPES.get(arrival.product)
            after = _TRAIN_TYPES.get(departure.product)
            for types in ((before, after), (_ANY, after), (before, _ANY)):
                if types in of_type:
                    return of_type[types]
        default = DEFAULT_MINUTES if arrival.station == departure.station else None
        return self.by_mode.get(stations, {}).get((arrival.mode, departure.mode), default)

    def own_minutes(self, stop: SncfStop) -> int:
        """What MOTIS can be given for the stop itself (see the module's text)."""
        other = "F" if stop.mode == "R" else "R"
        by_mode = self.by_mode.get((stop.station, stop.station), {})
        times = [
            self.minutes(stop, stop),
            by_mode.get((stop.mode, other)),
            by_mode.get((other, stop.mode)),
        ]
        allowed = [t for t in times if t is not None and t != FORBIDDEN]
        return min(_LONGEST_OWN, *(allowed or [DEFAULT_MINUTES]))

    def pair_minutes(self, one: SncfStop, other: SncfStop) -> int:
        """What MOTIS can be given between two stops of one station, both ways."""
        times = [self.minutes(one, other), self.minutes(other, one)]
        return min(_LONGEST_WALK, max(t for t in times if t is not None))


def _connection_rows(raw: IO[bytes]) -> Iterator[dict[str, str]]:
    text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
    rows = csv.DictReader(text, delimiter=";")
    missing = [c for c in _COLUMNS if c not in (rows.fieldnames or [])]
    if missing:
        raise ValueError(f"no column {', '.join(missing)}")
    yield from rows


def _member(z: zipfile.ZipFile) -> str:
    for name in z.namelist():
        upper = name.upper()
        if "CONNECTION_TIMES" in upper and "TRAIN_CONNECTION" not in upper:
            return name
    raise ValueError("no CONNECTION_TIMES file in the zip")


def read(path: Path) -> SncfTimes:
    """The times of SNCF's file, a zip or its CSV alone. Raises ValueError, OSError,
    csv.Error or zipfile.BadZipFile on a file that is not one."""
    if zipfile.is_zipfile(path):  # whatever its name: an address may end without ".zip"
        with zipfile.ZipFile(path) as z, z.open(_member(z)) as raw:
            return _times(raw)
    with path.open("rb") as raw:
        return _times(raw)


def _times(raw: IO[bytes]) -> SncfTimes:
    found = SncfTimes()
    for row in _connection_rows(raw):
        modes = (row["ARRIVAL_MODE"], row["DEPARTURE_MODE"])
        types = (row["ARRIVAL_CONNECTION_TYPE"], row["DEPARTURE_CONNECTION_TYPE"])
        try:
            minutes = int(row["MIN_DELAY"])
        except (TypeError, ValueError):
            continue
        stations = (row["ARRIVAL_STATION_UIC"], row["DEPARTURE_STATION_UIC"])
        if all(modes):
            found.by_mode.setdefault(stations, {})[modes] = minutes
        elif all(types):
            found.by_type.setdefault(stations, {})[types] = minutes
    if not found.by_mode:
        raise ValueError("no time by mode")
    return found


def published_file(inbox: Path) -> Path | None:
    """The file a session's last refresh or upload stored, None without one."""
    folder = inbox / "runtime" / KIND
    files = [f for f in (folder / "latest.zip", folder / "latest.csv") if f.is_file()]
    return max(files, key=lambda f: f.stat().st_mtime_ns, default=None)


def fingerprint(inbox: Path) -> str:
    """Changes with the session's file; "none" without one."""
    path = published_file(inbox)
    if path is None:
        return "none"
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def times_of(inbox: Path) -> SncfTimes | None:
    """The times of the session's file, None without one or when it cannot be read: a
    build and a search do without. Reads the file (a second), so never on the event loop."""
    try:
        path = published_file(inbox)
        return _cached(path, fingerprint(inbox)) if path is not None else None
    except OSError as exc:
        log.warning("SNCF change times not read (%s)", type(exc).__name__)
        return None


@lru_cache(maxsize=2)
def _cached(path: Path, _fingerprint: str) -> SncfTimes | None:
    try:
        return read(path)
    except (ValueError, OSError, csv.Error, zipfile.BadZipFile) as exc:
        log.warning("SNCF change times unreadable: %s (%s)", path.name, type(exc).__name__)
        return None


def build_notes(inbox: Path) -> list[str]:
    """What a build's log says of a session's file that cannot be read."""
    if fingerprint(inbox) == "none" or times_of(inbox) is not None:
        return []
    return ["SNCF's times to change cannot be read: its stops get the time of any other stop"]


def minimums_of(journey: CanonicalJourney, times: SncfTimes) -> dict[int, int]:
    """`{leg boarded: minutes}` for the journey's changes from one SNCF stop to another,
    `FORBIDDEN` among the values."""
    found: dict[int, int] = {}
    for change in journey.transfers:
        if change.alight_at is None or change.board_at is None:
            continue
        arrival, departure = stop_of(change.alight_at.ref), stop_of(change.board_at.ref)
        if arrival is None or departure is None:
            continue
        minutes = times.minutes(arrival, departure)
        if minutes is not None:
            found[change.to_leg] = minutes
    return found
