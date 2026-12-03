"""Route trip frequency intermediate — per-route daily trip counts from BODS.

Computes `n_trips_per_day` per route_id from BODS trips active on the GTFS
reference weekday. Joins route_short_name, agency_name, and primary_region
from route_geometries.parquet for display/filtering.

Output contract (consumed by b4_route_frequency):
    route_id, n_trips_per_day, route_short_name, agency_name, primary_region
"""

from zipfile import ZipFile

import pandas as pd
from loguru import logger

from aequitas.core.config import PipelineConfig
from aequitas.core.gtfs_calendar import load_trip_flags, read_frequencies, trip_departure_counts
from aequitas.core.gtfs_tables import feed_tables
from aequitas.ingestion.bods import load_bods_routes

# GTFS route_type 3 = Bus. BODS includes other modes (rail, tube, DLR, coach,
# tram, ferry) under the same trips.txt — restricting to type 3 matches the
# ground-truth "13,099 unique BODS routes" (ground truth) and avoids non-bus
# services (e.g. London Underground, DLR) dominating the frequency ranking.
_BUS_ROUTE_TYPE = 3


def compute_route_trip_frequency(cfg: PipelineConfig) -> pd.DataFrame:
    """Build the route_id -> n_trips_per_day intermediate.

    Counts daily trips per bus route (GTFS route_type == 3) from BODS GTFS
    trips.txt on the reference weekday. Joins display and filtering fields
    from route_geometries.parquet.

    Args:
        cfg: Pipeline config — provides raw_dir for the BODS zip and
            audit_dir for route_geometries.parquet.

    Returns:
        DataFrame with columns: route_id, n_trips_per_day, route_short_name,
        agency_name, primary_region.
    """
    zip_path = cfg.raw_dir / "bods" / "bods_gtfs_all.zip"
    with ZipFile(zip_path) as zf, feed_tables(zf) as store:
        store.text_table(zf, "trips.txt")
        trips = store.db.execute("SELECT trip_id, service_id, route_id FROM trips").fetchdf()
        trips = trips.fillna("").drop_duplicates("trip_id")
        # routes.txt uses inferred numeric IDs when the entire column is numeric.
        try:
            trips["route_id"] = pd.to_numeric(trips["route_id"])
        except ValueError:
            pass
        frequencies = read_frequencies(zf)
        flags = load_trip_flags(zf, trips, country="england", frequencies=frequencies)
    routes = load_bods_routes(zip_path)

    bus_route_ids = set(routes.loc[routes["route_type"] == _BUS_ROUTE_TYPE, "route_id"])
    trips = trips.loc[
        trips["route_id"].isin(bus_route_ids) & trips["trip_id"].isin(flags.index[flags["weekday"]])
    ]

    routes_by_trip = trips.set_index("trip_id")["route_id"]
    departures = trip_departure_counts(routes_by_trip.index, frequencies)
    counts = departures.groupby(routes_by_trip).sum().reset_index(name="n_trips_per_day")
    logger.info(
        "route_trip_frequency: {} routes, n_trips_per_day min={}, median={}, max={}",
        len(counts),
        counts["n_trips_per_day"].min(),
        counts["n_trips_per_day"].median(),
        counts["n_trips_per_day"].max(),
    )

    route_geometries = pd.read_parquet(cfg.audit_dir / "route_geometries.parquet")
    join_cols = ["route_id", "route_short_name", "agency_name", "primary_region"]
    available_cols = [c for c in join_cols if c in route_geometries.columns]
    result = counts.merge(route_geometries[available_cols], on="route_id", how="left")

    n_unmatched = result["primary_region"].isna().sum() if "primary_region" in result.columns else 0
    if n_unmatched:
        logger.warning(
            "route_trip_frequency: {} routes have no match in route_geometries", n_unmatched
        )

    result.attrs.update(flags.attrs)
    return result
