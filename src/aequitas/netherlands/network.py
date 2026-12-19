"""OVapi route geometry, frequency, topology and operator concentration, by mode."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import numpy as np
import pandas as pd
from loguru import logger

from aequitas.core.gtfs_calendar import (
    REFERENCE_DATES,
    load_trip_flags,
    read_frequencies,
    reference_date_overrides,
    reference_provenance,
    trip_departure_counts,
    unavailable_day_types,
)
from aequitas.core.gtfs_tables import FeedTables, feed_tables
from aequitas.netherlands.constants import ALL_PT_ROUTE_TYPES, BUS_ROUTE_TYPES
from aequitas.netherlands.process import (
    join_stops_to_buurt,
    load_stop_times,
    on_demand_trip_ids,
    weekday_service_span,
)
from aequitas.processing.route_geometry import _compute_shape_lengths
from aequitas.processing.route_urban_rural import _classify_route

NETWORK_TABLES = (
    "route_geometries",
    "route_frequency",
    "stop_buurt",
    "buurt_route_counts",
    "provincie_route_counts",
)


def operator_concentration(routes: pd.DataFrame) -> dict:
    """Operator HHI (0–10,000) over distinct routes. No routes gives a NULL HHI."""
    n_routes = routes.groupby("agency_id")["route_id"].nunique()
    total = int(n_routes.sum())
    if not total:
        return {"hhi": None, "n_agencies": 0, "n_routes": 0, "agencies": []}
    names = routes.drop_duplicates("agency_id").set_index("agency_id")["agency_name"]
    ranking = [
        {"name": str(names[aid]), "agency_id": str(aid), "n_routes": int(n), "share": float(n / total)}
        for aid, n in n_routes.sort_values(ascending=False, kind="stable").items()
    ]
    return {
        "hhi": float(((n_routes / total) ** 2).sum() * 10_000.0),
        "n_agencies": int(len(n_routes)),
        "n_routes": total,
        "agencies": ranking,
    }


def filter_routes(routes: pd.DataFrame, *, region: str = "all", urban_rural: str = "all") -> pd.DataFrame:
    """Routes of one provincie (``primary_region``) and/or urban/rural/mixed class."""
    keep = pd.Series(True, index=routes.index)
    if region != "all":
        keep &= routes["primary_region"].eq(region).fillna(False).astype(bool)
    if urban_rural != "all":
        keep &= routes["urban_rural_classification"].eq(urban_rural).fillna(False).astype(bool)
    return routes.loc[keep]


def _read_routes(zf: ZipFile, names: dict[str, str], mode: str) -> pd.DataFrame:
    agencies = pd.read_csv(BytesIO(zf.read(names["agency.txt"])), dtype=str)
    routes = pd.read_csv(BytesIO(zf.read(names["routes.txt"])), dtype=str)
    allowed = BUS_ROUTE_TYPES if mode == "bus" else ALL_PT_ROUTE_TYPES
    routes["route_type"] = pd.to_numeric(routes.get("route_type"), errors="coerce")
    routes = routes[routes["route_type"].isin(allowed)].drop_duplicates("route_id").reset_index(drop=True)
    if "agency_id" not in routes.columns:
        routes["agency_id"] = "unknown"
    routes["agency_id"] = routes["agency_id"].fillna("unknown")
    agency_name = {}
    if "agency_id" in agencies.columns:
        name_col = "agency_name" if "agency_name" in agencies.columns else "agency_id"
        agency_name = dict(zip(agencies["agency_id"].astype(str), agencies[name_col].astype(str)))
    routes["agency_name"] = routes["agency_id"].map(agency_name).fillna(routes["agency_id"])
    for col in ("route_short_name", "route_long_name"):
        if col not in routes.columns:
            routes[col] = np.nan
    return routes[["route_id", "agency_id", "agency_name", "route_short_name", "route_long_name", "route_type"]]


def _network_trips(zf: ZipFile, names: dict[str, str], store: FeedTables, route_ids: list[str]) -> pd.DataFrame:
    columns = set(store.text_table(zf, names["trips.txt"]).columns)
    optional = ", ".join(
        f"coalesce({col}, '') AS {col}" if col in columns else f"'' AS {col}"
        for col in ("service_id", "shape_id")
    )
    return store.db.execute(
        f"SELECT trip_id, route_id, {optional} FROM trips WHERE route_id IN (SELECT unnest(?))",
        [route_ids],
    ).fetchdf().drop_duplicates("trip_id")


def _route_stops(zf: ZipFile, names: dict[str, str], store: FeedTables, trips: pd.DataFrame) -> pd.DataFrame:
    load_stop_times(store, zf, names["stop_times.txt"])
    store.db.register("network_trip_routes", trips[["trip_id", "route_id"]])
    try:
        return store.db.execute("""
            SELECT DISTINCT t.route_id, s.stop_id
            FROM stop_times s JOIN network_trip_routes t USING (trip_id)
            WHERE s.stop_id <> ''
        """).fetchdf()
    finally:
        store.db.unregister("network_trip_routes")


def _shape_lengths(zf: ZipFile, names: dict[str, str], store: FeedTables, shape_ids: pd.Series) -> pd.Series:
    """km per referenced shape: published distance (metres), else measured along its points.

    NULL when shapes.txt is absent, lacks the shape, or the shape has no extent.
    """
    lengths = pd.Series(np.nan, index=pd.Index(shape_ids, name="shape_id"), dtype=float)
    if "shapes.txt" not in names or lengths.empty:
        return lengths
    store.shape_distances(zf, names["shapes.txt"])
    published = store.db.execute(
        "SELECT shape_id, metres / 1000.0 AS km FROM shape_distances WHERE metres > 0",
    ).fetchdf()
    lengths.update(published.set_index("shape_id")["km"])
    # The shared point-by-point reader expects shapes.txt at the archive root.
    if lengths.isna().any() and names["shapes.txt"] == "shapes.txt":
        logger.info("{} shapes lack shape_dist_traveled; measuring their points", int(lengths.isna().sum()))
        measured = _compute_shape_lengths(Path(str(zf.filename))).set_index("shape_id")["length_km"]
        lengths = lengths.fillna(measured.where(measured > 0).reindex(lengths.index))
    return lengths


def _route_lengths(trips: pd.DataFrame, shape_km: pd.Series) -> pd.DataFrame:
    variants = trips.loc[trips["shape_id"].ne(""), ["route_id", "shape_id"]].drop_duplicates()
    variants = variants.assign(km=variants["shape_id"].map(shape_km))
    # The longest shape variant is the route length, as for England.
    return variants.groupby("route_id").agg(
        length_km=("km", "max"),
        mean_length_km=("km", "mean"),
        min_length_km=("km", "min"),
        n_shapes=("shape_id", "nunique"),
    ).reset_index()


def _route_topology(route_stops: pd.DataFrame, stop_buurt: pd.DataFrame) -> pd.DataFrame:
    """Gemeente/provincie crossing and urban/rural mix per route, from its Dutch stops."""
    joined = route_stops.merge(stop_buurt, on="stop_id", how="left")
    counts = joined.groupby("route_id")[["gm_code", "region"]].nunique()
    counts = counts.rename(columns={"gm_code": "n_gemeenten", "region": "n_provincies"}).astype("Int64")
    # No Dutch stop matched: unknown, not zero gemeenten.
    out = counts.mask(counts.eq(0))
    out["cross_gemeente"] = out["n_gemeenten"].gt(1)
    regions = (
        joined.dropna(subset=["region"]).groupby(["route_id", "region"]).size().reset_index(name="n")
        .sort_values(["route_id", "n", "region"], ascending=[True, False, True])
        .drop_duplicates("route_id").set_index("route_id")["region"]
    )
    out["primary_region"] = regions.reindex(out.index)
    known = joined.dropna(subset=["urban_rural"])
    classes = known["urban_rural"].str.capitalize().groupby(known["route_id"]).agg(_classify_route)
    out["urban_rural_classification"] = classes.reindex(out.index)
    return out.reset_index()


def _route_geometries(
    routes: pd.DataFrame,
    trips: pd.DataFrame,
    shape_km: pd.Series,
    route_stops: pd.DataFrame,
    stop_buurt: pd.DataFrame | None,
) -> pd.DataFrame:
    out = routes.merge(_route_lengths(trips, shape_km), on="route_id", how="left")
    out["has_geometry"] = out["length_km"].notna()
    out["n_shapes"] = out["n_shapes"].fillna(0).astype(int)
    out["stop_count"] = out["route_id"].map(route_stops.groupby("route_id").size()).fillna(0).astype(int)
    if stop_buurt is not None:
        out = out.merge(_route_topology(route_stops, stop_buurt), on="route_id", how="left")
    else:
        out = out.assign(
            n_gemeenten=pd.NA, n_provincies=pd.NA, cross_gemeente=pd.NA,
            primary_region=pd.NA, urban_rural_classification=pd.NA,
        )
    out = out.astype({
        "n_gemeenten": "Int64", "n_provincies": "Int64", "cross_gemeente": "boolean",
        "primary_region": "string", "urban_rural_classification": "string",
    })
    # Names the shared route stats builders read; here the authority is the gemeente.
    out["n_las"] = out["n_gemeenten"]
    out["cross_la"] = out["cross_gemeente"]
    return out


def _route_frequency(zf: ZipFile, names: dict[str, str], trips: pd.DataFrame, geometries: pd.DataFrame) -> pd.DataFrame:
    """Scheduled departures and first/last departure per route on the reference weekday.

    On-demand trips are bookable slots, not departures, so they are left out.
    """
    trips = trips[~trips["trip_id"].isin(on_demand_trip_ids(zf, names["stop_times.txt"]))]
    frequencies = read_frequencies(zf)
    flags = load_trip_flags(
        zf, trips, country="netherlands",
        reference_dates=reference_date_overrides(Path(str(zf.filename)).name),
        frequencies=frequencies,
    )
    if "weekday" in unavailable_day_types(flags):
        # No weekday date: every route is unknown, not idle.
        out = geometries[["route_id"]].assign(n_trips_per_day=pd.NA, first_dep=pd.NA, last_dep=pd.NA)
    else:
        weekday = trips.loc[trips["trip_id"].isin(flags.index[flags["weekday"]])]
        by_trip = weekday.set_index("trip_id")["route_id"]
        departures = trip_departure_counts(by_trip.index, frequencies)
        out = departures.groupby(by_trip).sum().reset_index(name="n_trips_per_day")
        span = weekday_service_span(zf, names["stop_times.txt"], flags, frequencies, trip_routes=weekday)
        out = out.merge(span, on="route_id", how="left")
    out = out.rename(columns={"first_dep": "first_service_min", "last_dep": "last_service_min"})
    out = out.astype(dict.fromkeys(("n_trips_per_day", "first_service_min", "last_service_min"), "Int64"))
    labels = geometries[["route_id", "route_short_name", "route_long_name", "agency_name", "primary_region"]]
    out = out.merge(labels, on="route_id", how="left")
    out["route_short_name"] = out["route_short_name"].fillna(out.pop("route_long_name")).fillna(out["route_id"])
    out.attrs.update(reference_provenance(flags))
    # attrs do not survive parquet, so the date is also a column.
    weekday_date = flags.attrs[REFERENCE_DATES][Path(str(zf.filename)).name]["weekday"]
    out["reference_weekday"] = pd.Series(weekday_date, index=out.index, dtype="string")
    return out


def _area_route_counts(route_stops: pd.DataFrame, stop_buurt: pd.DataFrame, column: str) -> pd.DataFrame:
    """Distinct routes calling at stops inside each buurt or provincie."""
    joined = route_stops.merge(stop_buurt[["stop_id", column]], on="stop_id").dropna(subset=[column])
    return joined.groupby(column)["route_id"].nunique().reset_index(name="route_count")


def load_ovapi_network(
    gtfs_zip: Path,
    *,
    mode: str = "bus",
    include_stops_per_route: bool = True,
    buurten: gpd.GeoDataFrame | None = None,
    areas: pd.DataFrame | None = None,
) -> dict:
    """Operator concentration plus route tables for one mode.

    ``buurten`` (see ``load_buurt_polygons``) and ``areas`` (buurt table with
    ``gm_code`` and ``region``) drive the gemeente, provincie and urban/rural
    columns. Without ``buurten`` those columns are NULL.
    """
    with ZipFile(gtfs_zip) as zf:
        names = {Path(n).name.lower(): n for n in zf.namelist()}
        routes = _read_routes(zf, names, mode)
    network = {
        **operator_concentration(routes),
        "mode": mode,
        "stops_per_route": [],
        "route_length_km": None,
        "mean_stops_per_route": None,
        "mean_length_km": None,
        "median_length_km": None,
        "n_cross_gemeente": None,
        "pct_cross_gemeente": None,
        **dict.fromkeys(NETWORK_TABLES),
    }
    if not include_stops_per_route or routes.empty or not {"trips.txt", "stop_times.txt"} <= set(names):
        logger.info("OVapi network ({}): {} routes (route tables skipped)", mode, len(routes))
        return network

    with ZipFile(gtfs_zip) as zf, feed_tables(zf) as store:
        trips = _network_trips(zf, names, store, routes["route_id"].tolist())
        route_stops = _route_stops(zf, names, store, trips)
        shape_ids = trips.loc[trips["shape_id"].ne(""), "shape_id"].drop_duplicates()
        shape_km = _shape_lengths(zf, names, store, shape_ids)
        stop_buurt = None
        if buurten is not None:
            stops = pd.read_csv(BytesIO(zf.read(names["stops.txt"])), dtype=str)
            stops = stops[stops["stop_id"].isin(route_stops["stop_id"])]
            stop_buurt = join_stops_to_buurt(stops, buurten, areas)
        geometries = _route_geometries(routes, trips, shape_km, route_stops, stop_buurt)
        frequency = _route_frequency(zf, names, trips, geometries)

    stops_per_route = geometries.loc[geometries["stop_count"] > 0, "stop_count"].tolist()
    lengths = geometries["length_km"].dropna()
    crossing = geometries["cross_gemeente"].dropna()
    network.update(
        stops_per_route=stops_per_route,
        mean_stops_per_route=float(np.mean(stops_per_route)) if stops_per_route else None,
        route_geometries=geometries,
        route_frequency=frequency,
        stop_buurt=stop_buurt,
    )
    if not lengths.empty:
        network.update(
            route_length_km=lengths.tolist(),
            mean_length_km=float(lengths.mean()),
            median_length_km=float(lengths.median()),
        )
    if not crossing.empty:
        network.update(
            n_cross_gemeente=int(crossing.sum()),
            pct_cross_gemeente=float(crossing.mean() * 100.0),
        )
    if stop_buurt is not None:
        network.update(
            buurt_route_counts=_area_route_counts(route_stops, stop_buurt, "buurt_code"),
            provincie_route_counts=_area_route_counts(route_stops, stop_buurt, "region"),
        )
    logger.info(
        "OVapi network ({}): {} agencies, HHI {:.0f}, {} routes",
        mode, network["n_agencies"], network["hhi"], network["n_routes"],
    )
    return network


def write_network_tables(network: dict, processed_dir: Path) -> dict[str, Path]:
    """Persist the route tables of one ``load_ovapi_network`` result, suffixed by mode."""
    nl = processed_dir / "netherlands"
    nl.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for name in NETWORK_TABLES:
        if network.get(name) is not None:
            paths[name] = nl / f"{name}_{network['mode']}.parquet"
            network[name].to_parquet(paths[name], index=False)
    return paths
