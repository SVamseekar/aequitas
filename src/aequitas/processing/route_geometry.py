"""Route geometry processing — Haversine lengths, cross-LA analysis, stop sequences.

Ported from Phase 0 notebook 04a. Streams shapes.txt (3.2GB) in chunks to
avoid OOM. shape_dist_traveled is 100% null in BODS — compute via Haversine.

Cross-LA analysis: spatial join BODS stops → LSOA boundaries, extract LA name
from LSOA21NM (format: "<LA Name> NNN<letter>"), count unique LAs per route.
"""

from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import numpy as np
import pandas as pd
from loguru import logger

from aequitas.core.config import PipelineConfig
from aequitas.core.gtfs_tables import feed_tables
from aequitas.ingestion.bods import load_bods_routes, load_bods_stops, load_bods_trips
from aequitas.ingestion.boundaries import load_region_boundaries
from aequitas.ingestion.tfl_routes import load_tfl_route_lengths, normalise_route_name

_LONDON_LA_NAMES: frozenset[str] = frozenset({
    "Barking and Dagenham",
    "Barnet",
    "Bexley",
    "Brent",
    "Bromley",
    "Camden",
    "City of London",
    "Croydon",
    "Ealing",
    "Enfield",
    "Greenwich",
    "Hackney",
    "Hammersmith and Fulham",
    "Haringey",
    "Harrow",
    "Havering",
    "Hillingdon",
    "Hounslow",
    "Islington",
    "Kensington and Chelsea",
    "Kingston upon Thames",
    "Lambeth",
    "Lewisham",
    "Merton",
    "Newham",
    "Redbridge",
    "Richmond upon Thames",
    "Southwark",
    "Sutton",
    "Tower Hamlets",
    "Waltham Forest",
    "Wandsworth",
    "Westminster",
})


EARTH_RADIUS_KM = 6371.0


def _haversine_km(lat1: np.ndarray, lon1: np.ndarray, lat2: np.ndarray, lon2: np.ndarray) -> np.ndarray:
    """Vectorised Haversine distance in km."""
    dlat = np.radians(lat2 - lat1)
    dlon = np.radians(lon2 - lon1)
    a = np.sin(dlat / 2) ** 2 + np.cos(np.radians(lat1)) * np.cos(np.radians(lat2)) * np.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_KM * np.arcsin(np.sqrt(a))


def _compute_shape_lengths(zip_path: Path, chunk_size: int = 500_000) -> pd.DataFrame:
    """Stream shapes.txt in chunks → per shape_id total length in km.

    BODS shape_dist_traveled is 100% null — compute via Haversine.
    """
    logger.info("Streaming shapes.txt to compute Haversine lengths")
    shape_lengths: dict[str, float] = {}

    with ZipFile(zip_path) as zf, feed_tables(zf) as store:
        with store.csv_rows(zf, "shapes.txt"):
            reader = store.db.execute("""
                SELECT shape_id, shape_pt_lat, shape_pt_lon, shape_pt_sequence FROM csv_rows
            """).to_arrow_reader(chunk_size)
            chunk_num = 0
            # Accumulate points per shape across chunks
            shape_points: dict[str, list[tuple[float, float]]] = {}
            for batch in reader:
                chunk = batch.to_pandas()
                for col in ("shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"):
                    chunk[col] = pd.to_numeric(chunk[col], errors="coerce")
                chunk_num += 1
                if chunk_num % 10 == 0:
                    logger.info("  shapes.txt chunk {}, processed {} shapes so far", chunk_num, len(shape_points))
                chunk = chunk.sort_values(["shape_id", "shape_pt_sequence"])
                for shape_id, grp in chunk.groupby("shape_id"):
                    pts = list(zip(grp["shape_pt_lat"].values, grp["shape_pt_lon"].values))
                    if shape_id not in shape_points:
                        shape_points[shape_id] = pts
                    else:
                        shape_points[shape_id].extend(pts)

    logger.info("Computing Haversine lengths for {} shapes", len(shape_points))
    for shape_id, pts in shape_points.items():
        if len(pts) < 2:
            shape_lengths[shape_id] = 0.0
            continue
        lats = np.array([p[0] for p in pts])
        lons = np.array([p[1] for p in pts])
        dists = _haversine_km(lats[:-1], lons[:-1], lats[1:], lons[1:])
        shape_lengths[shape_id] = float(dists.sum())

    if not shape_lengths:
        return pd.DataFrame(
            {"shape_id": pd.Series(dtype=str), "length_km": pd.Series(dtype=float)}
        )
    return pd.DataFrame({
        "shape_id": list(shape_lengths.keys()),
        "length_km": list(shape_lengths.values()),
    })


