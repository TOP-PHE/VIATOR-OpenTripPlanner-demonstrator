"""Integration: the provider list generated from the NAPs, through its two routes
(`GET` / `POST /api/sessions/{sid}/providers/generate`, app/nap_provider_list.py).

The French catalogue is replaced by three datasets; nothing is fetched. Preview
changes nothing; adding saves the ticked feeds on the session with the staleness
mark and an audit entry, and a second preview reports them as already there.

"NeTEx first" (a MOTIS session only): a timetable published in both formats is
listed twice, its NeTEx file as the provider and its GTFS file as the backup; a
GTFS provider the session already has becomes the backup of the NeTEx one added.

Fresh-DB harness mirrors the other integration tests. Skips when Postgres is down.
"""

from __future__ import annotations

import os
from typing import Any

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from alembic import command

_BOOTSTRAP = "test-bootstrap-token"
_SID = "fr-ch-all-modes-test"
_URL = f"/api/sessions/{_SID}/providers/generate"


def _postgres_or_skip() -> str:
    url = os.environ.get("DATABASE_URL", "")
    if not url.startswith("postgresql"):
        pytest.skip("DATABASE_URL is not Postgres; skipping generated-providers test")
    try:
        with create_engine(url).connect() as conn:
            conn.execute(text("SELECT 1"))
    except OperationalError as exc:
        pytest.skip(f"Postgres not reachable ({exc})")
    return url


@pytest.fixture
def fresh_db(monkeypatch: pytest.MonkeyPatch) -> str:
    url = _postgres_or_skip()
    from app.settings import settings as live

    monkeypatch.setattr(live, "bootstrap_token", _BOOTSTRAP)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE;"))
        conn.execute(text("CREATE SCHEMA public;"))
    cfg = Config("alembic.ini")
    cfg.set_main_option("script_location", "alembic")
    command.upgrade(cfg, "head")
    from app import config_service

    config_service.invalidate_cache()
    return url


@pytest.fixture
def client(fresh_db: str):
    from app.main import app

    with TestClient(app, follow_redirects=False) as c:
        yield c


@pytest.fixture
def admin(client: TestClient) -> dict[str, str]:
    r = client.post(
        "/api/auth/bootstrap-platform-user",
        json={
            "token": _BOOTSTRAP,
            "email": "admin@viator.example",
            "name": "Admin",
            "password": "a-strong-admin-password",
        },
    )
    r.raise_for_status()
    jwt = r.json()["jwt"]
    client.cookies.clear()
    return {"Authorization": f"Bearer {jwt}"}


def _resource(rid: int, stated_modes: list[str], end_date: str = "2099-12-31") -> dict[str, Any]:
    return {
        "id": rid,
        "format": "GTFS",
        "type": "main",
        "is_available": True,
        "title": f"file {rid}",
        "modes": stated_modes,
        "metadata": {
            "start_date": "2026-09-01",
            "end_date": end_date,
            "stats": {"trips_count": 100 * rid, "stops_count": 10},
        },
    }


def _dataset(n: int, title: str, resources: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": f"{n:024x}",
        "type": "public-transit",
        "title": title,
        "licence": "lov2",
        "covered_area": [{"type": "epci", "nom": "Somewhere", "insee": "200000001"}],
        "resources": resources,
    }


_CATALOGUE = [
    _dataset(1, "Réseau urbain Tango", [_resource(11, ["bus", "tramway"])]),
    _dataset(2, "Cars interurbains", [_resource(12, ["coach"])]),
    _dataset(3, "Ancien réseau", [_resource(13, ["bus"], end_date="2020-01-01")]),
]


