"""A session's provider list, generated from the NAPs by country and mode group.

Step 2 of docs/multimodal-sessions-design.md. France publishes several hundred
public-transport feeds; nobody types that list by hand. This module builds it
from what the National Access Points say, and says for every feed why it is in
the list or not.

Two sources:

  France       the catalogue of transport.data.gouv.fr (`/api/datasets`). Each
               GTFS resource states the modes found in the file, its first and
               last day of service and its size, and each dataset its licence.
               One provider per *main* GTFS resource (a dataset can hold several
               networks), fetched through the `tdg` resolver
               (`app/feed_resolvers.py`), so a publisher's file rotation does
               not break it.
  elsewhere    one national feed per country, listed in `NATIONAL_FEEDS`.

The modes are read from the catalogue, not guessed from titles as
`master.nap_importer.classify_modes` does, and are turned into the groups of
`app/modes.py`. A feed is taken whole: it is kept when at least one of its
groups is asked for. Nothing is removed from inside a feed here.

Pure: no network, no database. The caller fetches the catalogue
(`master.nap_importer.fetch_datasets`) and saves the providers. Not wired to
the API yet; `python -m app.nap_provider_list` prints the list for a saved
catalogue file.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Final

from . import modes, sncf_change_times

# ───────────────────────── why a feed is left out ─────────────────────────

KEPT: Final = "kept"
SKIPPED: Final = "skipped"

REASON_TEXTS: Final[dict[str, str]] = {
    "other_modes": "none of the modes asked for is in this feed",
    "modes_unknown": "the catalogue does not say which modes this feed holds",
    "expired": "its last day of service is past",
    "unavailable": "the catalogue marks the file unavailable",
    "aggregate": "a regional aggregate of feeds that are also published one by one",
    "licence": "its licence is not among those accepted for this list",
    "already_in_session": "the session already has a provider for this feed",
}

# ───────────────────────── national feeds outside France ─────────────────────────

# One feed carrying the whole country, every mode. Where a country publishes both, its
# GTFS is preferred to its NeTEx here: MOTIS reads transfer times from GTFS only.
NATIONAL_FEEDS: Final[dict[str, dict[str, Any]]] = {
    "CH": {
        "id": "CHGTFS",
        "label": "Switzerland: national timetable, all modes (GTFS)",
        "groups": modes.ALL_GROUPS,
        "timetable": {
            "format": "gtfs",
            "source": "nap",
            "resolver": {
                "type": "permalink",
                "url": (
                    "https://data.opentransportdata.swiss/dataset/"
                    "timetable-{timetable_year}-gtfs2020/permalink"
                ),
            },
        },
    },
    # DELFI's file, a new one each week under its date.
    "DE": {
        "id": "DEGTFS",
        "label": "Germany: national timetable, all modes (GTFS)",
        "groups": modes.ALL_GROUPS,
        "timetable": {
            "format": "gtfs",
            "source": "nap",
            "resolver": {
                "type": "dated",
                "url": (
                    "https://www.opendata-oepnv.de/fileadmin/datasets/delfi/"
                    "{date}_fahrplaene_gesamtdeutschland_gtfs.zip"
                ),
                "max_days_back": 21,
            },
        },
    },
}

FRANCE: Final = "FR"
_TDG_TYPE: Final = "public-transit"
_LABEL_MAX: Final = 120


@dataclass(frozen=True)
class Options:
    """What the operator asks for."""

    countries: tuple[str, ...]
    groups: tuple[str, ...] = modes.ALL_GROUPS
    today: date = field(default_factory=date.today)
    # A regional aggregate repeats the city feeds it is made of; loading both
    # would give every bus twice.
    include_aggregates: bool = False
    include_expired: bool = False
    # Licence codes accepted (the catalogue's own words: lov2, odc-odbl...).
    # None accepts every licence; the row still shows it.
    licences: frozenset[str] | None = None


@dataclass(frozen=True)
class Row:
    """One feed of a NAP, kept or not, with what the NAP says about it."""

    status: str
    reason: str | None
    country: str
    label: str
    groups: tuple[str, ...]
    licence: str | None = None
    first_day: str | None = None
    last_day: str | None = None
    trips: int | None = None
    stops: int | None = None
    aggregate: bool = False
    # Its dataset holds several main GTFS files. They can be separate networks
    # or the same network twice (a "complete" file beside one per network, the
    # current version beside the next): only a person can tell, so it is flagged.
    shares_dataset: bool = False
    provider: dict[str, Any] | None = None

    @property
    def kept(self) -> bool:
        return self.status == KEPT


@dataclass(frozen=True)
class ProviderList:
    rows: tuple[Row, ...]

    @property
    def providers(self) -> list[dict[str, Any]]:
        return [r.provider for r in self.rows if r.kept and r.provider is not None]

    def totals(self) -> dict[str, Any]:
        kept = [r for r in self.rows if r.kept]
        return {
            "feeds_kept": len(kept),
            "feeds_skipped": len(self.rows) - len(kept),
            "trips_kept": sum(r.trips or 0 for r in kept),
            "stops_kept": sum(r.stops or 0 for r in kept),
            "kept_sharing_a_dataset": sum(1 for r in kept if r.shares_dataset),
            "kept_by_country": dict(sorted(Counter(r.country for r in kept).items())),
            "kept_by_licence": dict(
                sorted(Counter(r.licence or "not stated" for r in kept).items())
            ),
            "skipped_by_reason": dict(
                sorted(Counter(r.reason or "" for r in self.rows if not r.kept).items())
            ),
        }


# ───────────────────────── France ─────────────────────────


def _plain(text: str) -> str:
    """Lower-case, accents removed: 'Agrégat' and 'AGREGAT' compare equal."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def is_aggregate(dataset: dict[str, Any]) -> bool:
    """True for the regional aggregates the French NAP builds from other feeds
    ("Agrégat des réseaux urbains et interurbains de Bretagne")."""
    return _plain(str(dataset.get("title") or "")).startswith("agregat")


