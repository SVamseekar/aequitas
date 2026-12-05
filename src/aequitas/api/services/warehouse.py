"""DuckDB query helpers — read-only access to pre-computed data."""
from __future__ import annotations

import json
import math
import re
from typing import Any, Literal

import duckdb
from loguru import logger

from aequitas.analytics.appraisal import SCENARIOS, Country
from aequitas.analytics.equity import CI_FORMULA, PALMA_FORMULA
from aequitas.warehouse.json_values import json_values, read_json_values
from aequitas.warehouse.provenance import has_legacy_metric_narrative
from aequitas.warehouse.stats_builders.economic import build_economic_stats, scenario_fields

# Dimension → section_id prefixes. The 55 section IDs follow a naming convention:
# a1_*, a2_*, ..., b1_*, ..., bsa1_*, ps1_*, etc.
# Each dimension maps to one or more prefix groups.
DIMENSION_PREFIXES: dict[str, list[str]] = {
    "equity": ["f"],
    "accessibility": ["a"],
    "service_quality": ["b"],
    "route_network": ["c"],
    "correlations": ["d", "g"],
    "economic": ["j"],
    "bus_services_act": ["bsa"],
    "scenarios": ["ps"],
}

# Headline section per dimension (section_id, stat_key)
# Keys must match actual stats produced by precompute.py
HEADLINE_SECTIONS: dict[str, tuple[str, str]] = {
    "equity": ("f1_gini", "gini"),
    "accessibility": ("a3_walking_distance", "pct_covered"),
    "service_quality": ("b1_frequency", "national_avg"),
    "route_network": ("c3_operator_hhi", "hhi"),
    "correlations": ("d1_coverage_deprivation", "r"),
    "economic": ("j3_carbon", "co2_saving_tonnes"),
    "bus_services_act": ("bsa1_franchising_readiness", "national_avg"),
    "scenarios": ("ps1_freq_restoration", "scenario.population_affected"),
}


def _build_prefix_pattern(prefixes: list[str]) -> str:
    """Build a SQL WHERE clause for prefix-based section_id matching.

    Single-letter prefixes (e.g. "b") use regexp to match "b<digit>..."
    to avoid collisions like "b%" matching "bsa1_*". Multi-letter prefixes
    (e.g. "bsa", "ps") use plain LIKE.

    Safety: prefixes are sourced exclusively from the DIMENSION_PREFIXES constant
    above — they are never derived from user input, so SQL injection is not possible.
    """
    conditions = []
    for p in prefixes:
        if len(p) == 1:
            conditions.append(f"regexp_matches(section_id, '^{p}[0-9]')")
        else:
            conditions.append(f"section_id LIKE '{p}%'")
    return " OR ".join(conditions)


def _has_mode_column(db: duckdb.DuckDBPyConnection) -> bool:
    cols = [r[1] for r in db.execute("PRAGMA table_info('section_results')").fetchall()]
    return "mode" in cols


def query_sections(
    db: duckdb.DuckDBPyConnection,
    dimension: str,
    region: str = "all",
    urban_rural: str = "all",
    mode: str | None = None,
    country: Country = "england",
) -> list[dict[str, Any]]:
    """Query section_results for a dimension's sections."""
    results, _ = query_sections_with_mode(db, dimension, region, urban_rural, mode, country)
    return results


