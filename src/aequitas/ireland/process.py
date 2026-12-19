"""Join TFI stops to Republic Small Areas; 400 m, evening, Sunday, SQI analogue."""

from __future__ import annotations

import math
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pandas as pd
from loguru import logger

from aequitas.core.gtfs_calendar import (
    count_stop_service,
    load_trip_flags,
    mask_unavailable_service,
    reference_provenance,
    unavailable_day_types,
)
from aequitas.core.gtfs_tables import FeedTables, feed_tables
from aequitas.ireland.constants import (
    EVENING_START_MIN,
    URBAN_DENSITY_PER_KM2,
    in_ireland_bbox,
    in_northern_ireland,
    slug_county,
)
from aequitas.ireland.demographics import (
    HP_PROVENANCE_COLUMNS,
    HP_UNAVAILABLE,
    record_hp_provenance,
    restrict_county_hp,
)
from aequitas.netherlands.process import on_demand_trip_ids

# Same 400 m walk as England.
WALK_M = 400.0
# ITM / Irish Transverse Mercator
ITM = "EPSG:2157"


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def clip_republic_stops(stops: pd.DataFrame) -> pd.DataFrame:
    """Drop NI / out-of-bbox stops. Requires stop_lat, stop_lon."""
    lat = pd.to_numeric(stops["stop_lat"], errors="coerce")
    lon = pd.to_numeric(stops["stop_lon"], errors="coerce")
    keep = []
    for la, lo in zip(lat.tolist(), lon.tolist(), strict=True):
        if la is None or lo is None or (isinstance(la, float) and math.isnan(la)):
            keep.append(False)
            continue
        la_f, lo_f = float(la), float(lo)
        if in_northern_ireland(la_f, lo_f):
            keep.append(False)
            continue
        keep.append(in_ireland_bbox(la_f, lo_f))
    out = stops.loc[np.asarray(keep)].copy()
    out["stop_lat"] = pd.to_numeric(out["stop_lat"], errors="coerce")
    out["stop_lon"] = pd.to_numeric(out["stop_lon"], errors="coerce")
    logger.info("Republic stops: {} / {} (NI / out-of-bbox dropped)", len(out), len(stops))
    return out


def load_tfi_stops(gtfs_zip: Path, *, county_boundaries: Path | None = None) -> pd.DataFrame:
    with ZipFile(gtfs_zip) as zf, feed_tables(zf) as store:
        name = next(n for n in zf.namelist() if Path(n).name.lower() == "stops.txt")
        df = _read_tfi_stops(zf, name, store)
    if county_boundaries is None or not county_boundaries.is_file():
        return clip_republic_stops(df)

    import geopandas as gpd
    import shapely
    from pyproj import Transformer

    counties = gpd.read_file(county_boundaries, columns=[])
    if len(counties) != 26 or counties.crs is None:
        raise ValueError("Expected 26 georeferenced Republic county polygons")
    republic = shapely.union_all(shapely.make_valid(counties.geometry.to_numpy()))
    shapely.prepare(republic)
    to_counties = Transformer.from_crs(4326, counties.crs, always_xy=True)
    xy = to_counties.transform(df["stop_lon"].to_numpy(), df["stop_lat"].to_numpy())
    keep = shapely.covers(republic, shapely.points(*xy))
    logger.info("Republic stops within official county polygons: {} / {}", keep.sum(), len(df))
    return df.loc[keep].copy()


def _read_tfi_stops(zf: ZipFile, member: str, store: FeedTables) -> pd.DataFrame:
    df = store.text_table(zf, member).df()
    need = {"stop_id", "stop_lat", "stop_lon"}
    missing = need - set(df.columns)
    if missing:
        raise ValueError(f"TFI stops.txt missing {missing}")
    if "stop_name" not in df.columns:
        df["stop_name"] = df["stop_id"].astype(str)
    df["stop_lat"] = pd.to_numeric(df["stop_lat"], errors="coerce")
    df["stop_lon"] = pd.to_numeric(df["stop_lon"], errors="coerce")
    return df.loc[
        df["stop_id"].notna() & np.isfinite(df["stop_lat"]) & np.isfinite(df["stop_lon"])
    ].drop_duplicates("stop_id")