def dataset_country(dataset: dict[str, Any]) -> str:
    """The country of a dataset of the French catalogue: the one it names when
    its area is a whole country (Monaco), else France."""
    areas = dataset.get("covered_area")
    first = areas[0] if isinstance(areas, list) and areas else None
    if isinstance(first, dict) and first.get("type") == "pays":
        code = str(first.get("insee") or "").strip().upper()
        if len(code) == 2 and code.isalpha():
            return code
    return FRANCE


def resource_groups(resource: dict[str, Any]) -> tuple[str, ...]:
    """The mode groups of a GTFS resource, from the modes the catalogue found in
    the file ('bus', 'tramway', 'gondola'...). Empty when it states none."""
    stated = resource.get("modes")
    if not isinstance(stated, list):
        stated = _dict(resource.get("metadata")).get("modes")
    found = {modes.group_of(word) for word in stated or [] if isinstance(word, str)}
    return tuple(g for g in modes.ALL_GROUPS if g in found)


def _is_main_gtfs(resource: object) -> bool:
    return (
        isinstance(resource, dict)
        and str(resource.get("format") or "").strip().lower() == "gtfs"
        and resource.get("type") == "main"
        and isinstance(resource.get("id"), int)
        and not isinstance(resource.get("id"), bool)
    )


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _label(dataset: dict[str, Any], resource: dict[str, Any], several: bool) -> str:
    title = " ".join(str(dataset.get("title") or "").split())
    if several:
        part = " ".join(str(resource.get("title") or "").split())
        if part and _plain(part) != _plain(title):
            title = f"{title} / {part}"
    return title[:_LABEL_MAX] or f"transport.data.gouv.fr resource {resource['id']}"


