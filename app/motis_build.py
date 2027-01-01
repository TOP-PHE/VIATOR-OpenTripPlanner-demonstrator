"""A MOTIS import run one task at a time (docs/multimodal-sessions-design.md, step 3).

`motis import` runs its tasks one after the other in one process and says
nothing of what each one cost. Here each task is its own `motis import
--filter <task>` container, so a build's log says, per task, how long it took,
how much memory its container held at most, and which task a failed build
stopped in.

What this rests on, read in MOTIS 2.11.2's source (`src/import.cc`,
`exe/main.cc`), the version `engine_versions` pins:

- the tasks are `tiles`, `osr`, `adr`, `tt`, `tbd`, `adr_extend`, `matches`,
  `osr_footpath`, `route_shapes`; `--filter X` runs X and whichever of the tasks
  it depends on are not done yet;
- a task that ends writes `meta/<task>.json` (hashes of its inputs and
  settings), and a later run skips a task whose file still matches: a task
  done in one container is not done again by the next one;
- `--filter` with a task the configuration does not enable stops MOTIS with
  `task <name> not found or disabled` (exit 1): read here as "not part of this
  build", never as a failure.

The last container runs `motis import` with no filter. Every task is then done,
so it does nothing, unless MOTIS has a task this list does not know: the build
ends with the same data as the one-container import either way.

Pure of the worker: the caller gives the import command and the function that
runs a command (`subprocess.run` in the worker, a fake in the tests).
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

# In an order that respects MOTIS's dependencies, so that each container runs
# one task: tbd needs tt; matches needs tt and osr; osr_footpath needs those
# and matches; adr_extend needs adr and tt; route_shapes needs tt and osr.
# `tiles` is absent: VIATOR removes the tiles block from the configuration.
STAGES: tuple[str, ...] = (
    "osr",
    "tt",
    "tbd",
    "matches",
    "osr_footpath",
    "adr",
    "adr_extend",
    "route_shapes",
)
# The closing container: no filter.
REMAINING = "remaining"

_DISABLED = re.compile(r"task \S+ not found or disabled")
# What MOTIS prints when every task asked for is done already (`fmt::println` of
# the tasks left to run, src/import.cc): app/motis_reuse.py brought it.
_NOTHING_TO_RUN = re.compile(r"^running tasks: \[\]\s*$", re.MULTILINE)
_MEMORY_SAMPLE_SECONDS = 5.0
# docker writes binary units; a decimal spelling is read as the same size.
_UNITS = {
    "B": 1,
    "KIB": 2**10,
    "MIB": 2**20,
    "GIB": 2**30,
    "TIB": 2**40,
    "KB": 2**10,
    "MB": 2**20,
    "GB": 2**30,
    "TB": 2**40,
}
_USAGE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?i?B)\b", re.IGNORECASE | re.ASCII)


Runner = Callable[..., Any]


@dataclass(frozen=True)
class StageResult:
    name: str
    # "done", "already done" (by an earlier build), "not enabled" (the
    # configuration has no such task) or "failed".
    outcome: str
    seconds: float
    peak_bytes: int | None = None
    exit_code: int = 0


@dataclass
class StagedImport:
    """What the worker reads in place of the one import's process: the exit
    status and output of the container that failed (or of the last one), the
    output of the ones before it, and one line per stage for the job's log."""

    returncode: int = 0
    stdout: str = ""
    stderr: str = ""
    stages: list[StageResult] = field(default_factory=list)

    @property
    def failed_stage(self) -> str | None:
        return next((s.name for s in self.stages if s.outcome == "failed"), None)

    def lines(self) -> list[str]:
        out = [f"motis stage {_stage_line(s)}" for s in self.stages]
        total = sum(s.seconds for s in self.stages)
        peaks = [s.peak_bytes for s in self.stages if s.peak_bytes is not None]
        summary = f"motis stages: {_duration(total)} in all"
        if peaks:
            summary += f", most memory held {size_label(max(peaks))}"
        out.append(summary)
        failed = self.failed_stage
        if failed is not None:
            out.append(f"motis import stopped in stage {failed}")
        return out


