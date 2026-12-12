"""France B national_stop_count: expected bus stop IDs per NAP resource from the PAN export.

Reads raw inputs only: the PAN stop export (transport.data.gouv.fr resource 81333), the
harvest manifest, the FR-06d refresh log (its ``reference_day``) and the GTFS zips. Never
reads the warehouse, the pack or production code.

Grade C (derived). The stop IDs and their coordinates come from the export's own rows. The
harvest GTFS is used for what the export does not carry: choosing the scope (feeds whose
boarding stop-ID set is identical to the export's), the bus and date filter (served by a bus
trip running on the reference day) and the cross-feed trip de-duplication.

De-duplication, restated from the written spec (docs/parity/FR-2_evidence.md §2), not from
production code: active bus trips match across feeds on (route_type, origin cell,
destination cell, first departure minute), cells at 3 decimals. Feeds are ranked fewest
active trips first, then resource id; a feed keeps max(0, c_f - max earlier c) trips of a
fingerprint. A trip with no coordinates, no time or origin cell == destination cell is never
matched. A stop is expected under its resource only when a kept trip serves it. Selected
feeds: on disk, not an orphan in the manifest, not the IDFM modified copy 84306
(docs/plan/countries/france.md), with a bus trip on the reference day. Not modelled: trips
defined by frequencies.txt are never matched; stops served only on the Saturday or Sunday
reference day are not expected (no raw record states those days).

Rerun: ``uv run python -m aequitas.verify.france.pan_stops [repo root]``; it prints the
``measurement`` block of data/raw/france/verify/pan_stops/SOURCE.json.
"""

import csv
import io
import json
import shutil
import sys
import zipfile
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
from loguru import logger
from pydantic import BaseModel, Field, model_validator

from aequitas.verify.france.carpool import carpool_routes_in_archive

# GTFS route_type 3 bus and 11 trolleybus; 700-799 are the extended bus types
# (https://developers.google.com/transit/gtfs/reference/extended-route-types).
BUS_ROUTE_TYPES = frozenset({3, 11, *range(700, 800)})
# Mainland and Corsica, WGS84 (west, south, east, north): the pack's metropolitan frame.
METRO_BBOX = (-5.20, 41.30, 9.70, 51.20)
# IDFM modified copy, excluded from feed selection (docs/plan/countries/france.md).
MODIFIED_COPIES = frozenset({"84306"})
# Spec cell: coordinates rounded to 3 decimals (about 110 m).
CELL_PLACES = 3
CELL = 10.0**-CELL_PLACES
# Float noise is dropped at 6 decimals first (5.7785 and 5.7785000434 are one point).
NOISE_PLACES = 6
# Stop copies fold across feeds on the same point to 1 m (5 decimals) and the same name.
FOLD_PLACES = 5

EXPORT = Path("data/raw/france/verify/pan_stops/gtfs_stops_france_export_2026-01-13.csv")
MANIFEST = Path("data/raw/france/nap_gtfs_manifest.json")
# Raw FR-06d refresh log; its reference_day is the national weekday every feed was checked on.
REFRESH_LOG = Path("data/raw/france/nap_fr06d_refresh_log.json")

type Coords = tuple[float | None, float | None]
type Fingerprint = tuple[int, float, float, float, float, int, int, int]
type BBox = tuple[float, float, float, float]


class StopExpectation(BaseModel, extra="forbid", frozen=True):
    """Counts of one resource's export boarding IDs inside METRO_BBOX (export coordinates)."""

    export: int = Field(ge=0)  # all of them: the export's own rows, no GTFS
    bus_any_service: int = Field(ge=0)  # of those, on any bus trip of the harvest feed
    reference_date: int = Field(ge=0)  # of those, on a kept bus trip on the reference day
    # Served on the reference day only by trips that de-duplication gives to an earlier feed.
    deduplicated: int = Field(default=0, ge=0)
    # Served and kept, but a copy of an earlier-ranked feed's stop (same point, same name).
    folded: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def nested(self) -> "StopExpectation":
        served = self.reference_date + self.deduplicated + self.folded
        if not served <= self.bus_any_service <= self.export:
            raise ValueError(
                "expected reference_date + deduplicated + folded <= bus_any_service <= export"
            )
        return self


class Measurement(BaseModel, extra="forbid"):
    reference_day: str
    export_resources: int
    in_both: int
    identical_id_sets: int
    selected_feeds: int
    scope: dict[int, StopExpectation]


