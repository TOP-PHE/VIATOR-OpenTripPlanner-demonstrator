"""A MOTIS import that goes on without the feeds MOTIS refuses
(app/motis_refused.py). The three messages are those of the first France +
Switzerland all-modes build, 26-27 Dec 2026."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app import motis_refused as mr

_BLOCK = "      extend_calendar: false\n      clasz_reservation_not_required:\n        AIR: false\n"


def _config(*datasets: tuple[str, str]) -> str:
    body = "".join(f"    {name}:\n      path: {path}\n{_BLOCK}" for name, path in datasets)
    return f"osm: /inbox/s/osm/osm.pbf\ntimetable:\n  first_day: TODAY\n  datasets:\n{body}street_routing: true\n"


@pytest.mark.parametrize(
    ("message", "path", "reason"),
    [
        (
            "failed to load /inbox/s/gtfs/tdg81648.zip: syntax error [boost.json:1 at x.hpp:701]",
            "/inbox/s/gtfs/tdg81648.zip",
            "syntax error [boost.json:1 at x.hpp:701]",
        ),
        (
            "failed to load /graphs/motis/s/_gtfs/tdg83846.zip: timezone not set",
            "/graphs/motis/s/_gtfs/tdg83846.zip",
            "timezone not set",
        ),
        (
            "no loader for /inbox/s/gtfs/tdg84018.zip found",
            "/inbox/s/gtfs/tdg84018.zip",
            "not a timetable MOTIS can read",
        ),
        (
            "unable to open zip at /inbox/s/netex/db.zip, error=0",
            "/inbox/s/netex/db.zip",
            "MOTIS cannot open the zip",
        ),
    ],
)
def test_the_refused_dataset_is_read_from_motis_message(
    message: str, path: str, reason: str
) -> None:
    refusal = mr.refused_dataset(message)
    assert refusal == mr.Refusal(path, reason)
    assert refusal is not None
    assert refusal.file == path.rsplit("/", 1)[-1]


@pytest.mark.parametrize("message", ["", "std::bad_alloc", "failed to parse base", "killed"])
def test_a_message_naming_no_dataset_gives_none(message: str) -> None:
    assert mr.refused_dataset(message) is None


def test_a_long_reason_is_cut() -> None:
    refusal = mr.refused_dataset("failed to load /inbox/s/gtfs/a.zip: " + "x" * 900)
    assert refusal is not None
    assert len(refusal.reason) == 200


def test_a_dataset_is_removed_with_its_whole_block(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yml"
    cfg.write_text(
        _config(
            ("a", "/inbox/s/gtfs/a.zip"),
            ("b", "/inbox/s/gtfs/b.zip\n      default_timezone: Europe/Paris"),
            ("c", "/graphs/motis/s/_gtfs/c.zip"),
        ),
        encoding="utf-8",
    )
    assert mr.drop_dataset(cfg, "/inbox/s/gtfs/b.zip") == "b"
    assert cfg.read_text(encoding="utf-8") == _config(
        ("a", "/inbox/s/gtfs/a.zip"), ("c", "/graphs/motis/s/_gtfs/c.zip")
    )
    # The last dataset of the file goes too, up to the next top-level key.
    assert mr.drop_dataset(cfg, "/graphs/motis/s/_gtfs/c.zip") == "c"
    assert cfg.read_text(encoding="utf-8") == _config(("a", "/inbox/s/gtfs/a.zip"))


def test_an_unknown_path_or_the_only_dataset_changes_nothing(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yml"
    two = _config(("a", "/inbox/s/gtfs/a.zip"), ("b", "/inbox/s/gtfs/b.zip"))
    cfg.write_text(two, encoding="utf-8")
    assert mr.drop_dataset(cfg, "/inbox/s/gtfs/zzz.zip") is None
    assert cfg.read_text(encoding="utf-8") == two
    one = _config(("a", "/inbox/s/gtfs/a.zip"))
    cfg.write_text(one, encoding="utf-8")
    assert mr.drop_dataset(cfg, "/inbox/s/gtfs/a.zip") is None
    assert cfg.read_text(encoding="utf-8") == one


def _proc(returncode: int, stdout: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def _run(tmp_path: Path, answers: list[SimpleNamespace], names: str = "abcd", **kw):
    cfg = tmp_path / "config.yml"
    cfg.write_text(_config(*((n, f"/inbox/s/gtfs/{n}.zip") for n in names)), encoding="utf-8")
    calls: list[str] = []

    def attempt() -> SimpleNamespace:
        calls.append(cfg.read_text(encoding="utf-8"))
        return answers[len(calls) - 1]

    proc, notes = mr.run_leaving_out_refused(attempt, cfg, error_of=lambda out: out, **kw)
    return proc, notes, calls, cfg


def test_a_success_runs_once_and_says_nothing(tmp_path: Path) -> None:
    proc, notes, calls, _ = _run(tmp_path, [_proc(0)])
    assert proc.returncode == 0
    assert notes == []
    assert len(calls) == 1


def test_refused_feeds_are_left_out_one_by_one(tmp_path: Path) -> None:
    proc, notes, calls, cfg = _run(
        tmp_path,
        [
            _proc(1, "failed to load /inbox/s/gtfs/b.zip: timezone not set"),
            _proc(1, "no loader for /inbox/s/gtfs/d.zip found"),
            _proc(0),
        ],
    )
    assert proc.returncode == 0
    assert len(calls) == 3
    assert cfg.read_text(encoding="utf-8") == _config(
        ("a", "/inbox/s/gtfs/a.zip"), ("c", "/inbox/s/gtfs/c.zip")
    )
    assert notes == [
        "motis refused b.zip: timezone not set. "
        "Left out of this build; the import was run again without it",
        "motis refused d.zip: not a timetable MOTIS can read. "
        "Left out of this build; the import was run again without it",
        "motis: 2 feeds left out of this build, their trips are missing: b.zip, d.zip",
    ]


def test_a_failure_naming_no_dataset_ends_it(tmp_path: Path) -> None:
    proc, notes, calls, _ = _run(tmp_path, [_proc(137, "")])
    assert proc.returncode == 137
    assert notes == []
    assert len(calls) == 1


def test_a_refused_file_that_is_no_dataset_ends_it(tmp_path: Path) -> None:
    proc, notes, calls, _ = _run(tmp_path, [_proc(1, "no loader for /inbox/s/gtfs/zzz.zip found")])
    assert proc.returncode == 1
    assert notes == []
    assert len(calls) == 1


def test_the_limit_stops_the_build(tmp_path: Path) -> None:
    proc, notes, calls, _ = _run(
        tmp_path,
        [
            _proc(1, "no loader for /inbox/s/gtfs/a.zip found"),
            _proc(1, "no loader for /inbox/s/gtfs/b.zip found"),
        ],
        limit=1,
    )
    assert proc.returncode == 1
    assert len(calls) == 2
    assert notes == [
        "motis refused a.zip: not a timetable MOTIS can read. "
        "Left out of this build; the import was run again without it",
        "motis refused b.zip too, after 1 feeds left out: the build stops there",
        "motis: 1 feeds left out of this build, their trips are missing: a.zip",
    ]