def _skip_reason(
    row_groups: tuple[str, ...],
    resource: dict[str, Any],
    last_day: str | None,
    aggregate: bool,
    licence: str | None,
    options: Options,
) -> str | None:
    if resource.get("is_available") is False:
        return "unavailable"
    if not row_groups:
        # A feed whose modes nobody states is taken only when everything is.
        if options.groups != modes.ALL_GROUPS:
            return "modes_unknown"
    elif not set(row_groups) & set(options.groups):
        return "other_modes"
    if aggregate and not options.include_aggregates:
        return "aggregate"
    if last_day and last_day < options.today.isoformat() and not options.include_expired:
        return "expired"
    if options.licences is not None and (licence or "") not in options.licences:
        return "licence"
    return None


def _french_row(
    dataset: dict[str, Any], resource: dict[str, Any], several: bool, options: Options
) -> Row:
    metadata = _dict(resource.get("metadata"))
    stats = _dict(metadata.get("stats"))
    row_groups = resource_groups(resource)
    licence = str(dataset.get("licence") or "").strip() or None
    last_day = metadata.get("end_date") if isinstance(metadata.get("end_date"), str) else None
    first_day = metadata.get("start_date") if isinstance(metadata.get("start_date"), str) else None
    aggregate = is_aggregate(dataset)
    country = dataset_country(dataset)
    label = _label(dataset, resource, several)
    reason = _skip_reason(row_groups, resource, last_day, aggregate, licence, options)
    provider: dict[str, Any] | None = None
    if reason is None:
        provider = {
            # The resource id is the NAP's own, stable across file rotations,
            # so the same feed keeps the same provider id at every generation.
            "id": f"TDG{resource['id']}",
            "label": label,
            "country_iso": country,
            "timetable": {
                "format": "gtfs",
                "source": "nap",
                "resolver": {
                    "type": "tdg",
                    "dataset_id": str(dataset.get("id") or ""),
                    "resource_id": resource["id"],
                },
            },
        }
        if dataset.get("slug") == sncf_change_times.TIMETABLE_DATASET:
            provider["mct_url"] = sncf_change_times.URL
    return Row(
        status=KEPT if reason is None else SKIPPED,
        reason=reason,
        country=country,
        label=label,
        groups=row_groups,
        licence=licence,
        first_day=first_day,
        last_day=last_day,
        trips=_count(stats.get("trips_count")),
        stops=_count(stats.get("stops_count")),
        aggregate=aggregate,
        shares_dataset=several,
        provider=provider,
    )


def french_rows(datasets: Iterable[object], options: Options) -> list[Row]:
    """One row per main GTFS resource of the catalogue's public-transport
    datasets whose country is asked for. Datasets of another kind (shared
    bikes, car-pooling areas...) and datasets without a GTFS file give no row."""
    rows: list[Row] = []
    for dataset in datasets:
        if not isinstance(dataset, dict) or dataset.get("type") != _TDG_TYPE:
            continue
        if dataset_country(dataset) not in options.countries:
            continue
        resources = dataset.get("resources")
        mains = [r for r in resources if _is_main_gtfs(r)] if isinstance(resources, list) else []
        rows.extend(_french_row(dataset, r, len(mains) > 1, options) for r in mains)
    return rows


# ───────────────────────── national feeds ─────────────────────────


def national_rows(options: Options) -> list[Row]:
    rows: list[Row] = []
    for country in options.countries:
        feed = NATIONAL_FEEDS.get(country)
        if feed is None:
            continue
        wanted = bool(set(feed["groups"]) & set(options.groups))
        rows.append(
            Row(
                status=KEPT if wanted else SKIPPED,
                reason=None if wanted else "other_modes",
                country=country,
                label=feed["label"],
                groups=tuple(feed["groups"]),
                provider={
                    "id": feed["id"],
                    "label": feed["label"],
                    "country_iso": country,
                    "timetable": {
                        **feed["timetable"],
                        "resolver": dict(feed["timetable"]["resolver"]),
                    },
                }
                if wanted
                else None,
            )
        )
    return rows


