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
  elsewhere    the feeds of `NATIONAL_FEEDS`: a national file, or a rail file
               and one per region or operator. Several are published in GTFS
               and in NeTEx.

`Options.prefer_netex` (the owner's choice of 2027-01-01, "NeTEx first, GTFS as
backup"): where a timetable exists in both formats, the NeTEx file is the
provider and the GTFS one its backup (`ingestion.BACKUP_FOR`), which a build
reads only when the NeTEx one cannot be used (`app/timetable_backup.py`).
Without it the GTFS file alone is taken, as before. In France a NeTEx file is
paired with a GTFS one only when its dataset holds exactly one of each:
nothing says which file matches which otherwise.

The modes are read from the catalogue, not guessed from titles as
`master.nap_importer.classify_modes` does, and are turned into the groups of
`app/modes.py`. A feed is taken whole: it is kept when at least one of its
groups is asked for. Nothing is removed from inside a feed here.

Pure: no network, no database. The caller fetches the catalogue
(`master.nap_importer.fetch_datasets`) and saves the providers. Not wired to
`python -m app.nap_provider_list` prints the list for a saved catalogue file.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Final

from . import ingestion, modes, sncf_change_times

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
    "no_timetable": "the catalogue says this NeTEx file holds no timetable",
    "several_files": (
        "its dataset holds several files: nothing says which GTFS file it would replace"
    ),
}

# The format of a row, as the page shows it.
GTFS: Final = "GTFS"
NETEX: Final = "NeTEx"

# ───────────────────────── national feeds outside France ─────────────────────────


@dataclass(frozen=True)
class Account:
    """What a portal asks for before it gives a file. One saved credential
    opens every feed that names the same account: a portal's login (Austria),
    or the key of one data set where the portal gives a key for each (Sweden)."""

    key: str  # how a request names it: "AT", "SE-NETEX"
    label: str  # what to choose, as the page says it


@dataclass(frozen=True)
class Feed:
    """One published file of a country outside France."""

    id: str
    label: str
    format: str  # a provider's timetable format (`ingestion.TIMETABLE_FORMATS`)
    timetable: Mapping[str, Any]  # its source: {"source": "nap", "resolver": …} or a url
    # The id of the same timetable in the other format, when both are published.
    twin: str | None = None
    # What its portal asks for before it gives the file, None when it is public.
    account: Account | None = None
    groups: tuple[str, ...] = modes.ALL_GROUPS

    @property
    def is_netex(self) -> bool:
        return self.format != "gtfs"

    @property
    def asks(self) -> str | None:
        """What its portal asks for, in words; None when the file is public."""
        return self.account.label if self.account else None


def _nap(resolver: dict[str, Any]) -> dict[str, Any]:
    return {"source": "nap", "resolver": resolver}


def _url(url: str) -> dict[str, Any]:
    return {"source": "url", "url": url}


def _permalink(url: str) -> dict[str, Any]:
    return _nap({"type": "permalink", "url": url})


_AT_ACCOUNT: Final = Account("AT", "Austria's mobility data portal (data.mobilitaetsverbuende.at)")
# Trafiklab, Samtrafiken's portal, gives one key per data set: the key of one is
# refused on the file of another ("Key does not have access to file"). Read in
# its documentation and its support forum on 2027-01-02; not tried with a key.
# The data sets are named as a Trafiklab project lists them: "NeTEx Regional
# Static data" (a file per operator) and "GTFS Sverige 2" are other data sets.
_SE_KEY: Final = 'Trafiklab: the key of its data set "{}", sent as the query parameter `key`'
_SE_NETEX_KEY: Final = Account("SE-NETEX", _SE_KEY.format("NeTEx Sweden Static data"))
_SE_GTFS_KEY: Final = Account("SE-GTFS", _SE_KEY.format("GTFS Sweden 3 Static data"))
_RAIL: Final = (modes.GROUP_RAIL,)


def _austria(area: str, what: str, netex: int, gtfs: int, groups: tuple[str, ...]) -> list[Feed]:
    """The two data sets of one Austrian area (docs/nap-feed-resolvers.md,
    "Austria: the regional data sets"): the same timetable in NeTEx and in GTFS."""
    base = (
        "https://data.mobilitaetsverbuende.at/api/public/v1/data-sets/{n}/{{timetable_year}}/file"
    )
    ids = (f"AT{area}NETEX", f"AT{area}GTFS")
    return [
        Feed(
            ids[0],
            f"Austria: {what} (NeTEx)",
            "netex_epip",
            _permalink(base.format(n=netex)),
            twin=ids[1],
            account=_AT_ACCOUNT,
            groups=groups,
        ),
        Feed(
            ids[1],
            f"Austria: {what} (GTFS)",
            "gtfs",
            _permalink(base.format(n=gtfs)),
            twin=ids[0],
            account=_AT_ACCOUNT,
            groups=groups,
        ),
    ]


