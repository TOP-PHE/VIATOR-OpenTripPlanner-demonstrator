"""Count the departures a MOTIS session shows twice because two feeds give them.

Read only. It asks the session's engine for the departures around stops drawn at random from the
session's feeds, then looks at some doubles to say why MOTIS kept both, then runs short local
searches and counts the journeys proposed twice. One to two minutes.

It needs the engine and the inbox, so it runs in the `web` container, from /opt/viator/docker:

    docker compose -p viator exec -T web python - fr-ch-all-motis --day 2027-01-12 \\
        < measure_double_trips.py

Take a working Tuesday inside the timetables, and keep the same options to compare two builds.
Results and what they mean: docs/multimodal-sessions-design.md, section 5.
"""

from __future__ import annotations

import argparse
import collections
import csv
import io
import json
import random
import zipfile
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from math import cos, hypot, radians
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

Point = tuple[float, float]
Event = dict[str, Any]

# The regional aggregates of the French NAP: feeds made of other feeds.
AGGREGATES = {
    "tdg78904",  # Auvergne-Rhône-Alpes
    "tdg79818",  # Pays de la Loire
    "tdg81559",  # Bretagne
    "tdg81942",  # Normandie
    "tdg82321",  # Nouvelle-Aquitaine
    "tdg83521",  # Centre-Val de Loire
    "tdg83634",  # Grand Est
}
GROUPS = ("regional aggregates", "other French feeds", "Switzerland", "Germany")
STOPS_KEPT = 40_000  # per group, in memory
SAME_PLACE_M = 300  # two trips end at the same place
MERGE_DISTANCE_M = 100  # MOTIS 2.11 merges stops nearer than this


def metres(a: Point, b: Point) -> float:
    north = (a[0] - b[0]) * 111_195
    return hypot(north, (a[1] - b[1]) * 111_195 * cos(radians(a[0])))


def point(place: dict[str, Any]) -> Point:
    return place["lat"], place["lon"]