def query_sections_with_mode(
    db: duckdb.DuckDBPyConnection,
    dimension: str,
    region: str,
    urban_rural: str,
    mode: str | None,
    country: Country,
) -> tuple[list[dict[str, Any]], Literal["bus", "all"] | None]:
    """Return sections and the mode applied by the warehouse query."""
    prefixes = DIMENSION_PREFIXES.get(dimension, [])
    if not prefixes:
        logger.debug(f"No prefixes for dimension={dimension}")
        return [], None

    where_prefix = _build_prefix_pattern(prefixes)
    logger.debug(f"Querying sections: dimension={dimension}, region={region}, urban_rural={urban_rural}")
    sql = f"""
        SELECT section_id, stats, chart_data, narrative
        FROM section_results
        WHERE ({where_prefix})
          AND region = ?
          AND urban_rural = ?
    """
    params: list[Any] = [region, urban_rural]
    filtered_mode: Literal["bus", "all"] | None = None
    if _has_mode_column(db):
        sql += " AND mode = ?"
        filtered_mode = "all" if mode == "all" else "bus"
        params.append(filtered_mode)
    sql += " ORDER BY section_id"
    rows = db.execute(sql, params).fetchall()

    results = []
    for section_id, stats, chart_data, narrative in rows:
        stats = read_json_values(stats) or {}
        chart_data = read_json_values(chart_data) or {}
        screen = stats.get("scheme_screen")
        suppressed = not narrative or narrative.strip() == ""
        # Historical packs remain read-only. Hide figures generated with
        # the former methods while preserving their other exhibits.
        if has_legacy_metric_narrative(section_id, stats, narrative or ""):
            narrative = ""
            if section_id in {"f1_gini", "a4_coverage_equity"}:
                stats.update(palma=None, concentration_index=None)
                stats.pop("palma_note", None)
            elif section_id == "ps5_scenario_comparison":
                stats.pop("best_bcr_scenario")
        if section_id in {"j1_economic_value", "j2_bcr"} and stats.get("appraisal_method") != "bus_scheme_v1":
            place = stats.get("region_name") or stats.get("area_name") or region
            result = build_economic_stats(section_id, None, place, country=country)
            people_chart = "people_gap" in stats or "people" in str(stats.get("unit", "")).lower()
            if not people_chart:
                chart_data = {}
            stats = {**{k: v for k, v in stats.items() if k in (
                "people_gap", "people_beyond_400m", "by_county", "title", "mode", "catalogue",
            )}, **result}
            narrative = result["reason"]
            suppressed = False
        elif section_id in {*SCENARIOS, "g5_scenario_model"} and isinstance(
            stats.get("scenario"), dict,
        ):
            sc = stats["scenario"]
            appraisals = (stats.get("appraisal"), sc.get("appraisal"))
            if not any(
                isinstance(item, dict) and item.get("appraisal_method") == "bus_scheme_v1"
                for item in appraisals
            ):
                result = build_economic_stats(section_id, None, region, country=country)
                target = {
                    key: sc[key]
                    for key in ("name", "scope", "who", "population_affected", "id")
                    if key in sc
                }
                if isinstance(sc.get("unavailable"), dict):
                    target["unavailable"] = {
                        key: reason for key, reason in sc["unavailable"].items() if key in target
                    }
                stats = {"scenario": {**target, **scenario_fields(result)}, "appraisal": result}
                chart_data = {k: v for k, v in chart_data.items() if k == "proportion"}
                narrative = result["reason"]
                suppressed = False
        elif section_id == "ps5_scenario_comparison" and stats.get("appraisal_method") != "bus_scheme_v1":
            for key in ("scenarios", "rows"):
                for row in stats.get(key, []):
                    for field in ("cost_m", "co2_t", "bcr", "estimated_annual_cost_m", "co2_saving_t_yr"):
                        if field in row:
                            row[field] = None
            stats.pop("lowest_cost_per_person_scenario", None)
            if "scenarios" in stats:
                chart_data = {}
                narrative = "Target populations are available. Scheme appraisal inputs are unavailable."
        if isinstance(screen, dict):
            stats["scheme_screen"] = screen
        results.append({
            "section_id": section_id,
            "dimension": dimension,
            "stats": stats,
            "chart_data": chart_data,
            "narrative": narrative or "",
            "suppressed": suppressed,
        })
    return results, filtered_mode


def query_overview(
    db: duckdb.DuckDBPyConnection,
    region: str = "all",
    urban_rural: str = "all",
    mode: str | None = None,
) -> list[dict[str, Any]]:
    """Query headline stats for each dimension."""
    results = []
    mode_params = [mode if mode in {"bus", "all"} else "bus"] if _has_mode_column(db) else []
    mode_clause = " AND mode = ?" if mode_params else ""
    for dim_id, (section_id, stat_key) in HEADLINE_SECTIONS.items():
        row = db.execute(
            "SELECT stats FROM section_results"
            " WHERE section_id = ? AND region = ? AND urban_rural = ?" + mode_clause,
            [section_id, region, urban_rural, *mode_params],
        ).fetchone()
        stats = (read_json_values(row[0]) or {}) if row else {}
        if dim_id == "service_quality":
            field = "value" if region != "all" or "national_avg" not in stats else "national_avg"
            raw = None if stats.get("insufficient_data") else stats.get(field)
            value = float(raw) if isinstance(raw, (int, float)) else None
        else:
            # A missing or unknown headline is None (rendered "Unavailable"), never a fabricated 0.
            raw = None if stats.get("insufficient_data") else stats
            for part in stat_key.split("."):
                raw = raw.get(part) if isinstance(raw, dict) else None
            if isinstance(raw, dict):
                raw = raw.get("national_avg", raw.get("value"))
            usable = isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw)
            value = float(raw) if usable else None

        results.append({
            "id": dim_id,
            "value": value,
            "stat_key": stat_key,
        })
    return results


# Only tables that exist (or may exist empty) in the built warehouse and are
# safe to expose via GET /api/lsoa/{table}. Phantom names from older builds are
# handled via TABLE_ALIASES — never listed here.
ALLOWED_TABLES = {
    "lsoa_demographics",
    "anomalies",
    "coverage_prediction",
    "lsoa_clusters",
    "routes",
    "stops",
    "route_clusters",
    "modal_shift_scenarios",
    "policy_scenarios",
    "stop_headways",
}

# Legacy / docs names → live warehouse tables (schema-compatible best-effort).
TABLE_ALIASES: dict[str, str] = {
    "lsoa_service_quality": "anomalies",
    "lsoa_equity_metrics": "lsoa_demographics",
    "lsoa_accessibility": "coverage_prediction",
    "lsoa_economic": "modal_shift_scenarios",
    "lsoa_policy": "policy_scenarios",
    "route_details": "routes",
}

