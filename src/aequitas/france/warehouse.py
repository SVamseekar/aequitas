"""Build the France warehouse and publish it only after both modes are written."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from multiprocessing import get_context
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import perf_counter, process_time
from typing import Any

import duckdb
import numpy as np
import pandas as pd
from loguru import logger

from aequitas.analytics.equity import CI_FORMULA, PALMA_FORMULA
from aequitas.analytics.ml_prediction import SKLEARN_JOBS_ENV
from aequitas.analytics.score import compute_score, terms_from_section_stats
from aequitas.core.datastore import data_dir
from aequitas.core.timing import _peak_rss_mb, record_stage
from aequitas.france import ml
from aequitas.france.bands import france_service_bands
from aequitas.france.constants import DENSITY_NOTE, FR_EVENING_NOTE, FR_MODES, FR_REGIONS
from aequitas.france.process import CARPOOL_TABLE_COLUMNS, apply_warehouse_aliases
from aequitas.france.sections import catalogue_counts, precompute_france

# process.carpool_route_table columns, typed so the table exists even with no carpool feed.
CARPOOL_ROUTE_TYPES = {
    column: "BIGINT" if column == "weekday_trips" else "VARCHAR"
    for column in CARPOOL_TABLE_COLUMNS
}


def _clean(obj: object) -> object:
    if obj is pd.NA or obj is pd.NaT:
        return None
    if isinstance(obj, np.generic):
        return _clean(obj.item())
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [_clean(v) for v in obj]
    return obj


def _json_safe(obj: object) -> str:
    return json.dumps(_clean(obj), default=str, allow_nan=False)


def france_warehouse_path(project_root: Path) -> Path:
    return data_dir(project_root) / "aequitas_france.duckdb"


def _limit_sklearn_jobs(n_jobs: int) -> None:
    """Section child initializer: cap forest threads so all children fit the CPU count."""
    os.environ[SKLEARN_JOBS_ENV] = str(n_jobs)


def _precompute_mode(
    areas: pd.DataFrame, extras: dict[str, Any]
) -> tuple[
    list[dict[str, Any]], dict[str, pd.DataFrame], dict[str, tuple[float, float, float]]
]:
    timings: dict[str, tuple[float, float, float]] = {}

    @contextmanager
    def measure(stage: str) -> Iterator[None]:
        wall_start, cpu_start = perf_counter(), process_time()
        try:
            yield
        finally:
            wall = perf_counter() - wall_start
            cpu = process_time() - cpu_start
            previous_wall, previous_cpu, _ = timings.get(stage, (0.0, 0.0, 0.0))
            # RSS is the process-lifetime peak so far. Wall and CPU sum across scopes.
            timings[stage] = (previous_wall + wall, previous_cpu + cpu, _peak_rss_mb())

    with measure("sections"):
        rows = precompute_france(areas, extras, measure=measure)
    with measure("ml_artifacts"):
        artifacts = ml.build_ml_artifacts(areas)
    return rows, artifacts, timings


def _write_rows(conn: duckdb.DuckDBPyConnection, rows_by_mode: dict[str, list[dict]]) -> None:
    # Bind section JSON directly. Loading it through Parquet can corrupt DuckDB's
    # allocator on macOS when the full set of regional and mode sections is written.
    conn.executemany(
        "INSERT INTO section_results VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            (
                row["region"],
                row["urban_rural"],
                row["section_id"],
                mode,
                _json_safe(row["stats"]),
                _json_safe(row["chart_data"]),
                row["narrative"],
            )
            for mode, rows in rows_by_mode.items()
            for row in rows
        ),
    )


def _write_frame(conn: duckdb.DuckDBPyConnection, name: str, frame: pd.DataFrame) -> None:
    if not len(frame.columns):
        return
    _load_frame(conn, f"CREATE TABLE {name} AS", frame)


def _load_frame(conn: duckdb.DuckDBPyConnection, prefix: str, frame: pd.DataFrame) -> None:
    # Read a Parquet snapshot so DuckDB never holds the pandas Arrow buffers.
    # Registering those buffers across the multi-mode build can crash on macOS.
    with NamedTemporaryFile(suffix=".parquet") as source:
        frame.to_parquet(source.name, index=False)
        conn.execute(f"{prefix} SELECT * FROM read_parquet(?)", [source.name])


def _write_carpool_routes(conn: duckdb.DuckDBPyConnection, frame: pd.DataFrame) -> None:
    """Carpool routes left out of every mode (FR-07b audit), one typed table, rows or none."""
    columns = ", ".join(f"{name} {kind}" for name, kind in CARPOOL_ROUTE_TYPES.items())
    conn.execute(f"CREATE TABLE carpool_routes ({columns})")
    if not frame.empty:
        _load_frame(
            conn, "INSERT INTO carpool_routes BY NAME",
            frame.reindex(columns=list(CARPOOL_ROUTE_TYPES)),
        )


def _write_ml_artifacts(
    conn: duckdb.DuckDBPyConnection, artifacts_by_mode: dict[str, dict[str, pd.DataFrame]]
) -> None:
    """Cluster and SHAP evidence for the verifier, one table per artifact, rows by mode."""
    for name in next(iter(artifacts_by_mode.values())):
        frames = [tables[name].assign(mode=mode) for mode, tables in artifacts_by_mode.items()]
        # An empty mode adds no rows and must not widen another mode's column types.
        filled = [frame for frame in frames if not frame.empty]
        _write_frame(conn, name, pd.concat(filled or frames[:1], ignore_index=True))


def _write_mode_tables(
    conn: duckdb.DuckDBPyConnection,
    areas_by_mode: dict[str, pd.DataFrame],
    extras_by_mode: dict[str, dict],
    stops_by_mode: dict[str, pd.DataFrame],
) -> None:
    _write_frame(
        conn,
        "iris_service_by_mode",
        pd.concat(
            [areas.assign(mode=mode) for mode, areas in areas_by_mode.items()], ignore_index=True
        ),
    )
    _write_frame(
        conn,
        "iris_access_bands",
        pd.concat(
            [
                france_service_bands(areas).assign(mode=mode)
                for mode, areas in areas_by_mode.items()
            ],
            ignore_index=True,
        ),
    )
    for name in ("route_geometries", "route_trip_frequency", "route_urban_rural"):
        frames = [
            getattr(network, name).assign(mode=mode)
            for mode, extras in extras_by_mode.items()
            if (network := extras.get("network")) is not None
        ]
        if frames:
            _write_frame(conn, name, pd.concat(frames, ignore_index=True))
            if name == "route_geometries" and "primary_region_slug" in frames[0]:
                conn.execute(
                    "CREATE VIEW routes AS SELECT *, primary_region_slug AS region "
                    "FROM route_geometries"
                )
    if stops_by_mode:
        cols = ["stop_id", "stop_lat", "stop_lon", "stop_name"]
        _write_frame(
            conn,
            "nap_stops_by_mode",
            pd.concat(
                [
                    stops.reindex(columns=cols).assign(mode=mode)
                    for mode, stops in stops_by_mode.items()
                ],
                ignore_index=True,
            ),
        )
        if "bus" in stops_by_mode:
            conn.execute(
                "CREATE VIEW naptan_stops AS SELECT * EXCLUDE (mode) "
                "FROM nap_stops_by_mode WHERE mode = 'bus'"
            )


def _write_provenance(
    conn: duckdb.DuckDBPyConnection,
    national: dict,
    extras: dict,
    vintages: dict,
    iris_polygons: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "CREATE TABLE provenance (metric_id VARCHAR PRIMARY KEY, value DOUBLE, "
        "formula VARCHAR, inputs JSON, source_files VARCHAR[])"
    )
    if iris_polygons is not None:
        conn.execute(
            "INSERT INTO provenance VALUES (?, ?, ?, ?, ?)",
            [
                "iris_polygons", None,
                "IGN CONTOURS-IRIS polygons joined to the INSEE Code officiel géographique",
                _json_safe(iris_polygons), [iris_polygons["file"]],
            ],
        )
    source_map = {
        "gini": ("gini_national", "Population-weighted Gini of NAP weekday departures per capita"),
        "palma": ("palma_ratio", PALMA_FORMULA),
        "concentration_index": ("concentration_index", CI_FORMULA),
    }
    equity = national.get("f1_gini", {})
    for field, (metric, method) in source_map.items():
        conn.execute(
            "INSERT INTO provenance VALUES (?, ?, ?, ?, ?)",
            [
                metric,
                equity.get(field),
                method,
                _json_safe(
                    {
                        "n_iris": equity.get("n_IRIS"),
                        "population": vintages.get("population"),
                        "deprivation": "F-EDI 2021",
                        "mode": equity.get("mode"),
                    }
                ),
                ["NAP deduplicated weekday stop departures", "INSEE RP 2023 Mélodi", "F-EDI 2021"]
                if "2023" in vintages.get("population", "")
                else ["NAP stop departures", "F-EDI 2021"],
            ],
        )
    conn.execute(
        "INSERT INTO provenance VALUES (?, ?, ?, ?, ?)",
        [
            "sfca_score_norm",
            national.get("a3_walking_distance", {}).get("sfca_score_norm"),
            "Mean of observed continuous FR-3 two-step floating catchment scores",
            _json_safe(extras.get("access_source", {})),
            ["FR-3 iris_2sfca.parquet"],
        ],
    )
    for sid, field in (
        ("j1_economic_value", "annual_benefit"),
        ("j2_bcr", "bcr"),
        ("j3_carbon", "co2_saving_tonnes"),
        ("d9d_environment_access", "r"),
    ):
        stats = national.get(sid, {})
        src = stats.get("source") or {}
        conn.execute(
            "INSERT INTO provenance VALUES (?, ?, ?, ?, ?)",
            [
                sid,
                stats.get(field),
                stats.get("reason") or stats.get("title"),
                _json_safe(
                    {
                        "source": src,
                        "unavailable": stats.get("unavailable"),
                        "provenance": stats.get("provenance"),
                    }
                ),
                [str(src["url"])] if src.get("url") else [],
            ],
        )


def build_france_warehouse(
    areas_by_mode: dict[str, pd.DataFrame],
    dest: Path,
    *,
    extras_by_mode: dict[str, dict[str, Any]] | None = None,
    vintages: dict[str, str] | None = None,
    stops_by_mode: dict[str, pd.DataFrame] | None = None,
    iris_polygons: dict[str, Any] | None = None,
) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    extras_by_mode = extras_by_mode or {}
    vintages = vintages or {}
    default_mode = next(
        (mode for mode in FR_MODES if mode in areas_by_mode and not areas_by_mode[mode].empty),
        next(iter(areas_by_mode)),
    )
    default_areas = areas_by_mode[default_mode]
    default_extras = extras_by_mode.get(default_mode, {})
    with TemporaryDirectory(prefix=f".{dest.stem}-", dir=dest.parent) as staging:
        tmp = Path(staging) / dest.name
        regional_scores = {}
        with duckdb.connect(str(tmp), config={"threads": 2}) as conn:
            conn.execute(
                """
                CREATE TABLE section_results (
                    region VARCHAR, urban_rural VARCHAR, section_id VARCHAR, mode VARCHAR,
                    stats JSON, chart_data JSON, narrative VARCHAR,
                    PRIMARY KEY (region, urban_rural, section_id, mode)
                )
                """
            )
            # Keep native FR-4 work isolated from the Arrow/DuckDB writer on macOS.
            # RF predictions and SHAP run on one thread, so outputs are bit-identical to the
            # serial baseline; compare with scripts/warehouse_table_hash.py (exact by default).
            # The children run at once, so they share the CPUs for forest fitting.
            rows_by_mode = {}
            artifacts_by_mode = {}
            with ProcessPoolExecutor(
                max_workers=len(FR_MODES),
                mp_context=get_context("spawn"),
                max_tasks_per_child=1,
                initializer=_limit_sklearn_jobs,
                initargs=(max(1, (os.cpu_count() or 1) // len(FR_MODES)),),
            ) as section_workers:
                pending = {
                    mode: section_workers.submit(
                        _precompute_mode,
                        areas_by_mode.get(mode, default_areas.iloc[:0]),
                        {**extras_by_mode.get(mode, {}), "mode": mode},
                    )
                    for mode in FR_MODES
                }
                for mode, future in pending.items():
                    rows, artifacts_by_mode[mode], timings = future.result()
                    rows_by_mode[mode] = rows
                    for family, (wall, cpu, rss) in timings.items():
                        record_stage(
                            "france",
                            f"fr6_{family}[{mode}]",
                            wall,
                            cpu_s=round(cpu, 3),
                            peak_rss_mb=rss,
                            source="section_child",
                        )
            rows = rows_by_mode.get(default_mode, [])
            national = {
                r["section_id"]: r["stats"]
                for r in rows
                if r["region"] == "all" and r["urban_rural"] == "all"
            }
            if rows:
                for slug in ("ile-de-france", "occitanie"):
                    scoped = {
                        r["section_id"]: r["stats"]
                        for r in rows
                        if r["region"] == slug and r["urban_rural"] == "all"
                    }
                    terms, n_areas = terms_from_section_stats(
                        scoped.get("a3_walking_distance"),
                        scoped.get("b2_operating_hours"),
                        scoped.get("b1_frequency"),
                        scoped.get("d1_coverage_deprivation"),
                    )
                    regional_scores[slug] = compute_score(terms, n_areas=n_areas).score
            _write_rows(conn, rows_by_mode)
            _write_ml_artifacts(conn, artifacts_by_mode)
            _write_mode_tables(conn, areas_by_mode, extras_by_mode, stops_by_mode or {})

            # Shared country endpoints use these compatibility names. The native
            # IRIS tables retain only F-EDI fields.
            demo = apply_warehouse_aliases(default_areas)
            _write_frame(conn, "lsoa_demographics", demo)
            conn.execute("CREATE VIEW lsoa_service_quality AS SELECT * FROM lsoa_demographics")
            conn.execute(
                """
                CREATE VIEW lsoa_centroids AS
                SELECT iris_code AS area, lat, lon, population AS pop,
                       fedi_decile AS imd_decile, region, name
                FROM lsoa_demographics
                """
            )
            for name, extra in (
                ("reach_france", "reach"),
                ("aom_governance", "aoms"),
                ("commune_health_apl", "health"),
                ("commune_crime", "crime"),
            ):
                frame = default_extras.get(extra)
                if frame is not None:
                    _write_frame(conn, name, frame)
            if (carpool := default_extras.get("carpool_routes")) is not None:
                _write_carpool_routes(conn, carpool)
            if "sfca_score_norm" in default_areas:
                _write_frame(
                    conn,
                    "iris_2sfca",
                    default_areas.reindex(
                        columns=[
                            "iris_code",
                            "region",
                            "sfca_score",
                            "sfca_score_norm",
                            "sfca_reason",
                            "sfca_reference_date",
                        ]
                    ).rename(columns={"sfca_reference_date": "reference_date"}),
                )

            _write_provenance(conn, national, default_extras, vintages, iris_polygons)
            counts = catalogue_counts()
            regions = [{"code": "all", "name": "All France"}] + [
                {"code": slug, "name": name}
                for slug, name, _ in FR_REGIONS
            ]
            meta = {
                **vintages,
                "country": "france",
                "built_at": datetime.now(UTC).isoformat(),
                "n_iris": str(len(default_areas)),
                "n_regions": str(len(regions) - 1),
                "regions_json": _json_safe(regions),
                "evening_definition": FR_EVENING_NOTE,
                "urban_rural": DENSITY_NOTE,
                "deprivation": "F-EDI 2021 (decile 1 is most deprived)",
                "scope": "Metropolitan France (13 régions, including Corsica).",
                "modes": ",".join(FR_MODES),
                **{f"catalogue_{key}": str(value) for key, value in counts.items()},
                "population_total": str(default_areas["population"].sum(min_count=1)),
                "demographic_joins": _json_safe(default_extras.get("demographic_joins", {})),
                "reach_sources": _json_safe(default_extras.get("access_source", {})),
                "gtfs_service_sources": _json_safe(
                    {
                        mode: areas.attrs.get("fr6_service_inputs")
                        for mode, areas in areas_by_mode.items()
                    }
                ),
                "pm25_source": _json_safe(default_extras.get("pm25_source")),
                "carbon_source": _json_safe(default_extras.get("carbon_source")),
            }
            if iris_polygons is not None:
                vintage = iris_polygons["vintage"] or "unknown edition"
                meta["small_areas"] = (
                    f"IGN CONTOURS-IRIS {vintage} / INSEE COG {iris_polygons['cog_vintage']}. "
                    f"{iris_polygons['vintage_basis']} {iris_polygons['url_basis']} "
                    f"URL {iris_polygons['url']}. "
                    f"SHA-256 {iris_polygons['sha256']}"
                )
            for slug, score in regional_scores.items():
                meta[f"n_{slug.replace('-', '_')}"] = str(default_areas["region"].eq(slug).sum())
                if default_mode == "bus":
                    meta[f"score_{slug.replace('-', '_')}_bus"] = str(score)
            conn.execute("CREATE TABLE metadata (key VARCHAR PRIMARY KEY, value VARCHAR)")
            conn.executemany("INSERT INTO metadata VALUES (?, ?)", list(meta.items()))
            conn.execute("CHECKPOINT")
        tmp.replace(dest)
    logger.info(
        "France warehouse {} ({} IRIS across {} modes)",
        dest,
        len(default_areas),
        len(areas_by_mode),
    )
    return dest
