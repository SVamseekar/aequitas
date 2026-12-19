"""Estimate annual England BODS mileage from a representative timetable week."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

import duckdb
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from loguru import logger

from aequitas.core.config import PipelineConfig
from aequitas.core.gtfs_calendar import (
    FrequencyWindow,
    _active_service_ids,
    _daily_trip_counts,
    _read_calendars,
    choose_national_reference_dates,
    public_holidays,
    read_frequencies,
    trip_departure_counts,
)
from aequitas.core.gtfs_tables import CLOCK_PATTERN, FeedTables, feed_tables
from aequitas.ingestion.tfl_routes import load_tfl_route_lengths
from aequitas.processing.route_geometry import _haversine_km, merge_tfl_route_lengths
from aequitas.processing.service_quality import _EVENING_START, _EVENING_THRESHOLD

# The archived 2 December 2026 export has incomplete terminal ID groups.
# Match the member CRC so a replacement export uses every available group.
_INCOMPLETE_TERMINALS = {
    "shapes.txt": (0x6AF01E05, "c24765eb-01be-47ad-a977-12ba6b6807df"),
    "stop_times.txt": (0x40A3BF10, "VJcbd1d6a1806c33706e188f808bde05eb09d724cd"),
}


def _incomplete_terminal(archive: ZipFile, member: str) -> str | None:
    checksum, terminal = _INCOMPLETE_TERMINALS[member]
    if member in archive.namelist() and checksum == archive.getinfo(member).CRC:
        return terminal
    return None


# Christmas and other bank holidays use the GTFS calendar and its overrides.
# Filtering holidays out is appropriate only for the reference weekday.
def _service_days(calendar: pd.DataFrame, exceptions: pd.DataFrame, start: pd.Timestamp) -> pd.Series:
    dates = pd.date_range(start, start + pd.DateOffset(years=1), inclusive="left")
    active = [_active_service_ids(calendar, exceptions, date) for date in dates]
    return active[0].append(active[1:]).value_counts().rename("days")


def annual_service_days(archive: ZipFile, start: pd.Timestamp) -> pd.Series:
    """Count days in the snapshot year including explicit holiday service."""
    return _service_days(*_read_calendars(archive), start)


def _sample_start(reference_date: str) -> pd.Timestamp:
    date = pd.Timestamp(reference_date)
    return date - pd.Timedelta(days=date.dayofweek)


def _representative_service_days(
    calendar: pd.DataFrame, exceptions: pd.DataFrame, start: pd.Timestamp, reference_date: str | None,
) -> pd.Series:
    if reference_date is None:
        return pd.Series(dtype="int64")
    year = pd.date_range(start, start + pd.DateOffset(years=1), inclusive="left")
    service_days = pd.Series(year.dayofweek).value_counts()
    sample = pd.date_range(_sample_start(reference_date), periods=7)
    daily = [
        pd.Series(service_days[date.dayofweek], index=_active_service_ids(calendar, exceptions, date))
        for date in sample
    ]
    return pd.concat(daily).groupby(level=0).sum()


def _shape_lengths(archive: ZipFile, store: FeedTables) -> pd.DataFrame:
    """Use the route-geometry distance, streaming the shape-ID ordered BODS member.

    Carry the entire final shape into the next batch so point sequences that
    straddle batches are ordered together and no segment is lost or repeated.
    """
    parts = []
    tail = pd.DataFrame()
    if "shapes.txt" not in archive.namelist():
        return pd.DataFrame({"shape_id": pd.Series(dtype=str), "length_km": pd.Series(dtype=float)})
    with store.csv_rows(archive, "shapes.txt"):
        reader = store.db.execute("""
            SELECT shape_id, try_cast(shape_pt_lat AS DOUBLE) AS lat,
                   try_cast(shape_pt_lon AS DOUBLE) AS lon,
                   try_cast(shape_pt_sequence AS BIGINT) AS seq
            FROM csv_rows WHERE shape_id IS NOT NULL
        """).to_arrow_reader(500_000)
        for batch in reader:
            points = pd.concat([tail, batch.to_pandas()], ignore_index=True)
            if not points["shape_id"].is_monotonic_increasing:
                raise ValueError("BODS shapes.txt must be grouped in ascending shape_id order")
            last_id = points["shape_id"].iat[-1]
            complete = points["shape_id"].ne(last_id)
            parts.append(_measure_shapes(points.loc[complete]))
            tail = points.loc[~complete]
    terminal = _incomplete_terminal(archive, "shapes.txt")
    if terminal is None:
        parts.append(_measure_shapes(tail))
    return pd.concat(parts).rename("length_km").rename_axis("shape_id").reset_index()


def _measure_shapes(points: pd.DataFrame) -> pd.Series:
    if points.empty:
        return pd.Series(dtype=float)
    points = points.sort_values(["shape_id", "seq"], kind="stable")
    same_shape = points["shape_id"].eq(points["shape_id"].shift())
    valid = points["lat"].between(-90, 90) & points["lon"].between(-180, 180) & points["seq"].notna()
    distances = _haversine_km(
        points["lat"].shift().to_numpy(), points["lon"].shift().to_numpy(),
        points["lat"].to_numpy(), points["lon"].to_numpy(),
    )
    lengths = pd.Series(np.where(same_shape, distances, 0.0), index=points.index)
    totals = lengths.groupby(points["shape_id"], sort=False).sum()
    complete = valid.groupby(points["shape_id"], sort=False).all()
    return totals.where(complete & totals.gt(0))


def _load_trips(
    archive: ZipFile, store: FeedTables, start: pd.Timestamp, reference_date: str | None,
) -> tuple[pd.DataFrame, dict[str, list[FrequencyWindow]], str | None]:
    calendar, exceptions = _read_calendars(archive)
    frequencies = read_frequencies(archive)
    db = store.db
    store.text_table(archive, "routes.txt")
    with store.csv_rows(archive, "trips.txt") as fields:
        shape = "t.shape_id" if "shape_id" in fields else "NULL::VARCHAR"
        trips = db.execute(f"""
            SELECT t.trip_id, t.service_id, t.route_id, {shape} AS shape_id
            FROM csv_rows t JOIN routes r USING (route_id)
            WHERE r.route_type = '3'
        """).df()
    if trips["trip_id"].isna().any() or trips["trip_id"].duplicated().any():
        raise ValueError("Bus trips must have unique non-empty trip identifiers")
    calendar_days = _service_days(calendar, exceptions, start)
    trips["calendar_days"] = trips["service_id"].map(calendar_days).fillna(0).astype("int32")
    departures = trip_departure_counts(pd.Index(trips["trip_id"]), frequencies).to_numpy()
    trips["departures_per_day"] = departures
    if reference_date is None:
        counts = _daily_trip_counts(
            calendar, exceptions, trips.groupby("service_id")["departures_per_day"].sum(),
        )
        holidays = {day for year in counts.index.year.unique() for day in public_holidays("england", year)}
        eligible = counts.loc[
            (counts.index >= start) & (counts.index < start + pd.DateOffset(years=1))
            & ~counts.index.isin(pd.to_datetime(sorted(holidays))) & counts.gt(0)
        ]
        reference_date = choose_national_reference_dates([eligible])["weekday"]
    days = _representative_service_days(calendar, exceptions, start, reference_date)
    trips["days"] = trips["service_id"].map(days).fillna(0).astype("int32")
    reference_ids = (
        _active_service_ids(calendar, exceptions, pd.Timestamp(reference_date))
        if reference_date else pd.Index([])
    )
    trips["reference"] = trips["service_id"].isin(reference_ids)
    trips = trips.loc[trips["calendar_days"].gt(0) | trips["days"].gt(0) | trips["reference"]].reset_index(drop=True)
    trips.index.name = "trip_key"
    return trips.reset_index(), frequencies, reference_date


def _load_visits(
    archive: ZipFile, store: FeedTables, trips: pd.DataFrame,
    frequencies: Mapping[str, list[FrequencyWindow]], stop_areas: pd.DataFrame,
) -> None:
    db = store.db
    db.register("trip_rows", trips[["trip_key", "trip_id", "days", "reference", "departures_per_day"]])
    window_rows = pd.DataFrame(
        [(trip, w.start, w.headway, w.departures) for trip, windows in frequencies.items() for w in windows],
        columns=["trip_id", "start_sec", "headway_sec", "departures"],
    ).astype({"trip_id": str, "start_sec": int, "headway_sec": int, "departures": int})
    db.register("window_rows", window_rows)
    # Keep the large member out of a single external hash join. Chunked CSV
    # projection bounds the scan, and each insert joins a small batch against
    # the pre-indexed trip and stop dimensions.
    trip_index = pd.Index(trips["trip_id"])
    stop_lookup = stop_areas.reset_index(drop=True)
    stop_index = pd.Index(stop_lookup["stop_id"])
    db.register("stop_keys", stop_lookup.drop(columns="stop_id").reset_index(names="stop_key"))
    db.execute("""
        CREATE TABLE scheduled_visits(
            trip_key INTEGER, stop_key INTEGER, lsoa_cd VARCHAR,
            reference BOOLEAN, seq INTEGER, sec INTEGER
        )
    """)
    incomplete_trip = _incomplete_terminal(archive, "stop_times.txt")
    reference = trips["reference"].to_numpy()
    with archive.open("stop_times.txt") as member:
        for index, chunk in enumerate(pd.read_csv(
            member, dtype=str, chunksize=750_000,
            usecols=lambda field: field in {"trip_id", "stop_id", "stop_sequence", "departure_time", "arrival_time"},
        )):
            trip_keys = trip_index.get_indexer(chunk["trip_id"])
            active = trip_keys >= 0
            if incomplete_trip is not None:
                active &= chunk["trip_id"].ne(incomplete_trip).to_numpy()
            if not active.any():
                continue
            visits = chunk.loc[active].copy()
            visits["trip_key"] = trip_keys[active].astype("int32")
            visits["stop_key"] = stop_index.get_indexer(visits["stop_id"]).astype("int32")
            visits["reference"] = reference[trip_keys[active]]
            clock = visits.get("departure_time", pd.Series(None, index=visits.index, dtype=object))
            if "arrival_time" in visits:
                clock = clock.fillna(visits["arrival_time"])
            visits["clock"] = clock
            db.register("visit_batch", visits[["trip_key", "stop_key", "reference", "stop_sequence", "clock"]])
            db.execute(f"""
                INSERT INTO scheduled_visits
                SELECT trip_key, stop_key, lsoa_cd, reference, seq,
                       try_cast(clock.h AS INTEGER)*3600 + try_cast(clock.m AS INTEGER)*60
                            + try_cast(clock.s AS INTEGER)
                FROM (
                    SELECT v.trip_key, v.stop_key, a.lsoa_cd, v.reference,
                           try_cast(v.stop_sequence AS INTEGER) AS seq,
                           regexp_extract(v.clock, '{CLOCK_PATTERN}', ['h','m','s']) AS clock
                    FROM visit_batch v LEFT JOIN stop_keys a USING (stop_key)
                )
            """)
            db.unregister("visit_batch")
            if (index + 1) % 40 == 0:
                logger.info("Read {:,} stop-time rows", (index + 1) * 750_000)
    # Most trips have no window. Expand only templates, anchoring them on the
    # first timed visit as in the shared GTFS calendar.
    db.execute("""
        CREATE TEMP VIEW weighted_visits AS
        WITH templates AS (
            SELECT t.trip_key, w.* FROM window_rows w JOIN trip_rows t USING (trip_id)
        ), timed_templates AS (
            SELECT v.*, first_value(sec IGNORE NULLS) OVER (
                PARTITION BY v.trip_key ORDER BY seq NULLS LAST
                ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
            ) AS anchor_sec
            FROM scheduled_visits v SEMI JOIN templates t USING (trip_key)
        )
        SELECT trip_key, stop_key, lsoa_cd, reference, sec
        FROM scheduled_visits ANTI JOIN templates USING (trip_key)
        UNION ALL
        SELECT v.trip_key, v.stop_key, v.lsoa_cd, v.reference,
               v.sec - v.anchor_sec + t.start_sec + t.headway_sec * unnest(range(t.departures)) AS sec
        FROM timed_templates v JOIN templates t USING (trip_key)
    """)


def _trip_lengths(
    db: duckdb.DuckDBPyConnection, trips: pd.DataFrame, shapes: pd.DataFrame,
    areas: pd.DataFrame, tfl: pd.DataFrame,
) -> pd.DataFrame:
    regions = areas[["lsoa_cd", "region"]]
    db.register("lsoa_regions", regions)
    primary = db.execute("""
        SELECT t.route_id, mode(r.region ORDER BY r.region) AS primary_region
        FROM scheduled_visits v
        JOIN trip_metadata t USING (trip_key) JOIN lsoa_regions r USING (lsoa_cd)
        GROUP BY t.route_id
    """).df()
    routes = db.execute("SELECT route_id, route_short_name, route_type FROM routes").df()
    london, _ = merge_tfl_route_lengths(routes.merge(primary, on="route_id", how="inner"), tfl)
    lengths = trips["shape_id"].map(shapes.set_index("shape_id")["length_km"])
    # TfL's mean of valid directional traces represents the mix of scheduled
    # directions. The canonical longest route geometry is for display.
    tfl_lengths = london["mean_length_km"].fillna(london["length_km"])
    fallback = trips["route_id"].map(pd.Series(tfl_lengths.to_numpy(), index=london["route_id"]))
    resolved = lengths.fillna(fallback)
    method = pd.Series(pd.NA, index=trips.index, dtype="string")
    method.loc[fallback.notna()] = "tfl_directional_trace"
    method.loc[lengths.notna()] = "gtfs_shape"

    db.register("missing_geometry", trips.loc[resolved.isna(), ["trip_key"]])
    straight = db.execute("""
        WITH ordered AS (
            SELECT trip_key, seq, lat, lon,
                   lag(seq) OVER trip_order AS previous_seq,
                   lag(lat) OVER trip_order AS previous_lat,
                   lag(lon) OVER trip_order AS previous_lon
            FROM scheduled_visits
            SEMI JOIN missing_geometry USING (trip_key)
            LEFT JOIN stop_keys USING (stop_key)
            WINDOW trip_order AS (PARTITION BY trip_key ORDER BY seq)
        ), distances AS (
            SELECT *, pow(sin(radians(lat - previous_lat) / 2), 2)
                   + cos(radians(lat)) * cos(radians(previous_lat))
                   * pow(sin(radians(lon - previous_lon) / 2), 2) AS haversine
            FROM ordered
        )
        SELECT trip_key, sum(12742 * asin(sqrt(least(1.0, haversine))))
                   FILTER (WHERE haversine IS NOT NULL) AS length_km
        FROM distances GROUP BY trip_key
        HAVING bool_and(coalesce(seq IS NOT NULL AND (previous_seq IS NULL OR seq > previous_seq)
                    AND lat BETWEEN -90 AND 90 AND lon BETWEEN -180 AND 180, false))
               AND length_km > 0
    """).df()
    stop_lengths = trips["trip_key"].map(straight.set_index("trip_key")["length_km"])
    method.loc[stop_lengths.notna()] = "stop_to_stop_straight_line"
    return pd.DataFrame({"length_km": resolved.fillna(stop_lengths), "length_method": method})


def _aggregate(
    db: duckdb.DuckDBPyConnection, trips: pd.DataFrame, lengths: pd.DataFrame, areas: pd.DataFrame,
) -> tuple[pd.DataFrame, dict[str, float]]:
    db.register("lengths", trips[["trip_key", "days", "calendar_days", "departures_per_day"]].join(lengths))
    db.execute(f"""
        CREATE TEMP TABLE visit_counts AS
        SELECT trip_key, lsoa_cd, count(*) AS visits,
               count(*) FILTER (WHERE sec >= {_EVENING_START * 60}) AS evening,
               count(*) FILTER (WHERE sec IS NULL) AS untimed
        FROM weighted_visits GROUP BY trip_key, lsoa_cd
    """)
    by_area = db.execute("""
        WITH shares AS (
            SELECT v.*, sum(visits) OVER (PARTITION BY trip_key) AS trip_visits
            FROM visit_counts v
        )
        , weighted AS (
            SELECT *, days * departures_per_day / trip_visits AS runs_per_visit,
                   calendar_days * departures_per_day / trip_visits AS calendar_runs_per_visit
            FROM shares JOIN lengths USING (trip_key)
        )
        SELECT lsoa_cd,
               sum(length_km * visits * runs_per_visit) FILTER (WHERE days > 0) AS observed_vehicle_km,
               sum(length_km * visits * calendar_runs_per_visit)
                   FILTER (WHERE calendar_days > 0) AS snapshot_calendar_vehicle_km,
               sum(length_km * visits * runs_per_visit)
                   FILTER (WHERE days > 0 AND length_method = 'stop_to_stop_straight_line') AS stop_to_stop_vehicle_km,
               sum(length_km * evening * runs_per_visit)
                   FILTER (WHERE days > 0 AND evening > 0) AS observed_evening_vehicle_km,
               sum(evening * runs_per_visit) FILTER (WHERE days > 0) AS evening_trip_equivalents,
               sum(visits * runs_per_visit) FILTER (WHERE days > 0) AS trip_equivalents,
               sum(visits * runs_per_visit) FILTER (WHERE days > 0 AND length_km IS NULL)
                   AS untraced_trip_equivalents,
               sum(untimed * runs_per_visit) FILTER (WHERE days > 0) AS untimed_trip_equivalents
        FROM weighted
        GROUP BY lsoa_cd
    """).df()
    headways = db.execute(f"""
        WITH departures AS (
            SELECT DISTINCT lsoa_cd, stop_key, CAST(floor(sec / 60.0) AS INTEGER) AS minute
            FROM weighted_visits WHERE reference AND lsoa_cd IS NOT NULL AND sec IS NOT NULL
        ), gaps AS (
            SELECT *, lag(minute) OVER (PARTITION BY stop_key ORDER BY minute) AS previous
            FROM departures
        ), stops AS (
            SELECT lsoa_cd, stop_key, median(minute - previous) AS headway,
                   median(minute - previous) FILTER (WHERE previous >= {_EVENING_START}) AS evening_headway,
                   max(minute) AS last_minute
            FROM gaps GROUP BY lsoa_cd, stop_key
        )
        SELECT lsoa_cd, median(headway) AS median_headway_min,
               median(evening_headway) AS evening_median_headway_min,
               max(last_minute) < {_EVENING_THRESHOLD} AS evening_isolated
        FROM stops GROUP BY lsoa_cd
    """).df()
    total = db.execute("""
        SELECT sum(length_km * days * departures_per_day) AS traced,
               sum(days * departures_per_day) FILTER (WHERE length_km IS NULL) AS untraced_trips,
               sum(days * departures_per_day) AS total_trips,
               sum(days * departures_per_day)
                   FILTER (WHERE length_method = 'stop_to_stop_straight_line') AS stop_to_stop_trips,
               sum(calendar_days * departures_per_day) AS snapshot_runs
        FROM lengths
    """).fetchone()
    outside = by_area.loc[by_area["lsoa_cd"].isna(), "observed_vehicle_km"].sum()
    without_visits = (total[0] or 0) - by_area["observed_vehicle_km"].sum()
    result = areas.merge(by_area, on="lsoa_cd", how="left", validate="one_to_one")
    no_visits = result["trip_equivalents"].isna()
    result["annual_vehicle_km"] = result["observed_vehicle_km"].mask(no_visits, 0.0)
    result["evening_annual_vehicle_km"] = result["observed_evening_vehicle_km"].mask(no_visits, 0.0)
    evening_known_zero = result["observed_evening_vehicle_km"].isna() & result["untimed_trip_equivalents"].eq(0)
    # Zero evening length is evidenced when every visit has a clock and none
    # takes place in the evening, even if some daytime shapes are missing.
    result.loc[evening_known_zero & result["evening_trip_equivalents"].eq(0), "evening_annual_vehicle_km"] = 0.0
    result = result.merge(headways, on="lsoa_cd", how="left", validate="one_to_one")
    result["evening_isolated"] = result["evening_isolated"].astype("boolean")
    if trips["reference"].any():
        reference_areas = db.execute("""
            SELECT DISTINCT lsoa_cd FROM scheduled_visits WHERE reference AND lsoa_cd IS NOT NULL
        """).df()["lsoa_cd"]
        result.loc[~result["lsoa_cd"].isin(reference_areas), "evening_isolated"] = True
    return result, {
        "traced_feed_vehicle_km": float(total[0] or 0),
        "scheduled_trip_departures": float(total[2] or 0),
        "untraced_scheduled_trip_departures": float(total[1] or 0),
        "stop_to_stop_scheduled_trip_departures": float(total[3] or 0),
        "snapshot_calendar_trip_departures": float(total[4] or 0),
        "unallocated_vehicle_km": float((total[0] or 0) - result["annual_vehicle_km"].sum()),
        "unlocated_or_outside_vehicle_km": float(outside),
        "traced_vehicle_km_without_visits": float(without_visits),
    }


def build_vehicle_km(
    archive_path: Path, stop_areas: pd.DataFrame, areas: pd.DataFrame, tfl: pd.DataFrame,
    *, reference_date: str | None = None,
) -> tuple[pd.DataFrame, dict[str, float | str | None]]:
    """Allocate each traceable trip's mileage across all of its stop visits."""
    if stop_areas["stop_id"].duplicated().any():
        raise ValueError("Each BODS stop must map to at most one LSOA")
    with ZipFile(archive_path) as archive, feed_tables(archive) as store:
        info = store.text_table(archive, "feed_info.txt").select("feed_start_date").fetchone()
        start = pd.to_datetime(info[0], format="%Y%m%d")
        store.db.execute("SET threads = 4")
        store.db.execute("SET preserve_insertion_order = false")
        store.db.execute("SET max_temp_directory_size = '6GB'")
        logger.info("Counting snapshot service days and building the representative-week estimate from {}", start.date())
        trips, frequencies, reference_date = _load_trips(archive, store, start, reference_date)
        store.db.register("trip_metadata", trips[["trip_key", "route_id"]])
        logger.info("Measuring BODS shape lengths")
        shapes = _shape_lengths(archive, store)
        # Retain coordinates for stops outside England so the fallback traces
        # the whole trip and the allocation accounts for cross-border visits.
        coords = pd.DataFrame(columns=["stop_id", "lat", "lon"])
        if "stops.txt" in archive.namelist():
            with archive.open("stops.txt") as member:
                coords = pd.read_csv(
                    member, usecols=["stop_id", "stop_lat", "stop_lon"], dtype={"stop_id": str},
                ).rename(columns={"stop_lat": "lat", "stop_lon": "lon"}).drop_duplicates()
            coords[["lat", "lon"]] = coords[["lat", "lon"]].apply(pd.to_numeric, errors="coerce")
        stops = stop_areas[["stop_id", "lsoa_cd"]].merge(coords, how="outer", on="stop_id", validate="one_to_one")
        stops[["lat", "lon"]] = stops[["lat", "lon"]].astype(float)
        logger.info("Reading stop visits for {:,} bus trip templates", len(trips))
        _load_visits(archive, store, trips, frequencies, stops)
        lengths = _trip_lengths(store.db, trips, shapes, areas, tfl)
        logger.info("Allocating traced mileage and measuring reference-day headways")
        result, audit = _aggregate(store.db, trips, lengths, areas)
    audit.update(
        source_archive=Path(archive_path).resolve().name,
        source_snapshot_directory=Path(archive_path).resolve().parent.parent.name,
        period_start=start.date().isoformat(),
        period_end_exclusive=(start + pd.DateOffset(years=1)).date().isoformat(),
        reference_weekday=reference_date,
        representative_week_start=None if reference_date is None else _sample_start(reference_date).date().isoformat(),
        annualisation="Representative-week estimate × service days. Each sampled day is weighted by the "
                      "number of its weekdays in the year from feed start. Sampled GTFS overrides are included. "
                      "Seasonal and separate holiday schedules outside the sample are unmodelled.",
        method="Snapshot calendar mileage is also retained as a coverage diagnostic. "
               "Trip Haversine shape length, London TfL mean directional line trace, or a flagged "
               "straight-line sum between consecutive GTFS stops when neither route trace exists. "
               "Equal share per stop visit including unmatched and outside-England stops in the denominator. "
               "Evening shares use timed stop visits from 18:30 GTFS local clock; untimed visits are counted "
               "in coverage metrics. Area totals represent traceable scheduled mileage.",
    )
    if reference_date is None:
        result[["annual_vehicle_km", "evening_annual_vehicle_km"]] = np.nan
    return result, audit


