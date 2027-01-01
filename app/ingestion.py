"""Per-session ingestion dispatcher.

Routes uploaded files into the right per-session inbox subtree and decides
whether an OTP rebuild is needed for that session.

Layout:
  /data/inbox/<session_id>/{gtfs,osm,netex,archive,runtime,_staging}/

Multi-feed GTFS:
  Sessions can have multiple GTFS feeds (SNCF + IDFM + Trenitalia, etc.).
  Each feed lands at `inbox/<sid>/gtfs/<feed_id_lower>.zip`. The OTP entrypoint
  scans `gtfs/*.zip` at build time and generates a `build-config.json` with
  one transitFeeds entry per file (feedId = filename stem, uppercased). See
  docker/otp/entrypoint.sh.

  Single-feed sessions (legacy and the common case) stage at the default
  `gtfs.zip` filename, which the build-config generator turns into a
  feedId of `GTFS` — same routing behaviour as before.
"""

from __future__ import annotations

import os
import re
import shutil
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session as DbSession

from . import modes
from .feed_resolvers import validate_resolver
from .models import RebuildJob
from .models import Session as SessionRow
from .settings import settings

# A session's config key: true = every rebuild of the session in max-memory
# mode, the ones a refresh or an upload queues included (`wants_max_memory`).
BUILD_MAX_MEMORY = "build_max_memory"
# A provider's key: the id of the provider of the same session it is the backup
# of. A MOTIS build reads a backup's file only when the other provider has no
# usable file (app/timetable_backup.py): "NeTEx first, GTFS as backup".
BACKUP_FOR = "backup_for"
# A session's config key: true = a MOTIS build runs its import one task per
# container (`app/motis_build.py`, `wants_staged_build`).
MOTIS_STAGED_BUILD = "motis_staged_build"
# Said in a job's log when the max-memory mode came from that setting.
_MAX_MEMORY_SETTING = " (max-memory: the session's setting)"

# The kind of a French-profile NeTEx timetable fetched for a provider of format
# `netex_fr`. `detect` never returns it (it says NeTEx-FR-Horaires or -Arrets,
# by the file names, which tell nothing reliable), so no manual upload can
# declare it: only a provider's download places such a file in a build slot.
FRENCH_NETEX_KIND = "NeTEx-FR"

# Which detected kinds get staged into OTP's build inbox vs. stored elsewhere.
STAGE_INTO_OTP_INBOX: dict[str, str] = {
    "GTFS": "gtfs",
    "NeTEx-Nordic": "netex",
    "NeTEx-EPIP": "netex",
    FRENCH_NETEX_KIND: "netex",
    "OSM-PBF": "osm",
}

# Canonical default filename per kind. For GTFS, multi-feed sessions override
# this with a per-feed name (`<feed_id_lower>.zip`) — see `dispatch(...,
# staged_filename=)`. The entrypoint reads zips by glob from `gtfs/*.zip`
# regardless of name, and the build-config generator derives feedId from the
# stem.
_NETEX_DEFAULT_FILENAME = "netex.zip"
STAGE_INTO_OTP_INBOX_FILENAME: dict[str, str] = {
    "GTFS": "gtfs.zip",
    "NeTEx-Nordic": _NETEX_DEFAULT_FILENAME,
    "NeTEx-EPIP": _NETEX_DEFAULT_FILENAME,
    FRENCH_NETEX_KIND: _NETEX_DEFAULT_FILENAME,
    "OSM-PBF": "osm.pbf",
}

# Feed IDs become OTP feedId namespaces on stop_ids (e.g. `SNCF:OCETrain-…`).
# OTP doesn't enforce a strict format but we keep ours alphanumeric-uppercase
# to avoid surprises with stop-id parsing in the journey UI. Filenames are
# the lowercased form (case-insensitive filesystems on macOS/Windows would
# otherwise collide on rename).
_FEED_ID_RE = re.compile(r"^[A-Z][A-Z0-9_-]{1,15}$")
_COUNTRY_ISO_RE = re.compile(r"^[A-Z]{2}$")