# Region filter column candidates (tables differ).
_REGION_COLUMNS = ("region_code", "region", "region_cd", "region_name")

# Public metric keys / section IDs → provenance.metric_id in warehouse.
PROVENANCE_ID_ALIASES: dict[str, str] = {
    "gini": "gini_national",
    "gini_coefficient": "gini_national",
    "gini_national": "gini_national",
    "f1_gini": "gini_national",
    "palma": "palma_ratio",
    "palma_ratio": "palma_ratio",
    "f2_palma": "palma_ratio",
    "concentration_index": "concentration_index",
    "ci": "concentration_index",
    "concentration": "concentration_index",
    "f3_concentration": "concentration_index",
}


def resolve_lsoa_table(table: str) -> str:
    """Resolve alias → canonical allowed table name, or raise ValueError."""
    resolved = TABLE_ALIASES.get(table, table)
    if resolved not in ALLOWED_TABLES:
        logger.warning(f"Rejected LSOA query for disallowed table: {table}")
        raise ValueError(
            f"Table '{table}' not in allowed list: {sorted(ALLOWED_TABLES)}"
        )
    return resolved


def _table_columns(db: duckdb.DuckDBPyConnection, table: str) -> list[str] | None:
    """Return column names for table, or None if the table is missing."""
    try:
        rows = db.execute(f"DESCRIBE {table}").fetchall()
    except duckdb.CatalogException:
        return None
    except Exception as exc:
        # Older DuckDB / alternate drivers may surface missing tables differently.
        logger.debug(f"DESCRIBE {table} failed: {exc}")
        return None
    return [r[0] for r in rows]


def _region_column(columns: list[str]) -> str | None:
    for col in _REGION_COLUMNS:
        if col in columns:
            return col
    return None


def query_lsoa(
    db: duckdb.DuckDBPyConnection,
    table: str,
    region: str | None = None,
    fields: list[str] | None = None,
    limit: int | None = None,
) -> tuple[list[dict], int]:
    """Query LSOA-level analytics table.

    Missing tables (catalog miss) return ``([], 0)`` — never raise CatalogException.
    Disallowed table names raise ValueError (router maps to 400).
    """
    table = resolve_lsoa_table(table)

    columns = _table_columns(db, table)
    if columns is None:
        logger.warning(f"LSOA table '{table}' not present in warehouse — returning empty")
        return [], 0

    region_col = _region_column(columns) if region else None
    # If caller asked for a region filter but the table has no region column,
    # ignore the filter rather than 500.
    apply_region = bool(region and region_col)

    try:
        count_sql = f"SELECT COUNT(*) FROM {table}"
        params: list = []
        if apply_region:
            count_sql += f" WHERE {region_col} = ?"
            params.append(region)
        total = int(db.execute(count_sql, params).fetchone()[0])

        if fields:
            for f in fields:
                if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", f):
                    raise ValueError(f"Invalid field name: '{f}'")
            missing = [f for f in fields if f not in columns]
            if missing:
                raise ValueError(f"Unknown field(s) for '{table}': {missing}")
        cols = ", ".join(fields) if fields else "*"
        sql = f"SELECT {cols} FROM {table}"
        params = []
        if apply_region:
            sql += f" WHERE {region_col} = ?"
            params.append(region)
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))

        rows = db.execute(sql, params).fetchdf().to_dict(orient="records")
        return json_values(rows), total
    except duckdb.CatalogException as exc:
        logger.warning(f"Catalog error querying '{table}': {exc}")
        return [], 0


def resolve_provenance_id(metric_id: str) -> str:
    """Map public / section keys onto warehouse provenance.metric_id values."""
    return PROVENANCE_ID_ALIASES.get(metric_id, metric_id)


def query_provenance(
    db: duckdb.DuckDBPyConnection,
    metric_id: str,
) -> dict | None:
    """Query provenance for a metric (accepts aliases like 'gini' → 'gini_national')."""
    resolved = resolve_provenance_id(metric_id)
    try:
        row = db.execute(
            "SELECT metric_id, value, formula, inputs, source_files FROM provenance WHERE metric_id = ?",
            [resolved],
        ).fetchone()
    except duckdb.CatalogException:
        logger.warning("provenance table missing from warehouse")
        return None
    if not row:
        return None
    metric, value, formula, inputs, source_files = row
    current_formula = {"palma_ratio": PALMA_FORMULA, "concentration_index": CI_FORMULA}.get(metric)
    if current_formula and formula != current_formula:
        value, formula, inputs, source_files = None, current_formula, {}, []
    return {
        "metric_id": metric,
        "value": value,
        "formula": formula,
        "inputs": json.loads(inputs) if isinstance(inputs, str) else (inputs or {}),
        "source_files": list(source_files) if source_files else [],
    }
