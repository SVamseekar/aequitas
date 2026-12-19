"""Tests for policy_scenario.py — covers ps1-ps4, g5, ps5."""
import math

import pandas as pd
import pytest

from aequitas.analytics.appraisal import Scheme
from aequitas.warehouse.stats_builders.policy_scenario import build_policy_scenario_stats


def _scenarios_df():
    return pd.DataFrame({
        "scenario": ["A", "B", "C", "D"],
        "name": [
            "Frequency restoration — bottom IMD decile",
            "Last bus extended to 23:00 — evening isolated",
            "DRT in rural elderly LSOAs",
            "Bus Services Act — franchise top-5 LADs",
        ],
        "scope": ["3,375 LSOAs", "5,189 LSOAs", "3,192 LSOAs", "5 LADs"],
        "population_affected": [5689818, 8392662, 5243877, 760008],
        "annual_additional_trips": [34583390, 7783500, 13634080, 4862418],
        "estimated_annual_cost_m": [72.7, 116.8, 109.1, math.nan],
        "co2_saving_t_yr": [952.0, math.nan, math.nan, math.nan],
        "confidence": ["Indicative (note A)", "Indicative (note B)", "Indicative (note C)", "Indicative (note D)"],
    })


def test_ps1_preserves_target_and_rejects_unverified_cost_and_carbon():
    stats = build_policy_scenario_stats("ps1_freq_restoration", scenarios_df=_scenarios_df())
    s = stats["scenario"]
    assert s["name"] == "Frequency restoration — bottom IMD decile"
    assert s["co2_saving_t_yr"] is None
    assert s["estimated_annual_cost_m"] is None


def test_ps2_preserves_nan_co2_as_none():
    stats = build_policy_scenario_stats("ps2_evening_extension", scenarios_df=_scenarios_df())
    assert stats["scenario"]["co2_saving_t_yr"] is None


def test_ps4_preserves_nan_cost_and_co2_as_none():
    stats = build_policy_scenario_stats("ps4_franchise", scenarios_df=_scenarios_df())
    assert stats["scenario"]["estimated_annual_cost_m"] is None
    assert stats["scenario"]["co2_saving_t_yr"] is None


def test_g5_mirrors_ps1_flagship_scenario():
    ps1 = build_policy_scenario_stats("ps1_freq_restoration", scenarios_df=_scenarios_df())
    g5 = build_policy_scenario_stats("g5_scenario_model", scenarios_df=_scenarios_df())
    assert g5 == ps1


def test_ps5_builds_portfolio_with_best_bcr_by_cost_per_beneficiary():
    stats = build_policy_scenario_stats("ps5_scenario_comparison", scenarios_df=_scenarios_df())
    assert len(stats["scenarios"]) == 4
    first = stats["scenarios"][0]
    assert first["name"] == "Frequency restoration — bottom IMD decile"
    assert first["population"] == 5689818
    assert first["cost_m"] is None
    assert first["co2_t"] is None
    assert stats["scenarios"][3]["cost_m"] is None  # row D not modeled, not coalesced to 0
    assert stats["lowest_cost_per_person_scenario"] is None


def test_empty_scenarios_returns_empty():
    assert build_policy_scenario_stats("ps1_freq_restoration", scenarios_df=pd.DataFrame()) == {}
    assert build_policy_scenario_stats("ps5_scenario_comparison", scenarios_df=pd.DataFrame()) == {}


def _elderly_df():
    """Tiny 6-LSOA stand-in for sources.correlation_df (region-filtered)."""
    return pd.DataFrame({
        "lsoa_cd": ["L1", "L2", "L3", "L4", "L5", "L6"],
        "imd_decile": [1, 1, 5, 10, 1, 3],
        "evening_isolated": [True, False, True, False, True, False],
        "urban_rural": ["Rural", "Urban", "Rural", "Rural", "Rural", "Urban"],
        "elderly_pct": [30.0, 10.0, 26.0, 20.0, 25.0, 5.0],
        "population": [1000, 2000, 1500, 1200, 900, 800],
    })


def test_ps1_without_elderly_df_falls_back_to_national_constant():
    stats = build_policy_scenario_stats("ps1_freq_restoration", scenarios_df=_scenarios_df())
    assert stats["scenario"]["population_affected"] == 5689818


def test_ps1_recomputes_population_from_imd_decile_1():
    stats = build_policy_scenario_stats(
        "ps1_freq_restoration", scenarios_df=_scenarios_df(), elderly_df=_elderly_df(),
    )
    # imd_decile == 1: L1 (1000) + L2 (2000) + L5 (900) = 3900
    assert stats["scenario"]["population_affected"] == 3900
    # smaller than the national constant
    assert stats["scenario"]["population_affected"] < 5689818
    assert stats["scenario"]["annual_additional_trips"] is None


