"""Service quality processing from reference-day GTFS headways.

Reuse calendar-aware audit headways when they match the feed and date settings.
Otherwise stream stop_times.txt from the BODS archive.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import numpy as np
import pandas as pd
from loguru import logger

from aequitas.core.config import PipelineConfig
from aequitas.core.gtfs_calendar import (
    load_trip_flags,
    read_cached_counts,
    read_frequencies,
    reference_date_overrides,
    reference_provenance,
    stop_visit_store,
    unavailable_day_types,
    write_cached_counts,
)
from aequitas.core.gtfs_tables import feed_tables
from aequitas.ingestion.boundaries import load_lsoa_boundaries

# Time band thresholds (minutes from midnight) — matches Phase 0 notebook 04b exactly
_AM_PEAK_START = 7 * 60       # 07:00
_AM_PEAK_END = 9 * 60 + 30    # 09:30
_INTERPEAK_END = 16 * 60      # 16:00
_PM_PEAK_END = 18 * 60 + 30   # 18:30
_EVENING_START = _PM_PEAK_END  # 18:30 — departure at or after this = "evening"
_EVENING_THRESHOLD = 19 * 60  # 19:00 — last service before 19:00 = evening isolated
_NIGHT_THRESHOLD = 22 * 60    # 22:00 — last service before 22:00 = night isolated


def _compute_headway_stats(departures: Mapping[int, int]) -> dict:
    """Compute headway statistics from counts by departure minute."""
    # Count departures individually, while preserving the distinct-minute
    # basis for headway gaps. Only rows placed in time (minute >= 0) count.
    deps = sorted(minute for minute in departures if minute >= 0)
    n_placed = sum(departures[d] for d in deps)
    first_dep = deps[0] if deps else None
    last_dep = deps[-1] if deps else None
    span = last_dep - first_dep if first_dep is not None and last_dep is not None else None
    gaps = np.diff(np.asarray(deps, dtype=float))
    mean_h = float(gaps.mean()) if len(gaps) else None

    n_am = sum(departures[d] for d in deps if _AM_PEAK_START <= d < _AM_PEAK_END)
    n_inter = sum(departures[d] for d in deps if _AM_PEAK_END <= d < _INTERPEAK_END)
    n_pm = sum(departures[d] for d in deps if _INTERPEAK_END <= d < _PM_PEAK_END)
    n_eve = sum(departures[d] for d in deps if d >= _EVENING_START)

    am_tph = n_am / 2.5 if n_am > 0 else 0.0
    inter_tph = n_inter / 6.5 if n_inter > 0 else 0.0
    peak_interpeak = round(am_tph / inter_tph, 2) if inter_tph > 0 else None

    return {
        "n_trips": n_placed,
        "mean_headway_min": round(mean_h, 1) if mean_h is not None else None,
        "median_headway_min": round(float(np.median(gaps)), 1) if len(gaps) else None,
        "max_headway_min": round(float(gaps.max()), 1) if len(gaps) else None,
        "cov_headway": round(float(gaps.std()) / mean_h, 3) if mean_h else None,
        "first_dep": first_dep,
        "last_dep": last_dep,
        "span_min": span,
        "peak_interpeak_ratio": peak_interpeak,
        "n_am_peak": n_am,
        "n_interpeak": n_inter,
        "n_pm_peak": n_pm,
        "n_evening": n_eve,
    }


# Rule for n_trips, desert flags, headway and time-window counts: every stop
# visit placed by gtfs_calendar.stop_visit_store counts. That one rule (timed
# stop, or untimed stop between two timed stops, interpolated in seconds and
# floored to the minute; frequency templates anchored on their first timed
# stop) is shared with stop_departure_chunks. Visits are summed per day type.
_DAY_COUNTS_SQL = """
SELECT v.stop_id, v.dep_min, {day_sums}
FROM stop_visits v JOIN flags f ON f.trip_id = v.trip_id
GROUP BY v.stop_id, v.dep_min
"""


def _add_counts(
    stop_day_departures: dict[tuple[str, str], Counter[int]],
    day_type: str,
    stops: Iterable[str],
    minutes: Iterable[int],
    counts: Iterable[int],
) -> None:
    for stop_id, minute, count in zip(stops, minutes, counts, strict=True):
        stop_day_departures.setdefault((stop_id, day_type), Counter())[minute] += count


def _stream_stop_times(
    zip_path: Path,
    trips_df: pd.DataFrame | None = None,
    chunk_size: int = 1_000_000,
    *,
    reference_dates: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Stream departures for each of the feed's reference service dates."""
    stop_day_departures: dict[tuple[str, str], Counter[int]] = {}
    logger.info("Streaming stop_times.txt for headway computation")

    with ZipFile(zip_path) as zf, feed_tables(zf) as store:
        if trips_df is None:
            store.text_table(zf, "trips.txt")
            trips_df = store.db.execute("SELECT trip_id, service_id FROM trips").fetchdf().fillna("")
        frequencies = read_frequencies(zf)
        flags = load_trip_flags(
            zf, trips_df, country="england", reference_dates=reference_dates,
            frequencies=frequencies,
        )
        active = flags.loc[flags.any(axis=1)]
        templates = active.index.intersection(pd.Index(list(frequencies)))
        day_types = [str(day_type) for day_type in flags.columns]
        with stop_visit_store(
            zf, "stop_times.txt", active.index, frequencies, templates, chunk_size=chunk_size,
        ) as con:
            con.register("flag_rows", active.rename_axis("trip_id").reset_index())
            con.execute("CREATE OR REPLACE TEMP TABLE flags AS SELECT * FROM flag_rows")
            day_sums = ", ".join(
                f'sum(CAST(f."{day}" AS INTEGER)) AS "{day}"' for day in day_types
            )
            cursor = con.execute(_DAY_COUNTS_SQL.format(day_sums=day_sums))
            while not (batch := cursor.fetch_df_chunk(vectors_per_chunk=256)).empty:
                for day_type in day_types:
                    rows = batch.loc[batch[day_type] > 0]
                    _add_counts(
                        stop_day_departures, day_type,
                        rows["stop_id"].tolist(), rows["dep_min"].tolist(),
                        rows[day_type].tolist(),
                    )

    logger.info("Computing headway stats for {} (stop, day_type) pairs", len(stop_day_departures))
    records = [
        {"stop_id": stop_id, "day_type": day_type, **_compute_headway_stats(departures)}
        for (stop_id, day_type), departures in stop_day_departures.items()
    ]
    result = pd.DataFrame(records, columns=["stop_id", "day_type", *_compute_headway_stats({})])
    result.attrs.update(flags.attrs)
    return result


