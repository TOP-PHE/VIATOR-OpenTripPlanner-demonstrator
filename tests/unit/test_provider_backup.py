"""A provider that is the backup of another one, and the French NeTEx format
(app/ingestion.py): what a session's config keeps of them, and on which engine."""

from __future__ import annotations

from typing import Any

import pytest

from app import feed_fetch, ingestion


def _provider(pid: str, fmt: str = "gtfs", **over: Any) -> dict[str, Any]:
    provider: dict[str, Any] = {
        "id": pid,
        "label": pid,
        "country_iso": "FR",
        "timetable": {"format": fmt, "url": f"https://example.org/{pid}.zip"},
    }
    provider.update(over)
    return provider


def _normalised(*providers: dict[str, Any]) -> dict[str, dict[str, Any]]:
    kept = ingestion.normalize_providers({"sources": {"providers": list(providers)}})
    return {p["id"]: p for p in kept}


def test_a_backup_keeps_the_id_of_the_provider_it_backs_up() -> None:
    kept = _normalised(_provider("NETEX", "netex_fr"), _provider("GTFS", backup_for=" NETEX "))
    assert kept["GTFS"][ingestion.BACKUP_FOR] == "NETEX"
    assert ingestion.BACKUP_FOR not in kept["NETEX"]


@pytest.mark.parametrize("value", [None, ""])
def test_no_backup_link_is_the_usual_provider(value: object) -> None:
    kept = _normalised(_provider("GTFS", backup_for=value))
    assert ingestion.BACKUP_FOR not in kept["GTFS"]


@pytest.mark.parametrize("value", ["GTFS", "not an id!", 12.5])
def test_a_backup_link_must_name_another_provider(value: object) -> None:
    providers = (_provider("NETEX", "netex_fr"), _provider("GTFS", backup_for=value))
    with pytest.raises(ValueError, match="backup_for"):
        _normalised(*providers)


def test_a_backup_whose_other_provider_is_gone_is_a_provider_again() -> None:
    """Removing the NeTEx card gives the GTFS one its place back."""
    kept = _normalised(_provider("GTFS", backup_for="NETEX"))
    assert ingestion.BACKUP_FOR not in kept["GTFS"]


def test_a_backup_of_a_backup_is_a_provider_again() -> None:
    kept = _normalised(
        _provider("NETEX", "netex_fr"),
        _provider("GTFS", backup_for="NETEX"),
        _provider("THIRD", backup_for="GTFS"),
    )
    assert kept["GTFS"][ingestion.BACKUP_FOR] == "NETEX"
    assert ingestion.BACKUP_FOR not in kept["THIRD"]


def test_the_french_netex_format_has_its_own_slot_and_kind() -> None:
    kept = _normalised(_provider("TDG2", "netex_fr"))
    assert ingestion.provider_slot(kept["TDG2"]) == ("netex", "tdg2.zip")
    assert ingestion.TIMETABLE_FORMAT_DETAILS["netex_fr"]["kind"] == ingestion.FRENCH_NETEX_KIND
    assert ingestion.FRENCH_NETEX_KIND in feed_fetch.TIMETABLE_KINDS
    assert "netex_fr" in ingestion.TIMETABLE_FORMATS
    assert sorted(ingestion.MOTIS_ONLY_FORMATS) == ["netex_fr"]


@pytest.mark.parametrize(
    ("declared", "detected", "accepted"),
    [
        # What `detect` calls a French file, and a file it takes for plain NeTEx.
        ("NeTEx-FR", "NeTEx-FR-Horaires", True),
        ("NeTEx-FR", "NeTEx-FR-Arrets", True),
        ("NeTEx-FR", "NeTEx-EPIP", True),
        ("NeTEx-FR", "GTFS", False),
        # The other formats do not take a French file, as before.
        ("NeTEx-EPIP", "NeTEx-FR-Horaires", False),
        ("NeTEx-Nordic", "NeTEx-EPIP", True),
        ("GTFS", "NeTEx-FR-Horaires", False),
        ("GTFS", "GTFS", True),
    ],
)
def test_which_downloaded_file_a_declared_format_accepts(
    declared: str, detected: str, accepted: bool
) -> None:
    assert feed_fetch._kind_matches(declared, detected) is accepted


def test_a_motis_session_takes_the_french_format_and_the_backups() -> None:
    kept = list(
        _normalised(_provider("NETEX", "netex_fr"), _provider("GTFS", backup_for="NETEX")).values()
    )
    assert ingestion.motis_only_problem(kept, "motis") is None


@pytest.mark.parametrize("engine", ["otp", None])
def test_another_engine_refuses_the_french_format(engine: str | None) -> None:
    kept = list(_normalised(_provider("NETEX", "netex_fr")).values())
    problem = ingestion.motis_only_problem(kept, engine)
    assert problem is not None
    assert "'NETEX'" in problem
    assert "netex_fr" in problem


def test_another_engine_refuses_a_backup_it_would_read_twice() -> None:
    kept = list(
        _normalised(
            _provider("NETEX", "netex_epip"), _provider("GTFS", backup_for="NETEX")
        ).values()
    )
    problem = ingestion.motis_only_problem(kept, "otp")
    assert problem is not None
    assert "'GTFS' is the backup of 'NETEX'" in problem
    assert ingestion.motis_only_problem([kept[0]], "otp") is None
