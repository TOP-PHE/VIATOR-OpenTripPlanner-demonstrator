"""A session's own MOTIS settings written into the build's config.yml
(app/motis_config.py): the four settings, where each goes, the choices MOTIS
would refuse, and the session config check."""

from __future__ import annotations

from pathlib import Path

import pytest

from app import motis_config, session_config

# What `motis config <osm.pbf> <feeds>` writes once VIATOR removed `tiles:`
# (MOTIS 2.11.2, `config::read_simple`), cut to the lines that matter here.
_CONFIG = (
    "osm: /inbox/s/osm/osm.pbf\n"
    "timetable:\n"
    "  first_day: TODAY\n"
    "  num_days: 365\n"
    "  railviz: true\n"
    "  with_shapes: true\n"
    "  datasets:\n"
    "    sncf:\n"
    "      path: /inbox/s/gtfs/sncf.zip\n"
    "      with_shapes: true\n"
    "street_routing: true\n"
    "osr_footpath: false\n"
    "geocoding: true\n"
    "reverse_geocoding: true\n"
)


def _lines(text: str) -> list[str]:
    return text.splitlines()


def test_with_no_setting_nothing_changes(tmp_path: Path) -> None:
    file = tmp_path / "config.yml"
    file.write_bytes(_CONFIG.encode())
    assert motis_config.apply(file, {}) == []
    assert file.read_bytes() == _CONFIG.encode()
    assert motis_config.rewrite(_CONFIG, {}) == (_CONFIG, [])


def test_footpaths_are_a_top_level_setting() -> None:
    text, notes = motis_config.rewrite(_CONFIG, {"footpaths": True})
    assert "osr_footpath: true" in _lines(text)
    assert "osr_footpath: false" not in _lines(text)
    assert notes == ["motis setting: walks between stops on the streets on (osr_footpath)"]


def test_shapes_and_railviz_are_set_in_the_timetable_only() -> None:
    text, notes = motis_config.rewrite(_CONFIG, {"shapes": False, "railviz": False})
    lines = _lines(text)
    assert "  with_shapes: false" in lines
    assert "  railviz: false" in lines
    # A dataset's own line of the same name, deeper, is not the setting.
    assert "      with_shapes: true" in lines
    assert notes == [
        "motis setting: exact route shapes off (timetable.with_shapes)",
        "motis setting: live map index off (timetable.railviz)",
    ]


def test_merging_duplicates_is_a_timetable_setting_motis_leaves_off() -> None:
    text, notes = motis_config.rewrite(_CONFIG, {"merge_duplicates": True})
    lines = _lines(text)
    assert lines[lines.index("timetable:") + 1] == "  merge_dupes_inter_src: true"
    # Only between feeds: duplicates inside one feed are not asked.
    assert "merge_dupes_intra_src" not in text
    assert notes == [
        "motis setting: merging of a trip two feeds give on (timetable.merge_dupes_inter_src)"
    ]


def test_geocoding_sets_both_of_motis_s_keys() -> None:
    text, _ = motis_config.rewrite(_CONFIG, {"geocoding": False})
    assert "geocoding: false" in _lines(text)
    assert "reverse_geocoding: false" in _lines(text)


def test_everything_else_is_left_as_written() -> None:
    text, _ = motis_config.rewrite(_CONFIG, {"footpaths": True, "shapes": False})
    changed = [(a, b) for a, b in zip(_lines(_CONFIG), _lines(text), strict=True) if a != b]
    assert changed == [
        ("  with_shapes: true", "  with_shapes: false"),
        ("osr_footpath: false", "osr_footpath: true"),
    ]


def test_a_key_motis_did_not_write_is_added() -> None:
    bare = "osm: x\ntimetable:\n  first_day: TODAY\n  datasets:\n    a:\n      path: a.zip\nstreet_routing: true\n"
    text, _ = motis_config.rewrite(bare, {"footpaths": True, "railviz": False})
    lines = _lines(text)
    assert lines[lines.index("timetable:") + 1] == "  railviz: false"
    assert lines[-1] == "osr_footpath: true"
    # Written twice, the file is the same: nothing is added a second time.
    assert motis_config.rewrite(text, {"footpaths": True, "railviz": False})[0] == text


@pytest.mark.parametrize(
    "config",
    [
        _CONFIG.replace("street_routing: true\n", "street_routing: false\n"),
        _CONFIG.replace("street_routing: true\n", ""),
    ],
)
def test_footpaths_without_street_routing_are_not_asked(config: str) -> None:
    text, notes = motis_config.rewrite(config, {"footpaths": True})
    assert text == config
    assert notes == [
        "motis setting: walks between stops on the streets left as MOTIS wrote it "
        "(it needs street routing, which needs an OSM file)"
    ]


def test_street_routing_given_as_a_block_counts_as_on() -> None:
    config = _CONFIG.replace(
        "street_routing: true\n", "street_routing:\n  elevation_data_dir: /srtm\n"
    )
    text, _ = motis_config.rewrite(config, {"footpaths": True})
    assert "osr_footpath: true" in _lines(text)