def _tfi_geography_path(gtfs_zip: Path, filename: str) -> Path | None:
    """Find inputs next to a feed or in the corresponding raw Ireland directory."""
    for directory in (gtfs_zip.parent, *(p / "ireland" for p in gtfs_zip.parents)):
        path = directory / filename
        if path.is_file():
            return path
    return None


def _scheduled_tfi_trips(
    zf: ZipFile, names: dict[str, str], store: FeedTables, stop_ids: pd.Series | None,
) -> pd.DataFrame:
    trip_table = store.text_table(zf, names["trips.txt"])
    on_demand_trip_ids(zf, names["stop_times.txt"])
    columns = ["trip_id", "service_id", "route_id", "shape_id"]
    select = ", ".join(col if col in trip_table.columns else f"NULL AS {col}" for col in columns)
    calls = ""
    crossing = "false"
    if stop_ids is not None:
        store.db.register("tfi_republic_stops", stop_ids.to_frame(name="stop_id"))
        calls = """
            JOIN (
                SELECT t.trip_id, bool_or(r.stop_id IS NULL) AS has_outside_calls
                FROM stop_times t LEFT JOIN tfi_republic_stops r USING (stop_id)
                WHERE t.stop_id IS NOT NULL AND t.stop_id <> ''
                GROUP BY t.trip_id HAVING count(r.stop_id) > 0
            ) USING (trip_id)
        """
        crossing = "has_outside_calls"
    try:
        return store.db.execute(f"""
            SELECT {select}, {crossing} AS has_outside_calls FROM trips
            ANTI JOIN on_demand_trips USING (trip_id)
            {calls}
            WHERE trip_id IS NOT NULL AND trip_id <> ''
        """).df().drop_duplicates("trip_id")
    finally:
        if stop_ids is not None:
            store.db.unregister("tfi_republic_stops")


def load_tfi_stop_times_sample(gtfs_zip: Path, *, max_rows: int | None = None) -> pd.DataFrame:
    """Scheduled stop departures on the shared TFI weekday and Sunday dates."""
    counties = _tfi_geography_path(gtfs_zip, "counties_2019.geojson")
    with ZipFile(gtfs_zip) as zf, feed_tables(zf) as store:
        names = {Path(n).name.lower(): n for n in zf.namelist()}
        # Without county polygons, load_tfi_stops falls back to the NI / bbox clip.
        stop_ids = (
            load_tfi_stops(gtfs_zip, county_boundaries=counties)["stop_id"]
            if "stops.txt" in names else None
        )
        trips = _scheduled_tfi_trips(zf, names, store, stop_ids)
        flags = load_trip_flags(zf, trips, country="ireland")
        counts = count_stop_service(
            zf, names["stop_times.txt"], flags, evening_start=EVENING_START_MIN, max_rows=max_rows,
            unavailable_as_null=True,
        )
    return counts.loc[counts["stop_id"].isin(stop_ids)] if stop_ids is not None else counts