@dataclass(frozen=True)
class Feed:
    """One selected feed on the reference day: active bus trips and boarding stops."""

    trips: dict[str, int]  # active bus trip_id -> route_type
    stops: dict[str, Coords]  # boarding stop_id -> GTFS coordinates

    def bbox(self) -> BBox | None:
        points = [
            (lat, lon) for lat, lon in self.stops.values() if lat is not None and lon is not None
        ]
        if not points:
            return None
        lats, lons = zip(*points, strict=True)
        return min(lats), min(lons), max(lats), max(lons)


def reference_day(path: Path) -> str:
    """The national reference weekday (YYYYMMDD) stated in the raw refresh log."""
    day = date.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["reference_day"])
    if day.weekday() >= 5:
        raise ValueError(f"{path.name} reference_day {day} is not a weekday")
    return day.strftime("%Y%m%d")


def weekend_days(day: str) -> tuple[str, str]:
    """The Saturday and Sunday just before the reference weekday ``day`` (YYYYMMDD)."""
    d = date(int(day[:4]), int(day[4:6]), int(day[6:]))
    sunday = d - timedelta(days=d.weekday() + 1)
    return (sunday - timedelta(days=1)).strftime("%Y%m%d"), sunday.strftime("%Y%m%d")


def _day(text: str) -> date:
    return date(int(text[:4]), int(text[4:6]), int(text[6:]))


DAY_KINDS = ("weekday", "saturday", "sunday")


def feed_days(zf: zipfile.ZipFile, day: str) -> dict[str, str]:
    """The feed's own date per day type, as the spec picks it (FR-2_evidence.md section 2).

    Weekday is the national reference ``day``. Saturday and Sunday are the national days
    (``weekend_days``) when a bus trip runs that day and it is not a public holiday;
    otherwise the feed's non-holiday day of that kind with the most bus trips (earliest
    on a tie). A day type with no bus service anywhere is absent.
    """
    from aequitas.verify.calendar_inputs import holidays

    trip_service = {t["trip_id"]: t.get("service_id", "") for t in _rows(zf, "trips.txt")}
    bus_services: dict[str, int] = defaultdict(int)
    for trip in _bus_trips(zf, day):
        bus_services[trip_service.get(trip, "")] += 1

    def trips(d: str) -> int:
        return sum(bus_services.get(s, 0) for s in active_services(zf, d))

    span = sorted(
        {c[k] for c in _rows(zf, "calendar.txt") for k in ("start_date", "end_date")
         if len(c.get(k, "")) == 8 and c[k].isdigit()}
        | {d["date"] for d in _rows(zf, "calendar_dates.txt")
           if len(d.get("date", "")) == 8 and d["date"].isdigit()}
    )
    out = {"weekday": day}
    for kind, national in zip(DAY_KINDS[1:], weekend_days(day), strict=True):
        target = _day(national)
        years = {_day(x).year for x in span} | {target.year}
        off = {h for y in years for h in holidays("france", y)}
        if target not in off and trips(national):
            out[kind] = national
            continue
        if not span:
            continue
        first, last = _day(span[0]), _day(span[-1])
        cur = first + timedelta(days=(target.weekday() - first.weekday()) % 7)
        best: tuple[int, str] | None = None
        while cur <= last:
            text = cur.strftime("%Y%m%d")
            if cur not in off and (n := trips(text)) and (best is None or n > best[0]):
                best = (n, text)
            cur += timedelta(days=7)
        if best is not None:
            out[kind] = best[1]
    return out


def active_by_kind(zf: zipfile.ZipFile, day: str) -> dict[str, frozenset[str]]:
    """Day type -> bus trips running on the feed's own date for it (``feed_days``)."""
    bus = _bus_trips(zf, day)
    services = {t["trip_id"]: t.get("service_id", "") for t in _rows(zf, "trips.txt")}
    out = {}
    for kind, d in feed_days(zf, day).items():
        on = active_services(zf, d)
        out[kind] = frozenset(t for t in bus if services.get(t) in on)
    return out


def in_metro(lat: float | None, lon: float | None) -> bool:
    west, south, east, north = METRO_BBOX
    return lat is not None and lon is not None and south <= lat <= north and west <= lon <= east


def _float(text: str | None) -> float | None:
    try:
        return float(text) if text and text.strip() else None
    except ValueError:
        return None