def _load_lsoa_region_lookup(cfg: PipelineConfig) -> dict[str, str]:
    """Load LSOA21CD -> ONS region name lookup from processed or audit parquets."""
    for directory in (cfg.processed_dir, cfg.audit_dir):
        path = directory / "lsoa_policy_synthesis.parquet"
        if path.exists():
            df = pd.read_parquet(path, columns=["lsoa_cd", "region"]).dropna(subset=["lsoa_cd", "region"])
            return dict(zip(df["lsoa_cd"].astype(str), df["region"].astype(str)))
    return {}


def merge_tfl_route_lengths(
    routes_df: pd.DataFrame, tfl_df: pd.DataFrame
) -> tuple[pd.DataFrame, dict[str, int | float]]:
    """Fill missing London bus ``length_km`` from TfL route traces.

    Only London bus routes (``primary_region == "London"`` and GTFS
    ``route_type == 3`` when ``route_type`` is present) lacking valid BODS
    shape geometry are eligible. Join key is normalised ``route_short_name``
    (stripped, uppercased) against TfL line names/IDs. Unmatched routes remain
    ``NaN`` (null), never ``0.0`` or a national fallback, and ``has_geometry``
    is recomputed from the combined ``length_km > 0``.
    """
    result = routes_df.copy()
    for col in ("length_km", "mean_length_km", "min_length_km"):
        if col not in result.columns:
            result[col] = np.nan
    if "n_shapes" not in result.columns:
        result["n_shapes"] = 0

    is_london = (
        result["primary_region"].eq("London")
        if "primary_region" in result.columns
        else pd.Series(False, index=result.index)
    )
    is_bus = (
        result["route_type"].astype(str).str.strip().isin({"3", "3.0"})
        if "route_type" in result.columns
        else pd.Series(True, index=result.index)
    )
    missing_bods = result["length_km"].isna() | (result["length_km"] <= 0)
    eligible = is_london & is_bus & missing_bods

    matched_mask = pd.Series(False, index=result.index)
    if not tfl_df.empty and eligible.any():
        valid_tfl = tfl_df[tfl_df["length_km"].notna() & (tfl_df["length_km"] > 0)].copy()
        if not valid_tfl.empty:
            if "route_short_name_norm" in valid_tfl.columns:
                valid_tfl["_join_key"] = valid_tfl["route_short_name_norm"].map(normalise_route_name)
            elif "tfl_line_name" in valid_tfl.columns:
                valid_tfl["_join_key"] = valid_tfl["tfl_line_name"].map(normalise_route_name)
            else:
                valid_tfl["_join_key"] = valid_tfl["tfl_line_id"].map(normalise_route_name)
            valid_tfl = (
                valid_tfl[valid_tfl["_join_key"] != ""]
                .sort_values("length_km", ascending=False)
                .drop_duplicates(subset=["_join_key"])
                .set_index("_join_key")
            )

            keys = result.loc[eligible, "route_short_name"].map(normalise_route_name)
            hit_keys = keys[keys.isin(valid_tfl.index)]
            if not hit_keys.empty:
                matched_mask.loc[hit_keys.index] = True
                result.loc[hit_keys.index, "length_km"] = hit_keys.map(valid_tfl["length_km"]).astype(float)
                if "mean_length_km" in valid_tfl.columns:
                    result.loc[hit_keys.index, "mean_length_km"] = hit_keys.map(valid_tfl["mean_length_km"]).astype(float)
                if "min_length_km" in valid_tfl.columns:
                    result.loc[hit_keys.index, "min_length_km"] = hit_keys.map(valid_tfl["min_length_km"]).astype(float)
                if "n_shapes" in valid_tfl.columns:
                    result.loc[hit_keys.index, "n_shapes"] = hit_keys.map(valid_tfl["n_shapes"]).astype(int)

    # Zero-length shapes carry no valid geometry; keep null rather than 0.0
    zero_len = result["length_km"].notna() & (result["length_km"] <= 0)
    if zero_len.any():
        result.loc[zero_len, ["length_km", "mean_length_km", "min_length_km"]] = np.nan
    result["has_geometry"] = result["length_km"].notna() & (result["length_km"] > 0)

    london_total = int(is_london.sum())
    london_bus_total = int((is_london & is_bus).sum())
    london_tfl_matched = int(matched_mask.sum())
    london_with_geometry = int((is_london & result["has_geometry"]).sum())
    match_rate = london_with_geometry / london_total if london_total else 0.0
    bus_match_rate = london_tfl_matched / london_bus_total if london_bus_total else 0.0

    logger.info(
        "TfL route geometry join: {}/{} London routes with geometry ({:.1%}); "
        "{}/{} London bus routes matched TfL ({:.1%})",
        london_with_geometry,
        london_total,
        match_rate,
        london_tfl_matched,
        london_bus_total,
        bus_match_rate,
    )
    stats: dict[str, int | float] = {
        "london_total": london_total,
        "london_bus_total": london_bus_total,
        "london_tfl_matched": london_tfl_matched,
        "london_with_geometry": london_with_geometry,
        "match_rate": match_rate,
        "bus_match_rate": bus_match_rate,
    }
    return result, stats


