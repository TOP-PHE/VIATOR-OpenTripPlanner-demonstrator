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
    assert npl.covered_countries() == ("AT", "BE", "CH", "DE", "DK", "FR", "LU", "NL", "NO", "SE")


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
        "kept_by_format": {"GTFS": 3},
        "backups_kept": 0,
        "made_backup_in_session": 0,
        "kept_needing_an_account": 0,
        "skipped_by_reason": {"aggregate": 1},
    }


def test_every_reason_has_its_sentence() -> None:
    used = {"other_modes", "modes_unknown", "expired", "unavailable", "aggregate", "licence"}
    netex = {"no_timetable", "several_files"}
    assert used | netex | {"already_in_session"} == set(npl.REASON_TEXTS)


# ─────────────────────── NeTEx first, GTFS as backup ───────────────────────


def _netex(rid: int, **over: Any) -> dict[str, Any]:
    resource = _resource(rid, format="NeTEx", **over)
    resource["metadata"]["stats"] = {"stop_places_count": 150}
    return resource


def _pair_dataset(title: str = "Tango") -> dict[str, Any]:
    return _dataset(title, [_resource(1), _netex(2)])


def _rows(result: npl.ProviderList) -> dict[str | None, npl.Row]:
    """The rows by their feed's id (a skipped row of a new feed has none)."""
    return {r.feed_id: r for r in result.rows}


def _providers_by_id(result: npl.ProviderList) -> dict[str, dict[str, Any]]:
    return {p["id"]: p for p in result.providers}


def test_without_the_option_a_netex_file_gives_no_row() -> None:
    rows = npl.french_rows([_pair_dataset()], _options())
    assert [(r.feed_id, r.format, r.backup_for) for r in rows] == [("TDG1", "GTFS", None)]


def test_one_file_of_each_the_netex_one_is_the_provider_the_gtfs_one_its_backup() -> None:
    result = npl.generate(_options(prefer_netex=True), french_catalogue=[_pair_dataset()])
    assert {i: (r.format, r.backup_for, r.kept) for i, r in _rows(result).items()} == {
        "TDG2": ("NeTEx", None, True),
        "TDG1": ("GTFS", "TDG2", True),
    }
    by_id = _providers_by_id(result)
    assert by_id["TDG2"]["timetable"]["format"] == "netex_fr"
    assert ingestion.BACKUP_FOR not in by_id["TDG2"]
    assert by_id["TDG1"][ingestion.BACKUP_FOR] == "TDG2"
    assert _rows(result)["TDG2"].stops == 150  # a NeTEx file counts its stop places
    # What is generated is what a session's config accepts.
    kept = ingestion.normalize_providers({"sources": {"providers": result.providers}})
    assert {p["id"]: p.get(ingestion.BACKUP_FOR) for p in kept} == {"TDG2": None, "TDG1": "TDG2"}
    totals = result.totals()
    assert totals["kept_by_format"] == {"GTFS": 1, "NeTEx": 1}
    assert totals["backups_kept"] == 1


def test_a_netex_file_alone_is_a_provider() -> None:
    result = npl.generate(
        _options(prefer_netex=True), french_catalogue=[_dataset("Tango", [_netex(2)])]
    )
    assert [(r.feed_id, r.format, r.backup_for) for r in result.rows] == [("TDG2", "NeTEx", None)]


@pytest.mark.parametrize(
    "resources",
    [[_resource(1), _resource(3), _netex(2)], [_resource(1), _netex(2), _netex(4)]],
)
def test_several_files_of_a_format_cannot_be_paired(resources: list[dict[str, Any]]) -> None:
    result = npl.generate(
        _options(prefer_netex=True), french_catalogue=[_dataset("Métropole", resources)]
    )
    netex = [r for r in result.rows if r.format == "NeTEx"]
    gtfs = [r for r in result.rows if r.format == "GTFS"]
    assert {r.reason for r in netex} == {"several_files"}
    assert all(r.kept and r.backup_for is None for r in gtfs)


def test_a_netex_file_of_stops_only_is_no_timetable() -> None:
    stops_only = _netex(2, features=["stops", "networks"])
    stated = _netex(4)
    stated["metadata"]["features"] = {"timetables": False}
    for resource in (stops_only, stated):
        result = npl.generate(
            _options(prefer_netex=True),
            french_catalogue=[_dataset("Tango", [_resource(1), resource])],
        )
        reasons = {r.format: r.reason for r in result.rows}
        assert reasons == {"NeTEx": "no_timetable", "GTFS": None}
        # Its GTFS file is then a provider like any other.
        assert result.providers[0].get(ingestion.BACKUP_FOR) is None