# Timetable formats OTP can ingest natively. NeTEx-FR is intentionally not
# in this set — OTP doesn't read it, so accepting it for routing would be
# a footgun. Operators wanting NeTEx-FR archive-only (compliance) should
# still use the manual upload path with `declared_standard=NeTEx-FR-…`,
# which dispatches to `inbox/<sid>/archive/` and never touches OTP.
_OTP_TIMETABLE_FORMATS: frozenset[str] = frozenset({"gtfs", "netex_nordic", "netex_epip"})
# Formats only MOTIS is given: the French NeTEx profile, which its loader has a
# code path for. A session of another engine refuses them at save
# (`motis_only_problem`), since OTP's entrypoint reads every zip of netex/.
MOTIS_ONLY_FORMATS: frozenset[str] = frozenset({"netex_fr"})
TIMETABLE_FORMATS: frozenset[str] = _OTP_TIMETABLE_FORMATS | MOTIS_ONLY_FORMATS

# Where a provider's timetable content comes from (v0.1.37).
#   "url"    — download from timetable.url (the original behaviour)
#   "upload" — an operator file attached to this provider, landed at its
#              inbox slot via POST /{sid}/uploads?provider_id=...
#   "cross_border_filter" — a *derived* provider: it owns no feed of its own,
#              only a link (`derived_from`) to a national provider's slot in
#              another session plus filter params. Build/refresh runs
#              app.gtfs_cross_border_filter.filter_to_cross_border on the
#              linked national feed into this provider's slot. One source of
#              truth, no drift. See docs/provider-source-modes-design.md §12.
#   "nap"    — a `resolver` names the feed on its National Access Point; each
#              refresh resolves the *current* file URL (the file name rotates
#              on most portals). See app/feed_resolvers.py and
#              docs/nap-feed-resolvers.md.
# A "server_file" mode (reference a pre-generated artifact) is still planned
# (§9 Phase 2) and is not yet a valid value.
_TIMETABLE_SOURCES: frozenset[str] = frozenset({"url", "upload", "cross_border_filter", "nap"})

# The OTP entrypoint's build-config generator reads each timetable file
# from one of these subdirs (the v0.1.4 single-feed code already did this
# for gtfs/; netex/ is now wired through the same path). Per-format inbox
# subdir + per-format `transitFeeds.type` value for build-config.json.
TIMETABLE_FORMAT_DETAILS: dict[str, dict[str, str]] = {
    "gtfs": {"subdir": "gtfs", "otp_type": "gtfs", "kind": "GTFS"},
    "netex_nordic": {"subdir": "netex", "otp_type": "netex", "kind": "NeTEx-Nordic"},
    "netex_epip": {"subdir": "netex", "otp_type": "netex", "kind": "NeTEx-EPIP"},
    "netex_fr": {"subdir": "netex", "otp_type": "netex", "kind": FRENCH_NETEX_KIND},
}

# Stored but does NOT trigger an OTP rebuild (Phase 6 — see strategy doc).
ARCHIVE_ONLY: set[str] = {
    "NeTEx-FR-Horaires",
    "NeTEx-FR-Arrets",
}

# Loaded into the database / staged for the OJP adapter (Phase 5).
LOAD_TO_DB: set[str] = {
    "SNCF-MCT",
    "SNCF-Stations",
}


def session_inbox(session_id: str | None) -> Path:
    """Return the per-session inbox dir, falling back to a `_phase1` bucket
    while the upload UI still lacks a session selector."""
    sid = session_id or "_phase1"
    return settings.inbox_dir / sid


def normalize_gtfs_sources(raw: object) -> list[dict[str, str]]:
    """Coerce `config.sources.gtfs` into a canonical multi-feed list.

    Accepts:
      - None / "" → []
      - str (legacy single URL) → [{"id": "GTFS", "url": <url>}]
      - list of {"id": str, "url": str} → returned as-is after validation

    Raises ValueError if the shape is wrong or any feed_id fails the regex.
    The "GTFS" default for the legacy single-string form keeps the OTP
    feedId stable across the migration: a graph that previously had a
    single feed with feedId="DEFAULT" (from the old hardcoded build-config)
    now has a single feed with feedId="GTFS" — small visible change in
    stop_id prefixes, but consistent with the new naming rule.
    """
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        return [{"id": "GTFS", "url": raw}]
    if not isinstance(raw, list):
        raise ValueError(f"config.sources.gtfs must be a string or list, got {type(raw).__name__}")
    out: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"feeds[{i}] must be an object with 'id' and 'url'")
        feed_id = (entry.get("id") or "").strip()
        url = (entry.get("url") or "").strip()
        if not feed_id or not _FEED_ID_RE.fullmatch(feed_id):
            raise ValueError(
                f"feeds[{i}].id={feed_id!r} must match /^[A-Z][A-Z0-9_-]{{1,15}}$/ "
                "(e.g. SNCF, IDFM, TRENITALIA, FR-SNCF)"
            )
        if feed_id in seen_ids:
            raise ValueError(f"feed id {feed_id!r} appears twice")
        seen_ids.add(feed_id)
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"feeds[{i}].url={url!r} must be an http(s) URL")
        out.append({"id": feed_id, "url": url})
    return out