# ───────────────────────── the list ─────────────────────────


def covered_countries() -> tuple[str, ...]:
    """The countries a list can be generated for today."""
    return tuple(sorted({FRANCE, *NATIONAL_FEEDS}))


def check_options(
    countries: Iterable[str],
    groups: Iterable[str] | None,
    **kwargs: Any,
) -> Options:
    """Clean options from an operator's choice. ValueError names what is wrong."""
    cleaned = tuple(dict.fromkeys(str(c).strip().upper() for c in countries))
    unknown = [c for c in cleaned if c not in covered_countries()]
    if not cleaned or unknown:
        raise ValueError(
            f"countries: {unknown or 'none given'}; a list can be generated for "
            f"{list(covered_countries())}"
        )
    return Options(
        countries=cleaned,
        groups=modes.validate_groups(None if groups is None else list(groups)),
        **kwargs,
    )


def _feed_key(provider: dict[str, Any]) -> str | None:
    """What identifies the feed behind a provider: its resolver."""
    timetable = provider.get("timetable")
    resolver = timetable.get("resolver") if isinstance(timetable, dict) else None
    if not isinstance(resolver, dict):
        return None
    return "|".join(f"{k}={resolver[k]}" for k in sorted(resolver))


def generate(
    options: Options,
    *,
    french_catalogue: Iterable[object] = (),
    existing_providers: Sequence[dict[str, Any]] = (),
) -> ProviderList:
    """The provider list for the options.

    `french_catalogue` is the answer of transport.data.gouv.fr's
    `/api/datasets`; it is read only when France is asked for. A feed the
    session already has (same resolver, or same provider id) is reported as
    `already_in_session` and not proposed again.
    """
    rows = national_rows(options)
    if FRANCE in options.countries:
        rows += french_rows(french_catalogue, options)
    have_keys = {k for p in existing_providers if (k := _feed_key(p)) is not None}
    have_ids = {p.get("id") for p in existing_providers}
    out: list[Row] = []
    for row in rows:
        p = row.provider
        if p is not None and (_feed_key(p) in have_keys or p["id"] in have_ids):
            row = replace(row, status=SKIPPED, reason="already_in_session", provider=None)
        out.append(row)
    out.sort(key=lambda r: (r.country, not r.kept, -(r.trips or 0), r.label))
    return ProviderList(rows=tuple(out))


# ───────────────────────── command line ─────────────────────────


def _main() -> int:
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(
        description="Print the provider list generated from the NAPs for countries and modes."
    )
    parser.add_argument("--countries", required=True, help="comma-separated, e.g. FR,CH")
    parser.add_argument(
        "--modes",
        default=None,
        help=f"comma-separated groups of {', '.join(modes.ALL_GROUPS)}; default: all",
    )
    parser.add_argument(
        "--catalogue",
        type=Path,
        default=None,
        help="a saved answer of https://transport.data.gouv.fr/api/datasets (needed for FR)",
    )
    parser.add_argument("--include-aggregates", action="store_true")
    parser.add_argument("--include-expired", action="store_true")
    parser.add_argument("--rows", action="store_true", help="print one line per feed")
    args = parser.parse_args()

    options = check_options(
        args.countries.split(","),
        args.modes.split(",") if args.modes else None,
        include_aggregates=args.include_aggregates,
        include_expired=args.include_expired,
    )
    catalogue = json.loads(args.catalogue.read_text(encoding="utf-8")) if args.catalogue else []
    result = generate(options, french_catalogue=catalogue)
    if args.rows:
        for r in result.rows:
            what = "kept" if r.kept else f"skipped ({r.reason})"
            print(
                f"{r.country}  {what:28}  {'+'.join(r.groups) or '?':22}  "
                f"{r.licence or '-':12}  {r.last_day or '-':10}  {r.trips or 0:>8}  "
                f"{'*' if r.shares_dataset else ' '} {r.label}"
            )
    print(json.dumps(result.totals(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