def test_the_gtfs_file_of_an_expired_netex_one_is_no_backup() -> None:
    old = _netex(2)
    old["metadata"]["end_date"] = "2026-01-01"
    result = npl.generate(
        _options(prefer_netex=True), french_catalogue=[_dataset("Tango", [_resource(1), old])]
    )
    assert {r.format: (r.reason, r.backup_for) for r in result.rows} == {
        "NeTEx": ("expired", None),
        "GTFS": (None, None),
    }
    assert ingestion.BACKUP_FOR not in result.providers[0]


def test_sncf_s_own_change_times_go_with_its_gtfs_file_only() -> None:
    dataset = _pair_dataset("SNCF")
    dataset["slug"] = sncf_change_times.TIMETABLE_DATASET
    by_id = _providers_by_id(npl.generate(_options(prefer_netex=True), french_catalogue=[dataset]))
    assert "mct_url" not in by_id["TDG2"]
    assert by_id["TDG1"]["mct_url"] == sncf_change_times.URL


def test_a_gtfs_provider_the_session_has_becomes_the_backup_of_the_new_netex_one() -> None:
    catalogue = [_pair_dataset()]
    first = npl.generate(_options(), french_catalogue=catalogue)
    assert [p["id"] for p in first.providers] == ["TDG1"]

    # Added by hand earlier, under another id.
    by_hand = {**first.providers[0], "id": "TANGO"}
    again = npl.generate(
        _options(prefer_netex=True), french_catalogue=catalogue, existing_providers=[by_hand]
    )
    assert {i: (r.reason, r.backup_for) for i, r in _rows(again).items()} == {
        "TDG2": (None, None),
        "TANGO": ("already_in_session", "TDG2"),
    }
    assert dict(again.links) == {"TANGO": "TDG2"}
    assert again.totals()["made_backup_in_session"] == 1
    providers, links = again.chosen(None)
    assert [p["id"] for p in providers] == ["TDG2"]
    assert links == {"TANGO": "TDG2"}
    # The NeTEx row left unticked: nothing is added and nothing becomes a backup.
    assert again.chosen([]) == ([], {})

    # Once both are there, a new list proposes nothing.
    both = [*providers, {**by_hand, ingestion.BACKUP_FOR: "TDG2"}]
    third = npl.generate(
        _options(prefer_netex=True), french_catalogue=catalogue, existing_providers=both
    )
    assert third.providers == []
    assert {r.reason for r in third.rows} == {"already_in_session"}


def test_a_backup_ticked_without_its_other_provider_is_a_provider_like_any_other() -> None:
    result = npl.generate(_options(prefer_netex=True), french_catalogue=[_pair_dataset()])
    providers, links = result.chosen(["TDG1"])
    assert [p["id"] for p in providers] == ["TDG1"]
    assert ingestion.BACKUP_FOR not in providers[0]
    assert links == {}
    # The list itself is not changed by the choice.
    assert _providers_by_id(result)["TDG1"][ingestion.BACKUP_FOR] == "TDG2"


# ─────────────────────── the other countries ───────────────────────


def test_a_country_published_in_both_formats_gives_its_gtfs_file_alone_without_the_option() -> None:
    result = npl.generate(_options(("NO",)))
    assert [(r.feed_id, r.format) for r in result.rows] == [("NOGTFS", "GTFS")]


def test_a_country_published_in_both_formats_gives_the_pair_with_the_option() -> None:
    result = npl.generate(_options(("NO",), prefer_netex=True))
    assert {i: (r.format, r.backup_for) for i, r in _rows(result).items()} == {
        "NONETEX": ("NeTEx", None),
        "NOGTFS": ("GTFS", "NONETEX"),
    }
    kept = ingestion.normalize_providers({"sources": {"providers": result.providers}})
    by_id = {p["id"]: p for p in kept}
    assert by_id["NONETEX"]["timetable"]["format"] == "netex_nordic"
    assert by_id["NONETEX"].get(ingestion.BACKUP_FOR) is None
    assert by_id["NOGTFS"][ingestion.BACKUP_FOR] == "NONETEX"


def test_a_country_with_one_format_is_the_same_with_or_without_the_option() -> None:
    for country, feed in (("NL", "NLGTFS"), ("LU", "LUNETEX")):
        for prefer in (False, True):
            result = npl.generate(_options((country,), prefer_netex=prefer))
            assert [(r.feed_id, r.backup_for) for r in result.rows] == [(feed, None)]


