"""DuckDB warehouse builder — creates and populates the pre-built warehouse.

Loads processed Parquet files → creates DuckDB tables → warehouse is
read-only after build. All analytics pre-computed at build time.

Usage::

    from aequitas.core.config import PipelineConfig
    from aequitas.warehouse.builder import build_warehouse

    cfg = PipelineConfig()
    build_warehouse(cfg)
"""

from pathlib import Path

import duckdb
from loguru import logger

from aequitas.analytics.equity import DEPRIVATION_RANK_ORDER
from aequitas.core.config import PipelineConfig
from aequitas.core.datastore import data_path
from aequitas.warehouse.json_values import json_values
from aequitas.warehouse.provenance import build_equity_provenance
from aequitas.warehouse.schema import ANALYTICS_PARQUET_SOURCES, CORE_TABLES


def load_core_tables(conn: duckdb.DuckDBPyConnection, cfg: PipelineConfig) -> None:
    """Load core LSOA reference tables from Phase 0 audit parquets.

    Falls back to audit/ when processed/ copy is absent, matching the
    same fallback logic used by precompute.py.

    Args:
        conn: Open DuckDB connection (read-write).
        cfg: Pipeline configuration with audit_dir and processed_dir.
    """
    def _p(filename: str) -> Path:
        proc = cfg.processed_dir / filename
        return proc if proc.exists() else cfg.audit_dir / filename

    parquet_map: dict[str, str] = {
        "lsoa_demographics": "master_lsoa_table.parquet",
        "lsoa_service_quality": "lsoa_service_quality.parquet",
        "lsoa_equity_metrics": "lsoa_equity_metrics.parquet",
        "lsoa_centroids": "lsoa_centroids.parquet",
    }
    for table_name, filename in parquet_map.items():
        path = _p(filename)
        if path.exists():
            conn.execute(
                f"CREATE OR REPLACE TABLE {table_name} AS SELECT * FROM read_parquet('{path}')"
            )
            count = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
            logger.info(f"Loaded {table_name}: {count:,} rows from {path.name}")
        else:
            logger.warning(f"Parquet not found for {table_name}: {path}")


