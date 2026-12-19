"""Stats builders for the 9 single/dual-section template contracts.

Covers: a3_walking_distance, a5_service_deserts, b2_operating_hours,
b3_weekend_penalty, c1_route_length, c2_stops_per_route,
d7_deprivation_urban_rural, g2_anomalies, bsa3_tier_distribution.
"""

from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree

from aequitas.analytics.centroids import (
    _normalise_frame as _normalise_centroids,
    load_centroid_points,
)
from aequitas.core.datastore import data_dir
from aequitas.ingestion.naptan import load_naptan

# LSOA-level statistics (coverage %, desert counts) become unstable/misleading
# below this sample size — mirrors equity.py's _MIN_LSOAS_FOR_GINI threshold.
_MIN_LSOAS_FOR_COVERAGE_STATS = 30
_WALK_BUFFER_M = 400.0
_METRIC_CRS = "EPSG:27700"
_BUS_STOP_TYPES = frozenset({"BCT", "BCS", "BCE"})
_ENGLAND_ATCO_PREFIXES = frozenset({"0", "1", "2", "3", "4"})


def _skew_label(mean: float, median: float, std: float) -> str:
    # Express the displayed two-place statistics in hundredths so a skew
    # exactly at the cutoff cannot cross it due to floating-point subtraction.
    mean, median, std = (round(round(value, 2) * 100, 0) for value in (mean, median, std))
    if std == 0:
        return "approximately symmetric"
    skew = (mean - median) / std
    if skew > 0.2:
        return "right-skewed (positive)"
    if skew < -0.2:
        return "left-skewed (negative)"
    return "approximately symmetric"


def _minutes_to_hhmm(minutes: float) -> str | None:
    if pd.isna(minutes):
        return None
    hours, mins = divmod(int(round(minutes)), 60)
    return f"{hours:02d}:{mins:02d}"


def _walking_distance_unavailable(reason: str, *, n_lsoas: int = 0) -> dict:
    return {
        "pct_covered": None,
        "pop_zero_access": None,
        "n_zero_access": None,
        "population_weighted": True,
        "insufficient_data": True,
        "n_lsoas": int(n_lsoas),
        "reason": reason,
    }


def _resolve_dirs(processed_dir: Path | None, raw_dir: Path | None) -> tuple[Path, Path]:
    base = data_dir() if (processed_dir is None or raw_dir is None) else None
    resolved_processed = processed_dir if processed_dir is not None else base / "processed"
    resolved_raw = raw_dir if raw_dir is not None else base / "raw"
    return resolved_processed, resolved_raw


@lru_cache(maxsize=1)
def _bng_transformer():
    from pyproj import Transformer

    return Transformer.from_crs("EPSG:4326", _METRIC_CRS, always_xy=True)


