"""Tests for economic.py — covers j1, j2, j3."""
import pandas as pd
import pytest

from aequitas.analytics.appraisal import AnnualInputs, Scheme
from aequitas.intelligence.engine import InsightEngine
from aequitas.warehouse.stats_builders.economic import build_economic_stats


def _appraisal_df():
    return pd.DataFrame({
        "lsoa_cd": ["E01000001", "E01000002"],
        "annual_time_benefit": [100_000.0, 200_000.0],
        "annual_additional_trips": [5_000.0, 7_000.0],
        "appraisal_source": ["test scheme appraisal"] * 2,
        "appraisal_years": [60, 60],
        "pv_benefits": [6_000_000.0, 6_000_000.0],
        "pv_costs": [2_000_000.0, 1_000_000.0],
        "modal_shift_co2_net_saving_kg": [50_000.0, 70_000.0],
        "modal_shift_car_trips_replaced": [1_000.0, 1_500.0],
    })


def test_j1_rejects_legacy_time_and_unsourced_blended_vot():
    stats = build_economic_stats("j1_economic_value", _appraisal_df(), "London")
    assert stats["region_name"] == "London"
    assert stats["annual_benefit"] is stats["vot"] is stats["n_trips"] is None
    assert stats["unavailable"]["time_benefit"]


def test_j2_free_text_provenance_does_not_authenticate_stored_pvs():
    stats = build_economic_stats("j2_bcr", _appraisal_df(), "London")
    assert stats["bcr"] is stats["investment_m"] is None
    assert stats["area_name"] == "London"
    assert stats["appraisal_years"] is None


def test_j2_bcr_rejects_legacy_constant_appraisal():
    df = _appraisal_df().drop(columns=["appraisal_source", "appraisal_years"])
    df["pv_benefits"] = df["pv_costs"] * [1.118252, 1.324246]
    stats = build_economic_stats("j2_bcr", df, "England")
    assert stats["bcr"] is None
    assert stats["vfm_band"] is None
    assert "Requires complete scheme benefits" in stats["reason"]


@pytest.mark.parametrize("field, value", [
    ("pv_costs", 0.0), ("pv_benefits", None), ("pv_costs", None),
    ("appraisal_source", ""), ("appraisal_years", None),
])
def test_j2_bcr_missing_inputs_are_null(field, value):
    df = _appraisal_df()
    df[field] = value
    assert build_economic_stats("j2_bcr", df, "London")["bcr"] is None


def test_j2_unverified_zero_is_unavailable():
    df = _appraisal_df()
    df["pv_benefits"] = 0.0
    assert build_economic_stats("j2_bcr", df, "London")["bcr"] is None


def test_j3_carbon_rejects_legacy_notebook_totals():
    stats = build_economic_stats("j3_carbon", _appraisal_df(), "London")
    assert stats["co2_saving_tonnes"] is stats["co2_value_k"] is stats["modal_shift_trips"] is None
    narrative = InsightEngine().generate("j3_carbon", stats=stats)["narrative"]
    assert "unavailable" in narrative


@pytest.mark.parametrize("tonnes", [0, -2, 2])
def test_j3_carbon_values_opening_year_scheme_tonnes(tonnes):
    scheme = Scheme(
        country="england", scenario="ps1", region="E12000007", urban_rural="all",
        price_year=2023, opening_year=2026,
        source_title="Test-only evidence", table_page="Fixture", url="https://example.test",
        forecasts={2026: AnnualInputs(net_tonnes_saved=tonnes)},
    )
    stats = build_economic_stats("j3_carbon", _appraisal_df(), "London", scheme=scheme)
    assert stats["co2_saving_tonnes"] == tonnes
    assert stats["carbon_price"] == pytest.approx(354.62)
    assert stats["co2_value_k"] == pytest.approx(tonnes * 354.62 / 1000)
    narrative = InsightEngine().generate("j3_carbon", stats=stats)["narrative"]
    assert "return flights" not in narrative and "occupancy" not in narrative
    assert ("added" in narrative) == (tonnes < 0)


def test_empty_appraisal_df_leaves_all_economic_metrics_unavailable():
    empty = pd.DataFrame()
    assert build_economic_stats("j1_economic_value", appraisal_df=empty, region_name="London")["annual_benefit"] is None
    assert build_economic_stats("j2_bcr", appraisal_df=empty, region_name="London")["bcr"] is None
    assert build_economic_stats("j3_carbon", appraisal_df=empty, region_name="London")["co2_saving_tonnes"] is None


def test_warehouse_import_clears_legacy_appraisal_columns() -> None:
    import duckdb

    from aequitas.warehouse.builder import _clear_unsourced_appraisal

    with duckdb.connect() as db:
        db.execute("CREATE TABLE lsoa_economic AS SELECT 1.32 AS bcr, 'Low' AS bcr_band, "
                   "132.0 AS pv_benefits, 100.0 AS pv_costs, 15.0 AS annual_time_benefit")
        _clear_unsourced_appraisal(db)
        assert db.execute("SELECT * FROM lsoa_economic").fetchone() == (None, None, None, None, None)
