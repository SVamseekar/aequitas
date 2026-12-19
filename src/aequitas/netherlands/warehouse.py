"""Build data/aequitas_netherlands.duckdb — never overwrites England or Ireland."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
from loguru import logger

from aequitas.core.datastore import data_dir


def _clean(obj: Any) -> Any:
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    return obj


def _json_safe(obj: Any) -> str:
    return json.dumps(_clean(obj), default=str, allow_nan=False)

from aequitas.netherlands.constants import KERNCIJFERS_TABLE, NL_EVENING_NOTE, NL_PROVINCES, STEDELIJKHEID_NOTE
from aequitas.netherlands.sections import catalogue_counts, precompute_netherlands

__all__ = ["build_netherlands_warehouse", "netherlands_warehouse_path"]

_DECILE_COLS = frozenset({"ses_decile", "hp_decile", "imd_decile"})
_INT_COLS = frozenset({"stop_count", "weekday_trips", "evening_trips", "sunday_trips", "stedelijkheid"})
_BOOL_COLS = frozenset({"within_400m", "evening_isolated", "sunday_desert", "no_service"})
_STR_COLS = frozenset(
    {
        "buurt_code",
        "sa_code",
        "lsoa_code",
        "area",
        "name",
        "region",
        "urban_rural",
        "stop_id",
        "stop_name",
        "stop_code",
    }
)


def _sanitize_for_duckdb(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize nullable extension/object columns before DuckDB conn.register()."""
    out = df.copy()
    for col in out.columns:
        s = out[col]
        if col in _DECILE_COLS or col in _INT_COLS:
            out[col] = pd.to_numeric(s, errors="coerce").round().astype("Int64")
        elif col in _BOOL_COLS or isinstance(s.dtype, pd.BooleanDtype):
            out[col] = s.map(lambda v: None if pd.isna(v) else bool(v)).astype("boolean")
        elif col == "stops_per_1k_reason":
            out[col] = s.astype("string")
        elif col in _STR_COLS or s.dtype == object or isinstance(s.dtype, pd.StringDtype):
            out[col] = s.map(lambda v: None if pd.isna(v) else str(v)).astype(object)
        else:
            out[col] = pd.to_numeric(s, errors="coerce").astype("float64")
    return out


def netherlands_warehouse_path(project_root: Path) -> Path:
    return data_dir(project_root) / "aequitas_netherlands.duckdb"