@pytest.fixture
def session(client: TestClient, admin: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> str:
    from app.master import nap_importer

    async def _catalogue(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return _CATALOGUE

    monkeypatch.setattr(nap_importer, "fetch_datasets", _catalogue)
    r = client.post(
        "/api/sessions",
        headers=admin,
        json={"id": _SID, "name": "FR + CH all modes", "category": "NAP", "config": {}},
    )
    assert r.status_code == 201, r.text

    # The country gate of a save: a country needs stations in master_stations.
    from app.db import SessionLocal
    from app.models import MasterStation

    with SessionLocal() as db:
        db.add(MasterStation(uic="8727100", name="Paris Gare de Lyon", country_iso="FR"))
        db.add(MasterStation(uic="8503000", name="Zürich HB", country_iso="CH"))
        db.commit()
    return _SID


def _stored_provider_ids() -> list[str]:
    from app.db import SessionLocal
    from app.models import Session as SessionRow

    with SessionLocal() as db:
        row = db.get(SessionRow, _SID)
        assert row is not None
        providers = (row.config or {}).get("sources", {}).get("providers") or []
        return [p["id"] for p in providers]


def test_options(client: TestClient, admin: dict[str, str], session: str) -> None:
    r = client.get(_URL, headers=admin)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["countries"] == ["AT", "BE", "CH", "DE", "DK", "FR", "LU", "NL", "NO", "SE"]
    assert body["groups"] == ["rail", "urban", "bus", "ferry", "lift", "air", "other"]
    # The session's engine is OTP: it would read both files of a timetable.
    assert body["netex_first"] is False
    # What a saved credential can be chosen for: the login of Austria's portal,
    # and one key per data set of Sweden's.
    assert [(a["key"], a["country"]) for a in body["accounts"]] == [
        ("AT", "AT"),
        ("SE-NETEX", "SE"),
        ("SE-GTFS", "SE"),
    ]
    assert all(isinstance(a["label"], str) and a["label"] for a in body["accounts"])


def test_routes_need_a_platform_admin(client: TestClient, session: str) -> None:
    assert client.get(_URL).status_code in (401, 403)
    assert client.post(_URL, json={"countries": ["FR"]}).status_code in (401, 403)


def test_preview_lists_every_feed_and_saves_nothing(
    client: TestClient, admin: dict[str, str], session: str
) -> None:
    r = client.post(_URL, headers=admin, json={"countries": ["FR", "CH"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["preview"] is True
    assert body["added"] == []
    assert body["config"] is None
    by_id = {f["provider_id"]: f for f in body["feeds"] if f["provider_id"]}
    assert set(by_id) == {"CHGTFS", "TDG11", "TDG12"}
    assert by_id["TDG11"]["groups"] == ["urban", "bus"]
    (old,) = [f for f in body["feeds"] if f["status"] == "skipped"]
    assert (old["reason"], old["reason_text"]) == ("expired", "its last day of service is past")
    assert body["totals"]["feeds_kept"] == 3
    assert _stored_provider_ids() == []


def test_preview_by_mode(client: TestClient, admin: dict[str, str], session: str) -> None:
    r = client.post(_URL, headers=admin, json={"countries": ["FR"], "modes": ["urban"]})
    assert r.status_code == 200, r.text
    kept = [f["provider_id"] for f in r.json()["feeds"] if f["status"] == "kept"]
    assert kept == ["TDG11"]


@pytest.mark.parametrize("body", [{"countries": ["IT"]}, {"countries": ["FR"], "modes": ["metro"]}])
def test_a_country_or_mode_that_cannot_be_generated_is_refused(
    client: TestClient, admin: dict[str, str], session: str, body: dict[str, Any]
) -> None:
    r = client.post(_URL, headers=admin, json=body)
    assert r.status_code == 400, r.text


def test_adding_saves_the_ticked_feeds_only(
    client: TestClient, admin: dict[str, str], session: str
) -> None:
    r = client.post(
        _URL,
        headers=admin,
        json={"countries": ["FR", "CH"], "preview": False, "provider_ids": ["TDG11", "CHGTFS"]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert sorted(body["added"]) == ["CHGTFS", "TDG11"]
    assert sorted(_stored_provider_ids()) == ["CHGTFS", "TDG11"]

    stored = {p["id"]: p for p in body["config"]["sources"]["providers"]}
    assert stored["TDG11"]["timetable"] == {
        "format": "gtfs",
        "source": "nap",
        "resolver": {"type": "tdg", "dataset_id": f"{1:024x}", "resource_id": 11},
    }
    assert stored["TDG11"]["country_iso"] == "FR"
    # The same mark a config save leaves: refresh before the next rebuild.
    assert (body["config"].get("_meta") or {}).get("sources_changed_at")

    from app.db import SessionLocal
    from app.models import AuditEvent

    with SessionLocal() as db:
        events = db.query(AuditEvent).filter_by(action="session.providers.bulk_imported").all()
    assert len(events) == 1

    # A second preview no longer proposes them; the third feed still is.
    again = client.post(_URL, headers=admin, json={"countries": ["FR", "CH"]}).json()
    assert again["totals"]["skipped_by_reason"] == {"already_in_session": 2, "expired": 1}
    assert [f["provider_id"] for f in again["feeds"] if f["status"] == "kept"] == ["TDG12"]


def test_adding_nothing_ticked_saves_nothing(
    client: TestClient, admin: dict[str, str], session: str
) -> None:
    r = client.post(
        _URL, headers=admin, json={"countries": ["FR"], "preview": False, "provider_ids": []}
    )
    assert r.status_code == 200, r.text
    assert r.json()["added"] == []
    assert r.json()["config"] is None
    assert _stored_provider_ids() == []


# ─────────────────────── NeTEx first, GTFS as backup ───────────────────────

_MOTIS_SID = "fr-netex-first-test"
_MOTIS_URL = f"/api/sessions/{_MOTIS_SID}/providers/generate"
_BACKUP_FOR = "backup_for"


def _netex_resource(rid: int) -> dict[str, Any]:
    resource = _resource(rid, ["bus", "tramway"])
    resource["format"] = "NeTEx"
    resource["metadata"]["stats"] = {"stop_places_count": 10}
    return resource


# The first network in both formats, the second in GTFS alone.
_BOTH_FORMATS = [
    _dataset(1, "Réseau urbain Tango", [_resource(11, ["bus", "tramway"]), _netex_resource(21)]),
    _dataset(2, "Cars interurbains", [_resource(12, ["coach"])]),
]


@pytest.fixture
def motis_session(
    client: TestClient, admin: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> str:
    from app.master import nap_importer

    async def _catalogue(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return _BOTH_FORMATS

    monkeypatch.setattr(nap_importer, "fetch_datasets", _catalogue)
    r = client.post(
        "/api/sessions",
        headers=admin,
        json={
            "id": _MOTIS_SID,
            "name": "FR NeTEx first",
            "category": "NAP",
            "config": {},
            "engine": "motis",
        },
    )
    assert r.status_code == 201, r.text

    from app.db import SessionLocal
    from app.models import MasterStation

    with SessionLocal() as db:
        db.add(MasterStation(uic="8727100", name="Paris Gare de Lyon", country_iso="FR"))
        db.commit()
    return _MOTIS_SID


def _stored_providers(sid: str) -> dict[str, dict[str, Any]]:
    from app.db import SessionLocal
    from app.models import Session as SessionRow

    with SessionLocal() as db:
        row = db.get(SessionRow, sid)
        assert row is not None
        providers = (row.config or {}).get("sources", {}).get("providers") or []
        return {p["id"]: p for p in providers}


def test_a_motis_session_can_ask_for_netex_first(
    client: TestClient, admin: dict[str, str], motis_session: str
) -> None:
    r = client.get(_MOTIS_URL, headers=admin)
    assert r.status_code == 200, r.text
    assert r.json()["netex_first"] is True


def test_netex_first_is_refused_on_a_session_that_is_not_motis(
    client: TestClient, admin: dict[str, str], session: str
) -> None:
    for preview in (True, False):
        r = client.post(
            _URL,
            headers=admin,
            json={"countries": ["FR"], "prefer_netex": True, "preview": preview},
        )
        assert r.status_code == 400, r.text
        assert "MOTIS" in r.json()["detail"]
    assert _stored_provider_ids() == []


def test_without_netex_first_a_motis_session_is_listed_as_before(
    client: TestClient, admin: dict[str, str], motis_session: str
) -> None:
    r = client.post(_MOTIS_URL, headers=admin, json={"countries": ["FR"]})
    assert r.status_code == 200, r.text
    feeds = r.json()["feeds"]
    assert sorted(f["provider_id"] for f in feeds) == ["TDG11", "TDG12"]
    assert {f["format"] for f in feeds} == {"GTFS"}
    assert {f["backup_for"] for f in feeds} == {None}


def test_netex_first_lists_the_netex_file_and_its_gtfs_backup_and_saves_both(
    client: TestClient, admin: dict[str, str], motis_session: str
) -> None:
    body = {"countries": ["FR"], "prefer_netex": True}
    r = client.post(_MOTIS_URL, headers=admin, json=body)
    assert r.status_code == 200, r.text
    preview = r.json()
    listed = {f["provider_id"]: (f["format"], f["backup_for"]) for f in preview["feeds"]}
    assert listed == {
        "TDG21": ("NeTEx", None),
        "TDG11": ("GTFS", "TDG21"),
        "TDG12": ("GTFS", None),
    }
    assert preview["totals"]["kept_by_format"] == {"GTFS": 2, "NeTEx": 1}
    assert preview["totals"]["backups_kept"] == 1
    assert _stored_providers(_MOTIS_SID) == {}

    r = client.post(_MOTIS_URL, headers=admin, json={**body, "preview": False})
    assert r.status_code == 200, r.text
    added = r.json()
    assert sorted(added["added"]) == ["TDG11", "TDG12", "TDG21"]
    assert added["made_backup"] == []
    stored = _stored_providers(_MOTIS_SID)
    assert stored["TDG21"]["timetable"] == {
        "format": "netex_fr",
        "source": "nap",
        "resolver": {"type": "tdg", "dataset_id": f"{1:024x}", "resource_id": 21},
    }
    assert {pid: p.get(_BACKUP_FOR) for pid, p in stored.items()} == {
        "TDG21": None,
        "TDG11": "TDG21",
        "TDG12": None,
    }


def test_a_gtfs_provider_of_the_session_becomes_the_backup_of_the_netex_one_added(
    client: TestClient, admin: dict[str, str], motis_session: str
) -> None:
    # The session as it is today: the GTFS file alone.
    r = client.post(
        _MOTIS_URL,
        headers=admin,
        json={"countries": ["FR"], "preview": False, "provider_ids": ["TDG11"]},
    )
    assert r.status_code == 200, r.text
    assert _stored_providers(_MOTIS_SID)["TDG11"].get(_BACKUP_FOR) is None

    body = {"countries": ["FR"], "prefer_netex": True}
    preview = client.post(_MOTIS_URL, headers=admin, json=body).json()
    (already,) = [f for f in preview["feeds"] if f["reason"] == "already_in_session"]
    assert already["backup_for"] == "TDG21"
    assert preview["totals"]["made_backup_in_session"] == 1
    assert (
        _stored_providers(_MOTIS_SID)["TDG11"].get(_BACKUP_FOR) is None
    )  # a preview saves nothing

    r = client.post(
        _MOTIS_URL, headers=admin, json={**body, "preview": False, "provider_ids": ["TDG21"]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["added"] == ["TDG21"]
    assert r.json()["made_backup"] == ["TDG11"]
    # Nothing is removed: the NeTEx provider is added beside the GTFS one.
    stored = _stored_providers(_MOTIS_SID)
    assert {pid: p.get(_BACKUP_FOR) for pid, p in stored.items()} == {
        "TDG11": "TDG21",
        "TDG21": None,
    }
    assert stored["TDG11"]["timetable"]["format"] == "gtfs"

    from app.db import SessionLocal
    from app.models import AuditEvent

    with SessionLocal() as db:
        events = db.query(AuditEvent).filter_by(action="session.providers.bulk_imported").all()
    assert len(events) == 2

    # A new list proposes neither of the two again.
    again = client.post(_MOTIS_URL, headers=admin, json=body).json()
    assert [f["provider_id"] for f in again["feeds"] if f["status"] == "kept"] == ["TDG12"]


def test_the_netex_row_left_unticked_makes_no_backup(
    client: TestClient, admin: dict[str, str], motis_session: str
) -> None:
    client.post(
        _MOTIS_URL,
        headers=admin,
        json={"countries": ["FR"], "preview": False, "provider_ids": ["TDG11"]},
    ).raise_for_status()
    r = client.post(
        _MOTIS_URL,
        headers=admin,
        json={
            "countries": ["FR"],
            "prefer_netex": True,
            "preview": False,
            "provider_ids": ["TDG12"],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["added"] == ["TDG12"]
    assert r.json()["made_backup"] == []
    assert _stored_providers(_MOTIS_SID)["TDG11"].get(_BACKUP_FOR) is None


def test_an_account_for_a_country_that_is_not_asked_for_is_refused(
    client: TestClient, admin: dict[str, str], motis_session: str
) -> None:
    r = client.post(
        _MOTIS_URL,
        headers=admin,
        json={"countries": ["FR"], "credentials": {"SE-NETEX": "some-credential"}},
    )
    assert r.status_code == 400, r.text
    assert "credentials" in r.json()["detail"]


def test_a_country_s_code_is_refused_where_the_portal_gives_a_key_per_data_set(
    client: TestClient, admin: dict[str, str], motis_session: str
) -> None:
    r = client.post(
        _MOTIS_URL,
        headers=admin,
        json={"countries": ["SE"], "credentials": {"SE": "some-credential"}},
    )
    assert r.status_code == 400, r.text
    assert "credentials" in r.json()["detail"]


def test_a_saved_configuration_with_a_backup_is_refused_on_a_session_that_is_not_motis(
    client: TestClient, admin: dict[str, str], session: str
) -> None:
    """A backup is read by a MOTIS build only: another engine would read both files."""

    def _provider(rid: int, **more: Any) -> dict[str, Any]:
        return {
            "id": f"TDG{rid}",
            "label": f"file {rid}",
            "country_iso": "FR",
            "timetable": {
                "format": "gtfs",
                "source": "nap",
                "resolver": {"type": "tdg", "dataset_id": f"{1:024x}", "resource_id": rid},
            },
            **more,
        }

    config = {"sources": {"providers": [_provider(21), _provider(11, **{_BACKUP_FOR: "TDG21"})]}}
    r = client.patch(f"/api/sessions/{_SID}", headers=admin, json={"config": config})
    assert r.status_code == 400, r.text
    assert "only a MOTIS build" in r.json()["detail"]
    assert _stored_provider_ids() == []