def test_ps2_recomputes_population_from_evening_isolated():
    stats = build_policy_scenario_stats(
        "ps2_evening_extension", scenarios_df=_scenarios_df(), elderly_df=_elderly_df(),
    )
    # evening_isolated == True: L1 (1000) + L3 (1500) + L5 (900) = 3400
    assert stats["scenario"]["population_affected"] == 3400
    assert stats["scenario"]["population_affected"] < 8392662


def test_ps3_recomputes_population_from_rural_and_elderly_threshold():
    stats = build_policy_scenario_stats(
        "ps3_drt_rural", scenarios_df=_scenarios_df(), elderly_df=_elderly_df(),
    )
    # Rural AND elderly_pct > 24.7: L1 (30.0, 1000) + L3 (26.0, 1500) + L5 (25.0, 900) = 3400
    # L4 is Rural but elderly_pct=20.0 (below threshold) -> excluded
    assert stats["scenario"]["population_affected"] == 3400
    assert stats["scenario"]["population_affected"] < 5243877


def test_ps4_missing_lad_does_not_publish_national_constant():
    stats = build_policy_scenario_stats(
        "ps4_franchise", scenarios_df=_scenarios_df(), elderly_df=_elderly_df(),
    )
    assert stats["scenario"]["population_affected"] is None
    assert stats["scenario"]["annual_additional_trips"] is None


def test_empty_elderly_df_returns_zero_population():
    stats = build_policy_scenario_stats(
        "ps1_freq_restoration", scenarios_df=_scenarios_df(), elderly_df=pd.DataFrame(),
    )
    assert stats["scenario"]["population_affected"] == 5689818  # falls back, empty -> national


def test_ps5_aggregates_recomputed_per_scenario_figures():
    stats = build_policy_scenario_stats(
        "ps5_scenario_comparison", scenarios_df=_scenarios_df(), elderly_df=_elderly_df(),
    )
    populations = {s["name"]: s["population"] for s in stats["scenarios"]}
    assert populations["Frequency restoration — bottom IMD decile"] == 3900
    assert populations["Last bus extended to 23:00 — evening isolated"] == 3400
    assert populations["DRT in rural elderly LSOAs"] == 3400
    assert populations["Bus Services Act — franchise top-5 LADs"] is None


@pytest.mark.parametrize("flag,expected", [(pd.NA, None), (False, 0), (True, 1000)])
def test_evening_scope_distinguishes_unknown_and_observed_zero(flag, expected):
    elderly = _elderly_df().iloc[:1].assign(evening_isolated=pd.array([flag], dtype="boolean"))
    scenarios = _scenarios_df()
    single = build_policy_scenario_stats("ps2_evening_extension", scenarios, elderly)
    comparison = build_policy_scenario_stats("ps5_scenario_comparison", scenarios, elderly)
    assert single["scenario"]["population_affected"] == expected
    assert comparison["scenarios"][1]["population"] == expected


def test_ps4_and_comparison_use_population_for_intersecting_lads():
    elderly = _elderly_df().assign(lad_cd=["x", "y", "x", "y", "y", "y"])
    readiness = pd.DataFrame({"lad_cd": ["a", "b", "c", "d", "x", "y"],
                              "franchising_readiness": [6, 5, 4, 3, 2, 1]})
    stats = build_policy_scenario_stats(
        "ps5_scenario_comparison", _scenarios_df(), elderly, readiness_df=readiness,
    )
    assert stats["scenarios"][3]["population"] == 2500
    assert stats["scenarios"][3]["cost_m"] is None
    assert stats["scenarios"][3]["cost_benchmarks"][0]["value"] == 3_300_000


def test_ps3_exposes_sourced_benchmarks_without_filling_scheme_cost():
    result = build_policy_scenario_stats("ps3_drt_rural", _scenarios_df(), _elderly_df())
    assert result["scenario"]["estimated_annual_cost_m"] is None
    assert result["appraisal"]["cost_benchmarks"][0]["value"] == 15.57
    assert "DRT cost needs a demand forecast" in result["appraisal"]["unavailable"]["operating_cost"]


def _frequency_scheme(*, trip_km: float | None, scheduled_km: float = 500) -> Scheme:
    from aequitas.analytics.england_schemes import build_england_schemes

    areas = pd.DataFrame({
        "lsoa_cd": ["a", "b", "c"], "region": "North West", "urban_rural": "Urban",
        "imd_decile": [1, 2, 3], "lad_cd": "x", "annual_vehicle_km": scheduled_km,
        "observed_trip_km": trip_km,
    })
    quality = pd.DataFrame({"lsoa_cd": areas["lsoa_cd"], "median_headway_min": [14, 10, 8]})
    return build_england_schemes(
        areas, quality, opening_year=2026, boarding_rates=pd.Series({"x": 2}, name=2026),
        authority_vehicle_km=pd.Series({"x": 3000}),
    )["all", "all", "bus", "ps1"]


