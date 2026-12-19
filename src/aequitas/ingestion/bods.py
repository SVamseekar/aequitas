"""BODS GTFS ingestion — routes, trips, stops, calendar from zip.

Reads from the bulk GTFS archive. stop_times.txt (5.8GB) and shapes.txt (3.2GB)
are NOT loaded here — they're streamed in processing stages that need them.
"""

from pathlib import Path
from zipfile import ZipFile

import pandas as pd
from loguru import logger

from aequitas.core.gtfs_tables import feed_tables


def _read_from_zip(
    zip_path: Path,
    filename: str,
    id_columns: tuple[str, ...],
    *,
    usecols: list[str] | None = None,
) -> pd.DataFrame:
    """Read GTFS IDs as text and treat only empty IDs as missing."""
    with ZipFile(zip_path) as zf, zf.open(filename) as f:
        # Converters bypass pandas' NA tokens and type inference for IDs only.
        return pd.read_csv(
            f, converters=dict.fromkeys(id_columns, lambda value: value or None),
            usecols=usecols,
        )


def load_bods_routes(zip_path: Path) -> pd.DataFrame:
    """Load routes.txt from BODS GTFS zip.

    Returns all routes as-is. Deduplication happens in processing stage.
    Ground truth: 13,099 unique route_ids.
    """
    logger.info("Loading BODS routes from {}", zip_path)
    df = _read_from_zip(zip_path, "routes.txt", ("route_id", "agency_id", "network_id"))
    logger.info("BODS routes loaded: {}", len(df))
    return df


def load_bods_trips(zip_path: Path) -> pd.DataFrame:
    """Load trips.txt from BODS GTFS zip.

    Ground truth: 1,752,443 trips.
    """
    logger.info("Loading BODS trips from {}", zip_path)
    with ZipFile(zip_path) as zf, feed_tables(zf) as store:
        store.text_table(zf, "trips.txt")
        df = store.db.table("trips").df()
    # Infer numeric columns as pandas did, but keep join identifiers as written.
    id_columns = ["route_id", "service_id", "trip_id", "block_id", "shape_id"]
    for col in df.columns.difference(id_columns):
        try:
            df[col] = pd.to_numeric(df[col])
        except ValueError:
            pass
    logger.info("BODS trips loaded: {}", len(df))
    return df


def load_bods_stops(zip_path: Path, *, coordinates_only: bool = False) -> pd.DataFrame:
    """Load stops.txt from BODS GTFS zip.

    Ground truth: 310,598 unique stop_ids.
    """
    logger.info("Loading BODS stops from {}", zip_path)
    coordinates = ["stop_lat", "stop_lon"]
    df = _read_from_zip(
        zip_path, "stops.txt", ("stop_id", "zone_id", "parent_station", "level_id"),
        usecols=["stop_id", *coordinates] if coordinates_only else None,
    )
    for col in df.columns.intersection(coordinates):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    logger.info("BODS stops loaded: {} rows, {} unique stop_ids", len(df), df["stop_id"].nunique())
    return df


def load_bods_calendar(zip_path: Path) -> pd.DataFrame:
    """Load calendar.txt from BODS GTFS zip."""
    logger.info("Loading BODS calendar from {}", zip_path)
    df = _read_from_zip(zip_path, "calendar.txt", ("service_id",))
    logger.info("BODS calendar loaded: {} services", len(df))
    return df