def compute_route_geometries(cfg: PipelineConfig) -> pd.DataFrame:
    """Compute route geometries: lengths, cross-LA flags, stop counts.

    Algorithm:
    1. Stream shapes.txt → Haversine length per shape_id
    2. trips.txt → map shape_id to route_id (canonical = max length variant)
    3. Spatial join: route stops → LA boundaries → n_las, cross_la flag
    4. routes.txt → merge metadata

    Returns DataFrame with columns matching Phase 0 route_geometries.parquet schema.
    """
    zip_path = cfg.raw_dir / "bods" / "bods_gtfs_all.zip"

    # Load routes + trips
    routes = load_bods_routes(zip_path)
    trips = load_bods_trips(zip_path)

    # Compute shape lengths
    shape_df = _compute_shape_lengths(zip_path, chunk_size=cfg.shapes_chunk_size)
    logger.info("Shape lengths computed: {} shapes", len(shape_df))

    # Link trips → shapes: for each route, find the shape with max length (canonical)
    valid_shape = trips["shape_id"].notna() & (trips["shape_id"].astype(str).str.strip() != "")
    trip_shapes = trips.loc[valid_shape, ["route_id", "shape_id"]].drop_duplicates()
    trip_shapes = trip_shapes.merge(shape_df, on="shape_id", how="left")

    # For each route: take max-length shape as canonical
    route_shapes = (
        trip_shapes.groupby("route_id")
        .agg(
            length_km=("length_km", "max"),
            mean_length_km=("length_km", "mean"),
            min_length_km=("length_km", "min"),
            n_shapes=("shape_id", "nunique"),
        )
        .reset_index()
    )

    # Stop count per route from stop sequences
    logger.info("Computing stop counts per route from stop_times.txt")
    with ZipFile(zip_path) as zf, feed_tables(zf) as store:
        store.stop_times(zf, "stop_times.txt")
        trip_routes = trips[["trip_id", "route_id"]].drop_duplicates("trip_id", keep="last")
        store.db.register("trip_routes", trip_routes)
        try:
            route_stops_df = store.db.execute("""
                SELECT DISTINCT t.route_id, s.stop_id FROM stop_times s
                JOIN trip_routes t ON s.trip_id = CAST(t.trip_id AS VARCHAR)
            """).fetchdf()
        finally:
            store.db.unregister("trip_routes")
    stop_count_df = route_stops_df.groupby("route_id").size().reset_index(name="stop_count")

    # Cross-LA analysis: spatial join BODS stops → LSOA boundaries → LA name
    # Methodology matches Phase 0 notebook 04a exactly.
    logger.info("Computing cross-LA analysis via spatial join of stops to LSOA boundaries")

    # Load BODS stops (England bbox filter)
    bods_stops = load_bods_stops(zip_path, coordinates_only=True)
    with ZipFile(zip_path) as zf:
        agency_df: pd.DataFrame | None = None
        if "agency.txt" in zf.namelist():
            with zf.open("agency.txt") as f:
                agency_df = pd.read_csv(
                    f, usecols=["agency_id", "agency_name"], dtype=str,
                    keep_default_na=False, na_values=[""],
                )

    # England bbox filter
    bods_stops = bods_stops[
        bods_stops["stop_lat"].between(49.8, 55.9)
        & bods_stops["stop_lon"].between(-6.5, 1.9)
    ].copy()

    # Spatial join stops → LSOA boundaries
    lsoa_gdf = gpd.read_file(cfg.raw_dir / "boundaries" / "lsoa_2021_england_buc.geojson")[
        ["LSOA21CD", "LSOA21NM", "geometry"]
    ]
    # Extract LA name from LSOA21NM: strip trailing " NNN[A-Z]" pattern
    lsoa_gdf["la_name"] = lsoa_gdf["LSOA21NM"].str.replace(r"\s+\d+[A-Z]$", "", regex=True).str.strip()

    stops_gdf = gpd.GeoDataFrame(
        bods_stops[["stop_id", "stop_lat", "stop_lon"]],
        geometry=gpd.points_from_xy(bods_stops["stop_lon"], bods_stops["stop_lat"]),
        crs="EPSG:4326",
    ).to_crs("EPSG:27700")
    lsoa_27700 = lsoa_gdf.to_crs("EPSG:27700")

    stops_with_lsoa = gpd.sjoin(
        stops_gdf, lsoa_27700[["LSOA21CD", "la_name", "geometry"]], how="left", predicate="within"
    )[["stop_id", "LSOA21CD", "la_name"]]

    # Build stop → LA lookup
    stop_to_la = stops_with_lsoa[["stop_id", "la_name"]].dropna(subset=["la_name"]).drop_duplicates()

    route_stops_la = route_stops_df.merge(stop_to_la, on="stop_id", how="left")

    route_la_counts = (
        route_stops_la.dropna(subset=["la_name"])
        .groupby("route_id")["la_name"]
        .nunique()
        .reset_index()
        .rename(columns={"la_name": "n_las"})
    )

    la_df = route_la_counts.copy()
    la_df["cross_la"] = la_df["n_las"] > 1

    # Assign primary_region per route (modal stop region)
    regions_path = cfg.raw_dir / "boundaries" / "regions_2021_england_buc.geojson"
    if regions_path.exists():
        regions_27700 = load_region_boundaries(cfg.raw_dir / "boundaries").to_crs("EPSG:27700")
        stops_with_region = gpd.sjoin(
            stops_gdf, regions_27700[["region_name", "geometry"]], how="left", predicate="within"
        )[["stop_id", "region_name"]].rename(columns={"region_name": "region"})
    else:
        lsoa_to_region = _load_lsoa_region_lookup(cfg)
        stops_with_region = stops_with_lsoa[["stop_id", "LSOA21CD", "la_name"]].copy()
        stops_with_region["region"] = (
            stops_with_region["LSOA21CD"].astype(str).map(lsoa_to_region).astype(object)
        )
        london_mask = stops_with_region["region"].isna() & stops_with_region["la_name"].isin(_LONDON_LA_NAMES)
        stops_with_region.loc[london_mask, "region"] = "London"
        stops_with_region = stops_with_region[["stop_id", "region"]]

    stop_to_region = stops_with_region.dropna(subset=["region"]).drop_duplicates(subset=["stop_id"])
    route_region_df = (
        route_stops_df.merge(stop_to_region, on="stop_id", how="left")
        .dropna(subset=["region"])
        .groupby("route_id")["region"]
        .agg(lambda s: s.mode().iloc[0])
        .reset_index()
        .rename(columns={"region": "primary_region"})
    )

    # Merge everything onto routes
    base_cols = ["route_id", "route_short_name", "route_long_name", "agency_id"]
    if "route_type" in routes.columns:
        base_cols.append("route_type")
    result = routes[base_cols].copy()
    if agency_df is not None:
        result = result.merge(agency_df.drop_duplicates("agency_id"), on="agency_id", how="left")
    result = result.merge(route_shapes, on="route_id", how="left")
    result = result.merge(stop_count_df, on="route_id", how="left")
    result = result.merge(la_df, on="route_id", how="left")
    result = result.merge(route_region_df, on="route_id", how="left")

    # Fill missing London bus lengths from cached TfL traces (unmatched stay null)
    tfl_df = load_tfl_route_lengths(cfg.raw_dir / "tfl")
    result, _ = merge_tfl_route_lengths(result, tfl_df)
    if "route_type" in result.columns:
        result = result.drop(columns=["route_type"])

    # Fill integer/boolean defaults for non-length fields; untraced length_km stays null
    result["n_shapes"] = result["n_shapes"].fillna(0).astype(int)
    result["n_las"] = result["n_las"].fillna(1).astype(int)
    result["cross_la"] = result["cross_la"].fillna(False)
    result["stop_count"] = result["stop_count"].fillna(0).astype(int)

    n_geom = result["has_geometry"].sum()
    n_cross = result["cross_la"].sum()
    mean_len = result[result["has_geometry"]]["length_km"].mean()
    logger.info(
        "Route geometries: {} routes, {} with geometry, {} cross-LA, mean length {:.1f} km",
        len(result), n_geom, n_cross, mean_len,
    )
    return result.reset_index(drop=True)
