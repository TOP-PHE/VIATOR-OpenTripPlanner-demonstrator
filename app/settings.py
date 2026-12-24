"""Process-level settings — env-driven, not user-editable.

User-editable runtime config (SMTP, concurrency limits, registration policy,
retention) lives in `platform_config` and is managed via the admin UI — see
`app.config_schema`.

Anything that needs to change without redeploying belongs in `platform_config`.
Anything that's an infrastructure invariant (DB URL, JWT secret, paths) belongs here.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings

_log = logging.getLogger(__name__)
_HEADROOM_RE = re.compile(r"^(\d+)\s*[gG]?$")
_HEADROOM_DEFAULTS = {"otp_serve_mem_headroom_gb": 6, "otp_build_mem_headroom_gb": 4}


def headroom_gb_or_default(value: Any, default: int, name: str) -> int:
    """Whole gigabytes from `value` (int, "8" or "8g"), else `default` (logged)."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    match = _HEADROOM_RE.match(value.strip()) if isinstance(value, str) else None
    if match:
        return int(match.group(1))
    _log.warning("%s=%r is not a whole number of GB; using %d", name.upper(), value, default)
    return default


# Default and smallest accepted value of the whole-number settings.
_WHOLE_NUMBER_SETTINGS = {
    "build_min_free_gb": (30, 0),
    "build_max_hours": (12, 0),
    "graph_builds_kept": (2, 1),
    "db_pool_size": (10, 1),
    "db_max_overflow": (10, 0),
    "db_pool_timeout_seconds": (30, 1),
}


def whole_number_or_default(value: Any, default: int, minimum: int, name: str) -> int:
    """A whole number not below `minimum` from `value` (int or digits, "30g" read
    as 30), else `default` (logged): a typo in `.env` must not stop the worker."""
    number = headroom_gb_or_default(value, default, name)
    if number >= minimum:
        return number
    _log.warning("%s=%r is below %d; using %d", name.upper(), value, minimum, default)
    return default


_TRUE_WORDS = {"true", "1", "yes", "on"}
_FALSE_WORDS = {"false", "0", "no", "off"}


def switch_or_default(value: Any, default: bool, name: str) -> bool:
    """A boolean from `value` (bool or true/false, 1/0, yes/no, on/off), else `default` (logged)."""
    if isinstance(value, bool):
        return value
    word = value.strip().lower() if isinstance(value, str) else None
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    _log.warning("%s=%r is not true or false; using %s", name.upper(), value, str(default).lower())
    return default


# HS256 signs with the secret itself: one shorter than the 256-bit digest is
# weaker than the signature it produces (RFC 7518, section 3.2).
JWT_SECRET_MIN_BYTES = 32
# The placeholders this repository publishes all begin so: the default of
# `Settings.jwt_secret` below and the line of docker/.env.example. Anyone can
# read them, so a session signed with one proves nothing.
_PLACEHOLDER_PREFIX = "change-me"


def jwt_secret_problem(secret: str) -> str | None:
    """Why `secret` may not sign sessions, in words for the operator; None when it may."""
    if secret.startswith(_PLACEHOLDER_PREFIX):
        return "is still a placeholder published in the repository"
    if len(secret.encode("utf-8")) < JWT_SECRET_MIN_BYTES:
        return f"is shorter than {JWT_SECRET_MIN_BYTES} bytes"
    return None


