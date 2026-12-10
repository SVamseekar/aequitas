"""France B national_stop_count: expected bus stop IDs per NAP resource from the PAN export.

Reads raw inputs only: the PAN stop export (transport.data.gouv.fr resource 81333), the
2026-12-02 harvest manifest and its GTFS zips. Never reads the warehouse or the pack.

Grade C (derived). The stop IDs and their coordinates come from the export's own rows. The
harvest GTFS is used for two things the export does not carry: choosing the scope (feeds
whose boarding stop-ID set is identical to the export's) and the bus and date filter
(served by a bus trip running on the reference date).

Rerun: ``uv run python -m aequitas.verify.france.pan_stops [repo root]``; it prints the
``measurement`` block of data/raw/france/verify/pan_stops/SOURCE.json.
"""

import csv
import io
import json
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path

import duckdb
from loguru import logger
from pydantic import BaseModel, Field, model_validator

from aequitas.verify.france.carpool import carpool_routes_in_archive

# GTFS route_type 3 bus and 11 trolleybus; 700-799 are the extended bus types
# (https://developers.google.com/transit/gtfs/reference/extended-route-types).
BUS_ROUTE_TYPES = frozenset({3, 11, *range(700, 800)})
# Mainland and Corsica, WGS84 (west, south, east, north): the pack's metropolitan frame.
METRO_BBOX = (-5.20, 41.30, 9.70, 51.20)
# Harvest date of nap_gtfs_manifest.json, a Wednesday: the bus weekday reference date.
REFERENCE_DATE = "20261202"
WEEKDAY = "wednesday"

EXPORT = Path("data/raw/france/verify/pan_stops/gtfs_stops_france_export_2026-01-13.csv")
MANIFEST = Path("data/raw/france/nap_gtfs_manifest.json")

type Coords = tuple[float | None, float | None]


class StopExpectation(BaseModel, extra="forbid", frozen=True):
    """Counts of one resource's export boarding IDs inside METRO_BBOX (export coordinates)."""

    export: int = Field(ge=0)  # all of them: the export's own rows, no GTFS
    bus_any_service: int = Field(ge=0)  # of those, on any bus trip of the harvest feed
    reference_date: int = Field(ge=0)  # of those, on a bus trip running on REFERENCE_DATE

    @model_validator(mode="after")
    def nested(self) -> "StopExpectation":
        if not self.reference_date <= self.bus_any_service <= self.export:
            raise ValueError("expected reference_date <= bus_any_service <= export")
        return self


class Measurement(BaseModel, extra="forbid"):
    export_resources: int
    in_both: int
    identical_id_sets: int
    scope: dict[int, StopExpectation]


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


def active_services(zf: zipfile.ZipFile, date: str = REFERENCE_DATE) -> set[str]:
    """Service IDs running on ``date`` (calendar.txt weekday range, then calendar_dates)."""
    on = {
        c["service_id"]
        for c in _rows(zf, "calendar.txt")
        if c.get("start_date", "") <= date <= c.get("end_date", "") and c.get(WEEKDAY) == "1"
    }
    for d in _rows(zf, "calendar_dates.txt"):
        if d.get("date") != date:
            continue
        if d.get("exception_type") == "1":
            on.add(d.get("service_id", ""))
        elif d.get("exception_type") == "2":
            on.discard(d.get("service_id", ""))
    return on


def _bus_route(route_type: str) -> bool:
    return route_type.lstrip("-").isdigit() and int(route_type) in BUS_ROUTE_TYPES


def measure_feed(zf: zipfile.ZipFile, export_stops: dict[str, Coords]) -> StopExpectation | None:
    """Counts for one feed, or None when its boarding stop IDs differ from the export's."""
    board = {
        s["stop_id"]
        for s in _rows(zf, "stops.txt")
        if s.get("stop_id") and (s.get("location_type") or "0") == "0"
    }
    if board != export_stops.keys():
        return None
    routes = {
        r["route_id"] for r in _rows(zf, "routes.txt") if _bus_route(r.get("route_type", ""))
    } - carpool_routes_in_archive(zf)
    active = active_services(zf)
    bus_trips: dict[str, bool] = {
        t["trip_id"]: t.get("service_id", "") in active
        for t in _rows(zf, "trips.txt")
        if t.get("route_id") in routes
    }
    any_service: set[str] = set()
    on_date: set[str] = set()
    for st in _rows(zf, "stop_times.txt"):
        runs = bus_trips.get(st.get("trip_id", ""))
        if runs is None or not st.get("stop_id"):
            continue
        any_service.add(st["stop_id"])
        if runs:
            on_date.add(st["stop_id"])
    metro = {sid for sid, (lat, lon) in export_stops.items() if in_metro(lat, lon)}
    return StopExpectation(
        export=len(metro),
        bus_any_service=len(metro & any_service),
        reference_date=len(metro & on_date),
    )


def measure(export_csv: Path, manifest: Path, root: Path) -> Measurement:
    """Scope = harvest feeds with the export's exact ID set and reference-date bus stops."""
    export = read_export(export_csv)
    feeds = {
        str(f["resource_id"]): root / f["path"]
        for f in json.loads(manifest.read_text(encoding="utf-8"))["feeds"]
        if f.get("path") and (root / f["path"]).exists()
    }
    in_both = sorted(export.keys() & feeds.keys(), key=int)
    identical = 0
    scope: dict[int, StopExpectation] = {}
    for rid in in_both:
        try:
            with zipfile.ZipFile(feeds[rid]) as zf:
                counts = measure_feed(zf, export[rid])
        except (zipfile.BadZipFile, KeyError) as exc:
            logger.warning("resource {} unreadable: {}", rid, type(exc).__name__)
            continue
        if counts is None:
            continue
        identical += 1
        if counts.reference_date:
            scope[int(rid)] = counts
    return Measurement(
        export_resources=len(export), in_both=len(in_both), identical_id_sets=identical,
        scope=scope,
    )


def classify(resource: int, expected: StopExpectation, warehouse: int) -> str | None:
    """Name the rule behind a per-resource difference; None when the counts agree."""
    ref, any_bus, export = expected.reference_date, expected.bus_any_service, expected.export
    head = f"{resource} warehouse {warehouse} vs {ref}:"
    if warehouse == ref:
        return None
    if warehouse == 0:
        return f"{head} missing, although the feed runs bus service on {REFERENCE_DATE}"
    if warehouse < ref:
        return (
            f"{head} below the count under the same date rule (the feed runs on "
            f"{REFERENCE_DATE}), so {ref - warehouse} served IDs are absent"
        )
    if warehouse <= any_bus:
        return (
            f"{head} date rule differs: IDs served by bus only on dates other than "
            f"{REFERENCE_DATE}"
        )
    if warehouse <= export:
        return f"{head} counts export IDs not served by bus in this feed ({any_bus} are)"
    return f"{head} more IDs than the export lists ({export}): cross-feed folding or foreign IDs"


def main(root: Path) -> None:
    got = measure(root / EXPORT, root / MANIFEST, root)
    block = got.model_dump(mode="json")
    block["by_resource"] = block.pop("scope")
    block["resources_in_scope"] = len(got.scope)
    block["expected_total"] = sum(c.reference_date for c in got.scope.values())
    print(json.dumps(block, indent=1))


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd())
