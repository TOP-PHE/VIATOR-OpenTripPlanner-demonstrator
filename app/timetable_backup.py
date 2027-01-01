"""NeTEx first, GTFS as backup: which file of a pair a MOTIS build reads.

The owner's choice of 2027-01-01: where an operator publishes its timetable in
NeTEx and in GTFS, VIATOR tries the NeTEx file and keeps the GTFS one as a
backup. A provider that is the backup of another says so with `backup_for`
(`ingestion.BACKUP_FOR`); both are refreshed like any provider, and both files
sit in the session's inbox.

A build gives MOTIS one file of the two, never both (the same trips twice):

- the other provider's file, when there is one MOTIS can be given;
- the backup's, when that file is missing, when its structure check (made at
  download, `app/netex_structure.py`) shows no course MOTIS reads, when MOTIS
  refused it alone in a trial (`Trials`), or when MOTIS refuses it during the
  import (`app/motis_refused.py` then puts the backup in its place).

A trial is one small import of the file alone, without the map: a refusal is
then found in seconds, where the session's own import would have to be run
again from its start for each refused file. Its verdict is kept for that very
file, so a build tries only what is new. A refusal met during the import is
kept the same way. A kept refusal is tried again after `REFUSAL_DAYS`: what
stopped MOTIS may have been the machine (a full disk) and not the file.

What none of this sees: a file MOTIS reads without an error and takes no trip,
or fewer trips, from. Nothing in MOTIS's output says so; the served engine does
(`GET /api/v6/map/stops` lists only the stations a vehicle serves).

Pure: no subprocess, no database. The worker runs the trials.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import ingestion

log = logging.getLogger(__name__)

# A file over this size is not tried alone: a trial reads the whole file, and
# for a large one that takes minutes at each new version, for feeds MOTIS has
# read for months. A refusal of such a file is met in the import (one more run
# of its timetable step) and kept from then on.
TRIAL_MAX_BYTES = 32 * 1024 * 1024
# The trials of one build stop after this long; the files left are not tried.
TRIAL_BUDGET_SECONDS = 30 * 60
# Part of a verdict's key: raise it to have every file tried again.
TRIAL_VERSION = 1
TRIAL_DIR = "_trial"
# A refusal is believed this long, then the file is tried again.
REFUSAL_DAYS = 7
_VERDICTS_FILE = "verdicts.json"
_REASON_MAX_CHARS = 200


@dataclass(frozen=True)
class Pair:
    """Two providers of one timetable."""

    primary: str  # provider ids
    backup: str
    primary_slot: str  # "<inbox subdir>/<file name>"
    backup_slot: str
    primary_state: str  # the fetch-state key of the primary's timetable


def slot_of(provider: dict[str, Any]) -> str:
    subdir, name = ingestion.provider_slot(provider)
    return f"{subdir}/{name}"


def pairs_of(providers: Iterable[dict[str, Any]]) -> list[Pair]:
    """The pairs of a normalised provider list: each provider naming another
    one with `backup_for`, and that other one."""
    listed = list(providers)
    by_id = {p["id"]: p for p in listed}
    pairs: list[Pair] = []
    for backup in listed:
        primary = by_id.get(backup.get(ingestion.BACKUP_FOR) or "")
        if primary is None:
            continue
        fmt = ingestion.provider_timetable_format(primary)
        pairs.append(
            Pair(
                primary=primary["id"],
                backup=backup["id"],
                primary_slot=slot_of(primary),
                backup_slot=slot_of(backup),
                primary_state=f"provider[{primary['id']}].timetable({fmt})",
            )
        )
    return pairs


def unreadable_reason(structure: object) -> str | None:
    """Why MOTIS would take no trip from a NeTEx file, read from the structure
    check stored with its download; None when the check does not say so (no
    check made included).

    MOTIS reads a course as a `ServiceJourney`, with its stops either in the
    `ServiceJourneyPattern` it names or as `Call`s of its own. A file with plain
    `JourneyPattern`s (the Nordic profile) gives it stations and no trip."""
    fingerprint = structure.get("fingerprint") if isinstance(structure, dict) else None
    elements = fingerprint.get("elements") if isinstance(fingerprint, dict) else None
    if not isinstance(elements, dict) or not elements:
        return None
    if not elements.get("ServiceJourney"):
        return "it holds no course (ServiceJourney)"
    if not elements.get("ServiceJourneyPattern") and not elements.get("Call"):
        return "its courses follow plain JourneyPatterns, which MOTIS does not read"
    return None


@dataclass(frozen=True)
class Held:
    """A file of a pair that the build does not give to MOTIS."""

    slot: str
    read_instead: str  # the other file of the pair
    is_backup: bool  # True: the backup, kept in reserve; False: a file its backup replaces
    reason: str = ""


@dataclass
class Choice:
    held: list[Held] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def held_slots(self) -> set[str]:
        return {h.slot for h in self.held}

    @property
    def reserve(self) -> dict[str, str]:
        """`{slot read: its backup's slot}`: what a refusal during the import
        can still be answered with."""
        return {h.read_instead: h.slot for h in self.held if h.is_backup}

    def replace(self, slot: str, reason: str) -> None:
        """`slot`, read so far, is left out and its backup read in its place."""
        for i, h in enumerate(self.held):
            if h.is_backup and h.read_instead == slot:
                self.held[i] = Held(slot, h.slot, is_backup=False, reason=reason)
                return

    def summary(self) -> list[str]:
        """The lines of the build log: how many backups stay in reserve, and
        each file its backup replaces, with the reason."""
        kept = sum(1 for h in self.held if h.is_backup)
        replaced = [h for h in self.held if not h.is_backup]
        lines = list(self.notes)
        if kept:
            lines.append(
                f"backups: {kept} backup files not given to MOTIS, the file they back up is read"
            )
        lines += [
            f"backup read: {_file(h.read_instead)} in place of {_file(h.slot)} ({h.reason})"
            for h in replaced
        ]
        if replaced:
            lines.append(
                f"backups: {len(replaced)} backup files read in place of the file they back up"
            )
        return lines


def _file(slot: str) -> str:
    return slot.rsplit("/", 1)[-1]


def choose(
    pairs: Iterable[Pair], present: Collection[str], unreadable: Mapping[str, str]
) -> Choice:
    """Which file of each pair the build reads. `present`: the slots that hold
    a file; `unreadable`: `{slot: why MOTIS would take no trip from it}`.

    A pair with one file missing holds nothing back: the file there is read."""
    choice = Choice()
    for pair in pairs:
        if pair.backup_slot not in present:
            continue
        if pair.primary_slot not in present:
            choice.notes.append(
                f"backup read: {_file(pair.backup_slot)}, {pair.primary} has no file yet"
            )
            continue
        reason = unreadable.get(pair.primary_slot)
        if reason:
            choice.held.append(
                Held(pair.primary_slot, pair.backup_slot, is_backup=False, reason=reason)
            )
        else:
            choice.held.append(Held(pair.backup_slot, pair.primary_slot, is_backup=True))
    return choice


# ───────────────────────── trials ─────────────────────────


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""
    at: float = 0.0  # when it was given, seconds since the epoch


def trial_key(image: str, read: Path) -> str | None:
    """Names one file as one MOTIS reads it: the engine, the file, its size
    and its time. None when the file cannot be read."""
    try:
        stat = read.stat()
    except OSError:
        return None
    return f"{TRIAL_VERSION}|{image}|{read.name}|{stat.st_size}|{stat.st_mtime_ns}"


def clip_reason(message: str) -> str:
    text = " ".join((message or "").split())
    return text if len(text) <= _REASON_MAX_CHARS else text[: _REASON_MAX_CHARS - 1] + "…"


class Trials:
    """The verdicts of the trials of a session, kept in
    `graphs/motis/<sid>/_trial/verdicts.json`."""

    def __init__(self, motis_root: Path):
        self._file = motis_root / TRIAL_DIR / _VERDICTS_FILE
        self._verdicts: dict[str, Verdict] = {}
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        for key, value in raw.items() if isinstance(raw, dict) else ():
            if isinstance(value, dict) and isinstance(value.get("ok"), bool):
                at = value.get("at")
                self._verdicts[str(key)] = Verdict(
                    value["ok"],
                    str(value.get("reason") or ""),
                    float(at) if isinstance(at, int | float) else 0.0,
                )

    def get(self, key: str | None, now: float | None = None) -> Verdict | None:
        """The verdict kept for the file, None when there is none or when it
        is a refusal older than `REFUSAL_DAYS`."""
        verdict = self._verdicts.get(key) if key else None
        if verdict is None or verdict.ok:
            return verdict
        age = (time.time() if now is None else now) - verdict.at
        return verdict if 0 <= age <= REFUSAL_DAYS * 86400 else None

    def record(self, key: str, verdict: Verdict, now: float | None = None) -> None:
        at = time.time() if now is None else now
        self._verdicts[key] = Verdict(verdict.ok, verdict.reason, at)

    def save(self, keep: Collection[str]) -> None:
        """Write the verdicts of the files still there (`keep`: their keys);
        best-effort, a lost file only costs the trials again."""
        kept = {k: v for k, v in self._verdicts.items() if k in keep}
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            self._file.write_text(
                json.dumps(
                    {
                        k: {"ok": v.ok, "reason": v.reason, "at": v.at}
                        for k, v in sorted(kept.items())
                    }
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("timetable trials: verdicts not saved (%s)", type(exc).__name__)


def wants_trial(read: Path) -> bool:
    """True for a file small enough to be tried alone."""
    try:
        return read.stat().st_size <= TRIAL_MAX_BYTES
    except OSError:
        return False