def test_shapes_stay_on_when_routed_shapes_are_asked() -> None:
    config = _CONFIG.replace("  datasets:\n", "  route_shapes:\n    mode: all\n  datasets:\n")
    text, notes = motis_config.rewrite(config, {"shapes": False})
    assert text == config
    assert "left as MOTIS wrote it" in notes[0]


def test_a_timetable_setting_without_a_timetable_is_not_asked() -> None:
    text, notes = motis_config.rewrite("osm: x\nstreet_routing: true\n", {"railviz": False})
    assert text == "osm: x\nstreet_routing: true\n"
    assert notes == [
        "motis setting: live map index left as MOTIS wrote it (the configuration has no timetable)"
    ]


def test_the_file_is_rewritten_in_place(tmp_path: Path) -> None:
    file = tmp_path / "config.yml"
    file.write_text(_CONFIG, encoding="utf-8")
    notes = motis_config.apply(file, {"footpaths": True})
    assert len(notes) == 1
    assert "osr_footpath: true" in file.read_text(encoding="utf-8").splitlines()


# ── the session config ──────────────────────────────────────────────


def test_a_session_s_settings_are_read_from_its_config() -> None:
    assert motis_config.settings_of({"motis_import": {"footpaths": True}}) == {"footpaths": True}
    assert motis_config.settings_of({}) == {}
    assert motis_config.settings_of(None) == {}


@pytest.mark.parametrize(
    "value", ["yes", ["footpaths"], {"footpaths": "true"}, {"footpaths": 1}, {"tiles": True}]
)
def test_settings_that_are_not_valid_change_nothing_at_a_build(value: object) -> None:
    assert motis_config.settings_of({"motis_import": value}) == {}


def test_the_session_config_check_accepts_the_four_settings() -> None:
    config = {"motis_import": dict.fromkeys(motis_config.SETTINGS, False)}
    session_config.validate_settings(config)
    assert config["motis_import"] == dict.fromkeys(motis_config.SETTINGS, False)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("yes", "motis_import must be a mapping"),
        ({"tiles": True}, "unknown setting 'tiles'"),
        ({"footpaths": "true"}, "motis_import.footpaths must be true or false"),
        ({"shapes": 0}, "motis_import.shapes must be true or false"),
    ],
)
def test_the_session_config_check_refuses_anything_else(value: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        session_config.validate_settings({"motis_import": value})


# ─────────────────────── the time to change at a NeTEx stop ───────────────────────


def test_a_session_with_a_netex_file_counts_four_minutes(tmp_path: Path) -> None:
    assert motis_config.change_minutes(tmp_path) == 2  # no inbox at all
    (tmp_path / "gtfs").mkdir()
    (tmp_path / "gtfs" / "sncf.zip").write_bytes(b"x")
    (tmp_path / "netex").mkdir()
    assert motis_config.change_minutes(tmp_path) == 2
    (tmp_path / "netex" / "notes.txt").write_bytes(b"x")
    assert motis_config.change_minutes(tmp_path) == 2
    (tmp_path / "netex" / "sbb.zip").write_bytes(b"x")
    assert motis_config.change_minutes(tmp_path) == 4


def test_four_minutes_are_written_as_a_timetable_setting(tmp_path: Path) -> None:
    config = tmp_path / "config.yml"
    config.write_text(_CONFIG, encoding="utf-8")
    notes = motis_config.set_change_minutes(config, 4)
    assert len(notes) == 1
    assert notes[0].startswith("motis: 4 min to change at a stop whose feed gives no time")
    lines = _lines(config.read_text(encoding="utf-8"))
    assert "  default_transfer_time: 4" in lines
    # Inside the timetable block, before the next top-level key, nothing else touched.
    assert lines.index("  default_transfer_time: 4") < lines.index("street_routing: true")
    assert [line for line in lines if "default_transfer_time" not in line] == _lines(_CONFIG)
    # Written once: a second pass replaces the line.
    motis_config.set_change_minutes(config, 4)
    assert config.read_text(encoding="utf-8").count("default_transfer_time") == 1


def test_motis_s_own_two_minutes_are_not_written(tmp_path: Path) -> None:
    config = tmp_path / "config.yml"
    config.write_text(_CONFIG, encoding="utf-8")
    assert motis_config.set_change_minutes(config, 2) == []
    assert config.read_text(encoding="utf-8") == _CONFIG


def test_a_configuration_without_a_timetable_gets_no_time_to_change(tmp_path: Path) -> None:
    config = tmp_path / "config.yml"
    config.write_text("osm: /inbox/s/osm/osm.pbf\nstreet_routing: true\n", encoding="utf-8")
    notes = motis_config.set_change_minutes(config, 4)
    assert notes == [
        "motis: default_transfer_time not written (the configuration has no timetable)"
    ]
    assert "default_transfer_time" not in config.read_text(encoding="utf-8")