def test_the_generated_national_feeds_pass_the_session_config_check() -> None:
    countries = tuple(npl.NATIONAL_FEEDS)
    result = npl.generate(_options(countries, prefer_netex=True))
    kept = ingestion.normalize_providers({"sources": {"providers": result.providers}})
    assert len(kept) == len(result.providers) == sum(len(f) for f in npl.NATIONAL_FEEDS.values())
    assert ingestion.motis_only_problem(kept, "motis") is None
    # Every twin names a feed of its own country, and that feed names it back.
    for feeds in npl.NATIONAL_FEEDS.values():
        by_id = {f.id: f for f in feeds}
        for feed in feeds:
            if feed.twin:
                assert by_id[feed.twin].twin == feed.id
                assert by_id[feed.twin].is_netex != feed.is_netex


_ACCOUNTS = [("AT", "AT"), ("SE-NETEX", "SE"), ("SE-GTFS", "SE")]


def test_a_feed_given_to_an_account_only_says_so_and_takes_its_account_s_credential() -> None:
    assert [(a["key"], a["country"]) for a in npl.accounts()] == _ACCOUNTS
    assert all(a["label"] for a in npl.accounts())
    netex = "3f2b8c1e-0000-4000-8000-000000000001"
    gtfs = "3f2b8c1e-0000-4000-8000-000000000002"
    chosen = {"SE-NETEX": netex, "SE-GTFS": gtfs}
    result = npl.generate(_options(("SE", "NO"), prefer_netex=True, credentials=chosen))
    by_id = {p["id"]: p for p in result.providers}
    # Trafiklab gives one key per data set: each Swedish file takes its own.
    assert by_id["SENETEX"]["timetable_credential_id"] == netex
    assert by_id["SEGTFS"]["timetable_credential_id"] == gtfs
    assert "timetable_credential_id" not in by_id["NONETEX"]
    assert {r.feed_id: bool(r.account) for r in result.rows} == {
        "SENETEX": True,
        "SEGTFS": True,
        "NONETEX": False,
        "NOGTFS": False,
    }
    # Both keys are chosen: no feed is left waiting for one.
    assert result.totals()["kept_needing_an_account"] == 0
    none_chosen = npl.generate(_options(("SE", "NO"), prefer_netex=True))
    assert none_chosen.totals()["kept_needing_an_account"] == 2


def test_the_key_of_one_data_set_is_not_given_to_the_other() -> None:
    only_netex = {"SE-NETEX": "key-of-netex-sweden"}
    result = npl.generate(_options(("SE",), prefer_netex=True, credentials=only_netex))
    by_id = {p["id"]: p for p in result.providers}
    assert by_id["SENETEX"]["timetable_credential_id"] == "key-of-netex-sweden"
    assert "timetable_credential_id" not in by_id["SEGTFS"]
    # The backup still waits for its own key, and the summary counts it.
    assert result.totals()["kept_needing_an_account"] == 1


def test_a_portal_s_login_opens_every_feed_of_that_portal() -> None:
    result = npl.generate(_options(("AT",), prefer_netex=True, credentials={"AT": "login"}))
    assert len(result.providers) > 2
    assert {p.get("timetable_credential_id") for p in result.providers} == {"login"}


def test_an_account_belongs_to_one_country_and_its_key_starts_with_it() -> None:
    seen: dict[str, str] = {}
    for country, feeds in npl.NATIONAL_FEEDS.items():
        for feed in feeds:
            if feed.account is None:
                assert feed.asks is None
                continue
            assert seen.setdefault(feed.account.key, country) == country
            assert feed.account.key == feed.account.key.upper()
            assert feed.account.key.split("-")[0] == country
            assert feed.asks == feed.account.label
    assert sorted(seen) == sorted(key for key, _ in _ACCOUNTS)


def test_check_credentials() -> None:
    given = {" se-netex": " abc ", "SE-GTFS": " "}
    assert npl.check_credentials(given, ["SE", "NO"]) == {"SE-NETEX": "abc"}
    assert npl.check_credentials(None, ["SE"]) == {}


@pytest.mark.parametrize(
    "refused",
    [
        {"AT": "abc"},  # an account of a country that is not asked for
        {"SE": "abc"},  # a country's code, where the portal gives one key per data set
        {"NO": "abc"},  # a country whose files are public
    ],
)
def test_check_credentials_refuses_what_is_not_an_account_asked_for(
    refused: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="credentials"):
        npl.check_credentials(refused, ["SE", "NO"])