def load_pobal_hp(path: Path) -> pd.DataFrame:
    """Load HP 2022. Accept SA or ED rows. Never rename to IMD."""
    if path.suffix.lower() in {".xlsx", ".xls"}:
        df = pd.read_excel(path)
    else:
        df = pd.read_csv(path)
    cols = {c.lower().strip(): c for c in df.columns}

    def pick(*cands: str) -> str | None:
        for c in cands:
            if c in cols:
                return cols[c]
        for key, orig in cols.items():
            if any(c in key for c in cands):
                return orig
        return None

    sa_col = pick("sa_guid_2022", "sa_pub2022", "sa_code", "sa2022", "small_area")
    ed_col = pick("ed_id_str", "ed_id", "ed_code", "csoed", "electoral")
    hp_col = pick(
        "index22_ed_std_rel_wt",
        "std_rel_wt",
        "hp2022",
        "relative_index",
        "hp_rel",
        "index2022",
        "hp_index",
    )
    if hp_col is None:
        # Prefer a column whose name looks like the relative index, not the 1–5 category.
        named = [
            c
            for c in df.columns
            if pd.api.types.is_numeric_dtype(df[c])
            and any(k in str(c).lower() for k in ("rel", "index", "hp"))
            and "cat" not in str(c).lower()
            and "lab" not in str(c).lower()
        ]
        hp_col = named[0] if named else None
    if hp_col is None:
        raise ValueError(f"Pobal CSV has no HP index column: {list(df.columns)}")
    out = pd.DataFrame()
    out["hp_relative"] = pd.to_numeric(df[hp_col], errors="coerce")
    if sa_col:
        out["sa_code"] = df[sa_col].astype(str)
    else:
        out["sa_code"] = (df[ed_col].astype(str) if ed_col else df.index.astype(str))
    if ed_col:
        # CSO ED_ID_STR is 6 digits; CKAN has 5-digit and slash-joined merged EDs.
        exploded = []
        for i, raw in enumerate(df[ed_col].astype(str)):
            parts = [p.strip() for p in raw.replace(";", "/").split("/") if p.strip()]
            if not parts:
                parts = [raw.strip()]
            for p in parts:
                digits = "".join(ch for ch in p if ch.isdigit())
                code = digits.zfill(6) if digits else p.strip()
                exploded.append((i, code))
        if exploded:
            idx, codes = zip(*exploded)
            out = out.iloc[list(idx)].copy()
            out["ed_code"] = list(codes)
        else:
            out["ed_code"] = df[ed_col].astype(str)
    name_col = pick("ed_name", "sa_name", "name")
    if name_col:
        out["name"] = df[name_col].astype(str)
    county_col = pick("county", "countyname", "localauthority")
    if county_col:
        out["county_raw"] = df[county_col].astype(str)
        out["region"] = out["county_raw"].map(slug_county)
    # HP relative: higher = more affluent (Pobal convention). Decile 1 = most deprived.
    valid = out["hp_relative"].dropna()
    if valid.empty:
        out["hp_decile"] = pd.NA
    else:
        # invert so decile 1 = most disadvantaged (same orientation as IMD decile)
        ranks = out["hp_relative"].rank(method="average", ascending=True)
        out["hp_decile"] = pd.qcut(ranks, 10, labels=False, duplicates="drop") + 1
    return out.dropna(subset=["hp_relative"])