def build_netherlands_warehouse(
    areas_by_mode: dict[str, pd.DataFrame],
    dest: Path,
    *,
    extras_by_mode: dict[str, dict[str, Any]] | None = None,
    vintages: dict[str, str] | None = None,
    stops_by_mode: dict[str, pd.DataFrame] | None = None,
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".duckdb.tmp")
    tmp_wal = tmp.with_name(tmp.name + ".wal")
    for stale in (tmp, tmp_wal):
        if stale.exists():
            stale.unlink()
    extras_by_mode = extras_by_mode or {}
    vintages = vintages or {}
    default_areas = areas_by_mode["bus"] if "bus" in areas_by_mode else next(iter(areas_by_mode.values()))

    # Precompute all section rows and sanitize DataFrames before opening DuckDB.
    mode_order = [m for m in ("bus", "all") if m in areas_by_mode] + [
        m for m in areas_by_mode if m not in ("bus", "all")
    ]
    sec_frames: dict[str, pd.DataFrame] = {}
    n_sections = 0
    gini_v = None
    for mode in mode_order:
        areas = areas_by_mode[mode]
        extras = dict(extras_by_mode.get(mode) or {})
        extras["mode"] = mode
        extras.setdefault("vintage", vintages.get("gtfs", "OVapi"))
        rows = precompute_netherlands(areas, extras)
        n_sections += len(rows)
        if mode == "bus":
            nat = next(
                (
                    r
                    for r in rows
                    if r["region"] == "all" and r["urban_rural"] == "all" and r["section_id"] == "f1_gini"
                ),
                None,
            )
            if nat:
                gini_v = nat["stats"].get("gini")
        if rows:
            sec_frames[mode] = pd.DataFrame(
                [
                    {
                        "region": str(r["region"]),
                        "urban_rural": str(r["urban_rural"]),
                        "section_id": str(r["section_id"]),
                        "mode": str(mode),
                        "stats": _json_safe(r["stats"]),
                        "chart_data": _json_safe(r["chart_data"]),
                        "narrative": str(r["narrative"] or ""),
                    }
                    for r in rows
                ]
            )

    keep = [
        c
        for c in (
            "buurt_code",
            "sa_code",
            "lsoa_code",
            "name",
            "lat",
            "lon",
            "population",
            "region",
            "urban_rural",
            "stedelijkheid",
            "ses_decile",
            "ses_score",
            "hp_decile",
            "hp_relative",
            "imd_decile",
            "imd_score",
            "stop_count",
            "within_400m",
            "sqi",
            "weekday_trips",
            "evening_trips",
            "sunday_trips",
            "evening_isolated",
            "sunday_desert",
            "no_service",
            "trips_per_capita",
            "stops_per_1k",
            "stops_per_1k_reason",
            "sfca_score_norm",
            "area_km2",
            "nearest_stop_m",
            "unemp_rate",
            "no_car_share",
            "elderly_share",
            "income",
            "wmo_share",
            "labour_part",
            "huur_share",
            "buiten_europa_share",
        )
        if c in default_areas.columns
    ]
    demo = _sanitize_for_duckdb(default_areas[keep])
    cents_src = demo.drop(columns=["imd_decile"], errors="ignore").rename(
        columns={"buurt_code": "area", "population": "pop", "ses_decile": "imd_decile"}
    )
    if "area" not in cents_src.columns:
        cents_src["area"] = cents_src.get("sa_code", cents_src.get("lsoa_code"))
    cents_clean = _sanitize_for_duckdb(
        cents_src[["area", "lat", "lon", "pop", "imd_decile", "region", "name"]]
    )
    stops_clean: pd.DataFrame | None = None
    if stops_by_mode and "bus" in stops_by_mode and not stops_by_mode["bus"].empty:
        raw_stops = stops_by_mode["bus"]
        stop_cols = [c for c in ("stop_id", "stop_lat", "stop_lon", "stop_name", "stop_code") if c in raw_stops.columns]
        stops_clean = _sanitize_for_duckdb(raw_stops[stop_cols])

    counts = catalogue_counts()
    nh = default_areas[default_areas["region"] == "noord-holland"]
    gr = default_areas[default_areas["region"] == "groningen"]
    meta = {
        "country": "netherlands",
        "built_at": datetime.now(timezone.utc).isoformat(),
        "n_buurten": str(len(default_areas)),
        "n_provincies": str(default_areas["region"].nunique()),
        "evening_definition": NL_EVENING_NOTE,
        "urban_rural": STEDELIJKHEID_NOTE,
        "deprivation": "CBS SES-WOA 2023 (86092NED). Never labelled IMD.",
        "gtfs": vintages.get("gtfs", "OVapi gtfs-nl.zip"),
        "small_areas": vintages.get("small_areas", "CBS / PDOK buurt 2024"),
        "scope": "Netherlands only. BE/DE stops clipped.",
        "join_rate": vintages.get("join_rate", ""),
        "stedelijkheid": vintages.get("stedelijkheid", STEDELIJKHEID_NOTE),
        "modes": ",".join(mode_order) if mode_order else "bus",
        "catalogue_same": str(counts["same"]),
        "catalogue_replace": str(counts["replace"]),
        "catalogue_omit": str(counts["omit"]),
        "catalogue_answers": str(counts["answers"]),
        "score_noord_holland_bus": vintages.get("score_nh", ""),
        "score_groningen_bus": vintages.get("score_gr", ""),
        "n_noord_holland": str(len(nh)),
        "n_groningen": str(len(gr)),
    }
    meta_df = pd.DataFrame([{"key": str(k), "value": str(v)} for k, v in meta.items()])
    regions = [{"code": "all", "name": "All Netherlands"}] + [
        {"code": s, "name": n} for s, n in NL_PROVINCES if s in set(default_areas["region"].astype(str))
    ]

    conn: duckdb.DuckDBPyConnection | None = None
    try:
        # Primary connection: schema + first mode + demographic/stop/metadata tables, then close.
        conn = duckdb.connect(str(tmp))
        conn.execute(
            """
            CREATE TABLE section_results (
                region VARCHAR,
                urban_rural VARCHAR,
                section_id VARCHAR,
                mode VARCHAR,
                stats JSON,
                chart_data JSON,
                narrative VARCHAR,
                PRIMARY KEY (region, urban_rural, section_id, mode)
            )
            """
        )
        first_mode = mode_order[0] if mode_order else None
        if first_mode and first_mode in sec_frames:
            conn.register("sec_df", sec_frames[first_mode])
            conn.execute(
                """
                INSERT INTO section_results
                SELECT region, urban_rural, section_id, mode,
                       CAST(stats AS JSON), CAST(chart_data AS JSON), narrative
                FROM sec_df
                """
            )
            conn.unregister("sec_df")

        conn.register("demo_df", demo)
        conn.execute("CREATE TABLE lsoa_demographics AS SELECT * FROM demo_df")
        conn.execute("CREATE TABLE lsoa_service_quality AS SELECT * FROM demo_df")
        conn.unregister("demo_df")

        conn.register("cents_df", cents_clean)
        conn.execute("CREATE TABLE lsoa_centroids AS SELECT * FROM cents_df")
        conn.unregister("cents_df")

        if stops_clean is not None and not stops_clean.empty:
            conn.register("stops_df", stops_clean)
            conn.execute("CREATE TABLE naptan_stops AS SELECT * FROM stops_df")
            conn.unregister("stops_df")

        conn.execute(
            "CREATE TABLE provenance (metric_id VARCHAR PRIMARY KEY, value DOUBLE, formula VARCHAR, inputs JSON, source_files VARCHAR[])"
        )
        if isinstance(gini_v, (int, float)) and not (isinstance(gini_v, float) and math.isnan(gini_v)):
            conn.execute(
                "INSERT INTO provenance VALUES (?, ?, ?, ?, ?)",
                [
                    "gini_national",
                    float(gini_v),
                    "population-weighted Gini of OVapi weekday trips/capita (buurten, bus mode)",
                    json.dumps({"n_buurten": int(len(default_areas)), **catalogue_counts()}),
                    ["ovapi", "cbs_ses_woa_86092NED", f"cbs_kerncijfers_{KERNCIJFERS_TABLE}"],
                ],
            )

        conn.execute("CREATE TABLE metadata (key VARCHAR PRIMARY KEY, value VARCHAR)")
        conn.register("meta_df", meta_df)
        conn.execute("INSERT INTO metadata SELECT key, value FROM meta_df")
        conn.unregister("meta_df")
        conn.execute("INSERT INTO metadata VALUES (?, ?)", ["regions_json", json.dumps(regions)])
        conn.close()
        conn = None

        # Append each additional mode in its own closed connection to avoid dual-mode SIGTRAP.
        for extra_mode in mode_order[1:]:
            if extra_mode not in sec_frames:
                continue
            conn = duckdb.connect(str(tmp))
            conn.register("sec_df", sec_frames[extra_mode])
            conn.execute(
                """
                INSERT INTO section_results
                SELECT region, urban_rural, section_id, mode,
                       CAST(stats AS JSON), CAST(chart_data AS JSON), narrative
                FROM sec_df
                """
            )
            conn.unregister("sec_df")
            conn.close()
            conn = None

        try:
            if dest.exists():
                dest.unlink()
            tmp.replace(dest)
            written = dest
        except OSError as exc:
            alt = dest.with_name(dest.stem + ".next.duckdb")
            if alt.exists():
                alt.unlink()
            tmp.replace(alt)
            logger.warning("Could not replace {} ({}). Wrote {}", dest, exc, alt)
            written = alt
        logger.info("Netherlands warehouse {} ({} buurten, {} sections)", written, len(default_areas), n_sections)
        return written
    except Exception:
        if conn is not None:
            conn.close()
            conn = None
        if tmp.exists():
            tmp.unlink()
        raise
    finally:
        if conn is not None:
            conn.close()
