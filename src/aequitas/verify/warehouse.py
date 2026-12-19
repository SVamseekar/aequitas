"""Read published values using the existing score service and stored exhibits."""

import os
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from aequitas.api.services.score import load_section_stats, score_for_filter
from aequitas.verify.compare import ChartDataMetric, SectionObservation, query_section
from aequitas.verify.registry import Scope, SectionMetric

WAREHOUSES = {
    "england": "aequitas.duckdb",
    "ireland": "aequitas_ireland.duckdb",
    "netherlands": "aequitas_netherlands.duckdb",
    "france": "aequitas_france.duckdb",
}
COUNTRIES = tuple(WAREHOUSES)


def warehouse_path(root: Path, country: str) -> Path:
    return root / "data" / WAREHOUSES[country]


def connection_config(scratch: str) -> dict[str, str]:
    config = {
        "threads": os.environ.get("AEQUITAS_VERIFY_THREADS", "4"),
        "temp_directory": scratch,
    }
    if limit := os.environ.get("AEQUITAS_VERIFY_MEMORY_LIMIT"):
        config["memory_limit"] = limit
    return config


@contextmanager
def open_warehouse(root: Path, country: str) -> Iterator[duckdb.DuckDBPyConnection]:
    with (
        TemporaryDirectory(prefix="aequitas-verify-warehouse-") as scratch,
        closing(
            duckdb.connect(
                str(warehouse_path(root, country)),
                read_only=True,
                config=connection_config(scratch),
            ),
        ) as db,
    ):
        yield db


def _columns(db: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    return {
        row[0]
        for row in db.execute(
            """
        SELECT column_name FROM information_schema.columns WHERE table_name = ?
    """,
            [table],
        ).fetchall()
    }


def _first(columns: set[str], *choices: str) -> str:
    return next((name for name in choices if name in columns), "NULL")


def prepare_sections(db: duckdb.DuckDBPyConnection) -> None:
    """Expose one row per top-level stats key, with its JSON value intact."""
    columns = _columns(db, "section_results")
    mode = "mode" if "mode" in columns else "'bus' AS mode"
    chart_data = "chart_data" if "chart_data" in columns else "NULL::JSON AS chart_data"
    db.execute(f"""
        CREATE TEMP VIEW warehouse_section_stats AS
        SELECT {mode}, region, urban_rural, section_id, stats, {chart_data}
        FROM section_results;

        CREATE TEMP VIEW warehouse_sections AS
        SELECT mode, region, urban_rural, section_id, entry.key, entry.value
        FROM warehouse_section_stats, LATERAL json_each(stats) AS entry;
    """)


def section_observation(
    db: duckdb.DuckDBPyConnection, metric: SectionMetric, scope: Scope
) -> SectionObservation:
    column = "chart_data" if isinstance(metric, ChartDataMetric) else "stats"
    return query_section(
        db,
        f"""SELECT {column} FROM warehouse_section_stats
           WHERE mode = ? AND region = ? AND urban_rural = ? AND section_id = ?""",
        metric,
        [scope.mode, scope.region, scope.urban_rural, metric.section_id],
    )


def prepare(db: duckdb.DuckDBPyConnection, country: str) -> None:
    """Expose temporary warehouse views without modifying any warehouse table."""
    cols = _columns(db, "lsoa_demographics")
    if not cols:
        raise ValueError("missing warehouse table lsoa_demographics")
    if country == "england":
        # Older packs omit this table entirely. Its absence cannot be treated as
        # zero trips. The 2SFCA-based national a3 proxy also cannot supply counts.
        service_cols = _columns(db, "lsoa_service_quality")
        key = _first(service_cols, "lsoa_code", "LSOA21CD", "lsoa_cd")
        join = f"LEFT JOIN lsoa_service_quality q ON d.lsoa_cd = q.{key}" if key != "NULL" else ""
        quality = _first(service_cols, "sqi", "service_quality_index")
        weekday = _first(service_cols, "total_weekday_departures")
        evening = _first(service_cols, "total_evening_departures", "evening_trips")
        # A present, all-area extract may represent no scheduled weekday
        # departures as a null count paired with an explicit no_service flag.
        if weekday != "NULL" and "no_service" in service_cols:
            weekday = f"CASE WHEN q.no_service THEN 0 ELSE q.{weekday} END"
        isolated = _first(service_cols, "evening_isolated")
        covered = _first(cols, "within_400m")
        distance = _first(cols, "nearest_stop_m", "dist_nearest_stop_m")
        if covered == "NULL" and distance != "NULL":
            covered = f"{distance} <= 400"
        db.execute(f"""
            CREATE TEMP VIEW warehouse_areas AS
            SELECT d.lsoa_cd::VARCHAR AS area_id, d.population::DOUBLE AS population,
                   d.region, d.imd_score::DOUBLE AS deprivation,
                   d.imd_rank AS deprivation_rank, d.imd_decile AS decile,
                   d.stop_count::DOUBLE AS stop_count, {distance}::DOUBLE AS nearest_stop_m,
                   ({covered})::BOOLEAN AS covered, {weekday}::BIGINT AS weekday,
                   {evening}::BIGINT AS evening, NOT ({isolated})::BOOLEAN AS evening_served,
                   {quality}::DOUBLE / 100 AS quality
            FROM lsoa_demographics d {join}
        """)
    else:
        area, score, decile = {
            "ireland": ("sa_code", "hp_relative", "hp_decile"),
            "netherlands": ("buurt_code", "ses_score", "ses_decile"),
            "france": ("iris_code", "fedi_score", "fedi_decile"),
        }[country]
        db.execute(f"""
            CREATE TEMP VIEW warehouse_areas AS
            SELECT {area}::VARCHAR AS area_id, population::DOUBLE AS population, region,
                   {score}::DOUBLE AS deprivation, NULL::DOUBLE AS deprivation_rank,
                   {decile} AS decile, stop_count::DOUBLE AS stop_count, nearest_stop_m,
                   within_400m AS covered, weekday_trips AS weekday, evening_trips AS evening,
                   NOT evening_isolated AS evening_served, sqi::DOUBLE / 100 AS quality
            FROM lsoa_demographics
        """)
    published_score = score_for_filter(db, mode="bus")
    sections = load_section_stats(db, "all", "all", mode="bus")
    equity = db.execute(
        """
        SELECT stats FROM section_results
        WHERE region = 'all' AND urban_rural = 'all' AND section_id = 'f1_gini'
    """
        + (" AND mode = 'bus'" if "mode" in _columns(db, "section_results") else "")
    ).fetchone()
    db.execute("""
        CREATE TEMP TABLE warehouse_published (
            r DOUBLE, score DOUBLE, gini DOUBLE, palma DOUBLE, concentration_index DOUBLE
        )
    """)
    # Preserve legacy stored numbers so verification exposes discrepancies.
    db.execute(
        """
        INSERT INTO warehouse_published
        SELECT ?, ?, json_extract(?, '$.gini')::DOUBLE, json_extract(?, '$.palma')::DOUBLE,
               json_extract(?, '$.concentration_index')::DOUBLE
    """,
        [
            sections.get("d1_coverage_deprivation", {}).get("r"),
            published_score.to_dict()["score"],
            *([equity[0] if equity else None] * 3),
        ],
    )
    if country == "france":
        prepare_sections(db)