def _itm_xy(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """Irish Transverse Mercator metres (or a local metres approx if pyproj missing)."""
    try:
        from pyproj import Transformer

        t = Transformer.from_crs("EPSG:4326", ITM, always_xy=True)
        x, y = t.transform(lon, lat)
        return np.column_stack([np.asarray(x), np.asarray(y)])
    except Exception:  # noqa: BLE001
        # ~111.32 km per degree; lon scaled by cos(mean lat)
        mean_lat = float(np.nanmean(lat)) if len(lat) else 53.4
        kx = 111_320.0 * math.cos(math.radians(mean_lat))
        return np.column_stack([np.asarray(lon) * kx, np.asarray(lat) * 110_540.0])


def join_sa_stops(
    areas: pd.DataFrame,
    stops: pd.DataFrame,
    *,
    walk_m: float = WALK_M,
) -> pd.DataFrame:
    """Each SA: stop_count within walk_m of its centroid (cKDTree in metres)."""
    if "lat" not in areas.columns or "lon" not in areas.columns:
        raise ValueError("areas need lat/lon centroids")
    out = areas.copy()
    if stops.empty:
        out["stop_count"] = 0
        out["nearest_stop_m"] = np.nan
        out["within_400m"] = False
        return out
    sa_xy = _itm_xy(out["lat"].astype(float).to_numpy(), out["lon"].astype(float).to_numpy())
    st_xy = _itm_xy(
        stops["stop_lat"].astype(float).to_numpy(),
        stops["stop_lon"].astype(float).to_numpy(),
    )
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


def assign_urban_rural(areas: pd.DataFrame) -> pd.DataFrame:
    """Density rule. Labelled in metadata — not England RUC."""
    out = areas.copy()
    population = pd.to_numeric(out["population"], errors="coerce").astype(float)
    if "area_km2" in out.columns and out["area_km2"].notna().any():
        dens = population / out["area_km2"].replace(0, np.nan)
        out["urban_rural"] = np.where(dens >= URBAN_DENSITY_PER_KM2, "urban", "rural")
    else:
        # No area: treat as urban if pop ≥ national median (documented fallback).
        med = population.median() if population.notna().any() else np.nan
        out["urban_rural"] = np.where(population >= med, "urban", "rural")
        out.attrs["urban_rural_rule"] = "population-median fallback (no SA area)"
    out.loc[population.isna(), "urban_rural"] = None
    return out


def attach_service_flags(
    areas: pd.DataFrame,
    stop_times: pd.DataFrame | None,
    stops: pd.DataFrame,
) -> pd.DataFrame:
    """Evening, Sunday and weekday departures from the feed's per-stop counts.

    A day type without a reference date gives NULL counts and flags, never 0.
    """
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
        return mask_unavailable_service(out, unavailable)

    st = stop_times.copy()
    st["stop_id"] = st["stop_id"].astype(str)
    per_stop = st.groupby("stop_id", as_index=False)[["weekday", "evening", "sunday"]].sum()

    stop_xy = stops[["stop_id", "stop_lat", "stop_lon"]].copy()
    stop_xy["stop_id"] = stop_xy["stop_id"].astype(str)
    per_stop = per_stop.merge(stop_xy, on="stop_id", how="left")
    per_stop = per_stop.dropna(subset=["stop_lat", "stop_lon"])
    if per_stop.empty:
        out["weekday_trips"] = 0
        out["evening_trips"] = 0
        out["sunday_trips"] = 0
    else:
        sa_xy = _itm_xy(out["lat"].astype(float).to_numpy(), out["lon"].astype(float).to_numpy())
        st_xy = _itm_xy(
            per_stop["stop_lat"].astype(float).to_numpy(),
            per_stop["stop_lon"].astype(float).to_numpy(),
        )
        from scipy.spatial import cKDTree

        tree = cKDTree(st_xy)
        neigh = tree.query_ball_point(sa_xy, r=WALK_M)
        wd = per_stop["weekday"].to_numpy()
        ev = per_stop["evening"].to_numpy()
        su = per_stop["sunday"].to_numpy()
        w_trips = [int(wd[ix].sum()) if ix else 0 for ix in neigh]
        e_trips = [int(ev[ix].sum()) if ix else 0 for ix in neigh]
        s_trips = [int(su[ix].sum()) if ix else 0 for ix in neigh]
        out["weekday_trips"] = w_trips
        out["evening_trips"] = e_trips
        out["sunday_trips"] = s_trips
    out["no_service"] = out["weekday_trips"].eq(0)
    out["evening_isolated"] = out["evening_trips"].eq(0)
    out["sunday_desert"] = out["sunday_trips"].eq(0)
    # SQI analogue 0–100: log1p weekday trips, scaled to the pack max.
    mx = max(float(out["weekday_trips"].max()), 1.0)
    out["sqi"] = (np.log1p(out["weekday_trips"].astype(float)) / math.log1p(mx) * 100.0).clip(0, 100)
    return mask_unavailable_service(out, unavailable)


def hp_decile_from_relative(series: pd.Series) -> pd.Series:
    if series.nunique() < 2:
        return series * np.nan
    ranks = series.rank(method="average", ascending=True)
    return pd.qcut(ranks, 10, labels=False, duplicates="drop") + 1


def build_ireland_areas(
    *,
    areas: pd.DataFrame,
    stops: pd.DataFrame,
    stop_times: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Fixture-friendly builder: 400 m + bands inputs + HP decile + county."""
    need = {"sa_code", "lat", "lon", "population"}
    missing = need - set(areas.columns)
    if missing:
        raise ValueError(f"areas missing {missing}")
    joined = join_sa_stops(restrict_county_hp(areas), stops)
    joined = attach_service_flags(joined, stop_times, stops)
    if stop_times is not None:
        joined.attrs.update(reference_provenance(stop_times))
    if "hp_relative" not in joined.columns:
        joined["hp_relative"] = np.nan
    if "hp_decile" not in joined.columns:
        joined["hp_decile"] = hp_decile_from_relative(joined["hp_relative"])
    joined["hp_decile"] = joined["hp_decile"].where(joined["hp_relative"].notna())
    if (
        "hp_relative_reason" not in joined
        and joined[["hp_relative", "hp_decile"]].isna().any().any()
    ):
        record_hp_provenance(joined, missing_note=HP_UNAVAILABLE)
    if "region" not in joined.columns:
        joined["region"] = "dublin"
    if "name" not in joined.columns:
        joined["name"] = joined["sa_code"].astype(str)
    pop = pd.to_numeric(joined["population"], errors="coerce")
    pop_pos = pop.where(pop.gt(0))
    infinite_pop = np.isinf(pop).fillna(False)
    joined["trips_per_capita"] = joined["weekday_trips"].astype(float) / pop_pos
    # Zero population fills 0, but unavailable weekday trips or missing population stay NULL.
    zero_pop_with_trips = pop.eq(0) & joined["weekday_trips"].notna()
    joined["trips_per_capita"] = joined["trips_per_capita"].where(~zero_pop_with_trips, 0.0)
    stop_rate_pop = pop_pos.where(np.isfinite(pop))
    joined["stops_per_1k"] = joined["stop_count"].astype(float) / stop_rate_pop * 1000.0
    joined["stops_per_1k_reason"] = pd.Series(pd.NA, index=joined.index, dtype="string")
    joined.loc[pop.isna(), "stops_per_1k_reason"] = "Population is missing."
    joined.loc[pop.le(0), "stops_per_1k_reason"] = "Population is nonpositive."
    joined.loc[infinite_pop, "stops_per_1k_reason"] = "Population is not finite."
    # Keep infinities out of downstream population totals after recording the reason.
    joined["population"] = pop.mask(infinite_pop)
    joined = assign_urban_rural(joined)
    joined["imd_decile"] = joined["hp_decile"]  # warehouse reuse only — UI says HP
    joined["imd_score"] = joined["hp_relative"]
    joined["lsoa_code"] = joined["sa_code"]
    joined["sfca_score_norm"] = np.where(joined["within_400m"], 1.0, 0.0)
    return joined


def write_processed(areas: pd.DataFrame, processed_dir: Path) -> dict[str, Path]:
    """Write Ireland parquets (does not touch England processed files)."""
    ie = processed_dir / "ireland"
    ie.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    demo = ie / "sa_table.parquet"
    areas.to_parquet(demo, index=False)
    paths["sa_table"] = demo
    cents = ie / "sa_centroids.parquet"
    columns = ["sa_code", "lat", "lon", "population", "hp_decile", "region", "name"]
    columns.extend(column for column in HP_PROVENANCE_COLUMNS if column in areas)
    areas[columns].rename(
        columns={"sa_code": "area", "population": "pop", "hp_decile": "imd_decile"}
    ).to_parquet(cents, index=False)
    paths["centroids"] = cents
    # Also the path Studio looks at for Ireland
    (processed_dir / "ireland").mkdir(exist_ok=True)
    return paths
