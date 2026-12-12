"""A-ROUTE verification from NAP GTFS and independently assigned stop geography."""

from __future__ import annotations

import shutil
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import duckdb
import numpy as np
import pandas as pd
import shapely

from aequitas.verify.compare import ChartDataMetric
from aequitas.verify.france import carpool, on_demand
from aequitas.verify.france.a7_geometry import OVERRUN_KM, Shape, _legs, trace_km
from aequitas.verify.france.area import (
    ALL_TYPES,
    BUS_TYPES,
    COMMUNES,
    DAYS,
    PROJECT,
    REGIONS,
    _archives,
    _calendar_index,
    _extract_archive,
    _half,
    _input,
    _pinned_polygon_input,
    _repaired_calendar,
    _xlsx,
)
from aequitas.verify.registry import FRANCE_SCOPES, CompareKind, SectionMetric
from aequitas.verify.second import SecondEvidence, _feed_csv

C1 = "c1_route_length"
C2 = "c2_stops_per_route"
C3 = "c3_operator_hhi"
C4 = "c4_urban_rural_routes"
C7 = "c7_network_topology"
NATIONAL = tuple(s for s in FRANCE_SCOPES if s.region == "all")
TABLE_NS = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
OFFICE_NS = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
AOM_SHEET = "RT_2026_composition_communale"


def _metric(
    section: str,
    field: str,
    tolerance: float = 0,
    kind: CompareKind = "scalar",
    *,
    chart_data: bool = False,
    national: bool = False,
) -> SectionMetric:
    metric_type = ChartDataMetric if chart_data else SectionMetric
    return metric_type(
        section,
        f"$.{field}",
        f"""SELECT payload FROM route_section_stats WHERE section_id = '{section}'
            AND mode = getvariable('verify_mode') AND region = getvariable('verify_region')
            AND urban_rural = getvariable('verify_urban_rural')""",
        tolerance,
        kind,
        NATIONAL if national else FRANCE_SCOPES,
    )


# The reference is unrounded. Values production publishes rounded are compared
# within half a unit of the published decimal place (see area._half).
SECTION_METRICS = (
    _metric("a1_route_density", "regions", 1e-8, "list"),
    _metric("a1_route_density", "national_routes_per_km2", 1e-8),
    _metric("b4_route_frequency", "n_routes"),
    *(
        _metric("b4_route_frequency", field, kind="list")
        for field in ("top_routes", "bottom_routes")
    ),
    _metric("b4_route_frequency", "on_demand_routes", kind="list"),
    *(
        _metric(section, field, _half(4))
        for section in (C1, C2)
        for field in (
            "mean",
            "median",
            "std",
            "cv",
            "iqr",
            "p10",
            "p90",
            "n_outliers",
            "n_observed",
        )
    ),
    *(_metric(section, "groups", _half(2), "list", chart_data=True) for section in (C1, C2)),
    # Current box/violin packs publish groups. Keep the planned histogram check
    # explicit so the report shows when its published bins are missing.
    _metric(C1, "bins", kind="list", chart_data=True),
    _metric(C3, "hhi", _half(1)),
    _metric(C3, "by_region", _half(1), "list"),
    *(_metric(C4, field) for field in ("n_urban", "n_rural", "n_mixed", "n_cross_la")),
    _metric(C4, "pct_cross_la", _half(1)),
    _metric("c5_length_vs_frequency", "r", _half(4)),
    _metric("c5_length_vs_frequency", "n"),
    _metric(C7, "n_cross_la"),
    _metric(C7, "pct_cross_la", _half(1)),
    _metric(C7, "mean_length", _half(1)),
    _metric(C7, "cross_aom_by_region", kind="map", national=True),
    _metric("bsa2_operator_concentration", "hhi", _half(1)),
    _metric("bsa2_operator_concentration", "by_region", _half(1), "list"),
)

