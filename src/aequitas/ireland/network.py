"""Republic of Ireland route geometry, scheduled service and operator concentration."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from loguru import logger
from shapely.geometry import LineString
from shapely.geometry.base import BaseGeometry

from aequitas.analytics.route_distributions import network_charts
from aequitas.core.gtfs_calendar import (
    REFERENCE_DATES,
    load_trip_flags,
    read_frequencies,
    reference_provenance,
    stop_visit_store,
    trip_departure_counts,
)
from aequitas.core.gtfs_tables import FeedTables, feed_tables
from aequitas.intelligence.calculators import describe_distribution
from aequitas.ireland.constants import (
    COUNTY_NAME_BY_SLUG,
    northern_ireland_outline,
    slug_county,
)
from aequitas.ireland.process import (
    ITM,
    WALK_M,
    _read_tfi_stops,
    _scheduled_tfi_trips,
    _tfi_geography_path,
    clip_republic_stops,
)
from aequitas.netherlands.network import operator_concentration
from aequitas.processing.route_geometry import _haversine_km
from aequitas.processing.route_urban_rural import _classify_route


def _read_routes(zf: ZipFile, names: dict[str, str], store: FeedTables) -> pd.DataFrame:
    routes = store.text_table(zf, names["routes.txt"]).df().drop_duplicates("route_id")
    agencies = store.text_table(zf, names["agency.txt"]).df()
    names_by_id = (
        agencies.dropna(subset=["agency_id"]).drop_duplicates("agency_id")
        .set_index("agency_id")["agency_name"]
        if "agency_id" in agencies else pd.Series(dtype=str)
    )
    if len(agencies) == 1 and names_by_id.empty:
        names_by_id.loc["unknown"] = agencies["agency_name"].iloc[0]
    default_id = names_by_id.index[0] if len(agencies) == len(names_by_id) == 1 else "unknown"
    routes["agency_id"] = routes.get("agency_id", pd.Series(index=routes.index, dtype=str))
    routes["agency_id"] = routes["agency_id"].replace("", None).fillna(default_id)
    routes["agency_name"] = routes["agency_id"].map(names_by_id).fillna(routes["agency_id"])
    for name in ("route_short_name", "route_long_name", "route_type"):
        if name not in routes:
            routes[name] = pd.NA
    return routes[[
        "route_id", "route_short_name", "route_long_name", "route_type", "agency_id", "agency_name",
    ]]


def _load_counties(path: Path) -> gpd.GeoDataFrame:
    counties = gpd.read_file(path)
    column = next(key for key in ("COUNTY_SLUG", "COUNTY", "ENGLISH") if key in counties)
    counties["region"] = counties[column].str.lower().map(slug_county)
    counties = counties.loc[counties["region"].isin(COUNTY_NAME_BY_SLUG), ["region", "geometry"]]
    counties = counties.to_crs(ITM)
    counties["geometry"] = counties.geometry.make_valid()
    return counties.dissolve(by="region", as_index=False)


def _assign_stop_areas(
    stops: gpd.GeoDataFrame, small_areas: Path, saps: Path | None,
) -> pd.DataFrame:
    areas = gpd.read_file(small_areas, columns=["SA_GUID_2022", "SA_NUTS1"])
    areas = areas.loc[areas["SA_NUTS1"].eq("IE0")].rename(columns={"SA_GUID_2022": "sa_code"})
    areas = areas[["sa_code", "geometry"]].to_crs(ITM)
    areas["sa_code"] = areas["sa_code"].str.lower()
    matched = stops.sjoin(areas, predicate="covered_by")[["stop_id", "sa_code"]]
    # A stop just outside a generalised boundary may match the nearest SA within 400 m.
    unmatched = stops.loc[~stops["stop_id"].isin(matched["stop_id"])]
    nearby = unmatched.sjoin_nearest(areas, max_distance=WALK_M)[["stop_id", "sa_code"]]
    result = (
        pd.concat([matched, nearby]).sort_values("sa_code").drop_duplicates("stop_id")
    )
    lookup = _saps_urban_rural(saps) if saps is not None else None
    if lookup is not None:
        result["urban_rural"] = result["sa_code"].map(lookup)
    return result


def _saps_urban_rural(saps: Path) -> pd.Series | None:
    """CSO urban/rural category by Small Area GUID; None when the file lacks either column."""
    sap = pd.read_csv(saps, usecols=lambda col: col in {"GUID", "SA_GUID_2022", "UR_Category"})
    guid = next((col for col in ("GUID", "SA_GUID_2022") if col in sap), None)
    if guid is None or "UR_Category" not in sap:
        logger.warning("SAPS file {} has no Small Area GUID or UR_Category; urban/rural left null",
                       saps.name)
        return None
    category = pd.to_numeric(sap["UR_Category"], errors="coerce")
    classes = dict.fromkeys((1, 2, 3), "Urban") | dict.fromkeys((4, 5, 6), "Rural")
    urban_rural = category.map(classes)
    return pd.Series(urban_rural.to_numpy(), index=sap[guid].astype(str).str.lower())


def _stop_geography(
    stops: pd.DataFrame,
    counties: gpd.GeoDataFrame | None,
    small_areas: Path | None,
    saps: Path | None,
) -> pd.DataFrame:
    if counties is None:
        return clip_republic_stops(stops)[["stop_id"]].assign(region=pd.NA)
    points = gpd.GeoDataFrame(
        stops[["stop_id"]], geometry=gpd.points_from_xy(stops["stop_lon"], stops["stop_lat"]),
        crs=4326,
    ).to_crs(ITM)
    domestic = (
        points.sjoin(counties, predicate="covered_by")[["stop_id", "region", "geometry"]]
        .sort_values("region").drop_duplicates("stop_id")
    )
    result = domestic[["stop_id", "region"]]
    if small_areas is not None:
        result = result.merge(_assign_stop_areas(domestic, small_areas, saps), how="left")
    return pd.DataFrame(result)


def _route_stops(store: FeedTables, trips: pd.DataFrame, stops: pd.DataFrame) -> pd.DataFrame:
    store.db.register("tfi_trips", trips[["trip_id", "route_id"]])
    store.db.register("tfi_stops", stops[["stop_id"]])
    try:
        links = store.db.execute("""
            SELECT DISTINCT t.route_id, s.stop_id
            FROM stop_times s JOIN tfi_trips t USING (trip_id)
            SEMI JOIN tfi_stops USING (stop_id)
        """).df()
    finally:
        store.db.unregister("tfi_trips")
        store.db.unregister("tfi_stops")
    return links.merge(stops, on="stop_id", validate="many_to_one")


def _trace_km(xy: np.ndarray) -> float:
    lon, lat = xy.T
    return float(_haversine_km(lat[:-1], lon[:-1], lat[1:], lon[1:]).sum())


def _in_country_km(trace: BaseGeometry) -> float:
    if trace.is_empty:
        return 0.0
    if trace.geom_type == "LineString":
        return _trace_km(np.asarray(trace.coords))
    if trace.geom_type in {"MultiLineString", "GeometryCollection"}:
        return sum(_in_country_km(part) for part in shapely.get_parts(trace))
    return 0.0


def _shape_km(xy: np.ndarray, republic: BaseGeometry | None, *, must_clip: bool) -> float:
    """Shape length inside the Republic: clip calls abroad and corridors that leave it."""
    if republic is None:
        return _trace_km(xy)
    line = LineString(xy)
    if must_clip:
        return _in_country_km(line.intersection(republic))
    if republic.covers(line):
        return _trace_km(xy)
    # Generalised county polygons cut coasts; only the stretch inside Northern Ireland
    # is abroad. Sea and coastline slivers stay in the route length.
    return _trace_km(xy) - _in_country_km(line.intersection(northern_ireland_outline()))


def _route_lengths(
    zf: ZipFile, member: str | None, store: FeedTables, trips: pd.DataFrame,
    counties: gpd.GeoDataFrame | None,
) -> pd.DataFrame:
    variants = trips[["route_id", "shape_id"]].dropna().drop_duplicates()
    lengths: dict[str, float] = {}
    if member is not None and not variants.empty:
        clip_shapes = set(trips.loc[trips["has_outside_calls"], "shape_id"])
        republic = counties.to_crs(4326).geometry.union_all() if counties is not None else None
        if republic is not None:
            shapely.prepare(republic)
        store.db.register("tfi_shape_ids", variants[["shape_id"]].drop_duplicates())
        try:
            with store.csv_rows(zf, member) as columns:
                required = {"shape_id", "shape_pt_lon", "shape_pt_lat", "shape_pt_sequence"}
                if required <= columns:
                    batches = store.db.execute("""
                        SELECT shape_id, list([lon, lat] ORDER BY seq) AS points
                        FROM (
                            SELECT shape_id, try_cast(shape_pt_lon AS DOUBLE) AS lon,
                                   try_cast(shape_pt_lat AS DOUBLE) AS lat,
                                   try_cast(shape_pt_sequence AS BIGINT) AS seq
                            FROM csv_rows SEMI JOIN tfi_shape_ids USING (shape_id)
                        )
                        GROUP BY shape_id
                        HAVING count(*) > 1 AND count(seq) = count(*)
                            AND count(*) FILTER (WHERE lat BETWEEN -90 AND 90
                                AND lon BETWEEN -180 AND 180) = count(*)
                    """).to_arrow_reader(64)
                    for batch in batches:
                        for shape_id, points in zip(*batch.columns, strict=True):
                            key = shape_id.as_py()
                            xy = np.asarray(points.as_py())
                            km = _shape_km(xy, republic, must_clip=key in clip_shapes)
                            if np.isfinite(km) and km > 0:
                                lengths[key] = km
        finally:
            store.db.unregister("tfi_shape_ids")
    valid = variants.assign(km=variants["shape_id"].map(lengths)).dropna(subset=["km"])
    return valid.groupby("route_id").agg(
        length_km=("km", "max"),
        mean_length_km=("km", "mean"),
        min_length_km=("km", "min"),
        n_shapes=("km", "size"),
    ).reset_index()


def _route_topology(routes: pd.DataFrame, calls: pd.DataFrame) -> pd.DataFrame:
    routes = routes.copy()
    routes["stop_count"] = routes["route_id"].map(calls.groupby("route_id").size()).astype("Int64")
    by_county = calls.dropna(subset=["region"]).groupby(["route_id", "region"]).size()
    primary = (
        by_county.reset_index(name="n")
        .sort_values(["n", "region"], ascending=[False, True])
        .drop_duplicates("route_id").set_index("route_id")["region"]
    )
    routes["primary_region"] = routes["route_id"].map(primary).astype("string")
    routes["n_counties"] = routes["route_id"].map(by_county.groupby(level=0).size()).astype("Int64")
    routes["cross_county"] = routes["n_counties"].gt(1)
    routes["n_las"] = routes["n_counties"]
    routes["cross_la"] = routes["cross_county"]
    classes = pd.Series(dtype=str)
    if "urban_rural" in calls:
        known = calls.dropna(subset=["urban_rural"])
        classes = known.groupby("route_id")["urban_rural"].agg(_classify_route)
    routes["urban_rural_classification"] = routes["route_id"].map(classes).astype("string")
    return routes


def _route_frequency(
    zf: ZipFile,
    member: str,
    trips: pd.DataFrame,
    routes: pd.DataFrame,
    stops: pd.DataFrame,
) -> pd.DataFrame:
    frequencies = read_frequencies(zf)
    flags = load_trip_flags(zf, trips, country="ireland", frequencies=frequencies)
    reference_weekday = flags.attrs[REFERENCE_DATES][Path(str(zf.filename)).name]["weekday"]
    result = routes[["route_id", "route_short_name", "agency_name", "primary_region"]].copy()
    result["route_short_name"] = (
        result["route_short_name"].fillna(routes["route_long_name"]).fillna(result["route_id"])
    )
    result["reference_weekday"] = pd.Series(reference_weekday, index=result.index, dtype="string")
    result = result.assign(n_trips_per_day=pd.NA, first_service_min=pd.NA, last_service_min=pd.NA)
    if reference_weekday is not None:
        active = trips.loc[trips["trip_id"].isin(flags.index[flags["weekday"]])]
        route_ids = active.set_index("trip_id")["route_id"]
        counts = trip_departure_counts(route_ids.index, frequencies).groupby(route_ids).sum()
        result["n_trips_per_day"] = result["route_id"].map(counts).fillna(0)
        templates = route_ids.index.intersection(frequencies)
        with stop_visit_store(
            zf, member, route_ids.index, frequencies, templates, chunk_size=400_000,
        ) as db:
            db.register("tfi_weekday_routes", active[["trip_id", "route_id"]])
            db.register("tfi_weekday_stops", stops[["stop_id"]])
            try:
                span = db.execute("""
                    SELECT route_id, min(dep_min) AS first_service_min,
                           max(dep_min) AS last_service_min
                    FROM stop_visits JOIN tfi_weekday_routes USING (trip_id)
                    SEMI JOIN tfi_weekday_stops USING (stop_id)
                    WHERE dep_min >= 0 GROUP BY route_id
                """).df().set_index("route_id")
            finally:
                db.unregister("tfi_weekday_routes")
                db.unregister("tfi_weekday_stops")
        for col in span:
            result[col] = result["route_id"].map(span[col])
    result = result.astype(dict.fromkeys(
        ("n_trips_per_day", "first_service_min", "last_service_min"), "Int64",
    ))
    result.attrs.update(reference_provenance(flags))
    return result


def _county_summary(
    routes: pd.DataFrame, calls: pd.DataFrame, counties: gpd.GeoDataFrame,
) -> tuple[pd.DataFrame, dict]:
    links = calls[["route_id", "region"]].drop_duplicates().merge(routes, on="route_id")
    by_county = {region: operator_concentration(group) for region, group in links.groupby("region")}
    counts = counties[["region"]].copy()
    counts["area_km2"] = counties.area / 1_000_000
    route_counts = links.groupby("region").size()
    counts["route_count"] = counts["region"].map(route_counts).fillna(0).astype(int)
    area = counts["area_km2"].where(counts["area_km2"] > 0)
    counts["routes_per_km2"] = counts["route_count"] / area
    for region in counts["region"]:
        if region not in by_county:
            by_county[region] = operator_concentration(routes.iloc[:0])
    return counts, by_county


def _summarize(
    routes: pd.DataFrame, frequency: pd.DataFrame, calls: pd.DataFrame,
    counties: gpd.GeoDataFrame | None,
) -> dict:
    lengths = routes["length_km"].dropna()
    stop_counts = routes["stop_count"].dropna()
    crossing = routes["cross_county"].dropna()
    classes = routes["urban_rural_classification"].value_counts(normalize=True)
    mix = {f"pct_{kind}": float(classes.get(kind, 0) * 100) if len(classes) else None
           for kind in ("urban", "rural", "mixed")}
    urban, rural = mix["pct_urban"], mix["pct_rural"]
    ranked = frequency.loc[frequency["n_trips_per_day"].gt(0)]
    top = ranked.sort_values(["n_trips_per_day", "route_id"], ascending=[False, True]).head(5)
    bottom = ranked.drop(index=top.index).sort_values(["n_trips_per_day", "route_id"]).head(5)
    network = {
        **operator_concentration(routes),
        **reference_provenance(frequency),
        "route_geometries": routes,
        "route_frequency": frequency,
        "top_routes": top.to_dict("records"),
        "bottom_routes": bottom.to_dict("records"),
        "stops_per_route": stop_counts.tolist(),
        "mean_stops_per_route": float(stop_counts.mean()) if len(stop_counts) else None,
        "route_length_km": lengths.tolist() or None,
        "mean_length_km": float(lengths.mean()) if len(lengths) else None,
        "median_length_km": float(lengths.median()) if len(lengths) else None,
        "n_cross_la": int(crossing.sum()) if len(crossing) else None,
        "pct_cross_la": float(crossing.mean() * 100) if len(crossing) else None,
        "route_mix": {**mix, "gap_pct": (urban - rural) / urban * 100 if urban else None},
        "county_route_counts": None,
        "county_hhi": None,
        "densest_county": None,
        "sa_route_counts": None,
    }
    distribution = (
        asdict(describe_distribution(stop_counts.astype(float))) if len(stop_counts) else {}
    )
    network["stop_count_distribution"] = {
        key: value if np.isfinite(value) else None for key, value in distribution.items()
    } or None
    _, network["stop_count_histogram"] = network_charts(
        network, place="Ireland", length_title="Route length", stops_title="Stops per route",
    )
    if counties is not None:
        counts, by_county = _county_summary(routes, calls, counties)
        network["county_route_counts"] = counts
        network["county_hhi"] = by_county
        density = counts.loc[counts["route_count"].gt(0)].dropna(subset=["routes_per_km2"])
        if not density.empty:
            network["densest_county"] = density.sort_values(
                ["routes_per_km2", "region"], ascending=[False, True],
            ).iloc[0]["region"]
    if "sa_code" in calls:
        network["sa_route_counts"] = calls.groupby("sa_code")["route_id"].nunique().reset_index(
            name="route_count",
        )
    return network


def load_tfi_network(
    gtfs_zip: Path,
    *,
    county_boundaries: Path | None = None,
    small_areas: Path | None = None,
    saps: Path | None = None,
) -> dict:
    """Build IE-2 route tables and summaries using TFI and Republic geography.

    Length is the longest valid shape variant. Routes are scoped to scheduled
    trips calling in the Republic. Shapes of variants with outside calls are
    clipped to the Republic when county boundaries are available.
    """
    county_path = county_boundaries or _tfi_geography_path(gtfs_zip, "counties_2019.geojson")
    counties = _load_counties(county_path) if county_path is not None else None
    small_areas = small_areas or _tfi_geography_path(gtfs_zip, "sa_2022.geojson")
    saps = saps or _tfi_geography_path(gtfs_zip, "saps_2022.csv")
    with ZipFile(gtfs_zip) as zf, feed_tables(zf) as store:
        names = {Path(n).name.lower(): n for n in zf.namelist()}
        routes = _read_routes(zf, names, store)
        stops = _read_tfi_stops(zf, names["stops.txt"], store)
        stop_areas = _stop_geography(stops, counties, small_areas, saps)
        trips = _scheduled_tfi_trips(zf, names, store, stop_areas["stop_id"])
        trips = trips.loc[trips["route_id"].isin(routes["route_id"])]
        calls = _route_stops(store, trips, stop_areas)
        routes = routes.loc[routes["route_id"].isin(trips["route_id"])]
        lengths = _route_lengths(zf, names.get("shapes.txt"), store, trips, counties)
        routes = routes.merge(lengths, on="route_id", how="left")
        routes["has_geometry"] = routes["length_km"].notna()
        routes["n_shapes"] = routes["n_shapes"].fillna(0).astype(int)
        routes = _route_topology(routes, calls)
        frequency = _route_frequency(zf, names["stop_times.txt"], trips, routes, stop_areas)
    network = _summarize(routes, frequency, calls, counties)
    logger.info("TFI network: {} Republic routes, {} with geometry, {} cross-county",
                network["n_routes"], int(routes["has_geometry"].sum()), network["n_cross_la"])
    return network