def build_warehouse(
    cfg: PipelineConfig,
    overwrite: bool = False,
    section_results: list[dict] | None = None,
) -> None:
    """Create and populate the DuckDB warehouse from processed Parquet files.

    Steps:
    1. Create/open DuckDB file at cfg.warehouse_path
    2. Create all core table schemas
    3. Insert precomputed section_results (if provided)
    4. Load analytics Parquet files as DuckDB tables

    Args:
        cfg: Pipeline configuration with warehouse_path and processed_dir.
        overwrite: If True, drop and recreate existing tables.
        section_results: Precomputed section results from precompute_all_sections().
    """
    import json as _json

    warehouse_path = cfg.warehouse_path
    warehouse_path.parent.mkdir(parents=True, exist_ok=True)

    logger.info(f"Building warehouse at {warehouse_path}")
    conn = duckdb.connect(str(warehouse_path))

    try:
        # Step 1: Create core tables
        for table_name, ddl in CORE_TABLES.items():
            if overwrite:
                conn.execute(f"DROP TABLE IF EXISTS {table_name}")
            conn.execute(ddl)
            logger.debug(f"Created core table: {table_name}")

        # Step 1.5: Load LSOA reference tables from Phase 0 parquets
        load_core_tables(conn, cfg)

        # Step 2: Insert precomputed section results
        if section_results:
            conn.execute("DELETE FROM section_results")
            conn.executemany(
                "INSERT OR REPLACE INTO section_results "
                "(region, urban_rural, section_id, stats, chart_data, narrative) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        r["region"],
                        r["urban_rural"],
                        r["section_id"],
                        _json.dumps(json_values(r.get("stats", {})), allow_nan=False),
                        _json.dumps(json_values(r.get("chart_data", {})), allow_nan=False),
                        r.get("narrative", ""),
                    )
                    for r in section_results
                ],
            )
            logger.info(f"Inserted {len(section_results)} section results")

        # Step 2.5: Insert provenance — values computed from national equity section
        conn.execute("DELETE FROM provenance")
        provenance = build_equity_provenance(*_equity_from_sections(section_results))
        conn.executemany(
            "INSERT OR REPLACE INTO provenance (metric_id, value, formula, inputs, source_files) VALUES (?, ?, ?, ?, ?)",
            [
                (entry.metric_id, entry.value, entry.formula, _json.dumps(entry.inputs), entry.source_files)
                for entry in provenance
            ],
        )
        logger.info(f"Inserted {len(provenance)} provenance records")

        # Step 2.7: Insert metadata records
        import datetime
        build_time = datetime.datetime.now(datetime.timezone.utc).isoformat()
        conn.execute("DELETE FROM metadata")
        conn.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
            ("built_at", build_time)
        )
        logger.info(f"Inserted data freshness metadata: built_at = {build_time}")

        # Step 3: Load analytics Parquet tables
        for table_name, parquet_rel_path in ANALYTICS_PARQUET_SOURCES.items():
            parquet_path = Path(parquet_rel_path)
            if not parquet_path.is_absolute():
                # Preserve the flat processed override before trying the canonical path.
                candidate = cfg.processed_dir / parquet_path.name
                if not candidate.exists():
                    candidate = data_path(parquet_path, project_root=Path("."))
            else:
                candidate = parquet_path

            if overwrite:
                conn.execute(f"DROP TABLE IF EXISTS {table_name}")

            if candidate.exists():
                conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {table_name} AS "
                    f"SELECT * FROM read_parquet('{candidate}')"
                )
                if table_name == "lsoa_economic":
                    _clear_unsourced_appraisal(conn)
                n = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
                logger.info(f"Loaded {table_name}: {n:,} rows from {candidate.name}")
            else:
                # Create empty table placeholder — filled later by precompute
                logger.warning(
                    f"Parquet not found for {table_name} at {candidate} — "
                    "creating placeholder (run pipeline first)"
                )

        # Optional r5py reach table (may live under processed/reach/)
        reach_path = cfg.processed_dir / "reach" / "lsoa_access_times.parquet"
        if overwrite:
            conn.execute("DROP TABLE IF EXISTS lsoa_reach")
        if reach_path.exists():
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS lsoa_reach AS SELECT * FROM read_parquet('{reach_path}')"
            )
            n = conn.execute("SELECT COUNT(*) FROM lsoa_reach").fetchone()[0]
            logger.info(f"Loaded lsoa_reach: {n:,} rows")
        bands_path = cfg.processed_dir / "reach" / "lsoa_access_bands.parquet"
        if overwrite:
            conn.execute("DROP TABLE IF EXISTS lsoa_access_bands")
        if bands_path.exists():
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS lsoa_access_bands AS SELECT * FROM read_parquet('{bands_path}')"
            )
            n = conn.execute("SELECT COUNT(*) FROM lsoa_access_bands").fetchone()[0]
            logger.info(f"Loaded lsoa_access_bands: {n:,} rows")

        conn.execute("CHECKPOINT")
        logger.info("Warehouse build complete")

    finally:
        conn.close()


def _clear_unsourced_appraisal(conn: duckdb.DuckDBPyConnection) -> None:
    """Clear model-derived appraisal outcomes when importing a legacy table."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info('lsoa_economic')").fetchall()}
    fields = [name for name in ("pv_costs", "pv_benefits", "bcr", "bcr_band", "annual_time_benefit") if name in columns]
    if fields:
        assignments = ", ".join(f"{name} = NULL" for name in fields)
        condition = (
            " WHERE appraisal_method IS DISTINCT FROM 'bus_scheme_v1'"
            if "appraisal_method" in columns
            else ""
        )
        conn.execute(f"UPDATE lsoa_economic SET {assignments}{condition}")


def get_connection(cfg: PipelineConfig) -> duckdb.DuckDBPyConnection:
    """Open a read-only connection to the warehouse.

    Args:
        cfg: Pipeline configuration with warehouse_path.

    Returns:
        DuckDB connection (read_only=True).
    """
    return duckdb.connect(str(cfg.warehouse_path), read_only=True)


def _equity_from_sections(
    section_results: list[dict] | None,
) -> tuple[float | None, float | None, float | None]:
    """Read national Gini/Palma/CI from precomputed sections; no hardcoded pack."""
    for row in section_results or []:
        if (
            row.get("section_id") == "f1_gini"
            and row.get("region") == "all"
            and row.get("urban_rural") == "all"
        ):
            stats = row.get("stats") or {}
            if isinstance(stats, str):
                import json as _json_mod

                stats = _json_mod.loads(stats)
            if stats.get("deprivation_rank_order") != DEPRIVATION_RANK_ORDER:
                return stats.get("gini"), None, None
            return stats.get("gini"), stats.get("palma"), stats.get("concentration_index")
    return (None, None, None)
