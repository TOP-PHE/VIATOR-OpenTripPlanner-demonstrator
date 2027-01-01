"""A session's own MOTIS settings, written into the build's `config.yml`.

`motis config <osm> <feeds...>` writes a `config.yml` with MOTIS's choices
(read in MOTIS 2.11.2's `src/config.cc`, `config::read_simple`): street
routing, geocoding and reverse geocoding on when an OSM file is given, the
timetable with `railviz` and `with_shapes` on, and `osr_footpath` **off**.
Until this module VIATOR only removed the `tiles:` block and gave the NeTEx
datasets a time zone (`worker._strip_tiles_block`, `app/motis_timezones.py`).

A session's config key `motis_import` holds the settings its operator chose,
each true or false; one left out keeps what MOTIS wrote:

| Setting     | `config.yml`                               | What it costs or gives |
|-------------|--------------------------------------------|------------------------|
| `footpaths` | `osr_footpath`                             | Walks between nearby stops computed on the streets (import task `osr_footpath`). Longer import. The searches do not use them (design document, step 4). |
| `shapes`    | `timetable.with_shapes`                    | The exact route of each trip from the feeds' shapes, for a map. VIATOR draws none. |
| `railviz`   | `timetable.railviz`                        | The index of the live map of vehicles (`map/trips`), built at each start of the engine and held in memory. VIATOR does not call it. |
| `geocoding` | `geocoding` and `reverse_geocoding`        | MOTIS's place search (import tasks `adr`, `adr_extend`). VIATOR's search box asks it for the stops the station list lacks (`app/api/geocode.py`). |
| `merge_duplicates` | `timetable.merge_dupes_inter_src`   | The same trip given by two feeds runs once. Off in MOTIS. See below. |

**What MOTIS calls a duplicate** (nigiri 0a08a1c, `loader/merge_duplicates.cc`
and `build_footpaths.cc`, read 2026-12-25): two trips of different feeds
with the same number of stops, each stop of one linked by MOTIS to the stop
of the other at the same rank (its own linking of nearby stops), the same
first departure minute, times that differ in all by less than one minute a
stop, and at least one common day. On the common days one of the two no
longer runs; a trip only one feed carries is untouched. Stops the two feeds
place too far apart for MOTIS to link are not compared: such a trip stays
double.

**The time to change at a NeTEx stop.** MOTIS reads no time to change in a
NeTEx feed (nigiri 0a08a1c): each NeTEx stop takes `timetable.default_transfer_time`,
two minutes unless the file says otherwise, one value for the whole timetable.
A build whose inbox holds a NeTEx file writes four there (`change_minutes`,
`set_change_minutes`), the owner's rule for a stop without a published time.
The GTFS copy then writes the two minutes of the GTFS stops that must keep
them (`gtfs_change_times.plan`). Not a session setting: it follows the files.

The file is edited as text, line by line, like the two edits before it:
MOTIS's YAML is plain (no anchors, no flow style) and the worker has no YAML
library. Pure functions; `apply` is the only one that touches a file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import gtfs_change_times

# The session config key.
_UTF8 = "utf-8"
MOTIS_IMPORT = "motis_import"
# MOTIS's key for the time to change at a stop whose feed gives it none.
CHANGE_KEY = "default_transfer_time"

_TIMETABLE = "timetable"


@dataclass(frozen=True)
class Setting:
    """One choice: where it goes in `config.yml` and how the log names it."""

    keys: tuple[str, ...]
    in_timetable: bool
    label: str


SETTINGS: dict[str, Setting] = {
    "footpaths": Setting(("osr_footpath",), False, "walks between stops on the streets"),
    "shapes": Setting(("with_shapes",), True, "exact route shapes"),
    "railviz": Setting(("railviz",), True, "live map index"),
    "geocoding": Setting(("geocoding", "reverse_geocoding"), False, "place search"),
    "merge_duplicates": Setting(
        ("merge_dupes_inter_src",), True, "merging of a trip two feeds give"
    ),
}

_KEY_LINE_RE = re.compile(r"^(?P<indent> *)(?P<key>[A-Za-z_]+):(?P<value>.*)$")


def check_settings(value: Any) -> dict[str, bool]:
    """The settings of a session's `motis_import`, checked. `ValueError` on
    anything but a mapping of known names to true or false."""
    if not isinstance(value, dict):
        raise ValueError(f"{MOTIS_IMPORT} must be a mapping of settings to true or false")
    out: dict[str, bool] = {}
    for name, chosen in value.items():
        if name not in SETTINGS:
            known = ", ".join(sorted(SETTINGS))
            raise ValueError(f"{MOTIS_IMPORT}: unknown setting {name!r} (known: {known})")
        if not isinstance(chosen, bool):
            raise ValueError(f"{MOTIS_IMPORT}.{name} must be true or false")
        out[name] = chosen
    return out


def settings_of(config: object) -> dict[str, bool]:
    """A session config's settings, or none when the key is absent or not
    valid (a build never fails over it)."""
    if not isinstance(config, dict) or MOTIS_IMPORT not in config:
        return {}
    try:
        return check_settings(config[MOTIS_IMPORT])
    except ValueError:
        return {}


def _yaml(value: bool | int) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def change_minutes(inbox_root: Path) -> int:
    """What MOTIS counts at a stop whose feed gives it no time, in a build of
    this inbox: four minutes when it holds a NeTEx file, else MOTIS's own two."""
    try:
        has_netex = any((inbox_root / "netex").glob("*.zip"))
    except OSError:
        has_netex = False
    if has_netex:
        return gtfs_change_times.UNPUBLISHED_MINUTES
    return gtfs_change_times.ENGINE_DEFAULT_MINUTES