def _wgs84_to_bng(lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    x, y = _bng_transformer().transform(lon, lat)
    return np.asarray(x, dtype=float), np.asarray(y, dtype=float)


def _normalise_stops_frame(df: pd.DataFrame) -> tuple[pd.DataFrame, str | None]:
    if df is None or df.empty:
        return pd.DataFrame(columns=["x", "y"]), "active England NaPTAN bus stops are missing or empty"

    cols = {str(c).strip().lower(): c for c in df.columns}
    stop_type_col = cols.get("stoptype")
    status_col = cols.get("status")
    atco_col = cols.get("atcocode") or cols.get("atco_code") or cols.get("atco")
    missing_filter_cols = [
        name
        for name, col in (("StopType", stop_type_col), ("Status", status_col), ("ATCOCode", atco_col))
        if col is None
    ]
    if missing_filter_cols:
        return (
            pd.DataFrame(columns=["x", "y"]),
            f"active England NaPTAN bus stops are missing required column(s): {', '.join(missing_filter_cols)}",
        )

    work = df[
        df[stop_type_col].astype(str).str.strip().isin(_BUS_STOP_TYPES)
        & (df[status_col].astype(str).str.strip().str.lower() == "active")
        & df[atco_col].astype(str).str.strip().str[0].isin(_ENGLAND_ATCO_PREFIXES)
    ]
    if work.empty:
        return pd.DataFrame(columns=["x", "y"]), "no active England NaPTAN bus stops remain after filtering"

    lat_key = next((cols[k] for k in ("latitude", "lat") if k in cols), None)
    lon_key = next((cols[k] for k in ("longitude", "lon", "lng") if k in cols), None)
    if lat_key and lon_key:
        coords = pd.DataFrame({
            "lat": pd.to_numeric(work[lat_key], errors="coerce"),
            "lon": pd.to_numeric(work[lon_key], errors="coerce"),
        }).dropna()
        if coords.empty:
            return pd.DataFrame(columns=["x", "y"]), "active England NaPTAN bus stops have no valid coordinates"
        x, y = _wgs84_to_bng(coords["lat"].to_numpy(dtype=float), coords["lon"].to_numpy(dtype=float))
    else:
        x_key = cols.get("easting") or cols.get("x")
        y_key = cols.get("northing") or cols.get("y")
        if not (x_key and y_key):
            return pd.DataFrame(columns=["x", "y"]), "bus stop data is missing coordinate columns"
        coords = pd.DataFrame({
            "x": pd.to_numeric(work[x_key], errors="coerce"),
            "y": pd.to_numeric(work[y_key], errors="coerce"),
        }).dropna()
        x = coords["x"].to_numpy(dtype=float)
        y = coords["y"].to_numpy(dtype=float)

    finite = np.isfinite(x) & np.isfinite(y)
    clean = pd.DataFrame({"x": x[finite], "y": y[finite]})
    if clean.empty:
        return pd.DataFrame(columns=["x", "y"]), "active England NaPTAN bus stops have no valid coordinates"
    return clean.reset_index(drop=True), None


def _prepare_centroids(
    centroids_df: pd.DataFrame | None, processed_dir: Path
) -> tuple[pd.DataFrame, str | None]:
    if centroids_df is None:
        pts = load_centroid_points(processed_dir)
        if pts.empty:
            csv_fallback = processed_dir / "lsoa_centroids_ons_pwc_2021.csv"
            if csv_fallback.exists():
                try:
                    pts = _normalise_centroids(pd.read_csv(csv_fallback))
                except Exception as exc:  # noqa: BLE001
                    return pd.DataFrame(columns=["lsoa_code", "lat", "lon"]), f"LSOA centroids could not be loaded: {exc}"
        if pts.empty:
            return pd.DataFrame(columns=["lsoa_code", "lat", "lon"]), "LSOA population-weighted centroids are missing on disk"
        return pts, None

    if centroids_df.empty:
        return pd.DataFrame(columns=["lsoa_code", "lat", "lon"]), "LSOA population-weighted centroids are empty"
    try:
        return _normalise_centroids(centroids_df), None
    except ValueError as exc:
        return pd.DataFrame(columns=["lsoa_code", "lat", "lon"]), f"LSOA centroids are invalid: {exc}"


def _prepare_stops(
    stops_df: pd.DataFrame | None, processed_dir: Path, raw_dir: Path
) -> tuple[pd.DataFrame, str | None]:
    if stops_df is not None:
        return _normalise_stops_frame(stops_df)

    parquet_path = processed_dir / "naptan_stops.parquet"
    if parquet_path.exists():
        return _normalise_stops_frame(pd.read_parquet(parquet_path))

    for raw_name in ("NaPTANcsv.csv", "Stops.csv"):
        raw_path = raw_dir / "naptan" / raw_name
        if raw_path.exists():
            return _normalise_stops_frame(load_naptan(raw_path))

    return pd.DataFrame(columns=["x", "y"]), "active England NaPTAN bus stops are missing on disk"


def _compute_within_400m(centroids: pd.DataFrame, stops: pd.DataFrame) -> pd.DataFrame:
    cx, cy = _wgs84_to_bng(
        centroids["lat"].to_numpy(dtype=float),
        centroids["lon"].to_numpy(dtype=float),
    )
    finite_cent = np.isfinite(cx) & np.isfinite(cy)
    if not finite_cent.all():
        centroids = centroids.loc[finite_cent]
        cx, cy = cx[finite_cent], cy[finite_cent]
    if centroids.empty:
        return pd.DataFrame(columns=["lsoa_code", "within_400m"])
    cent_xy = np.column_stack([cx, cy])
    stop_xy = stops[["x", "y"]].to_numpy(dtype=float)
    distances, _ = cKDTree(stop_xy).query(cent_xy, k=1)
    out = centroids[["lsoa_code"]].copy()
    out["within_400m"] = distances <= _WALK_BUFFER_M
    return out


def _file_sig(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


@lru_cache(maxsize=4)
def _cached_disk_coverage(
    processed_dir_str: str,
    raw_dir_str: str,
    centroids_sig: tuple[int | None, int | None],
    stops_sig: tuple[int | None, int | None, int | None],
) -> tuple[pd.DataFrame | None, str | None]:
    del centroids_sig, stops_sig  # used solely as cache invalidation keys
    processed_dir = Path(processed_dir_str)
    raw_dir = Path(raw_dir_str)
    centroids, c_reason = _prepare_centroids(None, processed_dir)
    if c_reason is not None:
        return None, c_reason
    stops, s_reason = _prepare_stops(None, processed_dir, raw_dir)
    if s_reason is not None:
        return None, s_reason
    return _compute_within_400m(centroids, stops), None


def _build_walking_distance(
    policy_df: pd.DataFrame,
    region: str,
    *,
    stops_df: pd.DataFrame | None = None,
    centroids_df: pd.DataFrame | None = None,
    processed_dir: Path | None = None,
    raw_dir: Path | None = None,
    min_lsoas: int = _MIN_LSOAS_FOR_COVERAGE_STATS,
) -> dict:
    if policy_df.empty:
        return {"insufficient_data": True, "n_lsoas": 0}

    n_lsoas = len(policy_df)
    if n_lsoas < min_lsoas:
        return {"insufficient_data": True, "n_lsoas": n_lsoas}

    missing_cols = [c for c in ("lsoa_cd", "population") if c not in policy_df.columns]
    if missing_cols:
        return _walking_distance_unavailable(
            f"policy data is missing required column(s): {', '.join(missing_cols)}",
            n_lsoas=n_lsoas,
        )

    if stops_df is None and centroids_df is None:
        resolved_processed, resolved_raw = _resolve_dirs(processed_dir, raw_dir)
        centroids_sig = (
            _file_sig(resolved_processed / "lsoa_centroids.parquet"),
            _file_sig(resolved_processed / "lsoa_centroids_ons_pwc_2021.csv"),
        )
        stops_sig = (
            _file_sig(resolved_processed / "naptan_stops.parquet"),
            _file_sig(resolved_raw / "naptan" / "NaPTANcsv.csv"),
            _file_sig(resolved_raw / "naptan" / "Stops.csv"),
        )
        coverage_df, reason = _cached_disk_coverage(
            str(resolved_processed), str(resolved_raw), centroids_sig, stops_sig
        )
    else:
        resolved_processed, resolved_raw = _resolve_dirs(processed_dir, raw_dir)
        centroids, reason = _prepare_centroids(centroids_df, resolved_processed)
        if reason is None:
            stops, reason = _prepare_stops(stops_df, resolved_processed, resolved_raw)
            coverage_df = _compute_within_400m(centroids, stops) if reason is None else None
        else:
            coverage_df = None

    if reason is not None or coverage_df is None:
        return _walking_distance_unavailable(
            reason or "400m coverage inputs are unavailable",
            n_lsoas=n_lsoas,
        )

    work = policy_df.copy()
    work["lsoa_code"] = work["lsoa_cd"].astype(str)
    work["population"] = pd.to_numeric(work["population"], errors="coerce")
    valid = work[work["population"].notna() & (work["population"] >= 0)]
    if valid.empty:
        return _walking_distance_unavailable(
            "total population in selected LSOAs is zero or missing",
            n_lsoas=n_lsoas,
        )

    joined = valid.merge(coverage_df, on="lsoa_code", how="left")
    missing_centroid = joined["within_400m"].isna()
    unmatched_with_pop = missing_centroid & (joined["population"] > 0)
    if unmatched_with_pop.any():
        n_unmatched = int(unmatched_with_pop.sum())
        return _walking_distance_unavailable(
            f"{n_unmatched} selected LSOA(s) with population have no centroid",
            n_lsoas=n_lsoas,
        )

    joined = joined.loc[~missing_centroid]
    if joined.empty:
        return _walking_distance_unavailable(
            "no LSOAs in this selection matched LSOA population-weighted centroids",
            n_lsoas=n_lsoas,
        )

    total_pop = float(joined["population"].sum())
    if total_pop <= 0:
        return _walking_distance_unavailable(
            "total population in matched LSOAs is zero or missing",
            n_lsoas=n_lsoas,
        )

    within = joined["within_400m"].astype(bool)
    covered_pop = float(joined.loc[within, "population"].sum())
    zero_access = joined.loc[~within]
    pop_zero = float(zero_access["population"].sum())
    n_zero = int((~within).sum())

    stats: dict = {
        "pct_covered": covered_pop / total_pop * 100.0,
        "n_zero_access": n_zero,
        "pop_zero_access": pop_zero,
        "population_weighted": True,
    }

    if region == "all" and n_zero > 0 and "region" in zero_access.columns:
        worst = zero_access.groupby("region").size().idxmax()
        stats["worst_region"] = str(worst)

    return stats


def _build_service_deserts(policy_df: pd.DataFrame, service_levels_df: pd.DataFrame | None, region: str) -> dict:
    if policy_df.empty or service_levels_df is None or service_levels_df.empty:
        return {"insufficient_data": True, "n_lsoas": len(policy_df)}

    n_lsoas = len(policy_df)
    if n_lsoas < _MIN_LSOAS_FOR_COVERAGE_STATS:
        return {"insufficient_data": True, "n_lsoas": n_lsoas}

    joined = policy_df.merge(service_levels_df[["lsoa_cd", "stop_count"]], on="lsoa_cd", how="inner")
    deserts = joined[joined["stop_count"] == 0]
    if deserts.empty:
        return {}

    national_mean_imd = float(policy_df["imd_score"].mean())

    stats = {
        "n_desert_lsoas": int(len(deserts)),
        "pop_affected": float(deserts["population"].sum()),
        "mean_imd_score": round(float(deserts["imd_score"].mean()), 1),
        "national_mean_imd": round(national_mean_imd, 1),
    }

    if region == "all":
        by_region = deserts.groupby("region").size()
        largest = by_region.idxmax()
        stats["largest_region"] = str(largest)
        stats["largest_region_count"] = int(by_region.loc[largest])

    return stats


def _build_operating_hours(service_quality_df: pd.DataFrame | None) -> dict:
    if service_quality_df is None or service_quality_df.empty:
        return {}

    # NULL evening_isolated = no evening reference date: unknown, not False.
    known = service_quality_df["evening_isolated"].astype("boolean").dropna()
    n_total = len(known)
    n_evening_isolated = int(known.sum()) if n_total else None

    return {
        "median_first_service": _minutes_to_hhmm(service_quality_df["first_service_min"].median()) if n_total else None,
        "median_last_service": _minutes_to_hhmm(service_quality_df["last_service_min"].median()) if n_total else None,
        "n_evening_isolated": n_evening_isolated,
        "pct_evening_isolated": n_evening_isolated / n_total * 100 if n_evening_isolated is not None else None,
    }


def _build_weekend_penalty(service_quality_df: pd.DataFrame | None) -> dict:
    """Build sunday/weekend penalty stats from lsoa_service_quality.

    NOTE: lsoa_service_levels.total_weekday_trips/total_saturday_trips/
    total_sunday_trips are zero-filled (see MEMORY.md Critical Data Traps),
    so this builder uses lsoa_service_quality's total_weekday_departures /
    total_sunday_departures and sunday_desert flag instead. No Saturday
    departure figure exists in any audit table — saturday_pct_drop is
    therefore omitted (the template treats it as optional).
    """
    if service_quality_df is None or service_quality_df.empty:
        return {}
    required = {"total_weekday_departures", "total_sunday_departures", "sunday_desert"}
    if not required.issubset(service_quality_df.columns):
        return {}

    known_deserts = service_quality_df["sunday_desert"].astype("boolean").dropna()
    paired = service_quality_df.dropna(subset=["total_weekday_departures", "total_sunday_departures"])
    weekday = float(paired["total_weekday_departures"].sum())
    sunday = float(paired["total_sunday_departures"].sum())
    n_deserts = int(known_deserts.sum()) if not known_deserts.empty else None

    return {
        "sunday_pct_drop": (1 - sunday / weekday) * 100 if weekday else None,
        "n_sunday_desert": n_deserts,
        "pct_sunday_desert": round(n_deserts / len(known_deserts) * 100, 1) if n_deserts is not None else None,
    }


def _build_distribution_section(route_geometries_df: pd.DataFrame | None, region: str, region_name: str, column: str, metric_name: str, unit: str) -> dict:
    if route_geometries_df is None or route_geometries_df.empty or column not in route_geometries_df.columns:
        return {}

    df = route_geometries_df
    if region != "all" and "primary_region" in df.columns:
        df = df[df["primary_region"] == region_name]
    if df.empty:
        return {}

    values = df[column].dropna()
    if values.empty:
        # e.g. London: all 915 routes have has_geometry=False, so length_km
        # is 100% null — the summary would have NaN
        # mean/median that leak into the narrative as "nan km".
        return {"insufficient_data": True, "n_routes": int(len(df)), "metric_name": metric_name}

    p10, q1, median, q3, p90 = map(float, values.quantile([0.10, 0.25, 0.50, 0.75, 0.90]))
    mean = float(values.mean())
    std = float(values.std())
    iqr = q3 - q1
    return {
        "mean": mean,
        "median": median,
        "std": std,
        "cv": std / mean if mean != 0 else float("inf"),
        "iqr": iqr,
        "p10": p10,
        "p90": p90,
        "n_outliers": int(((values < q1 - 3 * iqr) | (values > q3 + 3 * iqr)).sum()),
        "metric_name": metric_name,
        "unit": unit,
        "skew_label": _skew_label(mean, median, std),
    }


def _build_deprivation_heatmap(policy_df: pd.DataFrame) -> dict:
    if policy_df.empty:
        return {}

    grouped = policy_df.groupby(["imd_decile", "urban_rural"])["service_quality_index"].mean().dropna()
    if grouped.empty:
        return {}

    worst_idx = grouped.idxmin()
    best_idx = grouped.idxmax()

    def _cell(idx: tuple) -> dict:
        decile, area_type = idx
        return {"label": f"Decile {decile}, {area_type}", "value": round(float(grouped.loc[idx]), 1)}

    return {
        "x_dimension": "IMD decile",
        "y_dimension": "urban/rural classification",
        "metric_name": "service quality index",
        "worst_cell": _cell(worst_idx),
        "best_cell": _cell(best_idx),
    }


def _build_anomalies(anomalies_df: pd.DataFrame | None) -> dict:
    if anomalies_df is None or anomalies_df.empty:
        return {}

    n_total = len(anomalies_df)
    type_counts = anomalies_df["anomaly_type"].value_counts()

    return {
        "n_anomalies": int(anomalies_df["both_anomaly"].sum()),
        "pct_anomalies": int(anomalies_df["both_anomaly"].sum()) / n_total * 100,
        "n_positive": int(type_counts.get("positive_deprived_well_served", 0)),
        "n_inefficiency": int(type_counts.get("inefficiency_affluent_poor_served", 0)),
        "n_policy_failure": int(type_counts.get("policy_failure_elderly_no_service", 0)),
    }


def _build_tier_distribution(lta_df: pd.DataFrame | None, urban_rural: str) -> dict:
    """Build the bsa3_tier_distribution stats dict.

    Args:
        lta_df: lta_franchising_readiness rows for the active region scope.
        urban_rural: Active area-type filter. lta_franchising_readiness is
            LAD-grain with no urban/rural classification, so the result is
            identical regardless of this value — `is_lad_level_unfiltered`
            tells the template whether to surface that caveat.

    Returns:
        Dict matching tier_distribution.j2's contract, or {} if lta_df is
        missing/empty.
    """
    if lta_df is None or lta_df.empty:
        return {}

    tier_counts = lta_df["readiness_tier"].value_counts()
    return {
        "n_total": int(len(lta_df)),
        "n_tier1": int(tier_counts.get("Tier 1 — High", 0)),
        "n_tier2": int(tier_counts.get("Tier 2 — Medium", 0)),
        "n_tier3": int(tier_counts.get("Tier 3 — Low", 0)),
        "is_lad_level_unfiltered": urban_rural != "all",
    }


def build_misc_stats(
    section_id: str,
    region: str,
    region_name: str,
    urban_rural: str,
    policy_df: pd.DataFrame,
    service_levels_df: pd.DataFrame | None,
    service_quality_df: pd.DataFrame | None,
    route_geometries_df: pd.DataFrame | None,
    anomalies_df: pd.DataFrame | None,
    lta_df: pd.DataFrame | None,
    *,
    stops_df: pd.DataFrame | None = None,
    centroids_df: pd.DataFrame | None = None,
    processed_dir: Path | None = None,
    raw_dir: Path | None = None,
    min_lsoas: int = _MIN_LSOAS_FOR_COVERAGE_STATS,
) -> dict:
    """Build stats for one of the 9 misc-module sections.

    Args:
        section_id: One of the 9 covered section IDs.
        region: Active region filter ("all" or an ONS region code) — used to
            decide whether to surface "worst region"/"largest region" keys
            (only meaningful at national scope) and to filter route_geometries
            by primary_region for c1/c2.
        region_name: Human-readable region name resolved via REGION_NAMES
            (e.g. "London" for code "E12000007"), or "all". Used to filter
            route_geometries_df.primary_region, which stores full region
            names rather than ONS codes — analogous to how precompute.py
            resolves region_name before filtering policy_df.
        urban_rural: Active area-type filter — unused for value computation
            (kept for signature symmetry with other builders), except for
            bsa3 where it flags an LAD-level "not subdivided" caveat.
        policy_df: lsoa_policy_synthesis rows for the active filter scope.
        service_levels_df: lsoa_service_levels rows for the active scope
            (joined to policy_df via lsoa_cd where needed). Required for
            a5/b3, otherwise None.
        service_quality_df: lsoa_service_quality rows for the active scope.
            Required for b2, otherwise None.
        route_geometries_df: route_geometries rows for the active scope.
            Required for c1/c2, otherwise None.
        anomalies_df: anomalies rows for the active scope. Required for g2,
            otherwise None.
        lta_df: lta_franchising_readiness rows for the active scope. Required
            for bsa3, otherwise None.

    Returns:
        Dict matching the relevant template's contract, or {} when required
        source data is missing/empty.
    """
    if section_id == "a3_walking_distance":
        return _build_walking_distance(
            policy_df,
            region,
            stops_df=stops_df,
            centroids_df=centroids_df,
            processed_dir=processed_dir,
            raw_dir=raw_dir,
            min_lsoas=min_lsoas,
        )
    if section_id == "a5_service_deserts":
        return _build_service_deserts(policy_df, service_levels_df, region)
    if section_id == "b2_operating_hours":
        return _build_operating_hours(service_quality_df)
    if section_id == "b3_weekend_penalty":
        return _build_weekend_penalty(service_quality_df)
    if section_id == "c1_route_length":
        return _build_distribution_section(route_geometries_df, region, region_name, "length_km", "route length", "km")
    if section_id == "c2_stops_per_route":
        return _build_distribution_section(route_geometries_df, region, region_name, "stop_count", "stops per route", "stops")
    if section_id == "d7_deprivation_urban_rural":
        return _build_deprivation_heatmap(policy_df)
    if section_id == "g2_anomalies":
        return _build_anomalies(anomalies_df)
    if section_id == "bsa3_tier_distribution":
        return _build_tier_distribution(lta_df, urban_rural)
    return {}