def is_disabled(stdout: str | None) -> bool:
    """True when MOTIS refused the filter because the configuration does not
    enable that task."""
    return bool(stdout) and _DISABLED.search(stdout or "") is not None


def parse_memory_usage(text: str) -> int | None:
    """Bytes of `docker stats`' memory column (`12.3GiB / 47GiB`): the part
    before the slash. None for anything else."""
    match = _USAGE.match(text or "")
    if match is None:
        return None
    factor = _UNITS.get(match.group(2).upper())
    return None if factor is None else int(float(match.group(1)) * factor)


def size_label(n: int) -> str:
    if n >= 2**30:
        return f"{n / 2**30:.1f} GiB"
    return f"{n / 2**20:.0f} MiB"


def _duration(seconds: float) -> str:
    whole = round(seconds)
    if whole < 60:
        return f"{whole} s"
    minutes, secs = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes} min {secs:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def _stage_line(stage: StageResult) -> str:
    if stage.outcome == "not enabled":
        return f"{stage.name}: not in this configuration"
    if stage.outcome == "already done":
        return f"{stage.name}: already done, not run again"
    text = f"{stage.name}: {stage.outcome} in {_duration(stage.seconds)}"
    if stage.peak_bytes is not None:
        text += f", most memory held {size_label(stage.peak_bytes)}"
    if stage.outcome == "failed":
        text += f" (exit {stage.exit_code})"
    return text


class MemoryWatch:
    """The most memory a named container held, asked of `docker stats` every
    few seconds while it runs. A sample, not a measure: a peak between two
    samples is missed, and docker's figure leaves out the file cache it can
    give back. Never fails a build: an error gives no figure."""

    def __init__(self, run: Runner, container_name: str | None, *, every: float | None = None):
        self._run = run
        self._name = container_name
        self._every = _MEMORY_SAMPLE_SECONDS if every is None else every
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.peak: int | None = None

    def __enter__(self) -> MemoryWatch:
        if self._name:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)

    def _loop(self) -> None:
        while not self._stop.wait(self._every):
            self.sample()

    def sample(self) -> None:
        try:
            proc = self._run(
                ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", self._name],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
        except Exception:  # sampling must never reach the build
            return
        if getattr(proc, "returncode", 1) != 0:
            return
        used = parse_memory_usage(getattr(proc, "stdout", "") or "")
        if used is not None and (self.peak is None or used > self.peak):
            self.peak = used


def run_staged(
    import_cmd: Sequence[str],
    *,
    run: Runner,
    container_name: str | None = None,
    stages: Sequence[str] = STAGES,
    clock: Callable[[], float] = time.monotonic,
    sample_every: float | None = None,
) -> StagedImport:
    """Run `import_cmd` (a complete `docker run … /motis import --data <dir>`)
    once per stage with `--filter <stage>`, then once with no filter. Stops at
    the first container that fails; a stage the configuration does not enable
    is passed over."""
    result = StagedImport()
    kept_output: list[str] = []
    for name in (*stages, REMAINING):
        cmd = list(import_cmd) if name == REMAINING else [*import_cmd, "--filter", name]
        started = clock()
        with MemoryWatch(run, container_name, every=sample_every) as watch:
            proc = run(cmd, capture_output=True, text=True, check=False)
        seconds = clock() - started
        stdout = proc.stdout or ""
        if proc.returncode != 0 and name != REMAINING and is_disabled(stdout):
            # Its output is MOTIS's refusal and the whole configuration: dropped.
            result.stages.append(StageResult(name, "not enabled", seconds))
            continue
        failed = proc.returncode != 0
        outcome = "done"
        if failed:
            outcome = "failed"
        elif name != REMAINING and _NOTHING_TO_RUN.search(stdout):
            outcome = "already done"
        result.stages.append(
            StageResult(
                name,
                outcome,
                seconds,
                peak_bytes=watch.peak,
                exit_code=proc.returncode,
            )
        )
        kept_output.append(f"--- motis import, stage {name} ---\n{stdout}")
        result.returncode = proc.returncode
        result.stderr = proc.stderr or ""
        if failed:
            break
    # The failed container's output is last, where the worker looks for
    # MOTIS's error message.
    result.stdout = "\n".join(kept_output)
    return result
