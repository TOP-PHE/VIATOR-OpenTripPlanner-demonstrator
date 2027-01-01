"""NeTEx first, GTFS as backup (app/timetable_backup.py): the pairs of a
provider list, which file of a pair a MOTIS build reads, and the verdicts kept
for the files MOTIS was given alone."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app import ingestion
from app import timetable_backup as tb


def _provider(pid: str, fmt: str, backup_for: str | None = None) -> dict[str, Any]:
    provider: dict[str, Any] = {
        "id": pid,
        "label": pid,
        "country_iso": "FR",
        "timetable": {"format": fmt, "url": f"https://example.org/{pid}.zip"},
    }
    if backup_for:
        provider[ingestion.BACKUP_FOR] = backup_for
    return provider


def _providers(*providers: dict[str, Any]) -> list[dict[str, Any]]:
    return ingestion.normalize_providers({"sources": {"providers": list(providers)}})


_PAIR = tb.Pair(
    primary="TDG2",
    backup="TDG1",
    primary_slot="netex/tdg2.zip",
    backup_slot="gtfs/tdg1.zip",
    primary_state="provider[TDG2].timetable(netex_fr)",
)


# ─────────────────────── pairs ───────────────────────


def test_a_provider_naming_another_one_makes_a_pair() -> None:
    listed = _providers(
        _provider("TDG2", "netex_fr"),
        _provider("TDG1", "gtfs", backup_for="TDG2"),
        _provider("ALONE", "gtfs"),
    )
    assert tb.pairs_of(listed) == [_PAIR]


def test_a_backup_of_a_provider_that_is_not_there_makes_no_pair() -> None:
    listed = _providers(_provider("TDG1", "gtfs", backup_for="GONE"))
    assert tb.pairs_of(listed) == []
    # Even when the list was not normalised first.
    assert tb.pairs_of([_provider("TDG1", "gtfs", backup_for="GONE")]) == []


# ─────────────────────── what the structure check says ───────────────────────


def _structure(**elements: int) -> dict[str, Any]:
    return {"fingerprint": {"elements": elements}}


@pytest.mark.parametrize(
    ("structure", "reason"),
    [
        (_structure(ServiceJourney=12, ServiceJourneyPattern=3), None),
        (_structure(ServiceJourney=12, Call=400), None),
        (_structure(StopPlace=40), "it holds no course (ServiceJourney)"),
        (_structure(ServiceJourney=0, StopPlace=40), "it holds no course (ServiceJourney)"),
        (
            _structure(ServiceJourney=12, JourneyPattern=3),
            "its courses follow plain JourneyPatterns, which MOTIS does not read",
        ),
        # No check made, or one that says nothing: the file is given to MOTIS.
        (None, None),
        ({}, None),
        ({"fingerprint": {}}, None),
        ({"fingerprint": {"elements": {}}}, None),
        ("text", None),
    ],
)
def test_what_the_structure_check_says_of_a_netex_file(
    structure: object, reason: str | None
) -> None:
    assert tb.unreadable_reason(structure) == reason


# ─────────────────────── which file is read ───────────────────────


def test_the_backup_stays_in_reserve_when_the_other_file_can_be_read() -> None:
    choice = tb.choose([_PAIR], {"netex/tdg2.zip", "gtfs/tdg1.zip"}, {})
    assert choice.held == [tb.Held("gtfs/tdg1.zip", "netex/tdg2.zip", is_backup=True)]
    assert choice.held_slots == {"gtfs/tdg1.zip"}
    assert choice.reserve == {"netex/tdg2.zip": "gtfs/tdg1.zip"}
    assert choice.summary() == [
        "backups: 1 backup files not given to MOTIS, the file they back up is read"
    ]


def test_the_backup_is_read_when_motis_would_take_no_trip_from_the_other_file() -> None:
    choice = tb.choose(
        [_PAIR], {"netex/tdg2.zip", "gtfs/tdg1.zip"}, {"netex/tdg2.zip": "it holds no course"}
    )
    assert choice.held_slots == {"netex/tdg2.zip"}
    assert choice.reserve == {}
    assert choice.summary() == [
        "backup read: tdg1.zip in place of tdg2.zip (it holds no course)",
        "backups: 1 backup files read in place of the file they back up",
    ]


def test_the_backup_is_read_while_the_other_provider_has_no_file() -> None:
    choice = tb.choose([_PAIR], {"gtfs/tdg1.zip"}, {})
    assert choice.held == []
    assert choice.summary() == ["backup read: tdg1.zip, TDG2 has no file yet"]


def test_a_pair_whose_backup_has_no_file_holds_nothing_back() -> None:
    choice = tb.choose([_PAIR], {"netex/tdg2.zip"}, {})
    assert (choice.held, choice.summary()) == ([], [])


def test_a_refused_file_is_replaced_by_its_backup_once() -> None:
    choice = tb.choose([_PAIR], {"netex/tdg2.zip", "gtfs/tdg1.zip"}, {})
    choice.replace("netex/tdg2.zip", "MOTIS refused it: no loader")
    assert choice.held == [
        tb.Held(
            "netex/tdg2.zip", "gtfs/tdg1.zip", is_backup=False, reason="MOTIS refused it: no loader"
        )
    ]
    assert choice.reserve == {}
    # Nothing is left to answer a second refusal with.
    choice.replace("gtfs/tdg1.zip", "again")
    choice.replace("netex/other.zip", "never held")
    assert choice.held_slots == {"netex/tdg2.zip"}


# ─────────────────────── the verdicts ───────────────────────


def _file(tmp_path: Path, name: str = "tdg2.zip", size: int = 10) -> Path:
    path = tmp_path / name
    path.write_bytes(b"x" * size)
    return path


def test_a_verdict_is_for_one_file_as_one_motis_reads_it(tmp_path: Path) -> None:
    path = _file(tmp_path)
    key = tb.trial_key("motis:2.11.2", path)
    assert key is not None
    assert key.startswith(f"{tb.TRIAL_VERSION}|motis:2.11.2|tdg2.zip|10|")
    assert tb.trial_key("motis:2.12.0", path) != key
    path.write_bytes(b"x" * 11)
    assert tb.trial_key("motis:2.11.2", path) != key
    assert tb.trial_key("motis:2.11.2", tmp_path / "missing.zip") is None


def test_verdicts_are_kept_from_one_build_to_the_next(tmp_path: Path) -> None:
    trials = tb.Trials(tmp_path)
    trials.record("a", tb.Verdict(ok=True), now=1000.0)
    trials.record("b", tb.Verdict(ok=False, reason="no loader"), now=1000.0)
    trials.record("gone", tb.Verdict(ok=True), now=1000.0)
    trials.save({"a", "b"})

    again = tb.Trials(tmp_path)
    assert again.get("a", now=1000.0) == tb.Verdict(ok=True, at=1000.0)
    assert again.get("b", now=1000.0) == tb.Verdict(ok=False, reason="no loader", at=1000.0)
    assert again.get("gone") is None  # its file is no longer there
    assert again.get(None) is None
    stored = json.loads((tmp_path / tb.TRIAL_DIR / "verdicts.json").read_text(encoding="utf-8"))
    assert sorted(stored) == ["a", "b"]


def test_a_refusal_is_believed_seven_days_and_a_success_for_good(tmp_path: Path) -> None:
    trials = tb.Trials(tmp_path)
    trials.record("ok", tb.Verdict(ok=True), now=0.0)
    trials.record("refused", tb.Verdict(ok=False, reason="disk full"), now=0.0)
    week = tb.REFUSAL_DAYS * 86400
    assert trials.get("refused", now=week) is not None
    assert trials.get("refused", now=week + 1) is None
    # A clock set back does not make an old refusal a new one.
    assert trials.get("refused", now=-5.0) is None
    assert trials.get("ok", now=100 * week) == tb.Verdict(ok=True, at=0.0)


@pytest.mark.parametrize("content", ["not json", "[]", '{"a": "yes"}', '{"a": {"ok": "true"}}'])
def test_a_verdict_file_that_cannot_be_read_only_costs_the_trials_again(
    tmp_path: Path, content: str
) -> None:
    folder = tmp_path / tb.TRIAL_DIR
    folder.mkdir()
    (folder / "verdicts.json").write_text(content, encoding="utf-8")
    assert tb.Trials(tmp_path).get("a") is None


def test_verdicts_that_cannot_be_written_do_not_stop_the_build(tmp_path: Path) -> None:
    (tmp_path / tb.TRIAL_DIR).write_text("a file where the folder should be", encoding="utf-8")
    trials = tb.Trials(tmp_path)
    trials.record("a", tb.Verdict(ok=True))
    trials.save({"a"})  # no exception


def test_only_a_small_file_is_tried_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _file(tmp_path, size=10)
    assert tb.wants_trial(path)
    monkeypatch.setattr(tb, "TRIAL_MAX_BYTES", 9)
    assert not tb.wants_trial(path)
    assert not tb.wants_trial(tmp_path / "missing.zip")


def test_a_long_reason_is_cut_to_one_line() -> None:
    assert tb.clip_reason("  two\n  lines ") == "two lines"
    cut = tb.clip_reason("x" * 500)
    assert len(cut) == 200
    assert cut.endswith("…")
