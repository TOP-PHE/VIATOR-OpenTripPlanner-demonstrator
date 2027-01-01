"""What a MOTIS build takes from an earlier one (docs/multimodal-sessions-design.md, step 3).

Two things:

- **The streets and the places of an unchanged map.** The tasks `osr` (streets)
  and `adr` (places and addresses) depend on the OSM file only, and took 28 of
  the 42 minutes of the France + Switzerland + Germany build. They are copied
  from the session's last build made with the same OSM file and the same MOTIS.
- **The finished tasks of a build that failed.** Its folder is set aside under
  `_unfinished`, one per session. The next build takes it whole when nothing it
  reads has changed, and goes on from the task that failed; when a timetable or
  a setting has changed, it takes the streets and the places only.

What this rests on, read in the source of MOTIS 2.11.2 (`src/import.cc`) and of
the two libraries it pins (osr 5b0f1bf, adr af7aa0a):

- a task that ends writes `meta/<task>.json`, hashes of its inputs, settings and
  version; an import skips a task whose file still matches, whatever the folder
  is called. MOTIS therefore has the last word: a folder brought here by mistake
  is rebuilt, not used;
- `osr` and `adr` depend on no other task, and hash the OSM file, their own
  version and, for `adr`, whether geocoding is on;
- `adr_extend`, which adds the stops to the places, writes inside `adr/`. It
  reads `t.bin`, which it leaves as it is, and empties the other files it writes
  before it starts: on a folder it has already been through, it does the same
  work as on a fresh one.

**Copied, never hard-linked.** `adr_extend` opens its files with `w+`, which
empties them in place: on a hard link it would empty the files of the engine in
service.

A folder says what it was made from in `viator-build.json`. One without it (any
build before this module) gives nothing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import disk_guard
from .motis_build import size_label
from .storage import UNFINISHED_DIR, path_size

log = logging.getLogger(__name__)

STATE_FILE = "viator-build.json"
_META_DIR = "meta"
CONFIG_FILE = "config.yml"
_BUILD_DIR_RE = re.compile(r"^\d{8}-\d{6}$")

# The tasks that read the map only, and the folder each one writes.
_MAP_TASKS: dict[str, str] = {"osr": "osr", "adr": "adr"}
_MAP_TASK_LABELS = {"osr": "streets", "adr": "places"}
_TIMETABLE_TASK = "tt"

# The timetables of a build start on the day they were read (`first_day: TODAY`).
# An older set-aside build still gives its streets.
RESUME_MAX_AGE_SECONDS = 48 * 3600


@dataclass
class _State:
    """`viator-build.json`."""

    map_key: str
    inputs_key: str
    # Tasks copied from a build that still exists: no reason to set a folder aside.
    copied: list[str] = field(default_factory=list)
    # Written when the folder is set aside.
    saved_at: float | None = None
    # The log lines of the feeds MOTIS refused: they are out of its config.yml.
    left_out: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Begun:
    """What `begin` did: lines for the job log, and the lines of the feeds the
    interrupted build had already left out (they stay out of this one)."""

    notes: list[str]
    left_out: list[str]


# ───────────────────────── what a build is made from ─────────────────────────


def _stamp(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def key_of_map(engine: str, osm_file: Path) -> str:
    """Names the OSM file and the MOTIS that reads it. A file replaced by an
    identical one gets another key: the streets are then built again."""
    return f"{engine}|{_stamp(osm_file)}"


def key_of_inputs(map_key: str, config_text: str, timetables: Iterable[Path]) -> str:
    """Names everything the import reads: the map, the configuration VIATOR
    settled on and each timetable file."""
    parts = [map_key, config_text, *(f"{p}|{_stamp(p)}" for p in timetables)]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


# ───────────────────────── the folder's own notes ─────────────────────────


def _read_state(folder: Path) -> _State | None:
    try:
        raw = json.loads((folder / STATE_FILE).read_text(encoding="utf-8"))
        return _State(**raw)
    except (OSError, ValueError, TypeError):
        return None


def _write_state(folder: Path, state: _State) -> None:
    (folder / STATE_FILE).write_text(json.dumps(asdict(state)), encoding="utf-8")


def _meta(folder: Path, task: str) -> Path:
    return folder / _META_DIR / f"{task}.json"


def _has(folder: Path, task: str) -> bool:
    """True when a map task is finished in this folder."""
    return _meta(folder, task).is_file() and (folder / _MAP_TASKS[task]).is_dir()


def _finished(folder: Path) -> set[str]:
    return {p.stem for p in (folder / _META_DIR).glob("*.json")}


# ───────────────────────── before the import ─────────────────────────


def begin(
    staging: Path,
    motis_root: Path,
    *,
    map_key: str,
    inputs_key: str,
    now: Callable[[], float] = time.time,
) -> Begun:
    """Put in `staging`, a build folder holding its config.yml and nothing else
    yet, what an earlier build of the session has already done. The folder set
    aside by a failed build is used up or deleted, never left behind."""
    unfinished = motis_root / UNFINISHED_DIR
    notes: list[str] = []
    left_out: list[str] = []
    state = _State(map_key, inputs_key)
    earlier = _read_state(unfinished)
    if earlier is not None and earlier.map_key == map_key:
        if _can_resume(unfinished, earlier, inputs_key, now()) and _take_whole(unfinished, staging):
            state.copied = earlier.copied
            left_out = earlier.left_out
            notes.append(
                "motis: goes on from the build that failed, nothing it reads has changed: "
                f"{', '.join(sorted(_finished(staging)))} already done"
            )
        else:
            taken = [t for t in _MAP_TASKS if _move_task(unfinished, staging, t)]
            if taken:
                notes.append(f"motis: {_named(taken)} kept from the build that failed, same map")
    shutil.rmtree(unfinished, ignore_errors=True)
    notes += _copy_from_earlier_builds(staging, motis_root, state)
    _write_state(staging, state)
    return Begun(notes, left_out)


def _named(tasks: Iterable[str]) -> str:
    return " and ".join(f"{_MAP_TASK_LABELS[t]} ({t})" for t in tasks)


def _can_resume(unfinished: Path, earlier: _State, inputs_key: str, now: float) -> bool:
    return (
        earlier.inputs_key == inputs_key
        and _TIMETABLE_TASK in _finished(unfinished)
        and (unfinished / CONFIG_FILE).is_file()
        and earlier.saved_at is not None
        and now - earlier.saved_at < RESUME_MAX_AGE_SECONDS
    )


def _take_whole(unfinished: Path, staging: Path) -> bool:
    """`unfinished` becomes the build's folder, its config.yml included (the
    feeds MOTIS refused are already out of it)."""
    fresh = staging.with_name(f"{staging.name}.fresh")
    try:
        staging.rename(fresh)
    except OSError as exc:
        log.warning("MOTIS build not resumed (%s)", type(exc).__name__)
        return False
    try:
        unfinished.rename(staging)
    except OSError as exc:
        log.warning("MOTIS build not resumed (%s)", type(exc).__name__)
        fresh.rename(staging)
        return False
    shutil.rmtree(fresh, ignore_errors=True)
    return True


def _move_task(source: Path, staging: Path, task: str) -> bool:
    if not _has(source, task):
        return False
    return _bring(source, staging, task, lambda src, dest: src.rename(dest))


def _copy_task(source: Path, staging: Path, task: str) -> bool:
    return _bring(source, staging, task, lambda src, dest: shutil.copytree(src, dest))


def _bring(source: Path, staging: Path, task: str, put: Callable[[Path, Path], object]) -> bool:
    """One map task's folder, then its meta file: MOTIS takes a task as done on
    the meta file alone, so it comes last. Nothing stays of a failed attempt."""
    folder = staging / _MAP_TASKS[task]
    try:
        put(source / _MAP_TASKS[task], folder)
        _meta(staging, task).parent.mkdir(exist_ok=True)
        shutil.copyfile(_meta(source, task), _meta(staging, task))
        return True
    except OSError as exc:  # shutil.Error is one
        log.warning("MOTIS task %s not taken from an earlier build (%s)", task, type(exc).__name__)
        _meta(staging, task).unlink(missing_ok=True)
        shutil.rmtree(folder, ignore_errors=True)
        return False


def _copy_from_earlier_builds(staging: Path, motis_root: Path, state: _State) -> list[str]:
    notes: list[str] = []
    for source in _earlier_builds(motis_root, staging):
        missing = [t for t in _MAP_TASKS if not _has(staging, t)]
        if not missing:
            break
        made_from = _read_state(source)
        if made_from is None or made_from.map_key != state.map_key:
            continue
        started = time.monotonic()
        taken = [t for t in missing if _has(source, t) and _copy_task(source, staging, t)]
        if taken:
            state.copied = [*state.copied, *taken]
            size = sum(path_size(staging / _MAP_TASKS[t]) for t in taken)
            notes.append(
                f"motis: {_named(taken)} copied from build {source.name}, same map "
                f"({size_label(size)} in {time.monotonic() - started:.0f} s)"
            )
    return notes


def _earlier_builds(motis_root: Path, staging: Path) -> list[Path]:
    """The session's other build folders: the one in service first, then the
    latest first."""
    current = motis_root / "current"
    try:
        serving = current.readlink().name if current.is_symlink() else ""
    except OSError:
        serving = ""
    builds = [
        p
        for p in motis_root.iterdir()
        if _BUILD_DIR_RE.match(p.name) and p.is_dir() and p.name != staging.name
    ]
    builds.sort(key=lambda p: p.name, reverse=True)
    return sorted(builds, key=lambda p: p.name != serving)


# ───────────────────────── after a failure ─────────────────────────


def set_aside(
    staging: Path,
    motis_root: Path,
    *,
    left_out: list[str],
    min_free_gb: int,
    now: Callable[[], float] = time.time,
) -> str | None:
    """Keep what a failed build finished, for the next one. Returns the line for
    the job log, or None when there is nothing worth keeping or too little disk
    left: the caller then deletes the folder, as it did for every failure before.

    One folder per session, and only while the disk keeps twice the room under
    which a running build is stopped (BUILD_MIN_FREE_GB): failed builds filled
    the disk on 2026-10-01."""
    state = _read_state(staging)
    finished = _finished(staging)
    if state is None or not finished - set(state.copied):
        return None
    timetables_read = _TIMETABLE_TASK in finished
    _drop_unfinished_parts(staging, finished, keep_all=timetables_read)
    free = disk_guard.free_bytes(motis_root)
    if free is not None and free < 2 * min_free_gb * disk_guard.GB:
        return None
    state.saved_at = now()
    state.left_out = left_out
    _write_state(staging, state)
    unfinished = motis_root / UNFINISHED_DIR
    shutil.rmtree(unfinished, ignore_errors=True)
    size = size_label(path_size(staging))
    staging.rename(unfinished)
    what = ", ".join(sorted(finished))
    return f"kept for the next build: {what} ({size}). " + (
        "It goes on from there if no timetable, map or setting changes, and keeps the "
        "streets and places if only the map is the same"
        if timetables_read
        else "It uses them if the map is the same"
    )


def _drop_unfinished_parts(staging: Path, finished: set[str], *, keep_all: bool) -> None:
    """MOTIS's logs (a looping import wrote 2 GiB of them a minute, 2026-11-29)
    and a map task's folder left half-written. Without the timetables nothing
    but the map tasks can be used again: the rest goes too."""
    for child in sorted(staging.iterdir()):  # read whole before anything is deleted
        task = next((t for t, name in _MAP_TASKS.items() if name == child.name), None)
        if task is not None:
            keep = task in finished
        elif child.name in (_META_DIR, STATE_FILE):
            keep = True
        else:
            keep = keep_all and child.name != "logs"
        if keep:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)