def _build_bods_stop_lsoa(zip_path: Path, lsoa_gdf: gpd.GeoDataFrame) -> pd.DataFrame:
    """Spatial join BODS stops.txt → LSOAs (matches Phase 0 04b methodology)."""
    with ZipFile(zip_path) as zf:
        with zf.open("stops.txt") as f:
            bods_stops = pd.read_csv(f, usecols=["stop_id", "stop_lat", "stop_lon"],
                                     dtype={"stop_id": str})

    bods_stops = bods_stops[
        bods_stops["stop_lat"].between(49.8, 55.9) &
        bods_stops["stop_lon"].between(-6.5, 1.9)
    ].copy()

    stops_gdf = gpd.GeoDataFrame(
        bods_stops[["stop_id"]],
        geometry=gpd.points_from_xy(bods_stops["stop_lon"], bods_stops["stop_lat"]),
        crs="EPSG:4326",
    ).to_crs("EPSG:27700")

    lsoa_27700 = lsoa_gdf.to_crs("EPSG:27700")
    joined = gpd.sjoin(
        stops_gdf[["stop_id", "geometry"]],
        lsoa_27700[["LSOA21CD", "geometry"]],
        how="left",
        predicate="within",
    )[["stop_id", "LSOA21CD"]].drop_duplicates(subset="stop_id")

    matched = joined["LSOA21CD"].notna().sum()
    logger.info("BODS stops → LSOA: {}/{} matched ({:.1f}%)",
                matched, len(stops_gdf), matched / len(stops_gdf) * 100)

    return joined.rename(columns={"LSOA21CD": "lsoa_code"})