def _belgium(operator: str, what: str, groups: tuple[str, ...]) -> Feed:
    """An operator's NeTEx file on Belgium's access point; no account."""
    return Feed(
        f"BE{operator.upper()}NETEX",
        f"Belgium: {what} (NeTEx)",
        "netex_epip",
        _url(
            "https://belgianmobilityversioned.blob.core.windows.net/netex/production/"
            f"netex-{operator}-latest.zip"
        ),
        groups=groups,
    )


_LOCAL: Final = tuple(g for g in modes.ALL_GROUPS if g not in (modes.GROUP_RAIL, modes.GROUP_AIR))

# The sources were probed on 2027-01-01 (address, size, whether an account is
# asked); what each file holds was not opened. A file in both formats names its
# twin. Sweden's two files answer 403 without a Trafiklab key, and each has its own.
NATIONAL_FEEDS: Final[dict[str, tuple[Feed, ...]]] = {
    "AT": (
        *_austria("RAIL", "railways", 67, 66, _RAIL),
        *_austria("VOR", "Eastern region (VOR)", 59, 52, _LOCAL),
        *_austria("STMK", "Styria", 60, 53, _LOCAL),
        *_austria("SBG", "Salzburg", 61, 54, _LOCAL),
        *_austria("KTN", "Carinthia", 62, 55, _LOCAL),
        *_austria("OOE", "Upper Austria", 63, 56, _LOCAL),
        *_austria("TIROL", "Tyrol", 64, 57, _LOCAL),
        *_austria("VBG", "Vorarlberg", 65, 58, _LOCAL),
        *_austria("LINZ", "Linz AG", 68, 69, _LOCAL),
    ),
    "BE": (
        _belgium("nmbssncb", "NMBS/SNCB, railways", _RAIL),
        _belgium("delijn", "De Lijn, Flanders", _LOCAL),
        _belgium("tec", "TEC, Wallonia", _LOCAL),
        _belgium("stibmivb", "STIB/MIVB, Brussels", _LOCAL),
    ),
    "CH": (
        Feed(
            "CHNETEX",
            "Switzerland: national timetable, all modes (NeTEx)",
            "netex_epip",
            _permalink(
                "https://data.opentransportdata.swiss/dataset/"
                "timetablenetex_{timetable_year}/permalink"
            ),
            twin="CHGTFS",
        ),
        Feed(
            "CHGTFS",
            "Switzerland: national timetable, all modes (GTFS)",
            "gtfs",
            _permalink(
                "https://data.opentransportdata.swiss/dataset/"
                "timetable-{timetable_year}-gtfs2020/permalink"
            ),
            twin="CHNETEX",
        ),
    ),
    # DELFI's files, new ones each week under their date.
    "DE": (
        Feed(
            "DENETEX",
            "Germany: national timetable, all modes (NeTEx)",
            "netex_epip",
            _nap(
                {
                    "type": "dated",
                    "url": (
                        "https://www.opendata-oepnv.de/fileadmin/datasets/delfi/"
                        "{date}_fahrplaene_gesamtdeutschland.zip"
                    ),
                    "max_days_back": 21,
                }
            ),
            twin="DEGTFS",
        ),
        Feed(
            "DEGTFS",
            "Germany: national timetable, all modes (GTFS)",
            "gtfs",
            _nap(
                {
                    "type": "dated",
                    "url": (
                        "https://www.opendata-oepnv.de/fileadmin/datasets/delfi/"
                        "{date}_fahrplaene_gesamtdeutschland_gtfs.zip"
                    ),
                    "max_days_back": 21,
                }
            ),
            twin="DENETEX",
        ),
    ),
    # Rejseplanen's NeTEx is given to an account of the Danish access point only.
    "DK": (
        Feed(
            "DKGTFS",
            "Denmark: national timetable, all modes (GTFS)",
            "gtfs",
            _url("https://www.rejseplanen.info/labs/GTFS.zip"),
        ),
    ),
    "LU": (
        Feed(
            "LUNETEX",
            "Luxembourg: national timetable, all modes (NeTEx)",
            "netex_epip",
            _nap(
                {
                    "type": "udata",
                    "api": "https://data.public.lu/api/1",
                    "dataset_id": "56fbd4e5855e9b6a1088f54e",
                    "title_regex": r"^netex-\d{8}-\d{8}\.zip$",
                }
            ),
        ),
    ),
    # The NeTEx of the Dutch operators is one dated file each, which no resolver reads yet.
    "NL": (
        Feed(
            "NLGTFS",
            "Netherlands: national timetable, all modes (GTFS)",
            "gtfs",
            _url("https://gtfs.ovapi.nl/nl/gtfs-nl.zip"),
        ),
    ),
    # Entur's national files; the NeTEx one is in the Nordic profile.
    "NO": (
        Feed(
            "NONETEX",
            "Norway: national timetable, all modes (NeTEx)",
            "netex_nordic",
            _url(
                "https://storage.googleapis.com/marduk-production/outbound/netex/"
                "rb_norway-aggregated-netex.zip"
            ),
            twin="NOGTFS",
        ),
        Feed(
            "NOGTFS",
            "Norway: national timetable, all modes (GTFS)",
            "gtfs",
            _url(
                "https://storage.googleapis.com/marduk-production/outbound/gtfs/"
                "rb_norway-aggregated-gtfs.zip"
            ),
            twin="NONETEX",
        ),
    ),
    "SE": (
        Feed(
            "SENETEX",
            "Sweden: national timetable, all modes (NeTEx)",
            "netex_nordic",
            _url("https://opendata.samtrafiken.se/netex-sweden/sweden.zip"),
            twin="SEGTFS",
            account=_SE_NETEX_KEY,
        ),
        Feed(
            "SEGTFS",
            "Sweden: national timetable, all modes (GTFS)",
            "gtfs",
            _url("https://opendata.samtrafiken.se/gtfs-sweden/sweden.zip"),
            twin="SENETEX",
            account=_SE_GTFS_KEY,
        ),
    ),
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
    # Where a timetable is published in both formats: the NeTEx file is the
    # provider and the GTFS one its backup. False: the GTFS file alone.
    prefer_netex: bool = False
    # A saved credential per account (`Account.key`), for the feeds whose
    # portal asks for one: {"AT": "<credential id>", "SE-NETEX": "<another>"}.
    credentials: Mapping[str, str] = field(default_factory=dict)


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
    format: str = GTFS
    # The session's provider for this feed: the one to add, or the one it has.
    feed_id: str | None = None
    # The provider this feed is the backup of (its id in the session).
    backup_for: str | None = None
    # The portal that gives this file to an account only.
    account: str | None = None

    @property
    def kept(self) -> bool:
        return self.status == KEPT


@dataclass(frozen=True)
class ProviderList:
    rows: tuple[Row, ...]
    # Providers the session already has that become backups: {their id: the
    # id of the provider they back up}.
    links: Mapping[str, str] = field(default_factory=dict)
    existing_ids: frozenset[str] = frozenset()

    @property
    def providers(self) -> list[dict[str, Any]]:
        return [r.provider for r in self.rows if r.kept and r.provider is not None]

    def chosen(
        self, provider_ids: Iterable[str] | None
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """What adding the rows left ticked does (`None`: every kept row): the
        providers to add, and the providers of the session to mark as backups.
        A backup whose other provider is neither added nor in the session is
        added as a provider like any other."""
        ticked = None if provider_ids is None else set(provider_ids)
        providers = [dict(p) for p in self.providers if ticked is None or p["id"] in ticked]
        present = {p["id"] for p in providers} | self.existing_ids
        for p in providers:
            if p.get(ingestion.BACKUP_FOR) not in present:
                p.pop(ingestion.BACKUP_FOR, None)
        return providers, {old: new for old, new in self.links.items() if new in present}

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
            "kept_by_format": dict(sorted(Counter(r.format for r in kept).items())),
            "backups_kept": sum(1 for r in kept if r.backup_for),
            "made_backup_in_session": len(self.links),
            # Those with no credential chosen yet: the rows that say so.
            "kept_needing_an_account": sum(
                1
                for r in kept
                if r.account and not (r.provider or {}).get("timetable_credential_id")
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


def _is_main(resource: object, fmt: str) -> bool:
    return (
        isinstance(resource, dict)
        and str(resource.get("format") or "").strip().lower() == fmt
        and resource.get("type") == "main"
        and isinstance(resource.get("id"), int)
        and not isinstance(resource.get("id"), bool)
    )


def _is_main_gtfs(resource: object) -> bool:
    return _is_main(resource, "gtfs")


def _holds_no_timetable(resource: dict[str, Any]) -> bool:
    """True when the catalogue lists what a NeTEx file holds and timetables are
    not in it (a file of stops or of lines). False when it says nothing."""
    stated = _dict(_dict(resource.get("metadata")).get("features")).get("timetables")
    if isinstance(stated, bool):
        return not stated
    listed = resource.get("features")
    return isinstance(listed, list) and bool(listed) and "timetables" not in listed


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


def _day(metadata: dict[str, Any], key: str) -> str | None:
    value = metadata.get(key)
    return value if isinstance(value, str) else None


def _netex_skip_reason(resource: dict[str, Any], unpaired: bool) -> str | None:
    """Why a NeTEx file the common rules keep is left out all the same."""
    if _holds_no_timetable(resource):
        return "no_timetable"
    return "several_files" if unpaired else None


def _french_provider(
    dataset: dict[str, Any], resource: dict[str, Any], label: str, country: str | None, netex: bool
) -> dict[str, Any]:
    provider: dict[str, Any] = {
        # The resource id is the NAP's own, stable across file rotations,
        # so the same feed keeps the same provider id at every generation.
        "id": f"TDG{resource['id']}",
        "label": label,
        "country_iso": country,
        "timetable": {
            "format": "netex_fr" if netex else "gtfs",
            "source": "nap",
            "resolver": {
                "type": "tdg",
                "dataset_id": str(dataset.get("id") or ""),
                "resource_id": resource["id"],
            },
        },
    }
    # SNCF's own times to change go with its GTFS file: MOTIS reads no
    # time to change for a NeTEx stop.
    if dataset.get("slug") == sncf_change_times.TIMETABLE_DATASET and not netex:
        provider["mct_url"] = sncf_change_times.URL
    return provider


def _french_row(
    dataset: dict[str, Any],
    resource: dict[str, Any],
    several: bool,
    options: Options,
    *,
    netex: bool = False,
    unpaired: bool = False,
) -> Row:
    """The row of one main resource. `netex`: a NeTEx file (French profile,
    `netex_fr`); `unpaired`: one whose GTFS counterpart cannot be told."""
    metadata = _dict(resource.get("metadata"))
    stats = _dict(metadata.get("stats"))
    row_groups = resource_groups(resource)
    licence = str(dataset.get("licence") or "").strip() or None
    last_day = _day(metadata, "end_date")
    first_day = _day(metadata, "start_date")
    aggregate = is_aggregate(dataset)
    country = dataset_country(dataset)
    label = _label(dataset, resource, several)
    reason = _skip_reason(row_groups, resource, last_day, aggregate, licence, options)
    if netex and reason is None:
        reason = _netex_skip_reason(resource, unpaired)
    provider: dict[str, Any] | None = None
    if reason is None:
        provider = _french_provider(dataset, resource, label, country, netex)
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
        stops=_count(stats.get("stop_places_count" if netex else "stops_count")),
        aggregate=aggregate,
        shares_dataset=several,
        provider=provider,
        format=NETEX if netex else GTFS,
        feed_id=provider["id"] if provider else None,
    )


def _as_backup(row: Row, of: Row) -> Row:
    """`row` as the backup of `of`, when both are kept."""
    if row.provider is None or of.provider is None:
        return row
    # `replace` gives a Row for a Row, and mypy checks it. python:S5886 reads
    # the bound of its type variable instead: a false positive, suppressed.
    return replace(  # NOSONAR
        row,
        provider={**row.provider, ingestion.BACKUP_FOR: of.provider["id"]},
        backup_for=of.provider["id"],
    )


def _dataset_rows(dataset: dict[str, Any], options: Options) -> list[Row]:
    resources = dataset.get("resources")
    listed = resources if isinstance(resources, list) else []
    gtfs = [r for r in listed if _is_main_gtfs(r)]
    netex = [r for r in listed if _is_main(r, "netex")] if options.prefer_netex else []
    gtfs_rows = [_french_row(dataset, r, len(gtfs) > 1, options) for r in gtfs]
    if not netex:
        return gtfs_rows
    # One file of each: the NeTEx one is the provider, the GTFS one its backup.
    # No GTFS file: each NeTEx file is a provider. Anything else cannot be paired.
    unpaired = bool(gtfs) and (len(gtfs) > 1 or len(netex) > 1)
    netex_rows = [
        _french_row(dataset, r, len(netex) > 1, options, netex=True, unpaired=unpaired)
        for r in netex
    ]
    if len(gtfs_rows) == 1 and len(netex_rows) == 1:
        gtfs_rows = [_as_backup(gtfs_rows[0], netex_rows[0])]
    return netex_rows + gtfs_rows


def french_rows(datasets: Iterable[object], options: Options) -> list[Row]:
    """One row per main GTFS resource of the catalogue's public-transport
    datasets whose country is asked for, and with `prefer_netex` one per main
    NeTEx resource too. Datasets of another kind (shared bikes, car-pooling
    areas...) and datasets without a timetable file give no row."""
    rows: list[Row] = []
    for dataset in datasets:
        if not isinstance(dataset, dict) or dataset.get("type") != _TDG_TYPE:
            continue
        if dataset_country(dataset) not in options.countries:
            continue
        rows.extend(_dataset_rows(dataset, options))
    return rows


# ───────────────────────── national feeds ─────────────────────────


def _national_provider(country: str, feed: Feed, options: Options) -> dict[str, Any]:
    timetable: dict[str, Any] = {"format": feed.format, **feed.timetable}
    if "resolver" in timetable:
        timetable["resolver"] = dict(timetable["resolver"])
    provider: dict[str, Any] = {
        "id": feed.id,
        "label": feed.label,
        "country_iso": country,
        "timetable": timetable,
    }
    credential = options.credentials.get(feed.account.key) if feed.account else None
    if credential:
        provider["timetable_credential_id"] = credential
    return provider


def _listed(feed: Feed, by_id: Mapping[str, Feed], options: Options) -> tuple[bool, str | None]:
    """(whether the feed is in the list, the feed it is the backup of)."""
    twin = by_id.get(feed.twin or "")
    if twin is None:
        return True, None
    if options.prefer_netex:
        return True, None if feed.is_netex else twin.id
    return not feed.is_netex, None


def _national_row(country: str, feed: Feed, backup_for: str | None, options: Options) -> Row:
    """The row of one national feed: kept when it carries a mode asked for."""
    word = NETEX if feed.is_netex else GTFS
    if not set(feed.groups) & set(options.groups):
        return Row(
            status=SKIPPED,
            reason="other_modes",
            country=country,
            label=feed.label,
            groups=feed.groups,
            format=word,
            account=feed.asks,
        )
    provider = _national_provider(country, feed, options)
    if backup_for:
        provider[ingestion.BACKUP_FOR] = backup_for
    return Row(
        status=KEPT,
        reason=None,
        country=country,
        label=feed.label,
        groups=feed.groups,
        provider=provider,
        format=word,
        feed_id=feed.id,
        backup_for=backup_for,
        account=feed.asks,
    )


def national_rows(options: Options) -> list[Row]:
    rows: list[Row] = []
    for country in options.countries:
        feeds = NATIONAL_FEEDS.get(country, ())
        by_id = {f.id: f for f in feeds}
        for feed in feeds:
            listed, backup_for = _listed(feed, by_id, options)
            if listed:
                rows.append(_national_row(country, feed, backup_for, options))
    return rows


# ───────────────────────── the list ─────────────────────────


def covered_countries() -> tuple[str, ...]:
    """The countries a list can be generated for today."""
    return tuple(sorted({FRANCE, *NATIONAL_FEEDS}))


def accounts() -> list[dict[str, str]]:
    """What a saved credential can be chosen for: each account a feed's portal
    asks for (its key, its country, what to choose), by country."""
    found: dict[str, dict[str, str]] = {}
    for country, feeds in sorted(NATIONAL_FEEDS.items()):
        for feed in feeds:
            if feed.account:
                found.setdefault(
                    feed.account.key,
                    {"key": feed.account.key, "country": country, "label": feed.account.label},
                )
    return list(found.values())


def check_credentials(value: Mapping[str, str] | None, countries: Iterable[str]) -> dict[str, str]:
    """An operator's credential per account (`Account.key`), kept for the
    accounts of the countries asked for. ValueError on any other key."""
    wanted = set(countries)
    asked = {a["key"] for a in accounts() if a["country"] in wanted}
    out: dict[str, str] = {}
    for key, credential in (value or {}).items():
        name = str(key).strip().upper()
        if name not in asked:
            raise ValueError(f"credentials: {key!r} is not an account of the countries asked for")
        if str(credential).strip():
            out[name] = str(credential).strip()
    return out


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
    """What identifies the feed behind a provider: its resolver, or its address."""
    timetable = provider.get("timetable")
    if not isinstance(timetable, dict):
        return None
    resolver = timetable.get("resolver")
    if isinstance(resolver, dict):
        return "|".join(f"{k}={resolver[k]}" for k in sorted(resolver))
    url = timetable.get("url")
    return f"url={url}" if isinstance(url, str) and url else None


def _in_session(rows: list[Row], existing: Sequence[dict[str, Any]]) -> list[Row]:
    """The rows, those the session already has a provider for marked so, each
    with the id its feed has in the session (`feed_id`)."""
    by_key = {k: str(p.get("id")) for p in existing if (k := _feed_key(p)) is not None}
    have_ids = {p.get("id") for p in existing}
    out: list[Row] = []
    for row in rows:
        p = row.provider
        if p is not None:
            had = by_key.get(_feed_key(p) or "") or (p["id"] if p["id"] in have_ids else None)
            if had is not None:
                row = replace(
                    row, status=SKIPPED, reason="already_in_session", provider=None, feed_id=had
                )
        out.append(row)
    return out


def _with_backups(
    rows: list[Row], generated: Mapping[str, str]
) -> tuple[list[Row], dict[str, str]]:
    """Each backup named by the id its other provider has in the session
    (`generated`: the id a feed was generated with to the id it has), and the
    providers of the session that become backups. A feed whose other provider
    is not in the list is no backup."""
    out: list[Row] = []
    links: dict[str, str] = {}
    for row in rows:
        of = generated.get(row.backup_for or "")
        if row.backup_for and of is None:
            row = replace(row, backup_for=None, provider=_without_link(row.provider))
        elif of is not None and row.provider is not None:
            row = replace(row, backup_for=of, provider={**row.provider, ingestion.BACKUP_FOR: of})
        elif of is not None:
            row = replace(row, backup_for=of)
            if row.reason == "already_in_session" and row.feed_id:
                links[row.feed_id] = of
        out.append(row)
    return out, links


def _without_link(provider: dict[str, Any] | None) -> dict[str, Any] | None:
    if provider is None:
        return None
    return {k: v for k, v in provider.items() if k != ingestion.BACKUP_FOR}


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
    # The id each feed was generated with, before the session's own is read.
    first_ids = [r.provider["id"] if r.provider else None for r in rows]
    placed = _in_session(rows, existing_providers)
    generated = {
        first: row.feed_id
        for first, row in zip(first_ids, placed, strict=True)
        if first and row.feed_id
    }
    out, links = _with_backups(placed, generated)
    # A provider of the session that is already a backup is left as it is.
    already = {str(p.get("id")) for p in existing_providers if p.get(ingestion.BACKUP_FOR)}
    links = {old: new for old, new in links.items() if old not in already}
    out.sort(key=lambda r: (r.country, not r.kept, -(r.trips or 0), r.label))
    return ProviderList(
        rows=tuple(out),
        links=links,
        existing_ids=frozenset(str(p.get("id")) for p in existing_providers),
    )


# ───────────────────────── command line ─────────────────────────


def _row_line(r: Row) -> str:
    what = "kept" if r.kept else f"skipped ({r.reason})"
    if r.backup_for:
        what += f", backup of {r.backup_for}"
    return (
        f"{r.country}  {r.format:5}  {what:44}  {'+'.join(r.groups) or '?':22}  "
        f"{r.licence or '-':12}  {r.last_day or '-':10}  {r.trips or 0:>8}  "
        f"{'*' if r.shares_dataset else ' '} {r.label}"
    )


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
    parser.add_argument(
        "--prefer-netex",
        action="store_true",
        help="NeTEx first where both formats are published, the GTFS file as its backup",
    )
    parser.add_argument("--rows", action="store_true", help="print one line per feed")
    args = parser.parse_args()

    options = check_options(
        args.countries.split(","),
        args.modes.split(",") if args.modes else None,
        include_aggregates=args.include_aggregates,
        include_expired=args.include_expired,
        prefer_netex=args.prefer_netex,
    )
    catalogue = json.loads(args.catalogue.read_text(encoding="utf-8")) if args.catalogue else []
    result = generate(options, french_catalogue=catalogue)
    if args.rows:
        for r in result.rows:
            print(_row_line(r))
    print(json.dumps(result.totals(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