def read_export(path: Path) -> dict[str, dict[str, Coords]]:
    """Boarding stops (location_type 0 or blank, non-blank stop_id) per export resource."""
    rows = duckdb.connect().execute(
        """
        SELECT trim(resource_id), trim(stop_id), stop_lat, stop_lon
        FROM read_csv(?, all_varchar = true, header = true)
        WHERE trim(coalesce(stop_id, '')) <> ''
          AND coalesce(nullif(trim(location_type), ''), '0') = '0'
        """,
        [str(path)],
    ).fetchall()
    export: dict[str, dict[str, Coords]] = {}
    for rid, sid, lat, lon in rows:
        export.setdefault(rid, {})[sid] = (_float(lat), _float(lon))
    return export


def _members(zf: zipfile.ZipFile) -> dict[str, str]:
    return {Path(n).name.lower(): n for n in zf.namelist()}


def _rows(zf: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    member = _members(zf).get(name)
    if member is None:
        return
    with zf.open(member) as fh:
        text = io.TextIOWrapper(fh, encoding="utf-8-sig", errors="replace", newline="")
        for row in csv.DictReader(text):
            yield {k.strip(): (v or "").strip() for k, v in row.items() if k}


def active_services(zf: zipfile.ZipFile, day: str) -> set[str]:
    """Service IDs running on ``day`` (calendar.txt weekday range, then calendar_dates)."""
    weekday = date(int(day[:4]), int(day[4:6]), int(day[6:])).strftime("%A").lower()
    on = {
        c["service_id"]
        for c in _rows(zf, "calendar.txt")
        if c.get("start_date", "") <= day <= c.get("end_date", "") and c.get(weekday) == "1"
    }
    for d in _rows(zf, "calendar_dates.txt"):
        if d.get("date") != day:
            continue
        if d.get("exception_type") == "1":
            on.add(d.get("service_id", ""))
        elif d.get("exception_type") == "2":
            on.discard(d.get("service_id", ""))
    return on


def _bus_type(route_type: str) -> int | None:
    if route_type.lstrip("-").isdigit() and int(route_type) in BUS_ROUTE_TYPES:
        return int(route_type)
    return None


def _bus_trips(zf: zipfile.ZipFile, day: str) -> dict[str, tuple[bool, int]]:
    """Bus trip id -> (runs on ``day``, route_type); carpool routes are not bus service."""
    carpool = carpool_routes_in_archive(zf)
    routes = {
        r["route_id"]: kind
        for r in _rows(zf, "routes.txt")
        if (kind := _bus_type(r.get("route_type", ""))) is not None
        and r["route_id"] not in carpool
    }
    active = active_services(zf, day)
    return {
        t["trip_id"]: (t.get("service_id", "") in active, routes[t["route_id"]])
        for t in _rows(zf, "trips.txt")
        if t.get("route_id") in routes
    }


def _boarding_stops(zf: zipfile.ZipFile) -> dict[str, Coords]:
    return {
        s["stop_id"]: (_float(s.get("stop_lat")), _float(s.get("stop_lon")))
        for s in _rows(zf, "stops.txt")
        if s.get("stop_id") and (s.get("location_type") or "0") == "0"
    }


def served_stops(zf: zipfile.ZipFile, trips: Collection[str]) -> set[str]:
    """Stop IDs called at by ``trips`` (stop_times.txt)."""
    wanted = set(trips)
    return {
        st["stop_id"] for st in _rows(zf, "stop_times.txt")
        if st.get("trip_id") in wanted and st.get("stop_id")
    }


def fold_keys(zf: zipfile.ZipFile) -> dict[str, tuple[float, float, str]]:
    """Boarding stop_id -> (lat, lon at 1 m, trimmed name); stops without a name never fold."""
    out = {}
    for row in _rows(zf, "stops.txt"):
        if not row.get("stop_id") or (row.get("location_type") or "0") != "0":
            continue
        cell = _cell((_float(row.get("stop_lat")), _float(row.get("stop_lon"))), FOLD_PLACES)
        if cell is not None and (name := (row.get("stop_name") or "").strip()):
            out[row["stop_id"]] = (*cell, name)
    return out


def read_feed(zf: zipfile.ZipFile, day: str) -> Feed:
    trips = {tid: kind for tid, (runs, kind) in _bus_trips(zf, day).items() if runs}
    return Feed(trips=trips, stops=_boarding_stops(zf))


def _minute(text: str | None) -> int | None:
    parts = (text or "").strip().split(":")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return int(parts[0]) * 60 + int(parts[1])


def _scaled(value: float, places: int) -> float:
    """Scale the binary float, then round half to even (5.7785 -> 5.778 at 3 places)."""
    factor = 10**places
    return round(value * factor) / factor


def _round(value: float, places: int) -> float:
    """Drop float noise at 6 places, then round to ``places``; -0.0 becomes 0.0."""
    return _scaled(_scaled(value, NOISE_PLACES), places) + 0.0


def _cell(coords: Coords | None, places: int = CELL_PLACES) -> tuple[float, float] | None:
    if coords is None or coords[0] is None or coords[1] is None:
        return None
    return _round(coords[0], places), _round(coords[1], places)


def fingerprints(zf: zipfile.ZipFile, feed: Feed) -> dict[str, Fingerprint | None]:
    """Active bus trip -> spec fingerprint, or None when the trip is never matched."""
    member = _members(zf).get("stop_times.txt")
    out: dict[str, Fingerprint | None] = dict.fromkeys(feed.trips)
    if member is None or not feed.trips:
        return out
    frequency = {f.get("trip_id", "") for f in _rows(zf, "frequencies.txt")}
    with TemporaryDirectory() as scratch:
        path = Path(scratch) / "stop_times.txt"
        with zf.open(member) as src, path.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        with duckdb.connect() as db:
            source = "read_csv(?, all_varchar = true, header = true)"
            names = [d[0] for d in db.execute(f"SELECT * FROM {source} LIMIT 0", [str(path)])
                     .description or ()]
            column = {name.strip().lstrip("﻿").lower(): name for name in names}
            if not {"trip_id", "stop_id", "stop_sequence"} <= column.keys():
                return out  # GTFS-Flex or malformed: no fingerprint, never matched

            def col(name: str) -> str:
                if name not in column:
                    return "NULL"
                return 'trim("' + column[name].replace('"', '""') + '")'

            rows = db.execute(
                f"""
                WITH st AS (
                    SELECT {col("trip_id")} AS tid, {col("stop_id")} AS sid,
                           TRY_CAST({col("stop_sequence")} AS BIGINT) AS seq,
                           coalesce(nullif({col("departure_time")}, ''),
                                    nullif({col("arrival_time")}, ''), '') AS t
                    FROM {source}
                ), ends AS (
                    SELECT tid, min(seq) AS lo, max(seq) AS hi
                    FROM st WHERE seq IS NOT NULL GROUP BY tid
                ), sizes AS (
                    SELECT tid, count(*) AS n FROM st GROUP BY tid
                )
                -- The first stop's own time: a blank there is not filled from a later stop.
                SELECT tid, any_value(CASE WHEN seq = lo THEN sid END),
                       any_value(CASE WHEN seq = hi THEN sid END),
                       any_value(CASE WHEN seq = lo THEN t END),
                       any_value(CASE WHEN seq = hi THEN t END),
                       any_value(n)
                FROM st JOIN ends USING (tid) JOIN sizes USING (tid) GROUP BY tid
                """,
                [str(path)],
            ).fetchall()
    for trip_id, first, last, time, end_time, n_stops in rows:
        kind = feed.trips.get(trip_id)
        if kind is None or trip_id in frequency:
            continue
        origin, destination = _cell(feed.stops.get(first)), _cell(feed.stops.get(last))
        minute = _minute(time)
        if origin is None or destination is None or minute is None or origin == destination:
            continue
        # Last-stop minute and stop count keep express and local apart; unknown is -1.
        end = _minute(end_time)
        out[trip_id] = (kind, *origin, *destination, minute, -1 if end is None else end,
                        int(n_stops))
    return out


def kept_trips(
    feeds: Mapping[str, Mapping[str, Fingerprint | None]],
    active: Mapping[str, int],
) -> dict[str, frozenset[str]]:
    """Per feed, the active trips that survive cross-feed de-duplication.

    ``active`` gives each feed's active trip count for the rank (fewest first, then
    resource id). ``feeds`` holds fingerprints for the feeds that can share one; a feed
    absent from it matches nothing. Within a fingerprint the lowest trip_ids are kept.
    """
    order = sorted(active, key=lambda rid: (active[rid], int(rid)))
    earlier: dict[Fingerprint, int] = {}
    out: dict[str, frozenset[str]] = {}
    for rid in order:
        if rid not in feeds:
            continue
        groups: dict[Fingerprint, list[str]] = defaultdict(list)
        keep: set[str] = set()
        for trip, key in feeds[rid].items():
            if key is None:
                keep.add(trip)
            else:
                groups[key].append(trip)
        for key, trips in groups.items():
            keep.update(sorted(trips)[: max(0, len(trips) - earlier.get(key, 0))])
        for key, trips in groups.items():
            earlier[key] = max(earlier.get(key, 0), len(trips))
        out[rid] = frozenset(keep)
    return out


def measure_feed(
    zf: zipfile.ZipFile,
    export_stops: dict[str, Coords],
    day: str,
    kept: Mapping[str, frozenset[str]] | None = None,
    folded: frozenset[str] = frozenset(),
) -> StopExpectation | None:
    """Counts for one feed, or None when its boarding stop IDs differ from the export's.

    Served = a bus calls on the feed's own weekday, Saturday or Sunday (``feed_days``),
    the three day types every section reads. ``kept`` maps a day type to that day's
    de-duplicated trips; a day type absent from it keeps every active trip. ``folded``
    holds the stop IDs that are copies of an earlier-ranked feed's stop (``measure``).
    """
    if _boarding_stops(zf).keys() != export_stops.keys():
        return None
    active = active_by_kind(zf, day)
    kept = kept or {}
    on_any = set().union(*active.values())
    survivors = set().union(
        *(trips if kind not in kept else trips & kept[kind] for kind, trips in active.items())
    )
    bus_trips = _bus_trips(zf, day)
    any_service: set[str] = set()
    on_date: set[str] = set()
    on_kept: set[str] = set()
    for st in _rows(zf, "stop_times.txt"):
        trip = st.get("trip_id", "")
        if trip not in bus_trips or not st.get("stop_id"):
            continue
        any_service.add(st["stop_id"])
        if trip in on_any:
            on_date.add(st["stop_id"])
            if trip in survivors:
                on_kept.add(st["stop_id"])
    metro = {sid for sid, (lat, lon) in export_stops.items() if in_metro(lat, lon)}
    return StopExpectation(
        export=len(metro),
        bus_any_service=len(metro & any_service),
        reference_date=len(metro & (on_kept - folded)),
        deduplicated=len(metro & (on_date - on_kept)),
        folded=len(metro & on_kept & folded),
    )


def selected_feeds(manifest: Path, root: Path) -> dict[str, Path]:
    """Harvest feeds on disk, minus orphans and modified copies."""
    return {
        str(f["resource_id"]): root / f["path"]
        for f in json.loads(manifest.read_text(encoding="utf-8"))["feeds"]
        if f.get("path")
        and (root / f["path"]).exists()
        and f.get("status") != "orphan"
        and str(f["resource_id"]) not in MODIFIED_COPIES
    }


def _overlaps(box: BBox | None, boxes: list[BBox]) -> bool:
    """True when ``box`` can share a spec cell with any of ``boxes`` (one-cell margin)."""
    if box is None:
        return False
    return any(
        box[0] <= b[2] + CELL and b[0] <= box[2] + CELL
        and box[1] <= b[3] + CELL and b[1] <= box[3] + CELL
        for b in boxes
    )


def measure(export_csv: Path, manifest: Path, root: Path, day: str) -> Measurement:
    """Scope = selected feeds with the export's exact ID set and bus stops served that week."""
    export = read_export(export_csv)
    paths = selected_feeds(manifest, root)
    feeds: dict[str, Feed] = {}
    days: dict[str, dict[str, str]] = {}
    active: dict[str, dict[str, frozenset[str]]] = {}
    for rid, path in paths.items():
        try:
            with zipfile.ZipFile(path) as zf:
                kinds = active_by_kind(zf, day)
                own = feed_days(zf, day)
                bus = _bus_trips(zf, day)
                stops = _boarding_stops(zf)
        except (zipfile.BadZipFile, KeyError) as exc:
            logger.warning("resource {} unreadable: {}", rid, type(exc).__name__)
            continue
        trips = {t: bus[t][1] for t in set().union(*kinds.values())}
        # Admission: a bus trip on the national reference weekday (no weekday fallback).
        if kinds.get("weekday"):
            feeds[rid] = Feed(trips=trips, stops=stops)
            days[rid], active[rid] = own, kinds
    in_both = sorted(export.keys() & feeds.keys(), key=int)
    candidates = [rid for rid in in_both if feeds[rid].stops.keys() == export[rid].keys()]
    boxes = [box for rid in candidates if (box := feeds[rid].bbox()) is not None]
    prints: dict[str, dict[str, Fingerprint | None]] = {}
    for rid, feed in feeds.items():
        if _overlaps(feed.bbox(), boxes):
            with zipfile.ZipFile(paths[rid]) as zf:
                prints[rid] = fingerprints(zf, feed)
    # Per day type, feeds are compared only with feeds counted on the same date, so a
    # feed on a fallback date is never compared with feeds on the national date.
    kept: dict[str, dict[str, frozenset[str]]] = defaultdict(dict)
    for kind in DAY_KINDS:
        by_date: dict[str, list[str]] = defaultdict(list)
        for rid in feeds:
            if kind in days[rid]:
                by_date[days[rid][kind]].append(rid)
        for members in by_date.values():
            group = {
                rid: {t: prints[rid][t] for t in active[rid][kind]}
                for rid in members if rid in prints
            }
            counts = {rid: len(active[rid][kind]) for rid in members}
            for rid, trips in kept_trips(group, counts).items():
                kept[rid][kind] = trips
    # Stop copies fold across feeds into the copy of the feed serving the fewest stops by
    # bus that week, then the first resource id in text order: a local AOM feed keeps
    # its IDs against a regional aggregate (FR-2 section 2).
    # Only stops served by bus that week take part, on both sides.
    served: dict[str, set[str]] = {}
    for rid in prints:
        with zipfile.ZipFile(paths[rid]) as zf:
            served[rid] = served_stops(zf, feeds[rid].trips.keys())
    rank = sorted(prints, key=lambda rid: (len(served[rid]), rid))
    seen: set[tuple[float, float, str]] = set()
    folded: dict[str, frozenset[str]] = {}
    wanted = set(candidates)
    for rid in rank:
        with zipfile.ZipFile(paths[rid]) as zf:
            keys = {sid: k for sid, k in fold_keys(zf).items() if sid in served[rid]}
        if rid in wanted:
            folded[rid] = frozenset(sid for sid, key in keys.items() if key in seen)
        seen.update(keys.values())
    scope: dict[int, StopExpectation] = {}
    for rid in candidates:
        with zipfile.ZipFile(paths[rid]) as zf:
            counts_ = measure_feed(
                zf, export[rid], day, kept.get(rid), folded.get(rid, frozenset())
            )
        if counts_ is not None and counts_.reference_date:
            scope[int(rid)] = counts_
    return Measurement(
        reference_day=day, export_resources=len(export), in_both=len(in_both),
        identical_id_sets=len(candidates), selected_feeds=len(feeds), scope=scope,
    )


def classify(resource: int, expected: StopExpectation, warehouse: int) -> str | None:
    """Name the rule behind a per-resource difference; None when the counts agree."""
    ref, any_bus, export = expected.reference_date, expected.bus_any_service, expected.export
    head = f"{resource} warehouse {warehouse} vs {ref}:"
    if warehouse == ref:
        return None
    if expected.folded and warehouse == ref + expected.folded:
        return (
            f"{head} stop owner rule differs: {expected.folded} IDs are copies of another "
            "feed's stops (same point, same name) that the warehouse keeps here; the feed "
            "serving the fewest bus stops that week must own them (FR-2 section 2)"
        )
    if warehouse == 0:
        return f"{head} missing, although the feed runs bus service on the reference day"
    if warehouse < ref:
        return (
            f"{head} below the count under the same date and de-duplication rule, so "
            f"{ref - warehouse} served IDs are absent"
        )
    if warehouse <= ref + expected.deduplicated:
        return (
            f"{head} de-duplication differs: {expected.deduplicated} IDs are served only by "
            "trips matched to an earlier feed"
        )
    if warehouse <= any_bus:
        return f"{head} date rule differs: IDs served by bus only on other days"
    if warehouse <= export:
        return f"{head} counts export IDs not served by bus in this feed ({any_bus} are)"
    return f"{head} more IDs than the export lists ({export}): cross-feed folding or foreign IDs"


def main(root: Path) -> None:
    got = measure(root / EXPORT, root / MANIFEST, root, reference_day(root / REFRESH_LOG))
    block = got.model_dump(mode="json", exclude={"scope"})
    block["by_resource"] = {str(rid): c.model_dump() for rid, c in got.scope.items()}
    block["resources_in_scope"] = len(got.scope)
    block["expected_total"] = sum(c.reference_date for c in got.scope.values())
    print(json.dumps(block, indent=1))


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd())
