"""A MOTIS import that goes on without the feeds MOTIS refuses.

MOTIS stops its whole import on the first timetable file it cannot load, and
names it. The first France + Switzerland all-modes build (489 feeds, 26-27 Dec
2026) stopped three times in a row on one feed each time, for three reasons:
a byte order mark in a GeoJSON, an agency without a time zone, a zip no
loader recognises. Each one cost a rebuild to find.

Here a failed import whose message names a dataset of the build's config.yml
is run again without that dataset, up to `MAX_REFUSED` times. MOTIS itself is
the judge: nothing is guessed about a feed before MOTIS reads it. Each feed
left out gets a line in the job log, with MOTIS's reason. The feed stays in
the session and in its inbox; the next build tries it again.

A refused feed that has a backup held in reserve (`app/timetable_backup.py`,
"NeTEx first, GTFS as backup") is not left out: its backup's dataset takes its
place in config.yml, and the import is run again with it.

The messages, read in MOTIS 2.11.2's output:

- `failed to load <path>: <reason>`
- `no loader for <path> found`
- `unable to open zip at <path>, error=<n>`

Pure of the worker: the caller gives the function that runs one import.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_UTF8 = "utf-8"
MAX_REFUSED = 25

_REASON_MAX_CHARS = 200
_REFUSALS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"failed to load (?P<path>/\S+): (?P<why>.+)"), ""),
    (re.compile(r"no loader for (?P<path>/\S+) found"), "not a timetable MOTIS can read"),
    (re.compile(r"unable to open zip at (?P<path>/[^\s,]+)"), "MOTIS cannot open the zip"),
)
# A dataset's `path:` line as `motis config` writes it (unquoted, or quoted).
_PATH_LINE_RE = re.compile(r"""^(?P<indent> +)path: *["']?(?P<path>[^"'\s]+)["']? *$""")


@dataclass(frozen=True)
class Refusal:
    path: str  # as MOTIS names it, in the container
    reason: str

    @property
    def file(self) -> str:
        return self.path.rstrip("/").rsplit("/", 1)[-1]


def refused_dataset(message: str) -> Refusal | None:
    """The dataset MOTIS's error message names, with its reason; None when the
    message names none (a crash, a kill, another error)."""
    text = " ".join((message or "").split())
    for pattern, fixed_reason in _REFUSALS:
        match = pattern.search(text)
        if match is None:
            continue
        reason = fixed_reason or match.group("why")
        if len(reason) > _REASON_MAX_CHARS:
            reason = reason[: _REASON_MAX_CHARS - 1] + "…"
        return Refusal(match.group("path"), reason)
    return None


@dataclass(frozen=True)
class Backup:
    """A dataset held in reserve for another one."""

    path: str  # as MOTIS names it, in the container
    block: str  # its lines of config.yml, as `take_out` returned them

    @property
    def file(self) -> str:
        return self.path.rstrip("/").rsplit("/", 1)[-1]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _path_lines(lines: list[str]) -> list[tuple[int, str]]:
    """`(line number, path)` of each dataset's `path:` line."""
    return [
        (i, m.group("path"))
        for i, line in enumerate(lines)
        if (m := _PATH_LINE_RE.match(line.rstrip("\r\n")))
    ]


def _block(lines: list[str], at: int) -> tuple[int, int] | None:
    """`(first line, line after the last)` of the dataset whose `path:` line is
    line `at`: its name line and every line of its block."""
    key_indent = _indent(lines[at])
    # The dataset's name line: the nearest line above, less indented.
    start = at - 1
    while start >= 0 and (not lines[start].strip() or _indent(lines[start]) >= key_indent):
        start -= 1
    if start < 0:
        return None
    name_indent = _indent(lines[start])
    end = at + 1
    while end < len(lines) and (not lines[end].strip() or _indent(lines[end]) > name_indent):
        end += 1
    return start, end


def _name(line: str) -> str:
    return line.strip().rstrip(":").strip("\"'")


def _write(config_yml: Path, lines: list[str]) -> None:
    # `config_yml` is the build's own staging file (a validated session id and
    # a timestamp), as in `motis_timezones`. pythonsecurity:S2083 suppressed.
    config_yml.write_text("".join(lines), encoding=_UTF8)  # NOSONAR


def drop_dataset(config_yml: Path, path: str) -> str | None:
    """Remove from config.yml the dataset whose `path:` is `path`: its name
    line and every line of its block. Returns the dataset's name, or None,
    changing nothing, when no dataset has that path or it is the only one
    (an import with no timetable is not what the operator asked for)."""
    lines = config_yml.read_text(encoding=_UTF8).splitlines(keepends=True)
    paths = _path_lines(lines)
    at = next((i for i, p in paths if p == path), None)
    if at is None or len(paths) < 2:
        return None
    span = _block(lines, at)
    if span is None:
        return None
    start, end = span
    _write(config_yml, lines[:start] + lines[end:])
    return _name(lines[start])