def gtfs_staged_filename(feed_id: str) -> str:
    """Canonical inbox filename for one GTFS feed in a multi-feed session.

    Lowercased so case-insensitive filesystems don't collide. The OTP
    entrypoint's build-config generator re-uppercases the stem to recover
    the operator-facing feedId.
    """
    return f"{feed_id.lower()}.zip"


def staged_filename_for_format(feed_id: str, fmt: str) -> str:
    """Canonical inbox filename for any timetable format (GTFS or NeTEx).

    Stem is the lowercased feed_id (case-insensitive FS safety); extension
    is always .zip — both GTFS and NeTEx ship as ZIP archives. The dispatch
    target subdir is determined by the format (`gtfs/` vs `netex/`), which
    keeps the entrypoint's build-config generator able to assign the right
    OTP `transitFeeds.type` value when scanning each subdir.
    """
    if fmt not in TIMETABLE_FORMATS:
        raise ValueError(f"Unknown timetable format {fmt!r}. Valid: {sorted(TIMETABLE_FORMATS)}")
    return f"{feed_id.lower()}.zip"


def staged_slot_for_format(feed_id: str, fmt: str) -> tuple[str, str]:
    """The `(subdir, filename)` slot a provider's timetable is placed in.

    The subdir is the one `place` (called by `dispatch`) picks for the kind
    the format is fetched as: `STAGE_INTO_OTP_INBOX[kind]`. GTFS and NeTEx
    share the file name, so the pair, not the name alone, tells one slot
    from the other (issue #381). ValueError for an unknown format.
    """
    filename = staged_filename_for_format(feed_id, fmt)
    return STAGE_INTO_OTP_INBOX[TIMETABLE_FORMAT_DETAILS[fmt]["kind"]], filename


# A derived (`cross_border_filter`) provider's file is always GTFS: the filter
# reads a GTFS feed and writes GTFS (app/gtfs_cross_border_filter.py), whatever
# format the provider declares. Saves refuse another format for a new derived
# provider; configs stored before keep loading (issue #381).
DERIVED_SOURCE = "cross_border_filter"
DERIVED_TIMETABLE_FORMAT = "gtfs"


def provider_timetable_format(provider: dict[str, Any]) -> str:
    """The format of the file in a provider's slot: its declared format, or
    GTFS for a derived provider (`DERIVED_TIMETABLE_FORMAT`)."""
    tt = provider.get("timetable") or {}
    if tt.get("source") == DERIVED_SOURCE:
        return DERIVED_TIMETABLE_FORMAT
    return str(tt.get("format") or "gtfs")


def provider_slot(provider: dict[str, Any]) -> tuple[str, str]:
    """The `(subdir, filename)` slot of a normalised provider's timetable.
    ValueError for an unknown format."""
    return staged_slot_for_format(provider["id"], provider_timetable_format(provider))


# ──────────────────── Provider-bundle schema (v0.1.6) ────────────────────