class Settings(BaseSettings):
    # Persistence
    database_url: str = "postgresql+psycopg://otp:otp@postgres:5432/otp"
    # Connections each process (web, worker) keeps to postgres (app/db.py): a
    # pool of `db_pool_size`, plus up to `db_max_overflow` opened when it is
    # busy. A request that finds all of them taken waits `db_pool_timeout_seconds`,
    # then fails. 10 + 10 covers the 20 journey searches web runs at once
    # (MAX_CONCURRENT_JOURNEYS); web and worker together stay well under the
    # server's 100 connections, with room for the station module's 12.
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_timeout_seconds: int = 30
    # How postgres names this process's connections (`pg_stat_activity`,
    # `pg_stat_statements`): docker-compose.yml sets `viator-web`, `viator-worker`.
    db_application_name: str = "viator"
    inbox_dir: Path = Path("/data/inbox")
    graph_dir: Path = Path("/data/graphs")

    # Phase-1 upload UI (HTTP basic auth — kept until journey UI lands).
    # Off unless BOTH are set; unset and empty mean the same thing (Phase-2 mode).
    admin_user: str = ""
    admin_password: str = ""
    max_upload_mb: int = 2048
    debounce_seconds: int = 1800
    # v0.1.32 — default bumped 12g → 24g. The 12g default fit when VIATOR
    # was France-only / single-provider (IDF-scale). With multi-NAP and
    # EU-scale rail-focused sessions the standard case is now ~3-8
    # providers, and 12g OOMs deep into "Intersecting unconnected areas".
    # Operators on tight VPS dial down per-session via session.config.
    # The .env's OTP_BUILD_HEAP override still wins; this only affects
    # the fallback when neither env nor session config sets a value.
    otp_build_heap: str = "24g"

    # Issue #374 — memory caps with no swap (app/memory_caps.py). Read by web,
    # which renders the per-session compose file, and by the worker.
    # OTP serve containers: capped by default at their -Xmx plus headroom
    # (app/otp_heap.serve_mem_limit_for_heap); the headroom setting can widen
    # the cap, never narrow it below heap + 4g. False = no cap (as before #374).
    otp_serve_mem_cap: bool = True
    otp_serve_mem_headroom_gb: int = 6
    # The build cap (app/otp_heap.mem_limit_for_heap) has no swap behind it
    # either; this widens it (never below heap + max(4g, heap/6)).
    otp_build_mem_headroom_gb: int = 4
    # Issue #384 — how an OTP serve JVM gives unused heap back to the host,
    # rendered by web into each otp-<sid> service (docker/otp/entrypoint.sh
    # reads it): g1-uncommit (default), zgc or legacy. An unknown value is
    # logged and the default rendered. The soft max heap (e.g. "24g") is read
    # by ZGC only and ignored, with a log line, where it is above a session's
    # heap. Both apply when compose next recreates the container.
    otp_serve_gc_mode: str = "g1-uncommit"
    otp_serve_soft_max_heap: str = ""
    # Prometheus as web reaches it on the compose network (no host port, no
    # credentials), for the peak memory on the Sessions page (#384).
    # Empty = do not ask; the page then shows each heap and cap only.
    prometheus_url: str = "http://prometheus:9090/prometheus"
    # MOTIS has no heap to derive a cap from (its memory follows the imported
    # data), so its caps are opt-in: empty = no cap. Set them from the
    # "Container memory" panel (peak plus a margin), e.g. "32g".
    motis_serve_mem_limit: str = ""
    motis_build_mem_limit: str = ""

    # The data disk during a rebuild (app/disk_guard.py). A build does not start
    # unless the disk has this much free beyond the size of the session's
    # current build, and the worker stops a running one as soon as the free
    # space falls under it, so that a build never fills the disk (postgres and
    # web stop on a full disk). Whole GB; 0 turns both checks off.
    build_min_free_gb: int = 30
    # The longest a rebuild job may run, counted from its start, before the
    # worker stops it (a hung import otherwise runs until someone notices).
    # Whole hours; 0 = no limit.
    build_max_hours: int = 12
    # Complete builds kept per session after a successful one: the build served
    # and the ones before it, each a rollback point. At least 1.
    graph_builds_kept: int = 2

    # JWT-based auth (step 3+). Web refuses to start on this placeholder, on the
    # one of docker/.env.example and on any secret under 32 bytes
    # (`jwt_secret_problem`, checked in app/main.py `_startup`).
    jwt_secret: str = "change-me-in-prod-use-32-bytes-random"  # noqa: S105 — placeholder default; JWT_SECRET must replace it
    jwt_alg: str = "HS256"
    jwt_ttl_seconds: int = 12 * 3600  # 12 h
    jwt_cookie_name: str = "viator_jwt"
    jwt_cookie_secure: bool = False  # set True behind TLS

    # First-platform-admin bootstrap. Empty disables the bootstrap endpoint.
    bootstrap_token: str = ""

    # Used to build magic-link URLs in confirmation / password-reset emails.
    public_base_url: str = "http://localhost:8000"

    # Structured logging — see app.logging_config.setup_logging.
    # log_format=json emits JSON to stdout (production / containers);
    # log_format=console emits human-readable colored output (local dev).
    log_level: str = "INFO"
    log_format: str = "json"

    # Build/release version surfaced in the UI header and /healthz/version.
    # Baked into the web image at build time via a Docker `ARG VIATOR_VERSION`
    # promoted to ENV (see docker/web/Dockerfile). The GHA workflow sets it
    # from the git tag (e.g. `v0.1.8`); local `docker compose build` passes
    # the value of the host-side `.env` `VIATOR_VERSION` — see compose `args:`.
    # If the env var is missing entirely (running tests, bare `python -m app`),
    # default `"dev"` keeps the badge non-blank.
    viator_version: str = "dev"

    # Multimodal Station Mapping module (MSMM) — the journey typeahead's
    # station source, see app/station_module.py. Both empty (the default):
    # the module is not used and the typeahead serves VIATOR's own
    # master_stations list. The URL is the module's in-network address,
    # `http://msmm-web:8000`; the token is the module's MSMM_INTERNAL_TOKEN,
    # generated on the server and kept in docker/.env only. repr=False keeps
    # it out of every repr of the settings, and SecretStr out of any dump of
    # them: app/station_module.py reads it with get_secret_value() only when it
    # builds the Authorization header. No `MSMM_` prefix on purpose:
    # the module refuses any unknown `MSMM_` name in its own environment.
    station_module_url: str = ""
    station_module_token: SecretStr = Field(default=SecretStr(""), repr=False)

    @field_validator("otp_serve_mem_cap", mode="before")
    @classmethod
    def _tolerant_cap_switch(cls, value: Any) -> Any:
        """A typo in OTP_SERVE_MEM_CAP must not stop web: the caps stay on."""
        return switch_or_default(value, True, "otp_serve_mem_cap")

    @field_validator("otp_serve_mem_headroom_gb", "otp_build_mem_headroom_gb", mode="before")
    @classmethod
    def _tolerant_headroom(cls, value: Any, info: Any) -> Any:
        """A headroom typo in `.env` must not stop web or the worker.

        Accepts an integer, or one followed by "g" ("8g" is read as 8); any
        other value is logged and replaced by the field's default.
        """
        return headroom_gb_or_default(value, _HEADROOM_DEFAULTS[info.field_name], info.field_name)

    @field_validator(*_WHOLE_NUMBER_SETTINGS, mode="before")
    @classmethod
    def _tolerant_whole_number(cls, value: Any, info: Any) -> Any:
        """A typo in a build setting must not stop the worker: logged, and the default used."""
        default, minimum = _WHOLE_NUMBER_SETTINGS[info.field_name]
        return whole_number_or_default(value, default, minimum, info.field_name)

    class Config:
        env_file = ".env"


settings = Settings()
