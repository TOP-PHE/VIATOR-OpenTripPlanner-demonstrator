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


# ─────────────────────── a backup held for a dataset ───────────────────────

_NETEX = "/inbox/s/netex/n.zip"
_GTFS = "/inbox/s/gtfs/g.zip"
_OTHER = "/inbox/s/gtfs/o.zip"


def _pair_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "config.yml"
    cfg.write_text(_config(("g", _GTFS), ("n", _NETEX), ("o", _OTHER)), encoding="utf-8")
    return cfg


def test_datasets_held_back_leave_the_config_with_their_lines(tmp_path: Path) -> None:
    cfg = _pair_config(tmp_path)
    taken = mr.take_out(cfg, [_GTFS, "/inbox/s/gtfs/unknown.zip"])
    assert taken == {_GTFS: f"    g:\n      path: {_GTFS}\n{_BLOCK}"}
    assert cfg.read_text(encoding="utf-8") == _config(("n", _NETEX), ("o", _OTHER))


def test_the_last_dataset_is_never_held_back(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yml"
    cfg.write_text(_config(("g", _GTFS), ("n", _NETEX)), encoding="utf-8")
    assert list(mr.take_out(cfg, [_GTFS, _NETEX])) == [_GTFS]
    assert cfg.read_text(encoding="utf-8") == _config(("n", _NETEX))


def test_a_backup_takes_the_place_of_the_dataset_it_backs_up(tmp_path: Path) -> None:
    cfg = _pair_config(tmp_path)
    block = mr.take_out(cfg, [_GTFS])[_GTFS]
    assert mr.put_in_place(cfg, _NETEX, block) == "n"
    assert cfg.read_text(encoding="utf-8") == _config(("g", _GTFS), ("o", _OTHER))
    # Nothing changes for a path no dataset has, or with no lines to put.
    assert mr.put_in_place(cfg, _NETEX, block) is None
    assert mr.put_in_place(cfg, _OTHER, "  \n") is None
    assert cfg.read_text(encoding="utf-8") == _config(("g", _GTFS), ("o", _OTHER))


def _run_with_reserve(tmp_path: Path, answers: list[SimpleNamespace], **kw):
    cfg = _pair_config(tmp_path)
    reserve = {_NETEX: mr.Backup(_GTFS, mr.take_out(cfg, [_GTFS])[_GTFS])}
    calls: list[str] = []
    told: list[mr.Refusal] = []

    def attempt() -> SimpleNamespace:
        calls.append(cfg.read_text(encoding="utf-8"))
        return answers[len(calls) - 1]

    proc, notes = mr.run_leaving_out_refused(
        attempt, cfg, error_of=lambda out: out, reserve=reserve, on_refused=told.append, **kw
    )
    return proc, notes, calls, told


def test_a_refused_dataset_is_replaced_by_its_backup(tmp_path: Path) -> None:
    proc, notes, calls, told = _run_with_reserve(
        tmp_path, [_proc(1, f"failed to load {_NETEX}: no line found"), _proc(0)]
    )
    assert proc.returncode == 0
    assert calls == [
        _config(("n", _NETEX), ("o", _OTHER)),
        _config(("g", _GTFS), ("o", _OTHER)),
    ]
    assert notes == [
        "motis refused n.zip: no line found. "
        "Its backup g.zip is read in its place; the import was run again",
        "motis: 1 feeds replaced by their backup in this build: n.zip by g.zip",
    ]
    assert told == [mr.Refusal(_NETEX, "no line found")]


def test_a_refused_backup_is_left_out_like_any_feed(tmp_path: Path) -> None:
    proc, notes, calls, told = _run_with_reserve(
        tmp_path,
        [
            _proc(1, f"failed to load {_NETEX}: no line found"),
            _proc(1, f"no loader for {_GTFS} found"),
            _proc(0),
        ],
    )
    assert proc.returncode == 0
    assert calls[-1] == _config(("o", _OTHER))
    assert [r.path for r in told] == [_NETEX, _GTFS]
    assert notes[-2:] == [
        "motis: 1 feeds replaced by their backup in this build: n.zip by g.zip",
        "motis: 1 feeds left out of this build, their trips are missing: g.zip",
    ]


def test_the_limit_counts_the_feeds_replaced(tmp_path: Path) -> None:
    proc, notes, calls, told = _run_with_reserve(
        tmp_path,
        [
            _proc(1, f"failed to load {_NETEX}: no line found"),
            _proc(1, f"no loader for {_OTHER} found"),
        ],
        limit=1,
    )
    assert proc.returncode == 1
    assert len(calls) == 2
    assert len(told) == 1
    assert notes[1] == (
        "motis refused o.zip too, after 1 feeds left out or replaced: the build stops there"
    )


def test_a_listener_that_fails_does_not_stop_the_import(tmp_path: Path) -> None:
    cfg = _pair_config(tmp_path)
    answers = [_proc(1, f"no loader for {_OTHER} found"), _proc(0)]

    def attempt() -> SimpleNamespace:
        return answers.pop(0)

    def listener(_refusal: mr.Refusal) -> None:
        raise OSError("disk full")

    proc, notes = mr.run_leaving_out_refused(
        attempt, cfg, error_of=lambda out: out, on_refused=listener
    )
    assert proc.returncode == 0
    assert len(notes) == 2