def take_out(config_yml: Path, paths: Iterable[str]) -> dict[str, str]:
    """Remove from config.yml the datasets with these paths and return each
    one's lines, as written, by its path. A path no dataset has is skipped,
    and the file's last dataset is never removed."""
    taken: dict[str, str] = {}
    for path in paths:
        lines = config_yml.read_text(encoding=_UTF8).splitlines(keepends=True)
        listed = _path_lines(lines)
        at = next((i for i, p in listed if p == path), None)
        span = _block(lines, at) if at is not None and len(listed) > 1 else None
        if span is None:
            continue
        start, end = span
        taken[path] = "".join(lines[start:end])
        _write(config_yml, lines[:start] + lines[end:])
    return taken


def put_in_place(config_yml: Path, path: str, block: str) -> str | None:
    """Replace the dataset whose `path:` is `path` with `block`, another
    dataset's lines. Returns the replaced dataset's name, or None, changing
    nothing, when no dataset has that path."""
    lines = config_yml.read_text(encoding=_UTF8).splitlines(keepends=True)
    at = next((i for i, p in _path_lines(lines) if p == path), None)
    span = _block(lines, at) if at is not None else None
    if span is None or not block.strip():
        return None
    start, end = span
    new = block if block.endswith("\n") else block + "\n"
    _write(config_yml, [*lines[:start], new, *lines[end:]])
    return _name(lines[start])


def _tell(on_refused: Callable[[Refusal], None] | None, refusal: Refusal) -> None:
    """Never lets the listener stop the import."""
    if on_refused is None:
        return
    try:
        on_refused(refusal)
    except Exception as exc:
        log.warning("motis refusal not noted (%s)", type(exc).__name__)


class _Refused:
    """What one build does about the datasets MOTIS refuses, and says of it."""

    def __init__(
        self,
        config_yml: Path,
        reserve: Mapping[str, Backup] | None,
        on_refused: Callable[[Refusal], None] | None,
    ) -> None:
        self._config_yml = config_yml
        self._held = dict(reserve or {})
        self._on_refused = on_refused
        self._notes: list[str] = []
        self._files: list[str] = []
        self._replaced: list[str] = []

    @property
    def count(self) -> int:
        return len(self._files) + len(self._replaced)

    def stop_at(self, refusal: Refusal, limit: int) -> None:
        done = "left out or replaced" if self._replaced else "left out"
        self._notes.append(
            f"motis refused {refusal.file} too, after {limit} feeds {done}: the build stops there"
        )

    def act_on(self, refusal: Refusal) -> bool:
        """The refused dataset replaced by its backup, else left out. False when
        config.yml could not be changed: the import is not run again."""
        backup = self._held.pop(refusal.path, None)
        if backup is not None and put_in_place(self._config_yml, refusal.path, backup.block):
            _tell(self._on_refused, refusal)
            self._replaced.append(f"{refusal.file} by {backup.file}")
            self._notes.append(
                f"motis refused {refusal.file}: {refusal.reason}. "
                f"Its backup {backup.file} is read in its place; the import was run again"
            )
            return True
        if drop_dataset(self._config_yml, refusal.path) is None:
            return False
        _tell(self._on_refused, refusal)
        self._files.append(refusal.file)
        self._notes.append(
            f"motis refused {refusal.file}: {refusal.reason}. "
            "Left out of this build; the import was run again without it"
        )
        return True

    def notes(self) -> list[str]:
        """One line per dataset refused, then the totals."""
        notes = list(self._notes)
        if self._replaced:
            notes.append(
                f"motis: {len(self._replaced)} feeds replaced by their backup in this build: "
                + ", ".join(self._replaced)
            )
        if self._files:
            notes.append(
                f"motis: {len(self._files)} feeds left out of this build, "
                "their trips are missing: " + ", ".join(self._files)
            )
        return notes


def run_leaving_out_refused(
    attempt: Callable[[], Any],
    config_yml: Path,
    *,
    error_of: Callable[[str], str],
    limit: int = MAX_REFUSED,
    reserve: Mapping[str, Backup] | None = None,
    on_refused: Callable[[Refusal], None] | None = None,
) -> tuple[Any, list[str]]:
    """Run `attempt` (one import; its result has `returncode` and `stdout`)
    until it succeeds, fails without naming a dataset, or `limit` datasets
    were refused. `error_of` gives MOTIS's error message from an output.
    `reserve`: `{a dataset's path: the backup held for it}`; a refused dataset
    found there is replaced by its backup, any other is left out. `on_refused`
    is told each refusal acted on.
    Returns the last result and one log line per dataset refused."""
    done = _Refused(config_yml, reserve, on_refused)
    while True:
        proc = attempt()
        if proc.returncode == 0:
            break
        refusal = refused_dataset(error_of(proc.stdout or ""))
        if refusal is None:
            break
        if done.count >= limit:
            done.stop_at(refusal, limit)
            break
        if not done.act_on(refusal):
            break
    return proc, done.notes()