def normalize_providers(raw_config: dict[str, Any]) -> list[dict[str, Any]]:
    """Coerce `config.sources` into a canonical providers list.

    Three input shapes accepted, in order of precedence:

      A. v0.1.6 native — `sources.providers = [{...}, ...]`. Pass through
         after validation.
      B. v0.1.4 multi-feed — `sources.gtfs = [{id, url}, ...]` plus optional
         `sources.mct`, `sources.stations`. Lifted into one provider per
         GTFS entry; the first provider inherits any session-level mct /
         stations URLs (operator can move them around afterwards).
      C. Pre-v0.1.4 single-feed — `sources.gtfs = "<url>"`. Wrapped into a
         single provider with id="GTFS".

    Raises ValueError on schema problems with a UI-friendly message.

    Each provider in the returned list has:
      - id              str   /^[A-Z][A-Z0-9_-]{1,15}$/   — OTP feedId namespace
      - label           str   operator-facing name (often the railway's brand)
      - country_iso     str|None  uppercase 2-letter ISO; the country-gate
                                  check at session-save time refuses save
                                  when no master_stations rows exist for
                                  the declared country (v0.1.6)
      - timetable       dict   {format: gtfs|netex_nordic|netex_epip, url?: str}
      - gtfs_rt         dict   {alerts_url?, trip_updates_url?, vehicle_positions_url?}
      - mct_url         str|None
      - stations_csv_url str|None

    The reverse direction (legacy → canonical) does NOT mutate operator-
    saved data — it's a runtime convenience. Saving a provider list back
    via PATCH /api/sessions/{sid}/config writes the v0.1.6 shape.
    """
    sources = raw_config.get("sources") or {}
    if not isinstance(sources, dict):
        raise ValueError(f"config.sources must be an object, got {type(sources).__name__}")

    # Path A — v0.1.6 native shape.
    if "providers" in sources:
        raw_providers = sources["providers"]
        if not isinstance(raw_providers, list):
            raise ValueError("config.sources.providers must be a list of provider objects")
        seen_ids: set[str] = set()
        out_providers: list[dict[str, Any]] = []
        for i, p in enumerate(raw_providers):
            cleaned = _validate_provider(p, i)
            if cleaned["id"] in seen_ids:
                raise ValueError(f"provider id {cleaned['id']!r} appears twice")
            seen_ids.add(cleaned["id"])
            out_providers.append(cleaned)
        _drop_loose_backup_links(out_providers)
        return out_providers

    # Path B/C — legacy lift. Reuse normalize_gtfs_sources for the GTFS
    # shape coercion (handles both list and string).
    feeds = normalize_gtfs_sources(sources.get("gtfs"))
    if not feeds:
        return []
    providers: list[dict[str, Any]] = []
    for i, feed in enumerate(feeds):
        provider: dict[str, Any] = {
            "id": feed["id"],
            "label": feed["id"],  # operator can rename via UI
            "country_iso": None,
            # Legacy feeds are always URL-sourced — set source explicitly so
            # the canonical shape is uniform (v0.1.37).
            "timetable": {"format": "gtfs", "source": "url", "url": feed["url"]},
            "gtfs_rt": {},
            "mct_url": None,
            "stations_csv_url": None,
        }
        # First provider inherits the session-level mct + stations CSV URLs
        # so a v0.1.4 SNCF session migrates cleanly. Subsequent providers
        # start empty (operator moves them around if they belong elsewhere).
        if i == 0:
            if isinstance(sources.get("mct"), str) and sources["mct"]:
                provider["mct_url"] = sources["mct"]
            if isinstance(sources.get("stations"), str) and sources["stations"]:
                provider["stations_csv_url"] = sources["stations"]
        providers.append(provider)
    return providers


def _validate_cross_border_filter(tt: dict[str, Any], index: int) -> dict[str, Any]:
    """Validate the extra fields a `cross_border_filter` provider carries.

    A derived provider owns no feed: it links to a national provider's slot
    (`derived_from = {session_id, provider_id}`) and stores the filter params.
    Build/refresh runs `filter_to_cross_border` on the linked national feed.
    See docs/provider-source-modes-design.md §12.
    """
    df = tt.get("derived_from")
    if not isinstance(df, dict):
        raise ValueError(
            f"providers[{index}].timetable.derived_from must be an object with "
            "session_id + provider_id (the national feed this is filtered from)"
        )
    src_session = str(df.get("session_id") or "").strip()
    src_provider = str(df.get("provider_id") or "").strip()
    if not src_session:
        raise ValueError(
            f"providers[{index}].timetable.derived_from.session_id is required "
            "(the session whose national feed is filtered)"
        )
    if not _FEED_ID_RE.fullmatch(src_provider):
        raise ValueError(
            f"providers[{index}].timetable.derived_from.provider_id={src_provider!r} "
            "must be a provider id (e.g. RENFE) in the source session"
        )

    out: dict[str, Any] = {"derived_from": {"session_id": src_session, "provider_id": src_provider}}

    home_raw = tt.get("home_country")
    if home_raw not in (None, ""):
        home = str(home_raw).strip().upper()
        if not _COUNTRY_ISO_RE.fullmatch(home):
            raise ValueError(
                f"providers[{index}].timetable.home_country={home_raw!r} must be a "
                "2-letter ISO code (ES, FR, ...) — origin-country ownership for the filter"
            )
        out["home_country"] = home

    out["modes"] = list(_derived_mode_groups(tt, index))
    # `rail_only` is kept beside `modes` for anything still reading the older
    # yes/no flag: true only when rail is the one group chosen.
    out["rail_only"] = out["modes"] == [modes.GROUP_RAIL]
    return out


