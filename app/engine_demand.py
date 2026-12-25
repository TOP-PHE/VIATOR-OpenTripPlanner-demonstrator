"""Engines started on demand (docs/multimodal-sessions-design.md, step 5).

A serving session whose config says `engine_on_demand: true` does not keep its
engine running. The worker keeps only the `ENGINES_ON_DEMAND_MAX_RUNNING` most
recently used of those engines up (default 1) and stops the others, so such a
session costs disk, not memory. A session without the setting is never touched
here: its engine runs all the time, as before.

Three parts, none of which talks to docker itself:

* **the record of use**: one empty file per session, `<state dir>/<sid>.used`,
  whose modification time is the last use. `mark_used` writes it (web for a
  journey search, the coverage executor before a run's pairs); the worker reads
  them with `last_used`. Files and not a table: web and worker already share
  `/data/generated` (the reload trigger lives there), and nothing else reads it.
* **the rule** (`decide`, pure): which engines to start and which to stop.
  An engine a running coverage run asks is *pinned*: it is always kept, even
  past the maximum, and never stopped for another session's search. The other
  places go to the most recently used.
* **the loop** (`DemandLoop`): the worker's thread, which asks which engines
  run, applies the rule every `POLL_SECONDS`, and does nothing while a
  max-memory rebuild holds every engine down. The docker calls are passed in,
  so the loop is tested without the worker.

`ready` is what a caller awaits before it asks an on-demand engine: it records
the use, then waits until the engine answers or the wait is over.

What starts an engine: a search of that one session (`/plan`, or a fan-out
that asks a single session) and a coverage run. A fan-out over several sessions
starts nothing (it would stop one on-demand engine to start the next at every
search); it asks the engines that run and says which ones are stopped.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# The session config key. A bool; absent = the engine runs all the time.
ON_DEMAND = "engine_on_demand"

# The execution `reason` of a search whose on-demand engine gave no answer.
NOT_READY = "engine_not_ready"

STATE_DIR = Path("/data/generated/engine-demand")
_USED_SUFFIX = ".used"

# A session id as a file name: the API only creates slugs, and nothing else is
# ever written to or read from the state directory.
_FILE_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", re.ASCII)

POLL_SECONDS = 5.0
PROBE_EVERY_S = 3.0
PROBE_TIMEOUT_S = 3.0

DEFAULT_MAX_RUNNING = 1


def wants_on_demand(config: Mapping[str, Any] | None) -> bool:
    """True when the session's config asks for an engine started on demand."""
    return config is not None and config.get(ON_DEMAND) is True


# ── the record of use ────────────────────────────────────────────────


def _used_file(session_id: str, state_dir: Path | None) -> Path | None:
    if not _FILE_SAFE_ID.fullmatch(session_id):
        return None
    return (state_dir or STATE_DIR) / f"{session_id}{_USED_SUFFIX}"


def mark_used(session_id: str, state_dir: Path | None = None, *, now: float | None = None) -> bool:
    """Record that the session's engine is wanted now. False when it could not
    be written (the caller goes on: the engine is then simply not started)."""
    path = _used_file(session_id, state_dir)
    if path is None:
        log.warning("engine demand: session id not usable as a file name, use not recorded")
        return False
    stamp = time.time() if now is None else now
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
        os.utime(path, (stamp, stamp))
    except OSError as exc:
        log.warning("engine demand: use not recorded (%s)", type(exc).__name__)
        return False
    return True


def last_used(state_dir: Path | None = None) -> dict[str, float]:
    """Each session's last recorded use (seconds since the epoch)."""
    folder = state_dir or STATE_DIR
    used: dict[str, float] = {}
    try:
        entries = list(folder.iterdir())
    except OSError:
        return used
    for entry in entries:
        if entry.suffix != _USED_SUFFIX or not _FILE_SAFE_ID.fullmatch(entry.stem):
            continue
        try:
            used[entry.stem] = entry.stat().st_mtime
        except OSError:
            continue
    return used


def forget(session_id: str, state_dir: Path | None = None) -> None:
    """Drop a session's record of use (the session is gone)."""
    path = _used_file(session_id, state_dir)
    if path is not None:
        path.unlink(missing_ok=True)


# ── the rule ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Decision:
    """What the loop does with the on-demand engines: session ids, in order."""

    start: tuple[str, ...] = ()
    stop: tuple[str, ...] = ()
    keep: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.start or self.stop)


