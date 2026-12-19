"""Independent A7 reference-weekday runs, commercial mileage and operating costs."""

from __future__ import annotations

import shutil
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zipfile import ZipFile

import numpy as np
import pandas as pd

from aequitas.verify.france.a7_geometry import PROJECT, Shape, _legs, trace_km
from aequitas.verify.france.carpool import carpool_routes_in_archive

if TYPE_CHECKING:
    import duckdb


@dataclass
class PatternSource:
    db: duckdb.DuckDBPyConnection
    measured: bool = False


_SOURCE: ContextVar[PatternSource | None] = ContextVar("a7_source", default=None)
DISTANCE_SOURCE = "(docs/guidelines/gotchas.md, GTFS route length)."
# DuckDB's ordered lists can retain the whole input in memory. Keep trips
# intact while limiting how many stop-time rows each ordered aggregate sees.
TRIP_BATCH_CALLS = 200_000


@contextmanager
def pattern_source(db: duckdb.DuckDBPyConnection) -> Iterator[None]:
    """Bind Method A's own temporary inputs during its policy calculation."""
    token = _SOURCE.set(PatternSource(db))
    try:
        yield
    finally:
        _SOURCE.reset(token)


def initialize(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("""
        CREATE TEMP TABLE a7_trip_geometry (
            feed VARCHAR, trip_id VARCHAR, route_id VARCHAR, route_type INTEGER,
            agency_id VARCHAR, short_name VARCHAR, long_name VARCHAR, description VARCHAR,
            stops VARCHAR[], pickup BOOLEAN[], distances DOUBLE[],
            arrivals BIGINT[], departures BIGINT[],
            sequences_valid BOOLEAN, shape_id VARCHAR
        );
        CREATE TEMP TABLE a7_runs (
            mode VARCHAR, feed VARCHAR, trip_id VARCHAR, is_bus BOOLEAN,
            signature VARCHAR, start_seconds BIGINT
        );
        CREATE TEMP TABLE a7_stops (feed VARCHAR, stop_id VARCHAR, lat DOUBLE, lon DOUBLE);
        CREATE TEMP TABLE a7_shapes (
            feed VARCHAR, shape_id VARCHAR, lat DOUBLE[], lon DOUBLE[],
            sequence DOUBLE[], distances DOUBLE[]
        );
    """)


def retain_feed(db: duckdb.DuckDBPyConnection, path: Path, scratch: Path) -> None:
    """Retain the fixed calls and geometry before releasing the feed's raw tables."""
    batches = db.execute(
        """
        WITH sizes AS (
            SELECT r.trip_id, count(*) AS calls
            FROM area_stop_rows r
            SEMI JOIN area_trip_dates d ON d.trip_id = r.trip_id AND d.weekday
            GROUP BY r.trip_id HAVING count(*) > 1
        ), buckets AS (
            SELECT trip_id, (sum(calls) OVER (ORDER BY trip_id) - calls) // ? AS batch
            FROM sizes
        )
        SELECT min(trip_id), max(trip_id) FROM buckets GROUP BY batch ORDER BY batch
        """,
        [TRIP_BATCH_CALLS],
    ).fetchall()
    geometry = Path(__file__).with_name("a7_trip_geometry.sql").read_text(encoding="utf-8")
    for first_trip, last_trip in batches:
        db.execute(geometry, [first_trip, last_trip])
    db.execute(Path(__file__).with_name("a7_feed.sql").read_text(encoding="utf-8"))
    from aequitas.verify.france.area import _members
    from aequitas.verify.second import _feed_csv

    csv_path = scratch / "shapes.txt"
    with ZipFile(path) as archive:
        member = _members(archive).get("shapes.txt")
        if member is None:
            return
        with archive.open(member) as source, csv_path.open("wb") as target:
            shutil.copyfileobj(source, target)
    # Malformed geometry triggers the stop-sequence fallback. It must not
    # discard usable calendar and stop observations for the publisher.
    import duckdb

    try:
        relation = _feed_csv(db, csv_path, france=True)
        required = {"shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"}
        if not required <= set(relation.columns):
            return
        distances = (
            "try_cast(shape_dist_traveled AS DOUBLE)"
            if "shape_dist_traveled" in relation.columns
            else "NULL::DOUBLE"
        )
        db.execute(f"""
            INSERT INTO a7_shapes
            WITH points AS (
                SELECT shape_id, try_cast(shape_pt_lat AS DOUBLE) AS lat,
                       try_cast(shape_pt_lon AS DOUBLE) AS lon,
                       try_cast(shape_pt_sequence AS DOUBLE) AS sequence, {distances} AS published
                FROM ({relation.sql_query()}) s
                SEMI JOIN a7_trip_geometry g ON g.feed = getvariable('area_feed')
                                           AND g.shape_id = s.shape_id
            )
            SELECT getvariable('area_feed'), shape_id,
                   list(lat ORDER BY sequence), list(lon ORDER BY sequence),
                   list(sequence ORDER BY sequence), list(published ORDER BY sequence)
            FROM points GROUP BY shape_id
        """)
    except duckdb.InvalidInputException:
        # The statement is atomic. A failed CSV read contributes no trace.
        return


def finish_retention(db: duckdb.DuckDBPyConnection) -> None:
    db.execute(Path(__file__).with_name("a7_patterns.sql").read_text(encoding="utf-8"))


def _catchments(db: duckdb.DuckDBPyConnection) -> None:
    points = db.execute("""
        SELECT DISTINCT lat, lon FROM a7_stops
        WHERE lat BETWEEN 41.30 AND 51.20 AND lon BETWEEN -5.20 AND 9.70
    """).df()
    points["x"], points["y"] = PROJECT.transform(points["lon"].to_numpy(), points["lat"].to_numpy())
    db.register("a7_points", points)
    try:
        db.execute("""
            CREATE OR REPLACE TEMP TABLE a7_stop_iris AS
            WITH stop_cells AS (
                SELECT feed, stop_id, x, y, floor(x / 400)::INTEGER AS col,
                       floor(y / 400)::INTEGER AS row
                FROM a7_stops JOIN a7_points USING (lat, lon)
            )
            SELECT feed, stop_id, iris_code
            FROM stop_cells s JOIN area_origin_cells a USING (col, row)
            WHERE (a.x - s.x)^2 + (a.y - s.y)^2 <= 160000;

            CREATE OR REPLACE TEMP TABLE a7_pattern_calls AS
            WITH patterns AS (
                SELECT DISTINCT mode, pattern, feed, stops, pickup, weekday_runs
                FROM a7_patterns
            ), calls AS (
                SELECT mode, pattern, feed, weekday_runs,
                       unnest(stops) AS stop_id, unnest(pickup) AS pickup,
                       generate_subscripts(stops, 1) < len(stops) AS onward
                FROM patterns
            )
            SELECT mode, pattern, iris_code, weekday_runs, count(*) AS boardable_stops
            FROM calls JOIN a7_stop_iris USING (feed, stop_id)
            WHERE pickup AND onward GROUP BY ALL
        """)
    finally:
        db.unregister("a7_points")


def _feed_distances(db: duckdb.DuckDBPyConnection, feed: str) -> list[tuple]:
    stops = {
        key: (lat, lon)
        for key, lat, lon in db.execute(
            "SELECT stop_id, lat, lon FROM a7_stops WHERE feed = ?",
            [feed],
        ).fetchall()
    }
    shapes = {
        key: fields
        for key, *fields in db.execute(
            "SELECT shape_id, lat, lon, sequence, distances FROM a7_shapes WHERE feed = ?",
            [feed],
        ).fetchall()
    }

    @lru_cache(maxsize=256)
    def shape_for(shape_id: str | None) -> Shape | None:
        fields = shapes.get(shape_id)
        return Shape.from_rows(*fields) if fields is not None else None

    @lru_cache(maxsize=4096)
    def geometry(stop_ids: tuple, shape_id: str | None, distances: tuple, valid: bool) -> tuple:
        if not valid or any(stop not in stops for stop in stop_ids):
            return None, None
        coords = np.array([stops[stop] for stop in stop_ids])
        direct = _legs(coords)
        shape = shape_for(shape_id)
        trace = shape.trace(coords, np.array(distances, dtype=float), direct) if shape else None
        return direct, trace

    rows = db.execute(
        """
        SELECT mode, pattern, route_id, route_type, agency_id, short_name, description,
               stops, shape_id, distances, sequences_valid, arrivals, departures, runs
        FROM a7_patterns WHERE feed = ? ORDER BY mode, pattern
    """,
        [feed],
    ).fetchall()
    values = []
    for (
        mode,
        pattern,
        route,
        route_type,
        agency,
        short,
        desc,
        stop_ids,
        shape_id,
        distances,
        valid,
        arrivals,
        departures,
        runs,
    ) in rows:
        direct, trace = geometry(tuple(stop_ids), shape_id, tuple(distances), valid)
        km = (
            None
            if trace is None
            else trace_km(
                trace,
                np.array(arrivals, dtype=float),
                np.array(departures, dtype=float),
                direct,
                route_type,
            )
        )
        if km is None and direct is not None:
            km = float(direct.sum()) or None
        values.append((mode, pattern, feed, route, route_type, agency, short, desc, km, runs))
    return values


def _measure(db: duckdb.DuckDBPyConnection) -> None:
    _catchments(db)
    feeds = db.execute("SELECT DISTINCT feed FROM a7_patterns ORDER BY feed").fetchall()
    records = [row for (feed,) in feeds for row in _feed_distances(db, feed)]
    distances = pd.DataFrame.from_records(
        records,
        columns=[
            "mode",
            "pattern",
            "feed",
            "route_id",
            "route_type",
            "agency_id",
            "short_name",
            "description",
            "km",
            "runs",
        ],
    ).astype({"km": float, "pattern": "int64", "runs": "int64", "route_type": "int64"})
    db.register("a7_variant_measurements", distances)
    try:
        db.execute("""
            CREATE OR REPLACE TEMP TABLE a7_pattern_km AS
            SELECT mode, pattern, feed, route_id, route_type, agency_id, short_name, description,
                   CASE WHEN count(km) = count(*) THEN sum(km * runs) / sum(runs) END AS km,
                   sum(runs) FILTER (WHERE km IS NULL) AS untraced_runs
            FROM a7_variant_measurements GROUP BY ALL
        """)
    finally:
        db.unregister("a7_variant_measurements")


BHNS_LABELS = {"bhns", "bus à haut niveau de service", "busway"}
TRAM_TYPES = {0, 900, 901, 902, 903, 906}
METRO_TYPES = {1, 401, 402}


def _is_bus_type(route_type: int) -> bool:
    return route_type in {3, 11} or 700 <= route_type <= 799


def _is_bhns(
    feed: str, route_id: str, agency: str | None, description: str | None, p: dict[str, Any],
) -> bool:
    # france.yaml bhns_census (Cerema national BHNS census) and reviewed agency lists.
    stem = feed.removesuffix(".zip")
    classification = p["opex_network_classification"].get(stem, {})
    named_agency = bool(agency) and agency == classification.get("agency_id")
    return (
        (description or "").strip().casefold() in BHNS_LABELS
        or (named_agency and route_id in classification.get("bhns_route_ids", ()))
        or route_id in p.get("bhns_census", {}).get("routes", {}).get(stem, ())
    )


def _cost_class(
    feed: str,
    route_id: str,
    route_type: int,
    agency: str | None,
    short_name: str | None,
    description: str | None,
    p: dict[str, Any],
) -> tuple[str, str]:
    # france.yaml:227 reviewed agency and line lists plus the Cerema BHNS census.
    # Descriptions are raw NAP fields. The census match is incomplete
    # (bhns_unmatched.csv), so a bus outside it is not proven standard.
    classification = p["opex_network_classification"].get(feed.removesuffix(".zip"), {})
    named_agency = bool(agency) and agency == classification.get("agency_id")
    network = classification.get("network_type", "unknown") if named_agency else "unknown"
    if _is_bus_type(route_type):
        if _is_bhns(feed, route_id, agency, description, p):
            return "bhns", "with_tcsp"
        label = (description or "").strip().casefold()
        if label in {"bus standard", "autobus standard"} or (
            named_agency and short_name in classification.get("standard_bus_short_names", ())
        ):
            return "bus", network
        return "unclassified bus", network
    if route_type in TRAM_TYPES:
        return "tram", "with_tcsp"
    if route_type in METRO_TYPES:
        return "metro", "with_tcsp"
    return f"GTFS route type {route_type}", network


def _rates(
    cost_mode: str,
    network: str,
    p: dict[str, Any],
) -> tuple[tuple[float, float] | None, str | None]:
    # france.yaml:177 (Cerema p. 127), :197–215 (DGITM 0% real trend),
    # :400–434 (INSEE CPI and €2022 convention).
    bounds = p["opex_mode_bounds"].get(cost_mode)
    if bounds is None:
        return None, f"No Cerema operating-cost rate for {cost_mode} (france.yaml:177,227)."
    trend = p["opex_tcsp_growth" if network == "with_tcsp" else "opex_growth"]
    if trend != 0:
        return None, "A nonconstant DGITM rate needs an assessment year (france.yaml:197–215)."
    base = p["bases"]["opex_mode_bounds"]
    price_year = p["price_year"]
    if base == price_year:
        return (bounds[0], bounds[1]), None
    base_index, target_index = (p["indices"].get(year) for year in (base, price_year))
    if any(
        level is None or not isfinite(level) or level <= 0 for level in (base_index, target_index)
    ):
        return None, f"Missing INSEE CPI for {base} or {price_year} (france.yaml:400–434)."
    return (bounds[0] * target_index / base_index, bounds[1] * target_index / base_index), None


def price_gap(
    mode: str,
    gaps: pd.Series,
    incomplete: bool,
    p: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]] | None:
    """Allocate local deficits across boardable calls and price the traced subset."""
    source = _SOURCE.get()
    if source is None:
        return None
    db = source.db
    if not source.measured:
        if not db.execute("""
            SELECT 1 FROM duckdb_tables() WHERE temporary AND table_name = 'a7_patterns'
        """).fetchone():
            return None
        _measure(db)
        source.measured = True

    deficits = gaps[gaps.gt(0)].rename("gap").rename_axis("iris_code").reset_index()
    db.register("a7_deficits", deficits)
    try:
        (no_boarding,) = db.execute(
            """
            SELECT count(*) FROM a7_deficits d ANTI JOIN a7_pattern_calls c
              ON d.iris_code = c.iris_code AND c.mode = ?
        """,
            [mode],
        ).fetchone()
        runs = db.execute(
            """
            WITH scheduled AS (
                SELECT pattern, gap, boardable_stops, weekday_runs * boardable_stops AS calls,
                       sum(weekday_runs * boardable_stops) OVER iris AS local_calls
                FROM a7_pattern_calls JOIN a7_deficits USING (iris_code) WHERE mode = ?
                WINDOW iris AS (PARTITION BY iris_code)
            ), needed AS (
                SELECT pattern, ceil(max(gap * calls / local_calls / boardable_stops)) AS runs
                FROM scheduled GROUP BY pattern
            )
            SELECT feed, route_id, route_type, agency_id, short_name, description, km, needed.runs
            FROM needed JOIN a7_pattern_km USING (pattern) WHERE mode = ?
            ORDER BY pattern
        """,
            [mode, mode],
        ).fetchall()
    finally:
        db.unregister("a7_deficits")

    gaps_in_coverage = []
    if incomplete:
        gaps_in_coverage.append("Some IRIS have unknown weekday service or population.")
    if no_boarding:
        gaps_in_coverage.append(
            f"{no_boarding} IRIS with positive gaps have no boardable onward reference-weekday "
            "calls within 400 m of their origins (a7_feed.sql, area.sql)."
        )
    priced = defaultdict(lambda: [0.0, 0.0, 0.0])
    traced = defaultdict(float)
    untraced: Counter[str] = Counter()
    missing_rates = {}
    for feed, route, route_type, agency, short, desc, km, added_runs in runs:
        cost_mode, network = _cost_class(feed, route, route_type, agency, short, desc, p)
        if km is None:
            untraced[cost_mode] += 1
            continue
        trace = km * added_runs
        traced[cost_mode] += trace
        rates, reason = _rates(cost_mode, network, p)
        if rates is None:
            missing_rates[cost_mode] = reason
        else:
            priced[cost_mode][0] += trace
            priced[cost_mode][1] += trace * rates[0]
            priced[cost_mode][2] += trace * rates[1]
    if untraced:
        gaps_in_coverage.append(
            f"{untraced.total()} required patterns lack complete shape or stop-sequence km "
            f"{DISTANCE_SOURCE}"
        )
    rate_reasons = sorted(set(missing_rates.values()))
    full_reason = " ".join([*gaps_in_coverage, *rate_reasons])
    covered_reason = " ".join(
        [
            "No required pattern has both complete commercial km and an applicable Cerema rate.",
            *gaps_in_coverage,
            *rate_reasons,
        ]
    )
    mode_split = {}
    for key in sorted(traced.keys() | untraced.keys()):
        distance_reason = f"No required {key} pattern has complete km {DISTANCE_SOURCE}"
        km, low, high = priced.get(key, (None, None, None))
        component = {
            "traced_vehicle_km": traced.get(key),
            "covered_vehicle_km": km,
            "covered_opex_low_eur": low,
            "covered_opex_high_eur": high,
        }
        unavailable = {
            field: missing_rates.get(key, distance_reason)
            for field, value in component.items()
            if value is None
        }
        mode_split[key] = {**component, "unavailable": unavailable}
    values: dict[str, Any] = {
        "additional_vehicle_km": sum(traced.values()) if traced and not gaps_in_coverage else None,
        "covered_additional_vehicle_km": sum(item[0] for item in priced.values())
        if priced
        else None,
        "costs_by_mode": mode_split,
    }
    reasons = {}
    for index, case in enumerate(("low", "high"), start=1):
        field = f"opex_{case}_eur"
        covered_field = f"covered_{field}"
        subtotal = sum(item[index] for item in priced.values()) if priced else None
        values[field] = None if full_reason else subtotal
        values[covered_field] = subtotal
        reasons[field] = full_reason or covered_reason
        reasons[covered_field] = covered_reason
    reasons["additional_vehicle_km"] = " ".join(gaps_in_coverage) or covered_reason
    reasons["covered_additional_vehicle_km"] = covered_reason
    return values, reasons


