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

The messages, read in MOTIS 2.11.2's output:

- `failed to load <path>: <reason>`
- `no loader for <path> found`
- `unable to open zip at <path>, error=<n>`

Pure of the worker: the caller gives the function that runs one import.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def drop_dataset(config_yml: Path, path: str) -> str | None:
    """Remove from config.yml the dataset whose `path:` is `path`: its name
    line and every line of its block. Returns the dataset's name, or None,
    changing nothing, when no dataset has that path or it is the only one
    (an import with no timetable is not what the operator asked for)."""
    lines = config_yml.read_text(encoding="utf-8").splitlines(keepends=True)
    paths = [
        (i, m) for i, line in enumerate(lines) if (m := _PATH_LINE_RE.match(line.rstrip("\r\n")))
    ]
    at = next((i for i, m in paths if m.group("path") == path), None)
    if at is None or len(paths) < 2:
        return None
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
    name = lines[start].strip().rstrip(":").strip("\"'")
    # `config_yml` is the build's own staging file (a validated session id and
    # a timestamp), as in `motis_timezones`. pythonsecurity:S2083 suppressed.
    config_yml.write_text("".join(lines[:start] + lines[end:]), encoding="utf-8")  # NOSONAR
    return name


def run_leaving_out_refused(
    attempt: Callable[[], Any],
    config_yml: Path,
    *,
    error_of: Callable[[str], str],
    limit: int = MAX_REFUSED,
) -> tuple[Any, list[str]]:
    """Run `attempt` (one import; its result has `returncode` and `stdout`)
    until it succeeds, fails without naming a dataset, or `limit` datasets
    were left out. `error_of` gives MOTIS's error message from an output.
    Returns the last result and one log line per dataset left out."""
    notes: list[str] = []
    files: list[str] = []
    while True:
        proc = attempt()
        if proc.returncode == 0:
            break
        refusal = refused_dataset(error_of(proc.stdout or ""))
        if refusal is None:
            break
        if len(files) >= limit:
            notes.append(
                f"motis refused {refusal.file} too, after {limit} feeds left out: "
                "the build stops there"
            )
            break
        if drop_dataset(config_yml, refusal.path) is None:
            break
        files.append(refusal.file)
        notes.append(
            f"motis refused {refusal.file}: {refusal.reason}. "
            "Left out of this build; the import was run again without it"
        )
    if files:
        notes.append(
            f"motis: {len(files)} feeds left out of this build, their trips are missing: "
            + ", ".join(files)
        )
    return proc, notes