def _derived_mode_groups(tt: dict[str, Any], index: int) -> tuple[str, ...]:
    """The mode groups a derived provider keeps (docs/multimodal-sessions-design.md, step 2).

    `modes` (a list of `app.modes` groups) wins when given. Without it the older
    yes/no `rail_only` is read: true, the default, means rail alone; false means
    every group.
    """
    if tt.get("modes") is not None:
        try:
            return modes.validate_groups(tt["modes"])
        except ValueError as exc:
            raise ValueError(f"providers[{index}].timetable.{exc}") from None
    rail_only = tt.get("rail_only", True)
    if not isinstance(rail_only, bool):
        raise ValueError(f"providers[{index}].timetable.rail_only must be true or false")
    return modes.groups_from_rail_only(rail_only)


def derived_mode_groups(tt: dict[str, Any]) -> tuple[str, ...]:
    """The groups of a stored derived timetable block, for the code that runs
    the filter. A block saved before `modes` existed holds only `rail_only`; a
    stored value that no longer validates falls back to rail alone, the default."""
    try:
        return _derived_mode_groups(tt, 0)
    except ValueError:
        return modes.groups_from_rail_only(True)


# A timetable's `default_mode`: "rail" (the feed is rail when the file names
# no mode, `station_extract.default_rail`), or absent. Only rail: the stop
# extract is of rail stations.
DEFAULT_MODE_RAIL = "rail"


def _default_mode(raw: object, index: int) -> bool:
    """Whether a timetable's `default_mode` is rail: True for "rail" (any
    case, spaces around), False when absent (None, "", false); anything
    else is refused."""
    if raw is None or raw is False or raw == "":
        return False
    if isinstance(raw, str) and raw.strip().lower() == DEFAULT_MODE_RAIL:
        return True
    raise ValueError(
        f'providers[{index}].timetable.default_mode={raw!r} must be "rail" or absent '
        "(the feed is rail when the file names no mode)"
    )


def _backup_for(raw: object, feed_id: str, index: int) -> str | None:
    """The id of the provider this one is the backup of (`BACKUP_FOR`), None
    when it names none."""
    if raw is None or raw == "":
        return None
    target = str(raw).strip()
    if not _FEED_ID_RE.fullmatch(target) or target == feed_id:
        raise ValueError(
            f"providers[{index}].{BACKUP_FOR}={raw!r} must be the id of another provider "
            "of the session"
        )
    return target


def _drop_loose_backup_links(providers: list[dict[str, Any]]) -> None:
    """A backup whose other provider is gone, or is itself a backup, is a
    provider like any other again: removing the NeTEx card gives the GTFS
    one its place back, with nothing else to edit."""
    ids = {p["id"] for p in providers}
    backups = {p["id"] for p in providers if p.get(BACKUP_FOR)}
    for p in providers:
        target = p.get(BACKUP_FOR)
        if target and (target not in ids or target in backups):
            del p[BACKUP_FOR]


def motis_only_problem(providers: list[dict[str, Any]], engine: str | None) -> str | None:
    """Why this provider list cannot be saved on a session of `engine`, None
    when it can: a format only MOTIS is given, or a backup only a MOTIS build
    holds back, on a session of another engine."""
    if engine == "motis":
        return None
    for p in providers:
        if p.get(BACKUP_FOR):
            return (
                f"provider {p['id']!r} is the backup of {p[BACKUP_FOR]!r}: only a MOTIS build "
                "reads one file of the two; this session's engine would read both"
            )
        fmt = (p.get("timetable") or {}).get("format")
        if fmt in MOTIS_ONLY_FORMATS:
            return (
                f"provider {p['id']!r}: the format {fmt} (NeTEx, French profile) is given to "
                "MOTIS only; this session's engine does not read it"
            )
    return None


