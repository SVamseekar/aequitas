"""Join OVapi stops to CBS buurten; 400 m; evening; Sunday; SES-WOA; stedelijkheid."""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import geopandas as gpd
import numpy as np
import pandas as pd
from loguru import logger

from aequitas.core.gtfs_calendar import (
    FrequencyWindow,
    count_stop_service,
    load_trip_flags,
    mask_unavailable_service,
    read_cached_counts,
    read_frequencies,
    reference_date_overrides,
    reference_provenance,
    stop_visit_store,
    unavailable_day_types,
    write_cached_counts,
)
from aequitas.core.gtfs_tables import FeedTables, feed_tables
from aequitas.netherlands.constants import (
    ALL_PT_ROUTE_TYPES,
    BUS_ROUTE_TYPES,
    EVENING_START_MIN,
    NL_BBOX,
    RDNEW,
    URBAN_STEDELIJKHEID_MAX,
    in_nl_bbox,
    slug_province,
)

WALK_M = 400.0
SPAN_COLS = ("first_dep", "last_dep")
# Marks a stop service cache built with the current on-demand trip rule.
_FLEX_MARKER = "on_demand_excluded_v2"
# Share of a trip's stop rows that must need a phone booking. In the OVapi feed
# of 2026-12-02 every bus trip sits at 0 or 1, so the exact value is not sensitive.
_PHONE_ROW_SHARE = 0.9
# CBS "Buitenland" polygon: covers everything abroad, so it is not a gemeente.
_ABROAD_GEMEENTE = "GM0998"


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def clip_nl_stops(stops: pd.DataFrame) -> pd.DataFrame:
    """Drop BE/DE / out-of-bbox stops. Requires stop_lat, stop_lon."""
    lat = pd.to_numeric(stops["stop_lat"], errors="coerce")
    lon = pd.to_numeric(stops["stop_lon"], errors="coerce")
    keep = []
    for la, lo in zip(lat.tolist(), lon.tolist(), strict=True):
        if la is None or lo is None or (isinstance(la, float) and math.isnan(la)):
            keep.append(False)
            continue
        keep.append(in_nl_bbox(float(la), float(lo)))
    out = stops.loc[np.asarray(keep)].copy()
    out["stop_lat"] = pd.to_numeric(out["stop_lat"], errors="coerce")
    out["stop_lon"] = pd.to_numeric(out["stop_lon"], errors="coerce")
    logger.info("NL stops: {} / {} (BE/DE / out-of-bbox dropped)", len(out), len(stops))
    return out


def _route_types(gtfs_zip: Path) -> pd.DataFrame:
    with ZipFile(gtfs_zip) as zf:
        names = {Path(n).name.lower(): n for n in zf.namelist()}
        routes = pd.read_csv(BytesIO(zf.read(names["routes.txt"])), dtype=str)
    routes["route_type"] = pd.to_numeric(routes.get("route_type"), errors="coerce")
    return routes


def load_ovapi_stops(gtfs_zip: Path, *, mode: str = "bus") -> pd.DataFrame:
    """Stops used by `mode` (`bus` or `all`) inside the Netherlands bbox."""
    routes = _route_types(gtfs_zip)
    allowed = BUS_ROUTE_TYPES if mode == "bus" else ALL_PT_ROUTE_TYPES
    keep_routes = routes.loc[routes["route_type"].isin(allowed), "route_id"].tolist()
    with ZipFile(gtfs_zip) as zf, feed_tables(zf) as store:
        names = {Path(n).name.lower(): n for n in zf.namelist()}
        stops = pd.read_csv(BytesIO(zf.read(names["stops.txt"])), dtype=str)
        need = {"stop_id", "stop_lat", "stop_lon"}
        if missing := need - set(stops.columns):
            raise ValueError(f"OVapi stops.txt missing {missing}")
        store.text_table(zf, names["trips.txt"])
        load_stop_times(store, zf, names["stop_times.txt"])
        used = store.db.execute("""
            SELECT DISTINCT stop_id FROM stop_times
            SEMI JOIN (SELECT trip_id FROM trips WHERE route_id IN (SELECT unnest(?))) USING (trip_id)
        """, [keep_routes]).fetchnumpy()["stop_id"]
    stops["stop_id"] = stops["stop_id"].astype(str)
    stops = stops[stops["stop_id"].isin(used)]
    return clip_nl_stops(stops)