def _aggregate_to_lsoa(
    stop_headways: pd.DataFrame,
    stops_with_lsoa: pd.DataFrame,
    lsoa_gdf: gpd.GeoDataFrame,
) -> pd.DataFrame:
    """Aggregate stop-level headways → LSOA-level quality metrics + SQI."""
    wd = stop_headways[stop_headways["day_type"] == "weekday"].copy()
    wd = wd.merge(stops_with_lsoa, on="stop_id", how="left")

    sunday = stop_headways.loc[
        stop_headways["day_type"].eq("sunday"), ["stop_id", "n_trips"]
    ].merge(stops_with_lsoa, on="stop_id", how="left")
    sunday_totals = sunday.groupby("lsoa_code")["n_trips"].sum().rename("total_sunday_departures")

    lsoa_agg = (
        wd.dropna(subset=["lsoa_code"])
        .groupby("lsoa_code")
        .agg(
            n_stops_with_service=("stop_id", "count"),
            mean_headway_min=("mean_headway_min", "mean"),
            median_headway_min=("median_headway_min", "median"),
            cov_headway=("cov_headway", "mean"),
            first_service_min=("first_dep", "min"),
            last_service_min=("last_dep", "max"),
            total_weekday_departures=("n_trips", "sum"),
            n_stops_with_evening=("n_evening", lambda x: (x > 0).sum()),
            peak_interpeak_ratio=("peak_interpeak_ratio", "median"),
            span_min=("span_min", "mean"),
        )
        .reset_index()
    )

    all_lsoas = pd.DataFrame({"lsoa_code": lsoa_gdf["LSOA21CD"].values})
    lsoa_quality = all_lsoas.merge(lsoa_agg, on="lsoa_code", how="left")
    lsoa_quality = lsoa_quality.join(sunday_totals, on="lsoa_code")
    unavailable = unavailable_day_types(stop_headways)
    if "sunday" in unavailable:
        # No Sunday reference date: unknown, not zero departures.
        lsoa_quality["total_sunday_departures"] = np.nan
    else:
        # A Sunday date exists, so an LSOA with no Sunday departure observed has 0 trips: a true
        # desert. This holds whether or not it has weekday service (and even if weekday is unknown).
        lsoa_quality["total_sunday_departures"] = lsoa_quality["total_sunday_departures"].fillna(0)
    lsoa_quality.attrs.update(reference_provenance(stop_headways))

    lsoa_quality["sqi"] = _compute_sqi(
        lsoa_quality,
        sunday_available="sunday" not in unavailable,
        weekday_available="weekday" not in unavailable,
    )

    lsoa_quality["evening_isolated"] = (
        lsoa_quality["last_service_min"].isna()
        | (lsoa_quality["last_service_min"] < _EVENING_THRESHOLD)
    )
    lsoa_quality["night_isolated"] = (
        lsoa_quality["last_service_min"].isna()
        | (lsoa_quality["last_service_min"] < _NIGHT_THRESHOLD)
    )
    # Desert = observed 0 departures; an unknown total (unavailable day type) stays NULL.
    lsoa_quality["sunday_desert"] = (
        lsoa_quality["total_sunday_departures"].eq(0)
        .where(lsoa_quality["total_sunday_departures"].notna())
        .astype("boolean")
    )
    lsoa_quality["no_service"] = lsoa_quality["n_stops_with_service"].isna()
    # A flag derived from a day type without a reference date is NULL, not True.
    for day_type, flags in (
        ("sunday", ("sunday_desert",)),
        ("weekday", ("evening_isolated", "night_isolated", "no_service")),
    ):
        if day_type in unavailable:
            for flag in flags:
                lsoa_quality[flag] = pd.array([pd.NA] * len(lsoa_quality), dtype="boolean")

    return lsoa_quality.reset_index(drop=True)


