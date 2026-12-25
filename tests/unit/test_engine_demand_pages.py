"""What the pages say about the engines started on demand (app/engine_demand.py)."""

from __future__ import annotations

from pathlib import Path

from app import engine_demand
from app.config_schema import CONFIG_SCHEMA, default_for

_TEMPLATES = Path(__file__).resolve().parents[2] / "app" / "templates"


def _page(name: str) -> str:
    return (_TEMPLATES / name).read_text(encoding="utf-8")


def test_the_sessions_page_has_the_tick_box_and_saves_the_config_key():
    page = _page("admin/sessions.html")
    assert 'data-role="engine-on-demand"' in page
    assert f"s.config.get('{engine_demand.ON_DEMAND}') is sameas true" in page
    assert f"cfg.{engine_demand.ON_DEMAND} = true" in page
    assert f"delete cfg.{engine_demand.ON_DEMAND}" in page


def test_the_journey_page_shows_the_sentence_of_an_engine_that_is_not_ready():
    assert f"e.reason === '{engine_demand.NOT_READY}'" in _page("journey.html")


def test_the_two_settings_exist_and_are_on_the_config_page():
    page = _page("admin/config.html")
    for key in ("ENGINES_ON_DEMAND_MAX_RUNNING", "ENGINE_ON_DEMAND_WAIT_S"):
        assert key in CONFIG_SCHEMA
        assert f"'{key}'" in page
    assert default_for("ENGINES_ON_DEMAND_MAX_RUNNING") == engine_demand.DEFAULT_MAX_RUNNING
    assert default_for("ENGINE_ON_DEMAND_WAIT_S") == 300


def test_the_wait_stays_under_the_time_nginx_gives_a_request():
    assert CONFIG_SCHEMA["ENGINE_ON_DEMAND_WAIT_S"]["max"] < 600