def _validate_provider(raw: object, index: int) -> dict[str, Any]:
    """Validate one provider entry, returning the cleaned dict.

    Run on every save (via the session-config PATCH endpoint) and on
    every read where the migration from legacy shape happens. Strict
    enough to catch operator typos, lenient enough to keep optional
    fields actually optional (gtfs_rt, mct_url, stations_csv_url).
    """
    if not isinstance(raw, dict):
        raise ValueError(f"providers[{index}] must be an object")

    # ── id ────────────────────────────────────────────────────────────
    feed_id = (raw.get("id") or "").strip()
    if not feed_id or not _FEED_ID_RE.fullmatch(feed_id):
        raise ValueError(
            f"providers[{index}].id={feed_id!r} must match "
            "/^[A-Z][A-Z0-9_-]{1,15}$/ (e.g. SNCF, IDFM, TRENITALIA, FR-SNCF)"
        )

    # ── label ─────────────────────────────────────────────────────────
    label = str(raw.get("label") or feed_id).strip() or feed_id

    # ── country_iso ──────────────────────────────────────────────────
    country_iso_raw = raw.get("country_iso")
    country_iso: str | None = None
    if country_iso_raw not in (None, ""):
        ci = str(country_iso_raw).strip().upper()
        if not _COUNTRY_ISO_RE.fullmatch(ci):
            raise ValueError(
                f"providers[{index}].country_iso={country_iso_raw!r} must be "
                "a 2-letter ISO code (FR, DE, IT, ...)"
            )
        country_iso = ci

    # ── timetable ────────────────────────────────────────────────────
    tt = raw.get("timetable")
    if not isinstance(tt, dict):
        raise ValueError(f"providers[{index}].timetable must be an object with format + url")
    fmt = (tt.get("format") or "").strip().lower()
    if fmt not in TIMETABLE_FORMATS:
        raise ValueError(
            f"providers[{index}].timetable.format={fmt!r} must be one of "
            f"{sorted(TIMETABLE_FORMATS)} (netex_fr, the French profile, for a MOTIS session only)"
        )
    url = (tt.get("url") or "").strip()
    if url and not url.startswith(("http://", "https://")):
        raise ValueError(
            f"providers[{index}].timetable.url={url!r} must be an http(s) URL "
            "(or empty if the operator will upload manually)"
        )
    # source discriminator (v0.1.37). Inferred for legacy configs that
    # predate the field: a URL present means "url", its absence means
    # "upload" (the operator will attach a file). See
    # docs/provider-source-modes-design.md.
    source_raw = (tt.get("source") or "").strip().lower()
    if source_raw and source_raw not in _TIMETABLE_SOURCES:
        raise ValueError(
            f"providers[{index}].timetable.source={source_raw!r} must be one of "
            f"{sorted(_TIMETABLE_SOURCES)}"
        )
    source = source_raw or ("url" if url else "upload")
    timetable: dict[str, Any] = {"format": fmt, "source": source}
    if url:
        timetable["url"] = url
    if source == "cross_border_filter":
        timetable.update(_validate_cross_border_filter(tt, index))
    if source == "nap":
        timetable["resolver"] = validate_resolver(
            tt.get("resolver"), f"providers[{index}].timetable.resolver"
        )
    # A derived (cross-border) feed gives no stop extract: no default mode.
    if _default_mode(tt.get("default_mode"), index) and source != "cross_border_filter":
        timetable["default_mode"] = DEFAULT_MODE_RAIL

    # ── gtfs_rt (optional) ───────────────────────────────────────────
    gtfs_rt_raw = raw.get("gtfs_rt") or {}
    if not isinstance(gtfs_rt_raw, dict):
        raise ValueError(
            f"providers[{index}].gtfs_rt must be an object "
            "with optional alerts_url / trip_updates_url / vehicle_positions_url"
        )
    gtfs_rt: dict[str, Any] = {}
    for key in ("alerts_url", "trip_updates_url", "vehicle_positions_url"):
        v = (gtfs_rt_raw.get(key) or "").strip()
        if v:
            if not v.startswith(("http://", "https://")):
                raise ValueError(f"providers[{index}].gtfs_rt.{key}={v!r} must be an http(s) URL")
            gtfs_rt[key] = v

    # ── mct_url, stations_csv_url (optional) ─────────────────────────
    def _opt_url(key: str) -> str | None:
        v = (raw.get(key) or "").strip()
        if not v:
            return None
        if not v.startswith(("http://", "https://")):
            raise ValueError(f"providers[{index}].{key}={v!r} must be an http(s) URL")
        return v

    # ── credential ids (v0.1.10, optional) ───────────────────────────
    # Each URL field can pair with a `<field>_credential_id` referencing
    # a row in user_credentials. We don't validate the UUID exists here
    # (that's the refresh-time concern; users delete credentials
    # asynchronously). We do validate it's at least UUID-shaped to catch
    # typos early.
    def _opt_cred_id(key: str) -> str | None:
        v = raw.get(key)
        if v is None or v == "":
            return None
        s = str(v).strip()
        # uuid.UUID() raises ValueError on bad input; we wrap it for a
        # field-prefixed message.
        try:
            uuid.UUID(s)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"providers[{index}].{key}={v!r} must be a UUID "
                f"(referencing a row in user_credentials)"
            ) from exc
        return s

    backup_for = _backup_for(raw.get(BACKUP_FOR), feed_id, index)
    return {
        "id": feed_id,
        "label": label,
        "country_iso": country_iso,
        "timetable": timetable,
        # Only when set, so a provider without one keeps the shape it had.
        **({BACKUP_FOR: backup_for} if backup_for else {}),
        "timetable_credential_id": _opt_cred_id("timetable_credential_id"),
        "gtfs_rt": gtfs_rt,
        # One credential applies to all three GTFS-RT URLs (alerts,
        # trip_updates, vehicle_positions) — they're virtually always on
        # the same domain with the same auth scheme. Per-URL credentials
        # would inflate the schema for negligible flexibility.
        "gtfs_rt_credential_id": _opt_cred_id("gtfs_rt_credential_id"),
        "mct_url": _opt_url("mct_url"),
        "mct_credential_id": _opt_cred_id("mct_credential_id"),
        "stations_csv_url": _opt_url("stations_csv_url"),
        "stations_csv_credential_id": _opt_cred_id("stations_csv_credential_id"),
    }