def _compute_sqi(
    lsoa_df: pd.DataFrame, *, sunday_available: bool = True, weekday_available: bool = True,
) -> pd.Series:
    """Compute composite Service Quality Index (0-100) for each LSOA.

    For an area with weekday departures but no measurable headway, omit the
    headway component. Omit the Sunday component without a Sunday reference
    date. Divide each area's weighted sum by its remaining component weight.
    Areas without weekday service score zero. Without a weekday date the SQI is NULL.

    Component scores and nominal weights from Phase 0 notebook 04b:
    1. Headway score  (40%): 0 for no service; 100 - (mean_headway/60)*100 clipped [0,100]
    2. Span score     (20%): (last_service - first_service) / (18*60) * 100 clipped [0,100]
    3. Frequency score(20%): total_weekday_departures / 100 * 100 clipped [0,100]
    4. Evening score  (10%): 0 for no service; (last_dep - 18*60) / (4*60) * 100 clipped [0,100]
    5. Sunday score   (10%): 0 when no weekday; sunday/weekday * 200 clipped [0,100]
    """
    q = lsoa_df.copy()

    has_service = q["total_weekday_departures"].fillna(0).gt(0)
    headway_score = (100 - q["mean_headway_min"] / 60 * 100).clip(0, 100)
    q["score_headway"] = headway_score.where(has_service, 0.0)

    service_span = (
        q["last_service_min"].fillna(0) - q["first_service_min"].fillna(0)
    ).clip(lower=0)
    q["score_span"] = (service_span / (18 * 60) * 100).clip(0, 100)

    q["score_frequency"] = (q["total_weekday_departures"].fillna(0) / 100 * 100).clip(0, 100)

    q["score_evening"] = np.where(
        q["last_service_min"].notna(),
        ((q["last_service_min"] - 18 * 60) / (4 * 60) * 100).clip(0, 100),
        0.0,
    )

    q["score_sunday"] = np.where(
        has_service,
        (q["total_sunday_departures"].fillna(0) / q["total_weekday_departures"].fillna(1) * 200).clip(0, 100),
        0.0,
    )

    if not weekday_available:
        return pd.Series(np.nan, index=q.index)
    sqi = (
        0.40 * q["score_headway"].fillna(0)
        + 0.20 * q["score_span"]
        + 0.20 * q["score_frequency"]
        + 0.10 * q["score_evening"]
    )
    if sunday_available:
        sqi += 0.10 * q["score_sunday"]
    total_weight = (1.0 if sunday_available else 0.90) - 0.40 * q["score_headway"].isna()
    return (sqi / total_weight).round(2)


def compute_service_quality(cfg: PipelineConfig) -> pd.DataFrame:
    """Compute England LSOA service quality on the selected GTFS dates."""
    zip_path = cfg.raw_dir / "bods" / "bods_gtfs_all.zip"
    audit_headways = cfg.audit_dir / "stop_headways.parquet"
    overrides = reference_date_overrides(zip_path.name)

    stop_headways = (
        None if cfg.force_full_network else read_cached_counts(audit_headways, zip_path, overrides)
    )
    if stop_headways is not None:
        logger.info("Loading calendar-aware stop headways from {}", audit_headways)
    else:
        logger.info("Streaming GTFS stop_times to compute calendar-aware headways")
        stop_headways = _stream_stop_times(
            zip_path, chunk_size=cfg.stop_times_chunk_size, reference_dates=overrides,
        )
        write_cached_counts(stop_headways, audit_headways, zip_path, overrides)

    # Spatial join BODS stops → LSOAs
    logger.info("Assigning stops to LSOAs for service quality aggregation")
    lsoa_gdf = load_lsoa_boundaries(cfg.raw_dir / "boundaries")
    stops_with_lsoa = _build_bods_stop_lsoa(zip_path, lsoa_gdf)

    # Aggregate to LSOA level
    lsoa_quality = _aggregate_to_lsoa(stop_headways, stops_with_lsoa, lsoa_gdf)

    n_eve = int(lsoa_quality["evening_isolated"].sum())
    n_sun = int(lsoa_quality["sunday_desert"].sum())
    mean_sqi = float(lsoa_quality["sqi"].mean())
    logger.info(
        "Service quality: {} LSOAs, mean SQI={:.1f}, evening_isolated={}, sunday_desert={}",
        len(lsoa_quality), mean_sqi, n_eve, n_sun,
    )
    return lsoa_quality