MEMBERS = {
    "routes": ("route_id", "route_type", "agency_id", "route_short_name", "route_long_name"),
    "trips": ("trip_id", "route_id", "service_id", "shape_id"),
    "stops": ("stop_id", "stop_lat", "stop_lon"),
    "stop_times": (
        "trip_id", "stop_id", "stop_sequence", "departure_time", "arrival_time",
        "shape_dist_traveled", *on_demand.COLUMNS,
    ),
    "shapes": (
        "shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence", "shape_dist_traveled",
    ),
    "agency": ("agency_id", "agency_name"),
}
REQUIRED = {
    "routes": {"route_id", "route_type"},
    "trips": {"trip_id", "route_id", "service_id"},
    "stops": {"stop_id", "stop_lat", "stop_lon"},
    "stop_times": {"trip_id", "stop_id"},
    "shapes": set(),
    "agency": set(),
}


def _feed_members(db: duckdb.DuckDBPyConnection, path: Path, scratch: Path) -> None:
    """Expose GTFS members with optional columns and preserve physical row order."""
    with ZipFile(path) as archive:
        names = {Path(name).name.lower(): name for name in archive.namelist()}
        for member, columns in MEMBERS.items():
            filename = f"{member}.txt"
            source = scratch / filename
            if filename not in names:
                selected = ", ".join(f"NULL::VARCHAR AS {col}" for col in columns)
                query = f"SELECT {selected}, 0::BIGINT AS row_id WHERE false"
            else:
                if not source.exists():
                    with archive.open(names[filename]) as stream, source.open("wb") as target:
                        shutil.copyfileobj(stream, target)
                relation = _feed_csv(db, source, france=True, parallel=False)
                if missing := REQUIRED[member] - set(relation.columns):
                    raise ValueError(f"{filename}: missing {', '.join(sorted(missing))}")
                selected = ", ".join(
                    col if col in relation.columns else f"NULL::VARCHAR AS {col}" for col in columns
                )
                if member == "stop_times" and "stop_sequence" not in relation.columns:
                    selected = selected.replace(
                        "NULL::VARCHAR AS stop_sequence",
                        "row_number() OVER ()::VARCHAR AS stop_sequence",
                    )
                query = relation.project(f"{selected}, row_number() OVER () AS row_id").sql_query()
            if member == "routes":
                # Carpool routes (carpool.py) get a NULL route_type, outside every mode.
                carpool.register(db, archive)
                query = carpool.without_carpool_sql(query)
            # A table, so row_id (file order) is fixed once and not re-drawn per read.
            db.execute(f"CREATE OR REPLACE TEMP TABLE route_raw_{member} AS {query}")


class _RouteShape(Shape):
    def _confirmed(self, index: int, stop: np.ndarray, path: np.ndarray) -> bool:
        # At a full-shape endpoint, the endpoint itself can be the local visit.
        # The incident-segment overrun check applies when trimming the shape.
        if index in (0, len(path) - 1):
            end = self.km[0 if index == 0 else -1]
            if abs(path[index] - end) <= OVERRUN_KM:
                visits, _ = self._projections(stop)
                if end in visits:
                    return True
        return super()._confirmed(index, stop, path)


def _measure_shape_batch(db: duckdb.DuckDBPyConnection) -> None:
    """Use the independent mileage matcher on one batch of shape IDs."""
    shapes = {
        shape_id: fields
        for shape_id, *fields in db.execute("SELECT * FROM route_feed_shapes").fetchall()
    }
    if not shapes:
        return

    @lru_cache(maxsize=256)
    def shape_for(shape_id: str) -> Shape | None:
        fields = shapes.get(shape_id)
        return _RouteShape.from_rows(*fields) if fields is not None else None

    @lru_cache(maxsize=4096)
    def trace_for(
        shape_id: str, latitudes: tuple[float, ...], longitudes: tuple[float, ...],
        distances: tuple[float | None, ...],
    ) -> tuple[np.ndarray, tuple[np.ndarray, np.ndarray, bool, bool] | None]:
        coordinates = np.column_stack((latitudes, longitudes))
        direct = _legs(coordinates)
        shape = shape_for(shape_id)
        trace = (
            shape.trace(coordinates, np.asarray(distances, dtype=float), direct) if shape else None
        )
        return direct, trace

    rows = db.execute("SELECT * FROM route_feed_shape_patterns ORDER BY shape_id")
    measured = []
    while batch := rows.fetchmany(512):
        for row in batch:
            (
                shape_id, route_type, latitudes, longitudes, distances, arrivals, departures,
                trip_ids,
            ) = row
            direct, trace = trace_for(
                shape_id, tuple(latitudes), tuple(longitudes), tuple(distances)
            )
            if trace is not None:
                km = trace_km(
                    trace,
                    np.asarray(arrivals, dtype=float),
                    np.asarray(departures, dtype=float),
                    direct,
                    int(route_type),
                )
                if km is not None:
                    measured.extend((trip_id, km) for trip_id in trip_ids)

    if measured:
        db.register("route_measured_shapes", pd.DataFrame(measured, columns=["trip_id", "km"]))
        try:
            db.execute("INSERT INTO route_feed_shape_lengths SELECT * FROM route_measured_shapes")
        finally:
            db.unregister("route_measured_shapes")