# --------------------------------------------------------------------------- UTPF calibration km

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _gtfs_table(z: ZipFile, name: str) -> pd.DataFrame | None:
    member = next((n for n in z.namelist() if n.rsplit("/", 1)[-1] == name), None)
    if member is None:
        return None
    with z.open(member) as f:
        frame = pd.read_csv(f, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    frame.columns = [c.strip() for c in frame.columns]
    return frame


def _gtfs_seconds(text: pd.Series) -> pd.Series:
    """Seconds after midnight; NaN for a blank or malformed GTFS time."""
    parts = text.str.extract(r"^\s*(\d+):(\d{2}):(\d{2})\s*$").apply(
        pd.to_numeric, errors="coerce"
    )
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def _gtfs_date(text: str) -> date:
    return datetime.strptime(text.strip(), "%Y%m%d").date()


def _polyline_km(lat: np.ndarray, lon: np.ndarray) -> float:
    x, y = PROJECT.transform(lon, lat)
    return float(np.hypot(np.diff(x), np.diff(y)).sum() / 1000)


def _service_days(
    z: ZipFile, window: tuple[date, date],
) -> tuple[dict[str, int], dict[str, list[date]]]:
    """Active days per service_id inside ``window``, and the dates each service declares.

    Declared dates are the start and end dates of calendar.txt rows with at least
    one active weekday, and added calendar_dates. A row with no active weekday and
    a removed date declare no service.
    """
    start, end = window
    active: dict[str, set[date]] = defaultdict(set)
    declared: dict[str, list[date]] = defaultdict(list)
    calendar = _gtfs_table(z, "calendar.txt")
    for row in [] if calendar is None else calendar.to_dict("records"):
        lo, hi = _gtfs_date(row["start_date"]), _gtfs_date(row["end_date"])
        runs = {i for i, day in enumerate(WEEKDAYS) if row[day].strip() == "1"}
        if runs:
            declared[row["service_id"]] += [lo, hi]
        day = max(lo, start)
        while day <= min(hi, end):
            if day.weekday() in runs:
                active[row["service_id"]].add(day)
            day += timedelta(days=1)
    exceptions = _gtfs_table(z, "calendar_dates.txt")
    for row in [] if exceptions is None else exceptions.to_dict("records"):
        day = _gtfs_date(row["date"])
        added = row["exception_type"].strip() == "1"
        if added:
            declared[row["service_id"]].append(day)
        if not start <= day <= end:
            continue
        if added:
            active[row["service_id"]].add(day)
        else:
            active[row["service_id"]].discard(day)
    return {sid: len(days) for sid, days in active.items()}, declared


def _trip_runs(z: ZipFile, trip_ids: pd.Index) -> pd.Series:
    """Daily runs per trip: 1, or the headway count from frequencies.txt.

    GTFS requires a positive headway_secs; any other value, a blank or malformed
    time, or a window that does not end after it starts leaves the trip's runs NaN.
    """
    runs = pd.Series(1.0, index=trip_ids)
    freq = _gtfs_table(z, "frequencies.txt")
    if freq is not None and len(freq):
        span = _gtfs_seconds(freq["end_time"]) - _gtfs_seconds(freq["start_time"])
        headway = pd.to_numeric(freq["headway_secs"], errors="coerce")
        counts = np.ceil(span.where(span > 0) / headway.where(headway > 0))
        # One invalid headway voids the trip's whole count, not just its own window.
        by_trip = counts.fillna(np.inf).groupby(freq["trip_id"]).sum().replace(np.inf, np.nan)
        shared = runs.index.intersection(by_trip.index)
        runs.loc[shared] = by_trip.loc[shared]
    return runs


def _legs_by(frame: pd.DataFrame, key: str, lat: str, lon: str) -> dict[str, float]:
    """Polyline km per key; NaN when fewer than two points, or any point has a missing,
    blank or malformed coordinate or sequence number."""
    frame = frame.assign(
        **{col: pd.to_numeric(frame[col], errors="coerce") for col in (lat, lon, "seq")}
    )
    return {
        k: _polyline_km(g[lat].to_numpy(), g[lon].to_numpy())
        if len(g) > 1 and not g[[lat, lon, "seq"]].isna().any().any() else np.nan
        for k, g in frame.sort_values([key, "seq"]).groupby(key, sort=False)
    }


def _feed_bus_km(path: Path, window: tuple[date, date]) -> tuple[float, str | None]:
    """Scheduled bus km in ``window`` for one feed, and a null reason if it is incomplete.

    A trip's km is its shape length in Lambert-93, else its straight stop-to-stop
    legs. GTFS lists revenue trips only, so this is commercial km with no deadhead.
    Coverage is judged per bus service: the feed covers ``window`` only if every
    service of its bus trips declares dates from its start to its end. A feed
    without routes.txt, trips.txt or stop_times.txt cannot be traced, so it nulls the
    total. A trip with no stop_times row is dropped first: it is not a scheduled run.
    """
    from aequitas.verify.france import null_reasons

    start, end = window
    with ZipFile(path) as z:
        days, declared = _service_days(z, window)
        routes, trips = _gtfs_table(z, "routes.txt"), _gtfs_table(z, "trips.txt")
        if routes is None or trips is None:
            return 0.0, null_reasons.UTPF_GTFS_UNTRACED
        bus = set(routes.loc[routes["route_type"].astype(int).map(_is_bus_type), "route_id"])
        bus -= carpool_routes_in_archive(z)
        trips = trips[trips["route_id"].isin(bus)]
        spans = [declared.get(sid, ()) for sid in trips["service_id"].unique()]
        covered = bool(spans) and all(
            bool(dates) and min(dates) <= start and max(dates) >= end for dates in spans
        )
        window_reason = None if covered else null_reasons.UTPF_GTFS_WINDOW
        trips = trips.assign(days=trips["service_id"].map(days).fillna(0).astype(int))
        trips = trips[trips["days"] > 0].set_index("trip_id")
        # A trip with no stop_times row is not a scheduled run: no run, no km, no untraced
        # share (ruling 2026-12-12). Read from the raw file, before any shape lookup.
        times = _gtfs_table(z, "stop_times.txt")
        if times is None or "trip_id" not in times.columns:
            return 0.0, null_reasons.UTPF_GTFS_UNTRACED
        trips = trips[trips.index.isin(set(times["trip_id"]))]
        if trips.empty:
            return 0.0, window_reason
        km = pd.Series(np.nan, index=trips.index)
        shaped = pd.Series(False, index=trips.index)
        shapes = _gtfs_table(z, "shapes.txt")
        if shapes is not None and "shape_id" in trips.columns:
            shapes = shapes.assign(seq=shapes["shape_pt_sequence"])
            shape_km = _legs_by(shapes, "shape_id", "shape_pt_lat", "shape_pt_lon")
            km = trips["shape_id"].map(shape_km).astype(float)
            # A listed but unusable shape stays NaN: straight stop legs would be shorter.
            shaped = trips["shape_id"].isin(shape_km.keys())
        missing = km.index[km.isna() & ~shaped]
        if len(missing):
            stops = _gtfs_table(z, "stops.txt")
            leg_km: dict[str, float] = {}
            # GTFS-Flex stop_times name zones, not stops: no leg, so the trip is untraced.
            if stops is not None and times is not None and "stop_id" in times.columns:
                times = times[times["trip_id"].isin(set(missing))].merge(
                    stops[["stop_id", "stop_lat", "stop_lon"]], on="stop_id", how="left"
                )
                times = times.assign(seq=times["stop_sequence"])
                leg_km = _legs_by(times, "trip_id", "stop_lat", "stop_lon")
            km.loc[missing] = [leg_km.get(t, np.nan) for t in missing]
        vehicle_km = km * trips["days"] * _trip_runs(z, trips.index)
    if vehicle_km.isna().any():
        return 0.0, null_reasons.UTPF_GTFS_UNTRACED
    return float(vehicle_km.sum()), window_reason


def annual_scheduled_bus_km(
    feeds: Sequence[Path], window: tuple[date, date],
) -> tuple[float | None, str | None]:
    """Scheduled commercial bus km over ``window`` from raw GTFS, or None with a reason."""
    from aequitas.verify.france import null_reasons

    if not feeds:
        return None, null_reasons.UTPF_GTFS_UNMAPPED
    total, reasons = 0.0, set()
    for feed in feeds:
        km, reason = _feed_bus_km(feed, window)
        total += km
        reasons.add(reason)
    # An untraced trip outranks a zero total: the zero may be the missing trip itself.
    if null_reasons.UTPF_GTFS_UNTRACED in reasons:
        return None, null_reasons.UTPF_GTFS_UNTRACED
    if total <= 0:
        return None, null_reasons.UTPF_GTFS_NO_BUS
    if null_reasons.UTPF_GTFS_WINDOW in reasons:
        return None, null_reasons.UTPF_GTFS_WINDOW
    return total, None
