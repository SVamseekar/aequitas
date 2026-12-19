"""Overview headlines: unknown stays None (UI shows Unavailable), never a fabricated 0.0."""
import duckdb

from aequitas.api.routers.overview import _severity
from aequitas.api.services.warehouse import query_overview


def _db(fixture_stats: dict) -> duckdb.DuckDBPyConnection:
    db = duckdb.connect(":memory:")
    db.execute(
        "CREATE TABLE section_results (region VARCHAR, urban_rural VARCHAR, section_id VARCHAR,"
        " stats JSON, narrative VARCHAR)"
    )
    for section_id, stats in fixture_stats.items():
        db.execute("INSERT INTO section_results VALUES (?, ?, ?, ?, ?)", ["all", "all", section_id, stats, "n"])
    return db


def test_missing_headlines_are_none_not_zero() -> None:
    db = _db({
        "f1_gini": {"gini": None},
        "d1_coverage_deprivation": {"r": None},
        "j3_carbon": {},
        "ps1_freq_restoration": {"scenario": {"population_affected": None}},
        "a3_walking_distance": {"pct_covered": 0.0, "insufficient_data": True},
        "c3_operator_hhi": {"hhi": 0.0},
    })
    by_id = {row["id"]: row["value"] for row in query_overview(db, region="all", urban_rural="all")}
    for dim in ("equity", "correlations", "economic", "scenarios", "accessibility", "bus_services_act"):
        assert by_id[dim] is None, dim
    assert by_id["route_network"] == 0.0  # a real observed 0 stays 0
    db.close()


def test_severity_none_is_low_but_real_zero_is_a_reading() -> None:
    assert _severity("accessibility", None) == "low"
    assert _severity("accessibility", 0.0) == "high"  # 0% coverage is a reading, not "missing"
