"""Tests for `app.nap_provider_list` — the provider list generated from the NAPs
(docs/multimodal-sessions-design.md, step 2).

The catalogue rows below have the shape transport.data.gouv.fr's `/api/datasets`
answered on 2026-12-24: a dataset with `type`, `licence`, `covered_area` and
`resources`; a GTFS resource with `modes`, `is_available`, `type` and a
`metadata` holding `start_date`, `end_date` and `stats`.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app import ingestion, modes, sncf_change_times
from app import nap_provider_list as npl

TODAY = date(2026, 12, 24)
_DATASET_ID = "5b0d2a1c88ee387a1f1c0001"


def _resource(rid: int, stated_modes: list[str] | None = None, **over: Any) -> dict[str, Any]:
    resource: dict[str, Any] = {
        "id": rid,
        "format": "GTFS",
        "type": "main",
        "is_available": True,
        "title": f"file {rid}",
        "modes": ["bus"] if stated_modes is None else stated_modes,
        "metadata": {
            "start_date": "2026-09-01",
            "end_date": "2027-07-04",
            "stats": {"trips_count": 1000, "stops_count": 200},
        },
    }
    resource.update(over)
    return resource


def _dataset(title: str, resources: list[dict[str, Any]], **over: Any) -> dict[str, Any]:
    dataset: dict[str, Any] = {
        "id": _DATASET_ID,
        "type": "public-transit",
        "title": title,
        "licence": "lov2",
        "covered_area": [{"type": "epci", "nom": "Somewhere", "insee": "200000001"}],
        "resources": resources,
    }
    dataset.update(over)
    return dataset


def _options(countries: tuple[str, ...] = ("FR",), **kwargs: Any) -> npl.Options:
    return npl.Options(countries=countries, today=TODAY, **kwargs)


def _one(dataset: dict[str, Any], **kwargs: Any) -> npl.Row:
    rows = npl.french_rows([dataset], _options(**kwargs))
    assert len(rows) == 1
    return rows[0]


# ─────────────────────── a kept French feed ───────────────────────


def test_a_feed_becomes_a_provider_fetched_through_the_tdg_resolver() -> None:
    row = _one(_dataset("Réseau urbain Tango", [_resource(81234, ["bus", "tramway"])]))
    assert row.kept
    assert row.reason is None
    assert row.groups == ("urban", "bus")  # the vocabulary's order
    assert (row.licence, row.first_day, row.last_day) == ("lov2", "2026-09-01", "2027-07-04")
    assert (row.trips, row.stops) == (1000, 200)
    assert row.provider == {
        "id": "TDG81234",
        "label": "Réseau urbain Tango",
        "country_iso": "FR",
        "timetable": {
            "format": "gtfs",
            "source": "nap",
            "resolver": {"type": "tdg", "dataset_id": _DATASET_ID, "resource_id": 81234},
        },
    }


def test_the_sncf_timetable_comes_with_the_file_of_its_change_times() -> None:
    catalogue = [
        _dataset("Horaires SNCF", [_resource(83582, ["rail"])], slug="horaires-sncf"),
        _dataset("Réseau urbain Tango", [_resource(81234)], slug="tango"),
    ]
    result = npl.generate(_options(), french_catalogue=catalogue)
    cleaned = ingestion.normalize_providers({"sources": {"providers": result.providers}})
    assert {p["id"]: p["mct_url"] for p in cleaned} == {
        "TDG83582": sncf_change_times.URL,
        "TDG81234": None,
    }


def test_generated_providers_pass_the_session_config_check() -> None:
    catalogue = [
        _dataset("Réseau urbain Tango", [_resource(81234), _resource(81235)]),
        _dataset("Réseau interurbain", [_resource(7, ["coach"])]),
    ]
    result = npl.generate(_options(("FR", "CH")), french_catalogue=catalogue)
    cleaned = ingestion.normalize_providers({"sources": {"providers": result.providers}})
    assert sorted(p["id"] for p in cleaned) == ["CHGTFS", "TDG7", "TDG81234", "TDG81235"]
    assert all(p["timetable"]["source"] == "nap" for p in cleaned)


@pytest.mark.parametrize(
    ("stated", "groups"),
    [
        (["rail"], ("rail",)),
        (["subway", "tramway", "cable_car"], ("urban",)),
        (["bus", "coach"], ("bus",)),
        (["ferry"], ("ferry",)),
        (["gondola", "funicular"], ("lift",)),
        (["air"], ("air",)),
        (["something new"], ("other",)),
        ([], ()),
    ],
)
def test_catalogue_modes_become_groups(stated: list[str], groups: tuple[str, ...]) -> None:
    assert npl.resource_groups({"modes": stated}) == groups
    assert npl.resource_groups({"metadata": {"modes": stated}}) == groups


# ─────────────────────── what is left out, and why ───────────────────────


def test_feed_of_other_modes_is_skipped() -> None:
    row = _one(_dataset("Bus only", [_resource(1, ["bus"])]), groups=("rail", "urban"))
    assert (row.status, row.reason, row.provider) == ("skipped", "other_modes", None)


def test_feed_with_one_asked_mode_is_kept_whole() -> None:
    row = _one(_dataset("Bus and tram", [_resource(1, ["bus", "tramway"])]), groups=("urban",))
    assert row.kept


def test_feed_without_stated_modes_is_kept_only_when_everything_is_asked() -> None:
    dataset = _dataset("Unknown", [_resource(1, [])])
    assert _one(dataset).kept
    assert _one(dataset, groups=("bus",)).reason == "modes_unknown"


def test_expired_feed() -> None:
    resource = _resource(1)
    resource["metadata"]["end_date"] = "2026-12-23"
    dataset = _dataset("Old", [resource])
    assert _one(dataset).reason == "expired"
    assert _one(dataset, include_expired=True).kept
    resource["metadata"]["end_date"] = TODAY.isoformat()  # its last day is today: still running
    assert _one(dataset).kept


def test_feed_without_dates_is_kept() -> None:
    assert _one(_dataset("No dates", [_resource(1, metadata={})])).kept


def test_unavailable_file() -> None:
    assert _one(_dataset("Down", [_resource(1, is_available=False)])).reason == "unavailable"


@pytest.mark.parametrize(
    "title", ["Agrégat des réseaux urbains de Bretagne", "AGREGAT oura", "agrégat x"]
)
def test_aggregate_is_left_out_unless_asked(title: str) -> None:
    dataset = _dataset(title, [_resource(1)])
    row = _one(dataset)
    assert (row.reason, row.aggregate) == ("aggregate", True)
    assert _one(dataset, include_aggregates=True).kept


def test_a_network_that_only_mentions_an_aggregate_is_not_one() -> None:
    assert not npl.is_aggregate(_dataset("Réseau urbain (hors agrégat régional)", []))


def test_licence_filter() -> None:
    dataset = _dataset("Lyon", [_resource(1)], licence="mobility-licence")
    assert _one(dataset).kept  # no filter: kept, and the row shows the licence
    assert _one(dataset).licence == "mobility-licence"
    assert _one(dataset, licences=frozenset({"lov2", "odc-odbl"})).reason == "licence"
    assert _one(_dataset("No licence", [_resource(1)], licence=None), licences=frozenset({"lov2"}))
    assert _one(dataset, licences=frozenset({"mobility-licence"})).kept


# ─────────────────────── which rows exist at all ───────────────────────


def test_only_public_transport_datasets_and_main_gtfs_files_give_rows() -> None:
    catalogue: list[object] = [
        _dataset("Bikes", [_resource(1)], type="vehicles-sharing"),
        _dataset(
            "Mixed",
            [
                _resource(2),
                _resource(3, format="NeTEx"),
                _resource(4, format="gtfs-rt"),
                _resource(5, type="update"),
                _resource(6, id="6"),
                "not a resource",
            ],
        ),
        _dataset("No resources", []),
        "not a dataset",
    ]
    rows = npl.french_rows(catalogue, _options())
    assert [r.provider["id"] for r in rows if r.provider] == ["TDG2"]
    assert not rows[0].shares_dataset


def test_several_files_of_one_dataset_are_one_provider_each_and_flagged() -> None:
    dataset = _dataset(
        "Métropole", [_resource(1, title="GTFS RTM"), _resource(2, title="Métropole")]
    )
    rows = npl.french_rows([dataset], _options())
    assert [r.label for r in rows] == ["Métropole / GTFS RTM", "Métropole"]
    assert all(r.shares_dataset for r in rows)


def test_country_of_a_dataset() -> None:
    monaco = _dataset("Monaco", [_resource(1)], covered_area=[{"type": "pays", "insee": "MC"}])
    national = _dataset("SNCF", [_resource(2)], covered_area=[{"type": "pays", "insee": "FR"}])
    assert npl.dataset_country(monaco) == "MC"
    assert npl.dataset_country(national) == "FR"
    assert npl.dataset_country(_dataset("City", [])) == "FR"
    # Monaco is not France: asking for FR leaves it out.
    assert [r.label for r in npl.french_rows([monaco, national], _options())] == ["SNCF"]


def test_long_label_is_cut() -> None:
    row = _one(_dataset("x" * 300, [_resource(1)]))
    assert len(row.label) == 120


# ─────────────────────── national feeds, options, the list ───────────────────────


def test_switzerland_is_one_national_feed() -> None:
    result = npl.generate(_options(("CH",)))
    (row,) = result.rows
    assert row.kept
    assert row.groups == modes.ALL_GROUPS
    assert row.provider is not None
    assert row.provider["timetable"]["resolver"] == {
        "type": "permalink",
        "url": "https://data.opentransportdata.swiss/dataset/"
        "timetable-{timetable_year}-gtfs2020/permalink",
    }
    # The table itself is never handed out to be changed.
    row.provider["timetable"]["resolver"]["url"] = "changed"
    assert "changed" not in str(npl.NATIONAL_FEEDS)


def test_germany_is_one_national_feed_found_by_its_date() -> None:
    result = npl.generate(_options(("DE",)))
    (provider,) = ingestion.normalize_providers({"sources": {"providers": result.providers}})
    assert (provider["id"], provider["country_iso"]) == ("DEGTFS", "DE")
    assert provider["timetable"]["format"] == "gtfs"
    assert provider["timetable"]["resolver"] == {
        "type": "dated",
        "url": "https://www.opendata-oepnv.de/fileadmin/datasets/delfi/"
        "{date}_fahrplaene_gesamtdeutschland_gtfs.zip",
        "max_days_back": 21,
    }


def test_french_catalogue_is_not_read_when_france_is_not_asked() -> None:
    result = npl.generate(_options(("CH",)), french_catalogue=[_dataset("Tango", [_resource(1)])])
    assert [r.country for r in result.rows] == ["CH"]


def test_check_options() -> None:
    options = npl.check_options([" fr", "CH", "FR"], ["bus", "rail"], today=TODAY)
    assert options.countries == ("FR", "CH")
    assert options.groups == ("rail", "bus")
    assert npl.check_options(["FR"], None).groups == modes.ALL_GROUPS
    assert npl.covered_countries() == ("CH", "DE", "FR")


@pytest.mark.parametrize("countries", [[], ["IT"], ["FR", "XX"]])
def test_check_options_refuses_a_country_it_cannot_generate(countries: list[str]) -> None:
    with pytest.raises(ValueError, match="countries"):
        npl.check_options(countries, None)


def test_check_options_refuses_an_unknown_group() -> None:
    with pytest.raises(ValueError, match="modes"):
        npl.check_options(["FR"], ["metro"])


def test_a_feed_the_session_already_has_is_not_proposed_again() -> None:
    catalogue = [_dataset("Tango", [_resource(1), _resource(2)])]
    first = npl.generate(_options(("FR", "CH")), french_catalogue=catalogue)
    assert len(first.providers) == 3

    # Same resolver under another provider id (a feed added by hand earlier).
    by_hand = {**first.providers[1], "id": "TANGO"}
    again = npl.generate(
        _options(("FR", "CH")),
        french_catalogue=catalogue,
        existing_providers=[first.providers[0], by_hand],
    )
    reasons = {r.label: r.reason for r in again.rows}
    assert list(reasons.values()).count("already_in_session") == 2
    assert len(again.providers) == 1

    # Same provider id with another source: still not proposed twice.
    clash = {"id": "TDG1", "timetable": {"format": "gtfs", "url": "https://example.org/x.zip"}}
    third = npl.generate(_options(), french_catalogue=catalogue, existing_providers=[clash])
    assert [p["id"] for p in third.providers] == ["TDG2"]


def test_rows_are_ordered_and_totals_counted() -> None:
    small = _resource(1)
    small["metadata"]["stats"]["trips_count"] = 10
    catalogue = [
        _dataset("Small", [small]),
        _dataset("Big", [_resource(2)], licence="odc-odbl"),
        _dataset("Agrégat de tout", [_resource(3)]),
    ]
    result = npl.generate(_options(("FR", "CH")), french_catalogue=catalogue)
    assert [r.label for r in result.rows][1:] == ["Big", "Small", "Agrégat de tout"]
    assert result.rows[0].country == "CH"
    assert result.totals() == {
        "feeds_kept": 3,
        "feeds_skipped": 1,
        "trips_kept": 1010,
        "stops_kept": 400,
        "kept_sharing_a_dataset": 0,
        "kept_by_country": {"CH": 1, "FR": 2},
        "kept_by_licence": {"lov2": 1, "not stated": 1, "odc-odbl": 1},
        "skipped_by_reason": {"aggregate": 1},
    }


def test_every_reason_has_its_sentence() -> None:
    used = {"other_modes", "modes_unknown", "expired", "unavailable", "aggregate", "licence"}
    assert used | {"already_in_session"} == set(npl.REASON_TEXTS)