def dispatch(
    stored_path: Path,
    kind: str,
    db: DbSession,
    *,
    session_id: str | None = None,
    staged_filename: str | None = None,
) -> bool:
    """Move the stored file to its destination (`place`), then queue a rebuild
    when the kind warrants one (`queue_rebuild`). Returns True if a rebuild
    was queued. An async caller runs `place` in a worker thread (it copies
    files of up to a few GB) and `queue_rebuild` on its own thread, which
    holds the request's database session."""
    rebuild = place(stored_path, kind, session_id=session_id, staged_filename=staged_filename)
    if rebuild:
        queue_rebuild(db, session_id=session_id, kind=kind)
    return rebuild


def queue_rebuild(db: DbSession, *, session_id: str | None, kind: str) -> None:
    """Queue a rebuild after a new `kind` file reached the session's slot."""
    _enqueue_rebuild(db, session_id=session_id, reason=f"new {kind} uploaded")


def place(
    stored_path: Path,
    kind: str,
    *,
    session_id: str | None = None,
    staged_filename: str | None = None,
) -> bool:
    """Copy the stored file to its destination; files only, no database.
    Returns True when the kind warrants a rebuild (`queue_rebuild`).

    `staged_filename` overrides the per-kind default (used by multi-feed GTFS
    to land each feed at `inbox/<sid>/gtfs/<feed_id_lower>.zip`). Other GTFS-
    family files (manual upload, single-source refresh) keep the canonical
    `gtfs.zip` name. For non-GTFS kinds the parameter is ignored.

    Rotation policy: when `staged_filename` is None (legacy single-feed flow)
    we rotate every existing non-`.old` file in the subdir to `.old` first —
    same as before. When a per-feed filename is given (multi-feed flow) we
    rotate ONLY the matching feed's prior file, so the other feeds in the
    same session stay live. This is the difference between "I'm replacing
    the only GTFS we have" and "I'm refreshing one of N feeds".
    """
    base = session_inbox(session_id)

    if kind in STAGE_INTO_OTP_INBOX:
        subdir = base / STAGE_INTO_OTP_INBOX[kind]
        subdir.mkdir(parents=True, exist_ok=True)
        _place_in_slot(
            stored_path,
            subdir,
            staged_filename or STAGE_INTO_OTP_INBOX_FILENAME[kind],
            rotate_all=staged_filename is None,
        )
        return True

    if kind in ARCHIVE_ONLY:
        archive = base / "archive" / kind
        archive.mkdir(parents=True, exist_ok=True)
        _copy_into(stored_path, archive / stored_path.name)
        return False

    if kind in LOAD_TO_DB:
        runtime = base / "runtime" / kind
        runtime.mkdir(parents=True, exist_ok=True)
        _copy_into(stored_path, runtime / f"latest{stored_path.suffix}")
        return False

    raise ValueError(f"No dispatch rule for kind={kind}")