def set_change_minutes(config_yml: Path, minutes: int) -> list[str]:
    """Write `timetable.default_transfer_time` into the build's `config.yml`
    when it is not MOTIS's own two minutes; the notes for the job log."""
    if minutes == gtfs_change_times.ENGINE_DEFAULT_MINUTES:
        return []
    doc = _Document(config_yml.read_text(encoding=_UTF8))
    if doc.timetable_at is None:
        return [f"motis: {CHANGE_KEY} not written (the configuration has no timetable)"]
    doc.set_in_timetable(CHANGE_KEY, minutes)
    # `config_yml` is the build's own staging file, as in `apply`.
    # pythonsecurity:S2083 suppressed.
    config_yml.write_text(doc.text(), encoding=_UTF8)  # NOSONAR
    return [
        f"motis: {minutes} min to change at a stop whose feed gives no time "
        f"(timetable.{CHANGE_KEY}): MOTIS reads none in a NeTEx feed. The GTFS stops "
        f"that keep {gtfs_change_times.ENGINE_DEFAULT_MINUTES} min have them in writing"
    ]


class _Document:
    """The lines of a MOTIS `config.yml`, with what the settings need to know
    about them: the top-level keys and the direct children of `timetable:`."""

    def __init__(self, text: str) -> None:
        self.lines = text.splitlines()
        self.top: dict[str, int] = {}
        self.timetable: dict[str, int] = {}
        self.timetable_at: int | None = None
        self._read()

    def _read(self) -> None:
        self.top, self.timetable, self.timetable_at = {}, {}, None
        section: str | None = None
        for at, line in enumerate(self.lines):
            m = _KEY_LINE_RE.match(line)
            if m is None:
                continue
            indent = len(m.group("indent"))
            if indent == 0:
                section = m.group("key")
                self.top[section] = at
                if section == _TIMETABLE:
                    self.timetable_at = at
            elif indent == 2 and section == _TIMETABLE:
                self.timetable[m.group("key")] = at

    def value(self, key: str) -> str | None:
        """A top-level key's text after the colon, None when the key is absent."""
        at = self.top.get(key)
        if at is None:
            return None
        m = _KEY_LINE_RE.match(self.lines[at])
        return m.group("value").strip() if m else None

    def set_top(self, key: str, value: bool) -> None:
        line = f"{key}: {_yaml(value)}"
        if key in self.top:
            self.lines[self.top[key]] = line
        else:
            self.lines.append(line)
        self._read()

    def set_in_timetable(self, key: str, value: bool | int) -> None:
        line = f"  {key}: {_yaml(value)}"
        if key in self.timetable:
            self.lines[self.timetable[key]] = line
        elif self.timetable_at is not None:
            self.lines.insert(self.timetable_at + 1, line)
        self._read()

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


def _refusal(doc: _Document, name: str, chosen: bool) -> str | None:
    """Why MOTIS would refuse this choice with this file (`config::verify`),
    None when it would not."""
    setting = SETTINGS[name]
    if setting.in_timetable and doc.timetable_at is None:
        return "the configuration has no timetable"
    if name == "footpaths" and chosen:
        if doc.timetable_at is None:
            return "the configuration has no timetable"
        if doc.value("street_routing") in (None, "false"):
            return "it needs street routing, which needs an OSM file"
    if name == "shapes" and not chosen and "route_shapes" in doc.timetable:
        return "the configuration asks for routed shapes, which need them"
    return None


def rewrite(text: str, settings: dict[str, bool]) -> tuple[str, list[str]]:
    """`text` with the settings written in, and one log note per setting.
    A choice MOTIS would refuse is left out, and its note says why."""
    doc = _Document(text)
    notes: list[str] = []
    for name in SETTINGS:
        if name not in settings:
            continue
        chosen = settings[name]
        setting = SETTINGS[name]
        why = _refusal(doc, name, chosen)
        if why is not None:
            notes.append(f"motis setting: {setting.label} left as MOTIS wrote it ({why})")
            continue
        for key in setting.keys:
            if setting.in_timetable:
                doc.set_in_timetable(key, chosen)
            else:
                doc.set_top(key, chosen)
        where = ("timetable." if setting.in_timetable else "") + setting.keys[0]
        notes.append(f"motis setting: {setting.label} {'on' if chosen else 'off'} ({where})")
    return doc.text(), notes


def apply(config_yml: Path, settings: dict[str, bool]) -> list[str]:
    """Write a session's settings into the build's `config.yml`; the notes
    for the job log. With no setting the file is not touched."""
    if not settings:
        return []
    text, notes = rewrite(config_yml.read_text(encoding=_UTF8), settings)
    # `config_yml` is the build's own staging file (see
    # `worker._strip_tiles_block`): a validated session id and a timestamp.
    # pythonsecurity:S2083 suppressed.
    config_yml.write_text(text, encoding=_UTF8)  # NOSONAR
    return notes