def seconds(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def feed(event: Event) -> str:
    """The feed in a MOTIS trip id: `20270112_07:05_tdg81559_<id in the feed>`."""
    return str(event["tripId"].split("_", 3)[2])


def group_of(tag: str) -> str:
    if tag in AGGREGATES:
        return GROUPS[0]
    return {"ch": GROUPS[2], "de": GROUPS[3]}.get(tag[:2], GROUPS[1])


def read_stops(folder: Path, rnd: random.Random) -> dict[str, list[Point]]:
    """Stops of every feed by group, each with the same chance to be kept."""
    groups: dict[str, list[Point]] = {g: [] for g in GROUPS}
    met: collections.Counter[str] = collections.Counter()
    for path in sorted(folder.glob("*.zip")):
        group = group_of(path.stem)
        kept = groups[group]
        try:
            with zipfile.ZipFile(path) as z:
                name = next(n for n in z.namelist() if n.split("/")[-1] == "stops.txt")
                with z.open(name) as raw:
                    text = io.TextIOWrapper(raw, "utf-8-sig", "replace")
                    for row in csv.DictReader(text, skipinitialspace=True):
                        place = stop_position(row)
                        if place is None:
                            continue
                        met[group] += 1
                        if len(kept) < STOPS_KEPT:
                            kept.append(place)
                        elif (rank := rnd.randrange(met[group])) < STOPS_KEPT:
                            kept[rank] = place
        except (OSError, zipfile.BadZipFile, StopIteration, csv.Error) as exc:
            print("   not read:", path.stem, type(exc).__name__)
    return groups


def stop_position(row: dict[str, Any]) -> Point | None:
    """Position of a stop vehicles call at; None for a station or a row without one."""
    if (row.get("location_type") or "0").strip() not in ("", "0"):
        return None
    try:
        lat, lon = float(row["stop_lat"]), float(row["stop_lon"])
    except (KeyError, TypeError, ValueError):
        return None
    return (lat, lon) if abs(lat) > 1 else None


def group_doubles(events: Iterable[Event]) -> list[list[Event]]:
    """Departures put together when several feeds give the same one: at most a minute apart, to
    the same place. A departure only one feed gives stays alone."""
    runs: dict[str, Event] = {}
    for event in events:
        runs.setdefault(event["tripId"], event)
    clusters: list[list[Event]] = []
    for event in sorted(runs.values(), key=lambda e: e["place"]["scheduledDeparture"]):
        for cluster in clusters:
            first = cluster[0]
            if (
                feed(event) not in {feed(e) for e in cluster}
                and abs(departure(first) - departure(event)) <= 60
                and metres(point(first["tripTo"]), point(event["tripTo"])) < SAME_PLACE_M
            ):
                cluster.append(event)
                break
        else:
            clusters.append([event])
    return clusters


def departure(event: Event) -> float:
    return seconds(event["place"]["scheduledDeparture"])


def why_kept(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> str:
    """Which of MOTIS's conditions two trips miss, from their stops. MOTIS 2.11
    (nigiri 0a08a1c, loader/merge_duplicates.cc)."""
    if len(a) != len(b):
        return "not the same number of stops"
    far = max(metres(point(x), point(y)) for x, y in zip(a, b, strict=True))
    if far > SAME_PLACE_M:
        return "a stop placed more than 300 m apart"
    if far > MERGE_DISTANCE_M:
        return "a stop placed 100 to 300 m apart"
    if a[0].get("scheduledDeparture") != b[0].get("scheduledDeparture"):
        return "first departure not the same minute"
    apart = sum(
        abs(seconds(x[when]) - seconds(y[when])) / 60
        for x, y in zip(a, b, strict=True)
        for when in ("scheduledArrival", "scheduledDeparture")
        if x.get(when) and y.get(when)
    )
    if apart >= len(a):
        return "times differ along the way"
    return "none: every condition is met"


def copies(journeys: list[dict[str, Any]]) -> tuple[int, int]:
    """Journeys by transit, and how many of them repeat another with another feed's trips."""
    rides = [[leg for leg in j["legs"] if leg.get("tripId")] for j in journeys]
    rides = [r for r in rides if r]
    repeated = sum(any(is_copy(r, s) for s in rides[:i]) for i, r in enumerate(rides))
    return len(rides), repeated


def is_copy(a: list[Event], b: list[Event]) -> bool:
    if len(a) != len(b) or [x["tripId"] for x in a] == [y["tripId"] for y in b]:
        return False
    return all(
        x["tripId"] == y["tripId"]
        or (
            feed(x) != feed(y)
            and abs(seconds(x["startTime"]) - seconds(y["startTime"])) <= 120
            and abs(seconds(x["endTime"]) - seconds(y["endTime"])) <= 120
        )
        for x, y in zip(a, b, strict=True)
    )


class Engine:
    def __init__(self, base: str, day: date, limit_s: float) -> None:
        self.base, self.limit_s = base, limit_s
        start = datetime.combine(day, time(7), ZoneInfo("Europe/Paris"))
        self.start = start.isoformat()
        self.end = (start + timedelta(hours=2)).timestamp()

    def get(self, path: str, **query: Any) -> dict[str, Any]:
        url = f"{self.base}/api/v6/{path}?{urlencode(query)}"
        request = Request(url, headers={"User-Agent": "viator-measure/1.0"})  # noqa: S310
        with urlopen(request, timeout=30) as answer:  # noqa: S310
            found: dict[str, Any] = json.load(answer)
        return found

    def board(self, place: Point) -> list[list[Event]]:
        """Departures of 120 m around a place in the two hours, doubles put together."""
        found = self.get(
            "stoptimes",
            center=f"{place[0]},{place[1]}",
            radius=120,
            exactRadius="true",
            time=self.start,
            window=7200,
            n=1,
        )["stopTimes"]
        timed = [e for e in found if e["place"].get("scheduledDeparture")]
        return group_doubles(e for e in timed if departure(e) < self.end)

    def stops(self, event: Event) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for leg in self.get("trip", tripId=event["tripId"])["legs"]:
            out += ([] if out else [leg["from"]]) + leg.get("intermediateStops", []) + [leg["to"]]
        return out

    def ride(self, start: Point, end: Point) -> tuple[int, int]:
        found = self.get(
            "plan",
            fromPlace=f"{start[0]},{start[1]}",
            toPlace=f"{end[0]},{end[1]}",
            time=self.start,
            numItineraries=5,
            searchWindow=7200,
            transitModes="TRANSIT",
        )
        return copies(found["itineraries"])

    def many[X, Y](self, ask: Callable[[X], Y], items: list[X], limit_s: float) -> list[Y]:
        """Four questions at a time; none is started after `limit_s`."""
        end = monotonic() + limit_s
        failed: collections.Counter[str] = collections.Counter()

        def one(item: X) -> list[Y]:
            if monotonic() > end:
                return []
            try:
                return [ask(item)]
            except (OSError, ValueError, KeyError) as exc:
                failed[f"{type(exc).__name__} {str(exc)[:60]}"] += 1
                return []

        with ThreadPoolExecutor(4) as pool:
            out = [y for answer in pool.map(one, items) for y in answer]
        if failed:
            print("   errors:", dict(failed.most_common(3)))
        return out


def line(event: Event) -> str:
    return "".join(c for c in (event.get("routeShortName") or "").lower() if c.isalnum())


def measure(
    engine: Engine, groups: dict[str, list[Point]], sample: int, rnd: random.Random
) -> None:
    doubles: dict[tuple[str, str], list[tuple[Event, Event]]] = collections.defaultdict(list)
    print(
        f"{'sampled stops of':20} {'asked':>6} {'with service':>13} {'departures':>11} {'twice':>6}"
    )
    for group, places in groups.items():
        wanted = sample if group in GROUPS[:2] else sample // 3
        drawn = rnd.sample(places, min(wanted, len(places)))
        boards = engine.many(engine.board, drawn, engine.limit_s)
        found = [c for board in boards for c in board]
        twice = [c for c in found if len(c) > 1]
        share = 100 * len(twice) / max(1, len(found))
        served = sum(1 for b in boards if b)
        print(
            f"{group:20} {len(boards):6} {served:13} {len(found):11} {len(twice):6} {share:.1f} %"
        )
        for cluster in twice:
            a, b = sorted(cluster[:2], key=feed)
            doubles[feed(a), feed(b)].append((a, b))
    by_count = sorted(doubles.items(), key=lambda kv: -len(kv[1]))
    every = [p for _, ps in by_count for p in ps]
    alike = sum(line(a) == line(b) for a, b in every)
    print(f"same line name in both feeds: {alike}, another name: {len(every) - alike}")
    print("feeds that give the same departure:")
    for (one, two), ps in by_count[:12]:
        a, b = ps[0]
        names = " + ".join(f"{f} ({e.get('agencyName', '')[:28]})" for f, e in ((one, a), (two, b)))
        print(
            f"   {len(ps):5} {names}: line {a.get('routeShortName')} to {a['tripTo']['name'][:28]}"
        )
    looked_at = [ps[i] for i in range(12) for _, ps in by_count[:40] if i < len(ps)][:120]
    reasons = collections.Counter(
        engine.many(
            lambda p: why_kept(engine.stops(p[0]), engine.stops(p[1])), looked_at, engine.limit_s
        )
    )
    print(f"condition for merging that is missing, on {reasons.total()} of them:")
    for reason, count in reasons.most_common():
        print(f"   {count:5} {reason}")
    trips = [t for g in GROUPS[:2] for t in local_trips(groups[g], sample // 6, rnd)]
    rides = engine.many(lambda t: engine.ride(*t), trips, 2 * engine.limit_s)
    print(
        f"short local searches: {len(rides)}, {sum(1 for n, _ in rides if n)} with journeys; "
        f"{sum(n for n, _ in rides)} journeys, {sum(d for _, d in rides)} a copy of another one"
    )


def local_trips(places: list[Point], count: int, rnd: random.Random) -> list[tuple[Point, Point]]:
    """Two stops 2.5 to 9 km apart."""
    out = []
    for start in rnd.sample(places, min(count, len(places))):
        near = [p for p in places if 2500 < metres(p, start) < 9000]
        if near:
            out.append((start, rnd.choice(near)))
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("session")
    parser.add_argument("--day", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    parser.add_argument("--sample", type=int, default=300, help="stops drawn per French group")
    parser.add_argument("--seconds", type=float, default=12, help="longest time per group")
    parser.add_argument("--engine", help="default: http://motis-<session>:8080")
    parser.add_argument("--feeds", type=Path, help="default: /data/inbox/<session>/gtfs")
    args = parser.parse_args()
    rnd = random.Random(7)  # noqa: S311 - the same stops at each run
    base = args.engine or f"http://motis-{args.session}:8080"
    folder = args.feeds or Path("/data/inbox") / args.session / "gtfs"
    groups = read_stops(folder, rnd)
    measure(Engine(base, args.day, args.seconds), groups, args.sample, rnd)


if __name__ == "__main__":
    main()