def _stop_areas(archive_path: Path, boundary_path: Path) -> pd.DataFrame:
    import geopandas as gpd

    areas = gpd.read_file(boundary_path, columns=["LSOA21CD"]).rename(columns={"LSOA21CD": "lsoa_cd"})
    areas = areas.loc[areas["lsoa_cd"].str.startswith("E")].to_crs("EPSG:4326")
    with ZipFile(archive_path) as archive, archive.open("stops.txt") as member:
        stops = pd.read_csv(member, usecols=["stop_id", "stop_lat", "stop_lon"], dtype={"stop_id": str})
    points = gpd.GeoDataFrame(
        stops[["stop_id"]], geometry=gpd.points_from_xy(stops["stop_lon"], stops["stop_lat"]), crs=4326,
    )
    joined = gpd.sjoin(points, areas, predicate="within")[["stop_id", "lsoa_cd"]].drop_duplicates()
    if joined["stop_id"].duplicated().any():
        raise ValueError("Overlapping England boundaries or conflicting stop locations")
    return joined


def main() -> None:
    import json
    import shutil

    from aequitas.analytics.england_schemes import bus_authority_codes, read_dft_bus_stats

    cfg = PipelineConfig()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=cfg.processed_dir / "bods_vehicle_km_lsoa.parquet")
    options = parser.parse_args()
    if shutil.disk_usage(options.output.parent).free < 13 * 1024**3:
        parser.error("Need 13 GiB free for the bounded GTFS working tables and 5 GiB reserve")
    archive = cfg.raw_dir / "bods" / "bods_gtfs_all.zip"
    policy_path = next(
        path for folder in (cfg.processed_dir, cfg.audit_dir)
        if (path := folder / "lsoa_policy_synthesis.parquet").is_file()
    )
    areas = pd.read_parquet(policy_path, columns=["lsoa_cd", "region", "lad_cd"])
    official = read_dft_bus_stats(cfg.raw_dir / "dft_bus_stats")
    areas["bus_authority_cd"] = bus_authority_codes(areas["lad_cd"], official.index)
    stops = _stop_areas(archive, cfg.raw_dir / "boundaries" / "lsoa2021_ew_bsc_v4.geojson")
    result, audit = build_vehicle_km(archive, stops, areas, load_tfl_route_lengths(cfg.raw_dir / "tfl"))
    table = pa.Table.from_pandas(result, preserve_index=False)
    metadata = dict(table.schema.metadata or {})
    metadata[b"aequitas_bods_method"] = json.dumps(audit).encode()
    with NamedTemporaryFile(suffix=".parquet", delete_on_close=False, dir="/private/tmp") as temp:
        pq.write_table(table.replace_schema_metadata(metadata), temp.name)
        Path(temp.name).replace(options.output)
    print(json.dumps(audit, indent=2))


if __name__ == "__main__":
    main()