def weekday_service_span(
    zf: ZipFile,
    stop_times_name: str,
    flags: pd.DataFrame,
    frequencies: Mapping[str, list[FrequencyWindow]],
    *,
    trip_routes: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """First and last reference-weekday departure (minutes after midnight).

    Grouped by ``stop_id``, or by ``route_id`` when ``trip_routes`` (trip_id,
    route_id) is given. Hours past midnight are kept, so 24:10 is 1450. Keys
    without a weekday departure are absent.
    """
    key = "stop_id" if trip_routes is None else "route_id"
    trip_ids = flags.index[flags["weekday"]]
    if trip_ids.empty:
        return pd.DataFrame(columns=[key, *SPAN_COLS])
    templates = trip_ids.intersection(pd.Index(list(frequencies)))
    with stop_visit_store(
        zf, stop_times_name, trip_ids, frequencies, templates, chunk_size=400_000,
    ) as con:
        join = ""
        if trip_routes is not None:
            con.register("span_trip_routes", trip_routes[["trip_id", "route_id"]])
            join = "JOIN span_trip_routes USING (trip_id)"
        try:
            return con.execute(f"""
                SELECT {key}, min(dep_min) AS first_dep, max(dep_min) AS last_dep
                FROM stop_visits {join}
                WHERE dep_min >= 0
                GROUP BY {key} ORDER BY {key}
            """).fetchdf()
        finally:
            if trip_routes is not None:
                con.unregister("span_trip_routes")


def load_stop_times(store: FeedTables, zf: ZipFile, member: str) -> None:
    """Load the shared stop_times table and the on-demand trip list in one read.

    The ZIP member is a single-use stream, so the needed columns are staged
    first. The shared loader then parses the staged rows, in file order.
    """
    if "on_demand_trips" in store.loaded:
        return
    phone_types = ("pickup_type", "drop_off_type")
    flex_values = (
        "pickup_booking_rule_id", "drop_off_booking_rule_id", "start_pickup_drop_off_window",
    )
    with store.csv_rows(zf, member) as columns:
        wanted = ("trip_id", "stop_id", "stop_sequence", "departure_time", *phone_types, *flex_values)
        kept = [col for col in wanted if col in columns]
        store.db.execute(f"CREATE TABLE stop_times_staged AS SELECT {', '.join(kept)} FROM csv_rows")
    phone = [f"coalesce(trim({col}), '') = '2'" for col in phone_types if col in kept]
    booked = [f"coalesce(trim({col}), '') <> ''" for col in flex_values if col in kept]
    store.db.execute(f"""
        CREATE TABLE on_demand_trips AS
        SELECT trip_id FROM stop_times_staged GROUP BY trip_id
        HAVING bool_or({" OR ".join(booked) or "false"})
            OR avg(({" OR ".join(phone) or "false"})::INTEGER) >= {_PHONE_ROW_SHARE}
    """)

    @contextmanager
    def staged_rows(_zf: ZipFile, _member: str) -> Iterator[set[str]]:
        store.db.execute("CREATE OR REPLACE TEMP VIEW csv_rows AS SELECT * FROM stop_times_staged")
        try:
            yield set(kept)
        finally:
            store.db.execute("DROP VIEW csv_rows")

    # Shadow the ZIP reader for this one load, so the parsing rules stay shared.
    store.csv_rows = staged_rows
    try:
        store.stop_times(zf, member)
    finally:
        del store.csv_rows
    store.db.execute("DROP TABLE stop_times_staged")
    store.loaded.add("on_demand_trips")


def on_demand_trip_ids(zf: ZipFile, stop_times_name: str) -> pd.Index:
    """Trips that only run when booked or arranged (U-flex, belbus, haltetaxi).

    A trip is on demand when any of its stop_times rows names a booking rule or
    sets a pickup/drop-off window, or when (nearly) all of its rows have
    pickup_type or drop_off_type 2 (phone the agency). A trip with only some
    phone stops is a scheduled service. Type 3 (ask the driver) also marks
    ordinary request stops, so it never counts. Route names play no part.
    Hail-and-ride (continuous_pickup) is a scheduled service and is not matched.
    """
    with feed_tables(zf) as store:
        load_stop_times(store, zf, stop_times_name)
        found = store.db.execute("SELECT trip_id FROM on_demand_trips").fetchnumpy()["trip_id"]
    logger.info("OVapi on-demand trips: {}", len(found))
    return pd.Index(found, name="trip_id")


def load_ovapi_stop_times(gtfs_zip: Path, *, mode: str = "bus") -> pd.DataFrame:
    """Per-stop scheduled departures and first/last departure; on-demand trips excluded."""
    cache = gtfs_zip.parent / f"stop_service_{mode}.parquet"
    overrides = reference_date_overrides(gtfs_zip.name)
    cached = read_cached_counts(cache, gtfs_zip, overrides)
    # A cache without first/last departures, or counting on-demand trips, is rebuilt.
    if cached is not None and {*SPAN_COLS, _FLEX_MARKER} <= set(cached.columns):
        logger.info("Using cached OVapi stop service {}", cache.name)
        return cached
    with ZipFile(gtfs_zip) as zf, feed_tables(zf) as store:
        names = {Path(n).name.lower(): n for n in zf.namelist()}
        store.text_table(zf, names["trips.txt"])
        trips = store.db.execute("SELECT trip_id, service_id, route_id FROM trips").fetchdf().fillna("")
        trips = trips[~trips["trip_id"].isin(on_demand_trip_ids(zf, names["stop_times.txt"]))]
        routes = pd.read_csv(BytesIO(zf.read(names["routes.txt"])), dtype=str)
        allowed = BUS_ROUTE_TYPES if mode == "bus" else ALL_PT_ROUTE_TYPES
        routes["route_type"] = pd.to_numeric(routes["route_type"], errors="coerce")
        keep_routes = routes.loc[routes["route_type"].isin(allowed), "route_id"]
        keep_trips = trips.loc[trips["route_id"].isin(keep_routes), "trip_id"]
        flags = load_trip_flags(zf, trips, country="netherlands", reference_dates=overrides)
        mode_flags = flags.loc[flags.index.isin(keep_trips)]
        counts = count_stop_service(
            zf, names["stop_times.txt"], mode_flags,
            evening_start=EVENING_START_MIN, unavailable_as_null=True,
        )
        span = weekday_service_span(zf, names["stop_times.txt"], mode_flags, read_frequencies(zf))
        result = counts.merge(span, on="stop_id", how="left")
        result[list(SPAN_COLS)] = result[list(SPAN_COLS)].astype("Int64")
        result[_FLEX_MARKER] = True
        result.attrs.update(counts.attrs)
    logger.info("OVapi per-stop service rows ({}): {}", mode, len(result))
    write_cached_counts(result, cache, gtfs_zip, overrides)
    return result


def _rd_xy(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    try:
        from pyproj import Transformer

        t = Transformer.from_crs("EPSG:4326", RDNEW, always_xy=True)
        x, y = t.transform(lon, lat)
        return np.column_stack([np.asarray(x), np.asarray(y)])
    except Exception:  # noqa: BLE001
        mean_lat = float(np.nanmean(lat)) if len(lat) else 52.1
        kx = 111_320.0 * math.cos(math.radians(mean_lat))
        return np.column_stack([np.asarray(lon) * kx, np.asarray(lat) * 110_540.0])


def join_buurt_stops(areas: pd.DataFrame, stops: pd.DataFrame, *, walk_m: float = WALK_M) -> pd.DataFrame:
    out = areas.copy()
    if stops.empty:
        out["stop_count"] = 0
        out["nearest_stop_m"] = np.nan
        out["within_400m"] = False
        return out
    sa_xy = _rd_xy(out["lat"].astype(float).to_numpy(), out["lon"].astype(float).to_numpy())
    st_xy = _rd_xy(stops["stop_lat"].astype(float).to_numpy(), stops["stop_lon"].astype(float).to_numpy())
    valid = np.isfinite(st_xy).all(axis=1)
    st_xy = st_xy[valid]
    from scipy.spatial import cKDTree

    tree = cKDTree(st_xy)
    counts = tree.query_ball_point(sa_xy, r=walk_m, return_length=True)
    dist, _ = tree.query(sa_xy, k=1)
    out["stop_count"] = np.asarray(counts, dtype=int)
    out["nearest_stop_m"] = np.asarray(dist, dtype=float)
    out["within_400m"] = out["stop_count"] > 0
    return out


def load_buurt_polygons(path: Path) -> gpd.GeoDataFrame:
    """Buurt polygons (RD New) with gemeente code and stedelijkheid.

    Reads the CBS Wijk- en Buurtkaart GeoPackage, either directly or from its
    zip. Water buurten stay (they belong to a gemeente); "Buitenland" does not.
    """
    if path.suffix.lower() == ".zip":
        with ZipFile(path) as zf, TemporaryDirectory(prefix="aequitas_wijkbuurt_") as scratch:
            member = next((n for n in zf.namelist() if n.lower().endswith(".gpkg")), None)
            if member is None:
                raise FileNotFoundError(f"No GeoPackage in {path}")
            target = Path(scratch) / "wijkbuurt.gpkg"
            with zf.open(member) as src, target.open("wb") as dst:
                copyfileobj(src, dst)
            return load_buurt_polygons(target)
    gdf = gpd.read_file(path, layer="buurten")
    cols = {c.lower(): c for c in gdf.columns}

    def pick(*names: str) -> str | None:
        return next((cols[n] for n in names if n in cols), None)

    code = pick("buurtcode", "bu_code", "statcode")
    gemeente = pick("gemeentecode", "gm_code")
    if code is None or gemeente is None:
        raise ValueError(f"buurt layer needs buurt and gemeente codes: {list(gdf.columns)}")
    sted_col = pick("stedelijkheid_adressen_per_km2", "sted", "stedelijkheid", "mate_van_stedelijkheid")
    sted = pd.to_numeric(gdf[sted_col], errors="coerce") if sted_col else pd.Series(np.nan, index=gdf.index)
    out = gpd.GeoDataFrame(
        {
            "buurt_code": gdf[code].astype(str).str.strip(),
            "gm_code": gdf[gemeente].astype(str).str.strip(),
            "stedelijkheid": sted.where(sted.between(1, 5)),
        },
        geometry=gdf.geometry,
        crs=gdf.crs,
    ).to_crs(RDNEW)
    abroad = out["gm_code"].eq(_ABROAD_GEMEENTE)
    if water := pick("water"):
        abroad |= gdf[water].astype(str).str.strip().str.upper().eq("B")
    return out.loc[~abroad].reset_index(drop=True)


def join_stops_to_buurt(
    stops: pd.DataFrame,
    buurten: gpd.GeoDataFrame,
    areas: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Point-in-polygon stop to buurt, gemeente, stedelijkheid and provincie.

    A stop outside every polygon stays NULL; no nearest-polygon guess. The
    provincie comes from the gemeente's ``region`` in ``areas``, and ``areas``
    stedelijkheid (with the Kerncijfers fill) wins over the polygon attribute.
    """
    points = gpd.GeoDataFrame(
        {"stop_id": stops["stop_id"].astype(str).to_numpy()},
        geometry=gpd.points_from_xy(
            pd.to_numeric(stops["stop_lon"], errors="coerce"),
            pd.to_numeric(stops["stop_lat"], errors="coerce"),
        ),
        crs="EPSG:4326",
    ).to_crs(RDNEW)
    joined = gpd.sjoin(points, buurten.to_crs(RDNEW), how="left", predicate="intersects")
    # A stop on a shared border matches two polygons; keep the lowest buurt code.
    joined = joined.sort_values("buurt_code", kind="stable")
    joined = joined[~joined.index.duplicated(keep="first")].sort_index()
    out = pd.DataFrame(joined[["stop_id", "buurt_code", "gm_code", "stedelijkheid"]]).reset_index(drop=True)
    out["region"] = np.nan
    if areas is not None:
        if "stedelijkheid" in areas.columns:
            by_buurt = areas.drop_duplicates("buurt_code").set_index("buurt_code")["stedelijkheid"]
            out["stedelijkheid"] = pd.to_numeric(
                out["buurt_code"].map(by_buurt), errors="coerce",
            ).fillna(out["stedelijkheid"])
        if {"gm_code", "region"} <= set(areas.columns):
            known = areas.loc[areas["region"].notna() & areas["region"].ne("unknown"), ["gm_code", "region"]]
            by_gemeente = known.drop_duplicates("gm_code").set_index("gm_code")["region"]
            out["region"] = out["gm_code"].map(by_gemeente)
    sted = out["stedelijkheid"]
    # Unlike buurt rows, a stop with unknown stedelijkheid is not defaulted to rural.
    out["urban_rural"] = pd.Series(
        np.where(sted.le(URBAN_STEDELIJKHEID_MAX), "urban", "rural"), index=out.index, dtype=object,
    ).where(sted.notna())
    return out


def attach_service_flags(
    areas: pd.DataFrame,
    stop_times: pd.DataFrame | None,
    stops: pd.DataFrame,
) -> pd.DataFrame:
    """Weekday, evening and Sunday departures; a day type without a date is NULL, never 0."""
    out = areas.copy()
    unavailable = unavailable_day_types(stop_times) if stop_times is not None else set()
    if stop_times is None or stop_times.empty or stops.empty:
        out["weekday_trips"] = 0
        out["evening_trips"] = 0
        out["sunday_trips"] = 0
        out["evening_isolated"] = True
        out["sunday_desert"] = True
        out["no_service"] = True
        out["sqi"] = 0.0
        out["first_service_min"] = np.nan
        out["last_service_min"] = np.nan
        return mask_unavailable_service(out, unavailable)
    st = stop_times.copy()
    st["stop_id"] = st["stop_id"].astype(str)
    per_stop = st.groupby("stop_id", as_index=False)[["weekday", "evening", "sunday"]].sum()
    has_span = set(SPAN_COLS) <= set(st.columns)
    if has_span:
        span = st.groupby("stop_id", as_index=False).agg(first_dep=("first_dep", "min"), last_dep=("last_dep", "max"))
        per_stop = per_stop.merge(span, on="stop_id", how="left")
    first_service = np.full(len(out), np.nan)
    last_service = np.full(len(out), np.nan)
    stop_xy = stops[["stop_id", "stop_lat", "stop_lon"]].copy()
    stop_xy["stop_id"] = stop_xy["stop_id"].astype(str)
    per_stop = per_stop.merge(stop_xy, on="stop_id", how="left").dropna(subset=["stop_lat", "stop_lon"])
    if per_stop.empty:
        out["weekday_trips"] = 0
        out["evening_trips"] = 0
        out["sunday_trips"] = 0
    else:
        sa_xy = _rd_xy(out["lat"].astype(float).to_numpy(), out["lon"].astype(float).to_numpy())
        st_xy = _rd_xy(per_stop["stop_lat"].astype(float).to_numpy(), per_stop["stop_lon"].astype(float).to_numpy())
        from scipy.spatial import cKDTree

        tree = cKDTree(st_xy)
        neigh = tree.query_ball_point(sa_xy, r=WALK_M)
        wd = per_stop["weekday"].to_numpy()
        ev = per_stop["evening"].to_numpy()
        su = per_stop["sunday"].to_numpy()
        out["weekday_trips"] = [int(wd[ix].sum()) if ix else 0 for ix in neigh]
        out["evening_trips"] = [int(ev[ix].sum()) if ix else 0 for ix in neigh]
        out["sunday_trips"] = [int(su[ix].sum()) if ix else 0 for ix in neigh]
        if has_span:
            first = per_stop["first_dep"].to_numpy(dtype=float, na_value=np.nan)
            last = per_stop["last_dep"].to_numpy(dtype=float, na_value=np.nan)
            for i, ix in enumerate(neigh):
                served = [j for j in ix if not np.isnan(first[j])]
                if served:
                    first_service[i] = first[served].min()
                    last_service[i] = last[served].max()
    out["first_service_min"] = first_service
    out["last_service_min"] = last_service
    out["no_service"] = out["weekday_trips"].eq(0)
    out["evening_isolated"] = out["evening_trips"].eq(0)
    out["sunday_desert"] = out["sunday_trips"].eq(0)
    mx = max(float(out["weekday_trips"].max()), 1.0)
    out["sqi"] = (np.log1p(out["weekday_trips"].astype(float)) / math.log1p(mx) * 100.0).clip(0, 100)
    return mask_unavailable_service(out, unavailable)


def assign_stedelijkheid(areas: pd.DataFrame) -> pd.DataFrame:
    out = areas.copy()
    sted = pd.to_numeric(out.get("stedelijkheid"), errors="coerce")
    out["urban_rural"] = np.where(sted.le(URBAN_STEDELIJKHEID_MAX), "urban", "rural")
    out.loc[sted.isna(), "urban_rural"] = "rural"
    return out


def ses_decile_from_score(series: pd.Series) -> pd.Series:
    """Higher SES-WOA = more advantaged. Decile 1 = lowest SES. Null SES stays null."""
    out = pd.Series(np.nan, index=series.index, dtype="float")
    valid = pd.to_numeric(series, errors="coerce").notna()
    if int(valid.sum()) < 10:
        return out
    ranks = series.loc[valid].rank(method="average", ascending=True)
    out.loc[valid] = pd.qcut(ranks, 10, labels=False, duplicates="drop") + 1
    return out


def build_nl_areas(
    *,
    areas: pd.DataFrame,
    stops: pd.DataFrame,
    stop_times: pd.DataFrame | None = None,
) -> pd.DataFrame:
    need = {"buurt_code", "lat", "lon", "population"}
    missing = need - set(areas.columns)
    if missing:
        raise ValueError(f"areas missing {missing}")
    joined = join_buurt_stops(areas, stops)
    joined = attach_service_flags(joined, stop_times, stops)
    if stop_times is not None:
        joined.attrs.update(reference_provenance(stop_times))
    if "ses_score" in joined.columns:
        joined["ses_decile"] = ses_decile_from_score(joined["ses_score"])
    else:
        joined["ses_decile"] = np.nan
        joined["ses_score"] = np.nan
    if "region" not in joined.columns:
        joined["region"] = "utrecht"
    if "name" not in joined.columns:
        joined["name"] = joined["buurt_code"].astype(str)
    joined = assign_stedelijkheid(joined)
    joined["trips_per_capita"] = joined["weekday_trips"].astype(float) / joined["population"].replace(0, np.nan)
    # Zero population fills 0, but unavailable weekday trips stay NULL.
    joined["trips_per_capita"] = joined["trips_per_capita"].where(
        joined["weekday_trips"].isna(), joined["trips_per_capita"].fillna(0.0),
    )
    pop = pd.to_numeric(joined["population"], errors="coerce")
    infinite_pop = np.isinf(pop).fillna(False)
    valid_pop = np.isfinite(pop) & pop.gt(0)
    joined["stops_per_1k"] = joined["stop_count"].astype(float) / pop.where(valid_pop) * 1000.0
    joined["stops_per_1k_reason"] = pd.Series(pd.NA, index=joined.index, dtype="string")
    joined.loc[pop.isna(), "stops_per_1k_reason"] = "Population is missing."
    joined.loc[pop.le(0), "stops_per_1k_reason"] = "Population is nonpositive."
    joined.loc[infinite_pop, "stops_per_1k_reason"] = "Population is not finite."
    # Keep infinities out of downstream population totals after recording the reason.
    joined["population"] = joined["population"].mask(infinite_pop)
    # warehouse reuse only — UI says SES-WOA
    joined["imd_decile"] = joined["ses_decile"]
    joined["imd_score"] = joined["ses_score"]
    joined["hp_decile"] = joined["ses_decile"]
    joined["hp_relative"] = joined["ses_score"]
    joined["lsoa_code"] = joined["buurt_code"]
    joined["sa_code"] = joined["buurt_code"]
    joined["sfca_score_norm"] = np.where(joined["within_400m"], 1.0, 0.0)
    return joined


def write_processed(areas: pd.DataFrame, processed_dir: Path, *, mode: str) -> dict[str, Path]:
    nl = processed_dir / "netherlands"
    nl.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    demo = nl / f"buurt_table_{mode}.parquet"
    areas.to_parquet(demo, index=False)
    paths["buurt_table"] = demo
    if mode == "bus":
        areas.to_parquet(nl / "buurt_table.parquet", index=False)
        cents = nl / "buurt_centroids.parquet"
        areas[["buurt_code", "lat", "lon", "population", "ses_decile", "region", "name"]].rename(
            columns={"buurt_code": "area", "population": "pop", "ses_decile": "imd_decile"}
        ).to_parquet(cents, index=False)
        paths["centroids"] = cents
    return paths