def decide(
    on_demand: Iterable[str],
    *,
    running: Iterable[str],
    used: Mapping[str, float],
    pinned: Iterable[str] = (),
    max_running: int = DEFAULT_MAX_RUNNING,
) -> Decision:
    """Which on-demand engines to start and to stop.

    Kept: every pinned engine, whatever the maximum, then the most recently
    used of the others while places are left (`max_running` counts the pinned
    ones). An engine never used is not kept. A session outside `on_demand` is
    in neither list.
    """
    sessions = sorted(set(on_demand))
    known = set(sessions)
    wanted_pins = set(pinned)
    pins = [sid for sid in sessions if sid in wanted_pins]
    places = max(0, max_running - len(pins))
    by_last_use = sorted(
        (sid for sid in sessions if sid in used and sid not in pins),
        key=lambda sid: (-used[sid], sid),
    )
    keep = [*pins, *by_last_use[:places]]
    up = set(running) & known
    return Decision(
        start=tuple(sid for sid in keep if sid not in up),
        stop=tuple(sid for sid in sessions if sid in up and sid not in keep),
        keep=tuple(keep),
    )


# ── the loop ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Engine:
    """An on-demand session and its compose service (`motis-<sid>`, `otp-<sid>`)."""

    session_id: str
    service: str


@dataclass
class DemandLoop:
    """The worker's thread. Every callable is the worker's; none is docker here.

    `engines` lists the serving on-demand sessions, `always_on` the services of
    the serving sessions without the setting, `pinned` the sessions a running
    coverage run asks, `running` the services of a list that have a running
    container (None when docker could not be asked), `paused` whether a
    max-memory rebuild holds the engines down.
    """

    engines: Callable[[], list[Engine]]
    pinned: Callable[[], set[str]]
    max_running: Callable[[], int]
    running: Callable[[list[str]], list[str] | None]
    start: Callable[[list[str]], None]
    stop: Callable[[list[str]], None]
    paused: Callable[[], bool] = lambda: False
    always_on: Callable[[], list[str]] = list
    state_dir: Path | None = None
    sleep: Callable[[float], None] = time.sleep
    _on_demand_before: dict[str, str] = field(default_factory=dict)

    def tick(self) -> Decision | None:
        """One pass. None when nothing could be decided (no on-demand session,
        a max-memory rebuild, or docker not answering)."""
        engines = self.engines()
        services = {e.session_id: e.service for e in engines}
        self._start_those_no_longer_on_demand(services)
        if not engines or self.paused():
            return None
        up_services = self.running(list(services.values()))
        if up_services is None:
            return None
        up = {sid for sid, service in services.items() if service in set(up_services)}
        decision = decide(
            services,
            running=up,
            used=last_used(self.state_dir),
            pinned=self.pinned(),
            max_running=self.max_running(),
        )
        # Stop first: the memory an engine frees is what the next one needs.
        if decision.stop:
            log.info("engine demand: stopping %s", _names(decision.stop))
            self.stop([services[sid] for sid in decision.stop])
        if decision.start:
            log.info("engine demand: starting %s", _names(decision.start))
            self.start([services[sid] for sid in decision.start])
        return decision

    def _start_those_no_longer_on_demand(self, services: dict[str, str]) -> None:
        """A session whose setting was just removed runs all the time again:
        start its engine if it is still serving (this process saw it on demand)."""
        left = {
            sid: service for sid, service in self._on_demand_before.items() if sid not in services
        }
        self._on_demand_before = dict(services)
        if not left or self.paused():
            return
        still_serving = set(self.always_on())
        back = [service for service in left.values() if service in still_serving]
        if back:
            log.info("engine demand: %s run all the time again, starting", _names(back))
            self.start(back)

    def serve_forever(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("engine demand: pass failed")
            self.sleep(POLL_SECONDS)


def _names(values: Iterable[str]) -> str:
    """Names for a log line, line breaks removed (they come from the database)."""
    return " ".join(v.replace("\r", "").replace("\n", "") for v in values)


# ── waiting for an engine ────────────────────────────────────────────


@dataclass(frozen=True)
class NotReady:
    """An on-demand engine gave no answer. `starting` says whether this call
    asked for it to be started (False: a fan-out over several sessions)."""

    starting: bool
    waited_s: int = 0

    def detail(self) -> str:
        """One line for the journey page and the stored execution."""
        if not self.starting:
            return "engine stopped (started on demand): search this session alone to start it"
        return (
            f"engine still starting after {self.waited_s} s, or its place is held by "
            f"another session: search again in a few minutes"
        )


async def ready(
    session_id: str,
    url: str,
    *,
    wait_s: float,
    probe: Callable[[str], Awaitable[bool]],
    start: bool = True,
    state_dir: Path | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> NotReady | None:
    """None when the session's engine answers at `url`, else why not.

    With `start`, the use is recorded first (the worker then starts the engine
    and stops the least recently used one) and the engine is asked every
    `PROBE_EVERY_S` for up to `wait_s`. Without it nothing is started: the use
    is recorded only when the engine already answers, so that an engine being
    used is not the next one stopped.
    """
    began = clock()
    if start:
        await asyncio.to_thread(mark_used, session_id, state_dir)
    while True:
        if await probe(url):
            if not start:
                await asyncio.to_thread(mark_used, session_id, state_dir)
            return None
        if not start or clock() - began + PROBE_EVERY_S > wait_s:
            return NotReady(starting=start, waited_s=int(clock() - began))
        await sleep(PROBE_EVERY_S)
