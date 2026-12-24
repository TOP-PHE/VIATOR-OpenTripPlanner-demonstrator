"""PostgreSQL configured for the work it does, and the connections that reach it.

The server ran on the image's defaults (128 MB of shared buffers, 4 MB per
sort, JIT on, no record of what statements cost), and each process on
SQLAlchemy's pool of 5 + 10. docker/docker-compose.yml now sets the server,
`app/db.py` the pool, and a revision the extension and the autovacuum of the
tables coverage runs fill. These tests hold the configuration as written; the
revision runs against PostgreSQL in tests/integration/test_migrations.py.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from app import db, db_steps
from app.models import Base
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker" / "docker-compose.yml"
REVISION = ROOT / "alembic" / "versions" / "20261224_1200_stmt_stats_vacuum.py"


def _services() -> dict[str, Any]:
    services: dict[str, Any] = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    return services


def _server_settings() -> dict[str, str]:
    command = _services()["postgres"]["command"]
    assert command[0] == "postgres"
    pairs = command[1:]
    assert pairs[::2] == ["-c"] * (len(pairs) // 2), "every setting follows a -c"
    return dict(item.split("=", 1) for item in pairs[1::2])


def test_the_server_memory_is_sized_and_overridable() -> None:
    server = _server_settings()

    assert server["shared_buffers"] == "${POSTGRES_SHARED_BUFFERS:-2GB}"
    assert server["effective_cache_size"] == "${POSTGRES_EFFECTIVE_CACHE_SIZE:-16GB}"
    assert server["work_mem"] == "${POSTGRES_WORK_MEM:-32MB}"
    assert server["maintenance_work_mem"] == "${POSTGRES_MAINTENANCE_WORK_MEM:-512MB}"
    assert server["random_page_cost"] == "${POSTGRES_RANDOM_PAGE_COST:-1.1}"


def test_jit_is_off() -> None:
    assert _server_settings()["jit"] == "off"


def test_statement_costs_are_kept_and_slow_statements_logged_without_parameters() -> None:
    server = _server_settings()

    assert server["shared_preload_libraries"] == "pg_stat_statements"
    assert server["pg_stat_statements.track"] == "top"
    assert server["track_io_timing"] == "on"
    assert server["log_min_duration_statement"] == "${POSTGRES_LOG_MIN_DURATION_MS:-1000}"
    # A slow login or reset statement must not write an email or a token to the log.
    assert server["log_parameter_max_length"] == "0"


def test_the_write_ahead_log_is_compressed_and_shared_memory_is_large_enough() -> None:
    server = _server_settings()

    assert server["wal_compression"] == "on"
    assert server["max_wal_size"] == "4GB"
    assert _services()["postgres"]["shm_size"] == "1gb"


@pytest.mark.parametrize(("service", "name"), [("web", "viator-web"), ("worker", "viator-worker")])
def test_web_and_worker_name_their_connections_and_share_the_pool_settings(
    service: str, name: str
) -> None:
    environment = _services()[service]["environment"]

    assert environment["DB_APPLICATION_NAME"] == name
    assert environment["DB_POOL_SIZE"] == "${DB_POOL_SIZE:-10}"
    assert environment["DB_MAX_OVERFLOW"] == "${DB_MAX_OVERFLOW:-10}"


# ── the pool ───────────────────────────────────────────────────────────


def test_the_pool_defaults_to_ten_and_ten_more() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert (settings.db_pool_size, settings.db_max_overflow) == (10, 10)
    assert settings.db_pool_timeout_seconds == 30
    assert settings.db_application_name == "viator"


@pytest.mark.parametrize(
    ("field", "value", "default"),
    [
        ("db_pool_size", "0", 10),
        ("db_max_overflow", "lots", 10),
        ("db_pool_timeout_seconds", "-5", 30),
    ],
)
def test_a_typo_in_a_pool_setting_falls_back_to_its_default(
    field: str, value: str, default: int
) -> None:
    settings = Settings(_env_file=None, **{field: value})  # type: ignore[call-arg]

    assert getattr(settings, field) == default


def test_the_engine_takes_its_pool_and_name_from_the_settings() -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        db_pool_size=7,
        db_max_overflow=3,
        db_pool_timeout_seconds=12,
        db_application_name="viator-zz",
    )

    options = db.engine_options(settings)

    assert options["pool_size"] == 7
    assert options["max_overflow"] == 3
    assert options["pool_timeout"] == 12
    assert options["pool_pre_ping"] is True
    assert options["connect_args"] == {"application_name": "viator-zz"}


def test_the_running_engine_uses_them() -> None:
    assert db.engine.pool.size() == db.settings.db_pool_size  # type: ignore[attr-defined]


def test_the_held_step_limiter_has_one_token_more_than_the_pool_has_connections() -> None:
    settings = db.settings
    pool_connections = settings.db_pool_size + settings.db_max_overflow
    assert pool_connections + 1 == db_steps.DB_STEP_TOKENS


# ── the revision ───────────────────────────────────────────────────────


def _revision() -> Any:
    spec = importlib.util.spec_from_file_location("statement_stats_autovacuum", REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_follows_the_last_one() -> None:
    revision = _revision()

    assert revision.revision == "20261224_1200_stmt_stats_vacuum"
    assert revision.down_revision == "20261116_1200_hafas_places"


def test_the_revision_tunes_tables_that_exist() -> None:
    revision = _revision()

    assert set(revision.CHURN_TABLES) <= set(Base.metadata.tables)
    assert revision.VACUUM_SCALE_FACTOR < 0.2  # PostgreSQL's default
    assert revision.ANALYZE_SCALE_FACTOR < 0.1


def test_every_revision_id_fits_alembics_version_column() -> None:
    """`alembic_version.version_num` is VARCHAR(32): a longer id makes every upgrade fail
    when it writes the version, after the revision's own statements have run."""
    ids = {}
    for path in sorted((ROOT / "alembic" / "versions").glob("*.py")):
        found = re.search(r'^revision: str = "([^"]+)"', path.read_text(encoding="utf-8"), re.M)
        assert found is not None, path.name
        ids[path.name] = found.group(1)

    too_long = {name: rid for name, rid in ids.items() if len(rid) > 32}
    assert not too_long
