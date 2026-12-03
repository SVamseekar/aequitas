"""Tests for economic.py — covers j1, j2, j3."""
import pandas as pd
import pytest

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


def test_j3_carbon_uses_tag_2025_carbon_price():
    stats = build_economic_stats("j3_carbon", appraisal_df=_appraisal_df(), region_name="London")
    assert stats["co2_saving_tonnes"] == pytest.approx(120.0)
    assert stats["carbon_price"] == pytest.approx(259.87)
    assert stats["co2_value_k"] == pytest.approx(120.0 * 259.87 / 1000)
    assert stats["modal_shift_trips"] == pytest.approx(2_500.0)
    assert stats["scope"] == "London"


@pytest.mark.parametrize(
    "co2_kg, trips, expected_tonnes, expected_trips",
    [
        (float("nan"), float("nan"), None, None),
        (float("nan"), 0.0, None, 0.0),
        (0.0, float("nan"), 0.0, None),
    ],
)
def test_j3_carbon_distinguishes_missing_observations_from_zero(
    co2_kg: float, trips: float, expected_tonnes: float | None, expected_trips: float | None,
) -> None:
    df = _appraisal_df().assign(
        modal_shift_co2_net_saving_kg=co2_kg,
        modal_shift_car_trips_replaced=trips,
    )
    stats = build_economic_stats("j3_carbon", df, "London")

    assert stats["co2_saving_tonnes"] == expected_tonnes
    assert stats["co2_value_k"] == expected_tonnes
    assert stats["modal_shift_trips"] == expected_trips


def test_empty_appraisal_df_returns_empty():
    empty = pd.DataFrame()
    assert build_economic_stats("j1_economic_value", appraisal_df=empty, region_name="London")["annual_benefit"] is None
    assert build_economic_stats("j2_bcr", appraisal_df=empty, region_name="London")["bcr"] is None
    assert build_economic_stats("j3_carbon", appraisal_df=empty, region_name="London") == {}


def test_warehouse_import_clears_legacy_appraisal_columns() -> None:
    import duckdb

    from aequitas.warehouse.builder import _clear_unsourced_appraisal

    with duckdb.connect() as db:
        db.execute("CREATE TABLE lsoa_economic AS SELECT 1.32 AS bcr, 'Low' AS bcr_band, "
                   "132.0 AS pv_benefits, 100.0 AS pv_costs, 15.0 AS annual_time_benefit")
        _clear_unsourced_appraisal(db)
        assert db.execute("SELECT * FROM lsoa_economic").fetchone() == (None, None, None, None, None)
