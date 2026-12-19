"""Choose France's dated NAP inputs from local, repaired GTFS archives."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from threading import Lock
from zipfile import BadZipFile

import duckdb
import pandas as pd

from aequitas.core import gtfs_calendar as calendar
from aequitas.france.constants import ALL_PT_ROUTE_TYPES
from aequitas.france.destinations import metropolitan, sha256
from aequitas.france.gtfs_repair import (
    FLEX_WINDOW_FIELDS,
    Audit,
    ScheduleFeed,
    catalogue_agency_url,
    scheduled_stop_times,
)
from aequitas.france.nap_harvest import MANIFEST_NAME

CATALOGUE_NAME = "nap_gtfs_catalog.json"
MODIFIED_COPIES = {"84305", "84306", "81943"}  # IDFM and TCL publisher copies
# Every route is carpool (repair audit ``carpool_routes``): no public transport left.
CARPOOL_ONLY_REASON = "carpool_routes_only"
GTFS_REQUIRED = {"routes.txt", "trips.txt", "stops.txt", "stop_times.txt"}
CALENDAR_TABLES = {"calendar.txt", "calendar_dates.txt"}
TIMETABLE_TABLES = GTFS_REQUIRED | CALENDAR_TABLES | {
    "frequencies.txt", "shapes.txt", "location_groups.txt", "location_group_stops.txt",
}
type AgencyRoutes = tuple[tuple[str, int, str, str], ...]
type StopPoints = tuple[tuple[float, float], ...]
type Geography = tuple[AgencyRoutes, StopPoints]


@dataclass(frozen=True)
class FeedSelection:
    paths: tuple[Path, ...]
    weekday: str | None = None
    records: dict[str, dict] = field(default_factory=dict)

    def require_weekday(self) -> str:
        if self.weekday is None:
            raise ValueError("No active French reference weekday in NAP feeds")
        return self.weekday

    def service_snapshot(self) -> dict:
        """The service date and admitted archive bytes shared by France builds."""
        return {
            "weekday": self.weekday,
            "feeds": {path.name: self.records[path.name]["sha256"] for path in self.paths},
        }

    @property
    def catalogue_provenance(self) -> dict[str, dict]:
        return {
            name: row
            for name, row in self.records.items()
            if row["catalogue_status"] != "available"
        }

    @property
    def repaired_feeds(self) -> set[str]:
        return {path.name for path in self.paths}


def keyed(frame: pd.DataFrame, key: str, name: str) -> pd.DataFrame:
    """Drop blank keys and exact repeats. Conflicting repeats make the feed unusable."""
    frame = frame.loc[frame[key].str.strip().ne("")].drop_duplicates()
    if frame[key].duplicated().any():
        raise ValueError(f"conflicting duplicate {key} in {name}")
    return frame


def services(feed: ScheduleFeed) -> pd.DataFrame:
    routes = feed.table("routes.txt").filter(
        items=["route_id", "route_type", "route_short_name", "route_long_name"]
    )
    routes = routes.loc[pd.to_numeric(routes.route_type, errors="coerce").isin(ALL_PT_ROUTE_TYPES)]
    trips = feed.table("trips.txt")[["trip_id", "route_id", "service_id"]]
    trips = keyed(trips, "trip_id", "trips.txt")
    return trips.merge(
        keyed(routes, "route_id", "routes.txt"), on="route_id", validate="many_to_one"
    )


def nap_catalogue(raw: Path) -> dict[str, dict]:
    catalog = json.loads((raw / CATALOGUE_NAME).read_text(encoding="utf-8"))
    return {str(entry["resource_id"]): entry for entry in catalog}


def _manifest_catalogue(path: Path) -> tuple[dict[str, dict], dict[str, dict]]:
    """The harvest manifest also carries NAP metadata in warehouse-only bundles."""
    manifest = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    entries = {
        str(row.get("resource_id") or Path(row["path"]).stem): row
        for row in manifest.get("feeds", [])
        if row.get("resource_id") or row.get("path")
    }
    catalogue = {
        resource: {
            "is_available": row.get("nap_is_available"),
            "updated": row.get("nap_updated"),
            "page_url": row.get("nap_page"),
            "url": row.get("source_url"),
        }
        for resource, row in entries.items()
        if row.get("status") != "orphan"
    }
    return catalogue, entries


def _normalized(value: str) -> str:
    return " ".join(value.casefold().split())


def _agency_routes(feed: ScheduleFeed, route_ids: pd.Series) -> AgencyRoutes | None:
    """Match public route identifiers within their agency, independent of ZIP IDs."""
    if "agency.txt" not in feed.members:
        return None
    agency = feed.table("agency.txt")
    if "agency_name" not in agency or agency.empty:
        return None
    routes = feed.table("routes.txt")
    routes = routes.loc[routes.route_id.isin(route_ids)]
    if routes.empty:
        return None
    if len(agency) == 1:
        names = pd.Series(agency.agency_name.iloc[0], index=routes.index)
    elif "agency_id" in agency and "agency_id" in routes and agency.agency_id.is_unique:
        names = routes.agency_id.map(agency.set_index("agency_id").agency_name).fillna("")
    else:
        return None
    names = names.map(_normalized)
    if names.eq("").any():
        return None
    empty = pd.Series("", index=routes.index)
    short = routes.get("route_short_name", empty).map(_normalized)
    long = routes.get("route_long_name", empty).map(_normalized)
    short = short.mask(short.eq("") & long.eq(""), routes.route_id.map(_normalized))
    return tuple(sorted(zip(names, pd.to_numeric(routes.route_type), short, long, strict=True)))


def _route_shapes(feed: ScheduleFeed) -> frozenset[StopPoints] | tuple[int, int] | None:
    """Compare polylines by geometry, independently of publisher shape IDs."""
    member = feed.members.get("shapes.txt")
    if member is None:
        return None
    try:
        shapes = feed.table("shapes.txt")
        columns = ["shape_pt_sequence", "shape_pt_lat", "shape_pt_lon"]
        shapes[columns] = shapes[columns].apply(pd.to_numeric, errors="raise")
        ordered = shapes.sort_values("shape_pt_sequence", kind="stable")
        return frozenset(
            tuple(points.round(5).itertuples(index=False, name=None))
            for _, points in ordered.groupby("shape_id")[["shape_pt_lat", "shape_pt_lon"]]
        ) or None
    except (ValueError, KeyError):
        info = feed.getinfo(member)
        return info.CRC, info.file_size


def _input_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


_selection_lock = Lock()


def select_nap_feeds(gtfs_dir: Path) -> FeedSelection:
    """Return the shared selection for this input snapshot and override configuration."""
    gtfs_dir = gtfs_dir.resolve()
    paths = tuple(sorted(gtfs_dir.glob("*.zip")))
    raw = gtfs_dir.parent
    inputs = (*paths, raw / CATALOGUE_NAME, raw / MANIFEST_NAME)
    stamps = tuple(_input_stamp(path) for path in inputs)
    with _selection_lock:
        return _select(paths, raw, stamps, os.environ.get("AEQUITAS_GTFS_REFERENCE_DATES"))


@lru_cache(maxsize=4)
def _select(
    paths: tuple[Path, ...], raw: Path, _stamps: tuple[tuple[int, ...] | None, ...],
    _overrides: str | None,
) -> FeedSelection:
    """Elect one weekday from current unique feeds, then admit local service on that day."""
    manifest = raw / MANIFEST_NAME
    has_catalogue = (raw / CATALOGUE_NAME).is_file()
    manifest_catalogue, prior = _manifest_catalogue(manifest)
    info = nap_catalogue(raw) if has_catalogue else manifest_catalogue

    def catalogue_status(resource: str) -> str:
        if resource not in info:
            return "missing"
        return "flagged_unavailable" if info[resource].get("is_available") is False else "available"

    records, dates, seen = {}, {}, {}
    scheduled_dates: dict[str, pd.Series] = {}
    identities: dict[Path, Geography] = {}
    candidates: list[Path] = []
    overrides = json.loads(_overrides) if _overrides is not None else {}
    if not isinstance(overrides, dict):
        raise ValueError("GTFS reference date overrides must be keyed by ZIP basename")
    for path in sorted(paths, key=lambda p: (catalogue_status(p.stem) != "available", p.name)):
        status = catalogue_status(path.stem)
        detail = info.get(path.stem, {})
        receipt = prior.get(path.stem, {})
        updated = detail.get("updated") or receipt.get("nap_updated")
        digest = sha256(path)
        row = records[path.name] = {
            "url": receipt.get("source_url") if receipt.get("sha256") in {None, digest} else None,
            "catalogue_url": detail.get("url"),
            "sha256": digest,
            "catalogue_status": status,
            "last_catalogue_update": updated,
            "reference_day_departures": None,
        }
        if row["url"] is None:
            row["url_reason"] = (
                "harvest_receipt_sha256_mismatch" if receipt.get("sha256") not in {None, digest}
                else "harvest_receipt_missing_download_url"
            )
        if detail.get("page_url"):
            row["page_url"] = detail["page_url"]
        if path.stem in MODIFIED_COPIES:
            row["reason"] = "modified_copy_of_publisher_timetable"
            continue
        repairs: Audit = {}
        try:
            with ScheduleFeed(path) as feed:
                members = feed.members
                if not members.keys() >= GTFS_REQUIRED:
                    row["reason"] = "incomplete_gtfs"
                    continue
                columns = feed.stop_time_columns()
                fixed = {"trip_id", "stop_id", "departure_time"} <= columns
                flex = {"trip_id", *FLEX_WINDOW_FIELDS} <= columns and (
                    "stop_id" in columns or (
                        "location_group_id" in columns
                        and {"location_groups.txt", "location_group_stops.txt"} <= members.keys()
                    )
                )
                if not (fixed or flex):
                    row["reason"] = "no_fixed_stop_departure_timetable"
                    continue
                tables = sorted(TIMETABLE_TABLES & members.keys())
                signature = tuple(
                    (name, feed.getinfo(members[name]).CRC, feed.getinfo(members[name]).file_size)
                    for name in tables
                )
                if signature in seen:
                    row["reason"] = "same_timetable_as_" + seen[signature]
                    continue
                if not CALENDAR_TABLES & members.keys():
                    row["reason"] = "missing_service_calendar"
                    continue
                feed.repair(repairs, agency_url=catalogue_agency_url(detail))
                trips = services(feed)
                if trips.empty and "carpool_routes" in repairs:
                    row["reason"] = CARPOOL_ONLY_REASON
                    row["repairs"] = repairs
                    continue
                stops = keyed(
                    feed.table("stops.txt")[["stop_lat", "stop_lon", "stop_id"]],
                    "stop_id",
                    "stops.txt",
                )
                coords = stops[["stop_lat", "stop_lon"]].set_axis(["lat", "lon"], axis=1)
                coords = coords.apply(pd.to_numeric, errors="coerce")
                coords = coords.loc[metropolitan(coords)].round(5).drop_duplicates()
                if coords.empty:
                    row["reason"] = "no_metropolitan_stops"
                    continue
                identity = _agency_routes(feed, trips.route_id)
                if identity is not None:
                    points = tuple(sorted(coords.itertuples(index=False, name=None)))
                    identities[path] = identity, points
                counts = calendar.eligible_trip_counts(feed, trips, country="france")
                if FLEX_WINDOW_FIELDS & columns:
                    if fixed:
                        with scheduled_stop_times(feed) as store:
                            timed = store.db.execute("""
                                SELECT DISTINCT trip_id FROM stop_times
                                WHERE stop_id <> '' AND sec IS NOT NULL
                            """).fetchnumpy()["trip_id"]
                        scheduled_dates[path.name] = calendar.eligible_trip_counts(
                            feed, trips.loc[trips["trip_id"].isin(timed)], country="france",
                        )
                    else:
                        scheduled_dates[path.name] = pd.Series(dtype="int64")
                pinned = calendar.reference_date_overrides(path.name, overrides.get(path.name, {}))
                if "weekday" in pinned:
                    counts = counts.loc[counts.index == pd.Timestamp(pinned["weekday"])]
                dates[path.name] = counts
                seen[signature] = path.name
                candidates.append(path)
        except (BadZipFile, ValueError, KeyError, duckdb.BinderException) as exc:
            row["reason"] = f"invalid_gtfs: {exc}"
        if repairs:
            row["repairs"] = repairs

    current = [
        dates[p.name] for p in candidates if records[p.name]["catalogue_status"] == "available"
    ]
    weekday = calendar.choose_national_reference_dates(current)["weekday"]
    if weekday is None:
        weekday = calendar.choose_national_reference_dates(dates.values())["weekday"]
    included: list[Path] = []
    owners: dict[Geography, list[Path]] = {}
    shapes = {}

    def route_shapes(path: Path) -> frozenset[StopPoints] | tuple[int, int] | None:
        if path not in shapes:
            with ScheduleFeed(path) as feed:
                shapes[path] = _route_shapes(feed)
        return shapes[path]

    for path in candidates:
        name = path.name
        row = records[name]
        if weekday is None:
            row["reason"] = "no_shared_reference_weekday"
            continue
        day = pd.Timestamp(weekday)
        active = int(dates[name].get(day, 0))
        if not active:
            row["reference_day_departures"] = 0
            row["reason"] = "inactive_on_shared_reference_weekday"
            continue
        row["reference_day_departures"] = int(scheduled_dates.get(name, dates[name]).get(day, 0))
        identity = identities.get(path)
        if identity is not None:
            matches = owners.setdefault(identity, [])
            if row["catalogue_status"] != "available":
                owner = next((p for p in matches if route_shapes(p) == route_shapes(path)), None)
                if owner is not None:
                    row["reason"] = "same_agency_routes_and_geography_as_" + owner.name
                    continue
            matches.append(path)
        included.append(path)
    return FeedSelection(tuple(included), weekday, records)
