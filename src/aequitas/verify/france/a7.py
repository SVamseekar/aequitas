"""Independent A7 reference-weekday runs, commercial mileage and operating costs."""

from __future__ import annotations

import shutil
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zipfile import ZipFile

import numpy as np
import pandas as pd

from aequitas.verify.france.a7_geometry import PROJECT, Shape, _legs, trace_km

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


def _cost_class(
    feed: str,
    route_id: str,
    route_type: int,
    agency: str | None,
    short_name: str | None,
    description: str | None,
    p: dict[str, Any],
) -> tuple[str, str]:
    # france.yaml:227, reviewed agency and line lists. Descriptions are raw NAP fields.
    classification = p["opex_network_classification"].get(feed.removesuffix(".zip"), {})
    named_agency = bool(agency) and agency == classification.get("agency_id")
    network = classification.get("network_type", "unknown") if named_agency else "unknown"
    if route_type in {3, 11} or 700 <= route_type <= 799:
        label = (description or "").strip().casefold()
        if label in {"bhns", "bus à haut niveau de service", "busway"} or (
            named_agency and route_id in classification.get("bhns_route_ids", ())
        ):
            return "bhns", "with_tcsp"
        if label in {"bus standard", "autobus standard"} or (
            named_agency and short_name in classification.get("standard_bus_short_names", ())
        ):
            return "bus", network
        return "unclassified bus", network
    if route_type in {0, 900, 901, 902, 903, 906}:
        return "tram", "with_tcsp"
    if route_type in {1, 401, 402}:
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