def _measure_shapes(db: duckdb.DuckDBPyConnection) -> None:
    # Grouping ordered call lists can exhaust memory on national and Île-de-France feeds.
    n_calls = db.sql("SELECT count(*) FROM route_feed_all_calls").fetchone()[0]
    batches = max(1, (n_calls + 999_999) // 1_000_000)
    db.execute("SET VARIABLE route_shape_batches = ?", [batches])
    for batch in range(batches):
        db.execute("SET VARIABLE route_shape_batch = ?", [batch])
        _measure_shape_batch(db)


def _feed(db: duckdb.DuckDBPyConnection, path: Path, scratch: Path, sql: str) -> None:
    _extract_archive(db, path, scratch, calendar_only=True)
    _repaired_calendar(db)
    _feed_members(db, path, scratch)
    db.execute("SET VARIABLE route_feed = ?", [path.name])
    db.execute("SET VARIABLE route_has_calendar = ?", [
        any((scratch / f"{member}.txt").is_file() for member in ("calendar", "calendar_dates"))
    ])
    sql = sql.replace("/*BUS_TYPES*/", BUS_TYPES).replace("/*ALL_TYPES*/", ALL_TYPES)
    db.execute(
        "CREATE OR REPLACE TEMP TABLE route_feed_on_demand AS "
        + on_demand.trip_flags_sql("route_raw_stop_times")
    )
    db.execute("SET VARIABLE route_on_demand_reason = ?", [on_demand.REASON])
    calls, trips = sql.split("-- measure shapes\n")
    db.execute(calls)
    _measure_shapes(db)
    db.execute(trips)


def _ods_aoms(path: Path) -> list[tuple[str, str]]:
    """Read Cerema's commune-to-authority membership, retaining overlaps."""
    membership = set()
    columns = None
    in_sheet = False
    with ZipFile(path) as archive, archive.open("content.xml") as stream:
        for event, element in ElementTree.iterparse(stream, events=("start", "end")):
            if element.tag == TABLE_NS + "table":
                if event == "start":
                    in_sheet = element.get(TABLE_NS + "name") == AOM_SHEET
                elif in_sheet:
                    break
            if event != "end" or element.tag != TABLE_NS + "table-row":
                continue
            if in_sheet:
                cells = []
                for cell in element:
                    value = "".join(cell.itertext()).strip() or cell.get(OFFICE_NS + "value", "")
                    repeat = int(cell.get(TABLE_NS + "number-columns-repeated", "1"))
                    cells.extend([value] * min(repeat, 64))
                if columns is None and "N° INSEE" in cells and "N° SIRENAOM" in cells:
                    columns = (cells.index("N° INSEE"), cells.index("N° SIRENAOM"))
                elif columns and len(cells) > max(columns):
                    commune, aom = (cells[index] for index in columns)
                    if commune and aom.isdigit():
                        membership.add((commune.upper().zfill(5), aom))
            element.clear()
    if not membership:
        raise ValueError(f"{path.name}: no {AOM_SHEET} memberships")
    return sorted(membership)


def _geography(
    db: duckdb.DuckDBPyConnection, root: Path, raw: Path, evidence: SecondEvidence
) -> None:
    polygons = _pinned_polygon_input(root, raw, evidence)
    density = _input(root, raw / "fr1_density_2025.xlsx", evidence)
    cog = _input(root, raw / "fr1_cog_2025.csv", evidence)
    db.register("route_density", _xlsx(density, "Maille communale", 5, ("CODGEO", "DENS7")))
    db.register("route_regions", pd.DataFrame(REGIONS, columns=["region_code", "region", "label"]))
    db.execute("CREATE TEMP TABLE route_aom (commune VARCHAR, aom VARCHAR)")
    aom_path = raw / "cerema_aom_2026/base-rt-2026.ods"
    try:
        aoms = _ods_aoms(_input(root, aom_path, evidence))
        db.register("route_aom_source", pd.DataFrame(aoms, columns=["commune", "aom"]))
        db.execute("INSERT INTO route_aom SELECT * FROM route_aom_source")
    except (OSError, ValueError, BadZipFile, KeyError, ElementTree.ParseError) as exc:
        for metric in SECTION_METRICS:
            if metric.section_id == C7 or (
                metric.section_id == C4 and "cross_la" in metric.json_path
            ):
                evidence.blocked[metric.key] = f"A-ROUTE Cerema source unavailable: {exc}"

    previous = db.execute("SELECT current_setting('enable_geoparquet_conversion')").fetchone()[0]
    db.execute("SET enable_geoparquet_conversion = false")
    try:
        # Same commune-to-parent geography as A-AREA (area.COMMUNES).
        db.execute(
            f"""
            CREATE TEMP TABLE route_polygons AS
            WITH communes AS (
                SELECT COM, parent AS commune, region_code AS REG FROM ({COMMUNES})
            ), levels AS (
                SELECT lpad(upper(trim(CODGEO)), 5, '0') AS commune,
                       min(try_cast(DENS7 AS INTEGER)) AS density
                FROM route_density GROUP BY 1
            )
            SELECT code_iris::VARCHAR AS iris, c.commune, r.region, r.label, d.density, p.geometry
            FROM read_parquet(?) p JOIN communes c ON c.COM = left(code_iris::VARCHAR, 5)
            JOIN route_regions r ON c.REG = r.region_code LEFT JOIN levels d USING (commune)
            WHERE p.geometry IS NOT NULL
        """,
            [str(cog), str(polygons)],
        )
    finally:
        db.execute("SET enable_geoparquet_conversion = ?", [previous])


def _place_stops(db: duckdb.DuckDBPyConnection, evidence: SecondEvidence) -> None:
    points = db.sql("""
        SELECT DISTINCT lat, lon FROM route_stops
        WHERE lat BETWEEN 41.30 AND 51.20 AND lon BETWEEN -5.20 AND 9.70
    """).df()
    points["x"], points["y"] = PROJECT.transform(points["lon"].to_numpy(), points["lat"].to_numpy())
    db.register("route_points", points)
    try:
        db.execute("LOAD spatial")
    except duckdb.IOException:
        # The optional extension is absent in some fixture environments. Use the
        # same Lambert-93 polygon coverage predicate with a GEOS spatial index.
        polygons = db.sql("SELECT iris, geometry FROM route_polygons").df()
        wkb = polygons["geometry"].map(bytes).to_numpy()
        geometries = shapely.make_valid(shapely.from_wkb(wkb))
        point_index, polygon_index = shapely.STRtree(geometries).query(
            shapely.points(points["x"], points["y"]), predicate="covered_by"
        )
        matches = points.iloc[point_index][["lat", "lon"]].copy()
        matches["iris"] = polygons["iris"].iloc[polygon_index].to_numpy()
        db.register("route_matches", matches)
        db.register(
            "route_measured_land",
            polygons[["iris"]].assign(area_km2=shapely.area(geometries) / 1e6),
        )
        db.execute("""
            CREATE TEMP VIEW route_land AS SELECT p.* EXCLUDE (geometry), m.area_km2
            FROM route_polygons p JOIN route_measured_land m USING (iris)
        """)
        evidence.notes.append(
            "A-ROUTE: DuckDB spatial unavailable; used indexed GEOS polygon coverage."
        )
    else:
        db.execute("""
            CREATE TEMP TABLE route_valid_polygons AS
            SELECT * EXCLUDE (geometry), ST_MakeValid(ST_GeomFromWKB(geometry)) AS geom
            FROM route_polygons;
            CREATE TEMP VIEW route_land AS
            SELECT * EXCLUDE (geom), ST_Area(geom) / 1e6 AS area_km2 FROM route_valid_polygons;
            CREATE TEMP TABLE route_matches AS
            SELECT s.lat, s.lon, p.iris FROM route_points s JOIN route_valid_polygons p
              ON ST_Covers(p.geom, ST_Point(s.x, s.y));
        """)
    # The Cerema polygons are represented by their constituent IGN IRIS polygons.
    # Assign a stop on a shared boundary to one stable IRIS. The summary query
    # accounts for communes with overlapping Cerema memberships.
    db.execute("""
        CREATE TEMP TABLE route_stop_places AS
        SELECT m.lat, m.lon, l.region, l.label, l.density, l.commune
        FROM route_matches m JOIN route_land l USING (iris)
        QUALIFY row_number() OVER (PARTITION BY m.lat, m.lon ORDER BY l.iris) = 1
    """)


def prepare(db: duckdb.DuckDBPyConnection, root: Path, evidence: SecondEvidence) -> None:
    """Calculate route metrics and retain the archive and reference date evidence."""
    raw = root / "data/raw/france"
    paths = _archives(root, raw, evidence)
    if not paths:
        raise FileNotFoundError("no admitted data/raw/france/nap_gtfs/*.zip route inputs")
    initial, per_feed, summarize = (
        Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").split("-- next phase\n")
    )
    _geography(db, root, raw, evidence)
    db.execute(initial)
    db.execute("""
        CREATE OR REPLACE TEMP TABLE excluded_holidays (day DATE);
        CREATE OR REPLACE TEMP MACRO is_public_holiday(d) AS
            d IN (SELECT day FROM excluded_holidays);
        SET VARIABLE country = 'france';
        SET VARIABLE bus_only = true;
    """)
    # Isolate the common verifier calendar's temporary views from A-AREA's run.
    with closing(db.cursor()) as calendar:
        readable = _calendar_index(calendar, paths, evidence)
        dates = calendar.sql("SELECT * FROM area_feed_dates").df()
    db.register("route_feed_dates", dates)
    for path in readable:
        try:
            db.execute("BEGIN")
            try:
                with TemporaryDirectory(prefix="verify-fr-route-") as scratch:
                    _feed(db, path, Path(scratch), per_feed)
                db.execute("COMMIT")
            except (duckdb.Error, OSError, ValueError, BadZipFile):
                db.execute("ROLLBACK")
                raise
        except (duckdb.Error, OSError, ValueError, BadZipFile) as exc:
            evidence.notes.append(f"A-ROUTE {path.name}: {str(exc).splitlines()[0]}")
            continue
        _input(root, path, evidence)
        for mode, kind, day in db.execute(
            "SELECT mode, kind, day::DATE FROM route_feed_dates WHERE feed = ?", [path.name]
        ).fetchall():
            dates = evidence.reference_dates.setdefault(
                f"routes/{mode}/{path.name}", dict.fromkeys(DAYS)
            )
            dates[kind] = day.isoformat() if day else None
    if not db.execute("SELECT EXISTS (SELECT 1 FROM route_trips)").fetchone()[0]:
        raise ValueError("no readable fixed-stop trips in admitted NAP archives")

    _place_stops(db, evidence)
    db.register(
        "route_scopes",
        pd.DataFrame(
            [(s.mode, s.region, s.urban_rural) for s in FRANCE_SCOPES],
            columns=["mode", "region", "urban_rural"],
        ),
    )
    db.execute(summarize)