def test_frequency_cost_and_carbon_qualify_scheduled_mileage_basis() -> None:
    from aequitas.warehouse.stats_builders.economic import build_economic_stats

    scheme = _frequency_scheme(trip_km=4)
    stats = build_policy_scenario_stats(
        "ps1_freq_restoration", _scenarios_df(), schemes={"ps1": scheme},
    )
    carbon = build_economic_stats("j3_carbon", None, "England", scheme=scheme)
    assert stats["appraisal"]["baseline_passenger_journeys"] == 2000
    assert stats["appraisal"]["baseline_vehicle_km"] == 500
    assert carbon["incremental_bus_vehicle_km"] == pytest.approx(200)
    for result in (stats["appraisal"], carbon):
        note = " ".join(result["qualifications"])
        assert "Operating cost and bus emissions use BODS scheduled vehicle-km" in note
        assert "can differ from BUS02 outturn by authority" in note


@pytest.mark.parametrize("scheduled_km", [500, 0])
def test_unavailable_net_carbon_narrative_shows_known_bus_component(scheduled_km: float) -> None:
    from aequitas.intelligence.engine import InsightEngine
    from aequitas.warehouse.stats_builders.economic import build_economic_stats

    scheme = _frequency_scheme(trip_km=None, scheduled_km=scheduled_km)
    stats = build_economic_stats("j3_carbon", None, "England", scheme=scheme)
    narrative = InsightEngine().generate(
        section_id="j3_carbon", region="all", urban_rural="all", stats=stats,
    )["narrative"]
    assert stats["co2_saving_tonnes"] is stats["co2_value_k"] is None
    assert "Net carbon change is unavailable" in narrative
    assert f"{scheduled_km * 0.4:,.0f} additional scheduled bus vehicle-km" in narrative
    assert f"{scheduled_km * 0.4 * 1.3199335 / 1000:,.2f} tonnes CO₂e" in narrative


@pytest.mark.parametrize("section,scenario", [("ps3_drt_rural", "ps3"), ("ps4_franchise", "ps4")])
def test_scenario_publishes_reviewed_local_cost(section, scenario):
    from aequitas.analytics.appraisal import AnnualInputs

    scheme = Scheme(
        country="england", scenario=scenario, region="all", urban_rural="all",
        price_year=2023, opening_year=2026, source_title="Test-only operating contract",
        table_page="Fixture", url="https://example.test",
        forecasts={2026: AnnualInputs(local_operating_cost=250_000)},
    )
    stats = build_policy_scenario_stats(
        section, _scenarios_df(), _elderly_df(), schemes={scenario: scheme},
    )
    assert stats["scenario"]["estimated_annual_cost_m"] == 0.25
    assert stats["scenario"]["bcr"] is None


def test_ps5_shows_benchmark_estimates_with_price_bases_without_ranking_them():
    from aequitas.analytics.appraisal import AnnualInputs

    drt = Scheme(
        country="england", scenario="ps3", region="all", urban_rural="all",
        price_year=2023, opening_year=2026, source_title="Test annual boarding baseline",
        table_page="Fixture", url="https://example.test", annual=AnnualInputs(baseline_passengers=1000),
    )
    elderly = _elderly_df().assign(lad_cd="x")
    readiness = pd.DataFrame({"lad_cd": ["x"], "franchising_readiness": [1]})
    stats = build_policy_scenario_stats(
        "ps5_scenario_comparison", _scenarios_df(), elderly,
        schemes={"ps3": drt}, readiness_df=readiness,
    )
    drt_row, franchise_row = stats["scenarios"][2:]
    net, gross = drt_row["benchmark_cost_estimates"]
    assert net["amount"] == 15570
    assert gross["amount"] == 7400
    assert all(item["label"].startswith("Full-volume DRT") for item in (net, gross))
    assert drt_row["cost_m"] is None
    assert net["price_base"] != gross["price_base"]
    admin, transition = franchise_row["benchmark_cost_estimates"]
    assert admin["amount"] == pytest.approx(3_300_000 * 7400 / 2_867_762)
    assert admin["period"] == "year"
    assert transition["amount"] == pytest.approx(27_400_000 * 7400 / 1_551_765)
    assert transition["period"] == "3 years"
    assert drt_row["bcr"] is franchise_row["bcr"] is None
    assert stats["lowest_cost_per_person_scenario"] is None