# One lock per slot directory and process: `place` runs in worker threads
# (an upload, a refresh's "storing" step and a derived provider writing into
# another session can meet on one slot), and the legacy rotation renames every
# file of the directory, so the directory is the unit. Only `web` places files.
_SLOT_LOCKS: dict[str, threading.Lock] = {}
_SLOT_LOCKS_GUARD = threading.Lock()
# Rotation generations: `.old` and `.old.N` (v0.1.14 numeric OSM generations).
_OLD_RE = re.compile(r"\.old(?:\.\d+)?$")
_TMP_SUFFIX = ".placing.tmp"


def _slot_lock(directory: Path) -> threading.Lock:
    key = os.path.realpath(directory)
    with _SLOT_LOCKS_GUARD:
        return _SLOT_LOCKS.setdefault(key, threading.Lock())


def _copy_beside(src: Path, target: Path) -> Path:
    """Copy `src` to a temporary name beside `target` (never matched by a
    build's `*.zip` / `*.pbf` glob nor rotated) and return it."""
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}{_TMP_SUFFIX}")
    try:
        shutil.copy2(src, tmp)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _copy_into(src: Path, target: Path) -> None:
    """Replace `target` by a copy of `src` in one rename, under its directory's lock."""
    with _slot_lock(target.parent):
        tmp = _copy_beside(src, target)
        try:
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)


def _place_in_slot(stored_path: Path, subdir: Path, target_name: str, *, rotate_all: bool) -> None:
    """Copy into `subdir/target_name`, the previous file rotated to `.old`
    (every current file of the directory in the legacy single-feed flow).
    The new file is copied beside the slot first: the slot keeps its current
    file until two renames replace it, all under the directory's lock."""
    target = subdir / target_name
    with _slot_lock(subdir):
        tmp = _copy_beside(stored_path, target)
        try:
            if rotate_all:
                _rotate_all(subdir)
            elif target.exists():
                # Multi-feed: rotate only the matching feed's prior file.
                target.rename(target.with_suffix(target.suffix + ".old"))
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)


def _rotate_all(subdir: Path) -> None:
    """Legacy single-feed flow: every current file of the directory becomes
    `.old` (already rotated generations and files being placed excepted)."""
    for existing in subdir.iterdir():
        name = existing.name
        if existing.is_file() and not _OLD_RE.search(name) and not name.endswith(_TMP_SUFFIX):
            existing.rename(existing.with_suffix(existing.suffix + ".old"))


def wants_staged_build(config: object) -> bool:
    """True when a session's config asks for its MOTIS import one task per
    container (`MOTIS_STAGED_BUILD` set to true). Anything but a literal true
    is off."""
    return isinstance(config, dict) and config.get(MOTIS_STAGED_BUILD) is True


def wants_max_memory(config: object) -> bool:
    """True when a session's config asks for every rebuild in max-memory mode
    (`BUILD_MAX_MEMORY` set to true, the Sessions page's "Always for this
    session"): the rebuilds a refresh or an upload queues, which no operator
    clicks, included. Anything but a literal true is off."""
    return isinstance(config, dict) and config.get(BUILD_MAX_MEMORY) is True


def _session_wants_max_memory(db: DbSession, session_id: str | None) -> bool:
    if session_id is None:
        return False
    row = db.get(SessionRow, session_id)
    return row is not None and wants_max_memory(row.config)


def _enqueue_rebuild(db: DbSession, *, session_id: str | None, reason: str) -> None:
    """Coalesce: a pending job for the same session takes this request (and
    becomes max-memory when the session asks for it, `wants_max_memory`);
    otherwise a new pending job, max-memory when the session asks for it."""
    max_memory = _session_wants_max_memory(db, session_id)
    pending = (
        db.query(RebuildJob)
        .filter(RebuildJob.status == "pending")
        .filter(RebuildJob.session_id == session_id)
        .first()
    )
    if pending is not None:
        if max_memory and not pending.max_memory:
            pending.max_memory = True
            pending.log = (pending.log or "") + (
                f"upgraded to max-memory at {datetime.now(UTC).isoformat()}{_MAX_MEMORY_SETTING}\n"
            )
            db.commit()
        return
    setting = _MAX_MEMORY_SETTING if max_memory else ""
    job = RebuildJob(
        session_id=session_id,
        status="pending",
        max_memory=max_memory,
        log=f"queued at {datetime.now(UTC).isoformat()} — {reason}{setting}\n",
    )
    db.add(job)
    db.commit()
