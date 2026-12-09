"""FR-6 review regressions through the France section and warehouse entry points."""

from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

from aequitas.analytics.appraisal import AnnualInputs, Scheme, parameters
from aequitas.api.services.warehouse import query_sections
from aequitas.france import ml, policy
from aequitas.france.constants import REGION_NAME_BY_SLUG
from aequitas.france.network import NetworkTables
from aequitas.france.sections import precompute_france
from aequitas.france.warehouse import build_france_warehouse
from aequitas.intelligence.section_registry import SECTION_REGISTRY


def _areas() -> pd.DataFrame:
    return pd.DataFrame({
        "iris_code": [f"{i:09d}" for i in range(20)],
        "region": "bretagne",
        "urban_rural": ["urban", "rural"] * 10,
        "population": 100,
        "lat": 48.0,
        "lon": -1.0,
        "name": "Test IRIS",
        "fedi_score": np.arange(20),
        "fedi_decile": np.arange(20) % 10 + 1,
        "trips_per_capita": np.arange(20) / 10,
        "within_400m": True,
        "evening_isolated": False,
    })


def _scope(rows: list[dict], region: str = "all", area_type: str = "all") -> dict:
    return {
        row["section_id"]: row for row in rows
        if (row["region"], row["urban_rural"]) == (region, area_type)
    }


def test_france_pipeline_imports_fr4_fitter() -> None:
    from aequitas.france import pipeline, sections

    assert pipeline.build_france_warehouse is build_france_warehouse
    assert sections.ml.build_filtered_coverage_sections is ml.build_filtered_coverage_sections


def test_scheme_money_is_rebased_and_ps5_discloses_price_year() -> None:
    profile = parameters("france")
    year = profile["price_year"].value
    factor = 112.01 / 119.82
    areas = _areas().assign(evening_isolated=True)
    base = Scheme(
        country="france", scenario="ps1", region="all", urban_rural="all",
        opening_year=2027, price_year=2024, years=1, capital_cost=100,
        residual_value=0, purpose="commute", public_contract=True,
        externalities_assessed_locally=True, source_title="Synthetic appraisal",
        url="https://example.test/appraisal", table_page="Test case",
        annual=AnnualInputs(
            baseline_passengers=1000, intervention_passengers=1200,
            time_saved_hours=0.1, local_operating_cost=400, local_fare_per_trip=2,
            net_tonnes_saved=1, carbon_price=80, net_other_external_benefits=50,
            public_tax_loss=0,
        ),
    )
    first = base.model_copy(update={"annual": None, "forecasts": {2027: base.annual}})
    second = base.model_copy(update={"scenario": "ps2", "price_year": year})
    studies = {("all", "all", "bus", s.scenario): s for s in (first, second)}
    sections = _scope(precompute_france(areas, {"bus_appraisals": studies}))
    result = sections["j1_economic_value"]["stats"]
    assert result["price_year"] == year
    assert result["operating_cost"] == pytest.approx(400 * factor)
    assert result["fare_revenue"] == pytest.approx(400 * factor)
    assert result["external_benefit"] == pytest.approx(50 * factor)
    assert result["carbon_benefit"] == pytest.approx(80 * factor)
    assert sections["j3_carbon"]["stats"]["price_year"] == year
    ps5 = sections["ps5_scenario_comparison"]
    priced_rows = [row for row in ps5["chart_data"]["data"] if row["Cost €m/yr"] is not None]
    assert len(priced_rows) == 2
    assert {row["Price year"] for row in priced_rows} == {year}
    assert ps5["stats"]["scenarios"][0]["price_year"] == year
    mixed = {
        row["id"]: {**row, "price_year": 2024 if row["id"] == "ps1" else year}
        for row in ps5["stats"]["rows"]
    }
    mixed_comparison = policy.build_ps5_stats(mixed, policy.PolicyParameters())
    assert mixed_comparison["lowest_cost_per_person_scenario"] is None
    assert profile["indices"].value["2021"] == pytest.approx(106.45)
    for source_year, expected_cost in ((2025, 400 * 112.01 / 120.95), (2026, None)):
        results = _scope(precompute_france(areas, {"bus_appraisals": {
            ("all", "all", "bus", "ps1"): first.model_copy(update={"price_year": source_year})
        }}))
        j1 = results["j1_economic_value"]["stats"]
        scenario = results["ps1_freq_restoration"]["stats"]["scenario"]
        if expected_cost is not None:
            assert j1["operating_cost"] == pytest.approx(expected_cost)
            assert scenario["price_year"] == year
        else:
            assert j1["operating_cost"] is None
            assert j1["annual_benefit"] > 0 and j1["n_trips"] == 200
            assert results["j2_bcr"]["stats"]["bcr"] is None
            assert scenario["estimated_annual_cost_m"] is None and scenario["price_year"] == year
            assert "2026" in j1["unavailable"]["operating_cost"]
            assert "2026" in scenario["unavailable"]["estimated_annual_cost_m"]
            assert scenario["co2_saving_t_yr"] == 1 and scenario["co2_value"] is None
            assert "2026" in scenario["unavailable"]["co2_value"]


def test_ps1_all_missing_fedi_ranks_returns_unavailable() -> None:
    areas = _areas().assign(fedi_decile=np.nan)
    rows = _scope(precompute_france(areas), "bretagne")
    ps1 = rows["ps1_freq_restoration"]
    scenario = ps1["stats"]["scenario"]
    assert scenario["population_affected"] is scenario["n_iris"] is None
    assert "F-EDI" in scenario["unavailable"]["population_affected"]
    assert "F-EDI" in ps1["chart_data"]["empty_reason"]
    assert "proportion" not in ps1["chart_data"]
    assert rows["ps5_scenario_comparison"]["stats"]["scenarios"][0]["population"] is None


def test_a7_and_j2_distinguish_unobserved_from_zero() -> None:
    national = _areas()
    missing = national.assign(trips_per_capita=np.nan, within_400m=None)
    params = policy.PolicyParameters()
    a7 = policy.build_a7_stats(missing, national, params, min_areas=1)
    assert a7["gap_trips"] is None and a7["unavailable"]["gap_trips"]
    assert a7["reason"] and not a7.get("chart_rows")
    assert policy.a7_chart_rows(missing, national) == []
    j2 = policy.build_j2_stats(missing)
    assert j2["people_gap"] is None and j2["people_gap_unavailable_reason"]
    observed = national.assign(trips_per_capita=10.0)
    assert policy.build_a7_stats(observed, national, params, min_areas=1)["gap_trips"] == 0
    assert policy.build_j2_stats(observed)["people_gap"] == 0


def test_required_scopes_publish_sections_when_input_is_absent(tmp_path: Path) -> None:
    path = build_france_warehouse({"bus": _areas()}, tmp_path / "france.duckdb")
    with duckdb.connect(str(path), read_only=True, config={"threads": 2}) as db:
        records = db.execute("""
            SELECT mode, region, urban_rural, count(*),
                   count(*) FILTER (WHERE chart_data->>'empty_reason' IS NOT NULL)
            FROM section_results GROUP BY ALL
        """).fetchall()
        scenarios = query_sections(db, "scenarios", "corse", "rural", "all", "france")
        assert len(scenarios) == 5
        assert all(row["chart_data"]["empty_reason"] for row in scenarios)
    assert {(m, r, u) for m, r, u, _, _ in records} == {
        (m, r, u) for m in ("bus", "all") for r in ("all", *REGION_NAME_BY_SLUG)
        for u in ("all", "urban", "rural")
    }
    for mode, region, _, count, reasons in records:
        assert count == len(SECTION_REGISTRY)
        if mode == "all" or region not in {"bretagne", "all"}:
            assert reasons == count


def test_single_region_hhi_has_empty_exhibit_reason() -> None:
    routes = pd.DataFrame({
        "route_id": ["r1", "r2"], "primary_region": ["Bretagne", "Normandie"],
        "agency_name": ["Operator", None], "length_km": [1.0, 2.0], "stop_count": [2, 3],
        "urban_rural_classification": "urban",
    })
    network = NetworkTables(routes, pd.DataFrame(), pd.DataFrame({
        "route_id": routes.route_id, "urban_rural_classification": "urban",
    }), {})
    sections = _scope(precompute_france(_areas(), {"network": network}))
    for sid in ("c3_operator_hhi", "bsa2_operator_concentration"):
        assert sections[sid]["stats"]["hhi"] == 10_000
        assert "régions" in sections[sid]["chart_data"]["empty_reason"]


def test_f2_and_d7_use_french_labels() -> None:
    sections = _scope(precompute_france(_areas()))
    title = sections["f2_disparity_ratio"]["chart_data"]["title"]
    assert "F-EDI" in title and "IMD" not in title
    d7 = sections["d7_deprivation_urban_rural"]
    assert d7["stats"]["coverage_by_cell"]["x_labels"] == ["Urbain", "Rural"]
    assert "F-EDI" in d7["chart_data"]["title"] and "IMD" not in d7["chart_data"]["title"]


def test_sections_fit_four_coverage_exhibits_within_scope() -> None:
    rng = np.random.default_rng(42)
    n = 1040
    areas = pd.concat([_areas()] * (n // 20), ignore_index=True).assign(
        iris_code=[f"{i:09d}" for i in range(n)],
        fedi_score=rng.uniform(0, 10, n),
        elderly_share=rng.uniform(0.1, 0.3, n),
        unemp_rate=rng.uniform(0.1, 0.3, n),
        no_car_share=rng.uniform(0.1, 0.3, n),
        trips_per_capita=rng.uniform(1, 5, n),
    )
    areas.loc[:19, "region"] = "normandie"
    rows = precompute_france(areas)
    rural = areas.loc[areas.region.eq("bretagne") & areas.urban_rural.eq("rural")]
    expected = ml.build_filtered_coverage_sections(rural)
    actual = _scope(rows, "bretagne", "rural")
    small = _scope(rows, "normandie")
    for sid, payload in expected.items():
        assert actual[sid]["stats"]["fit_method"] == "5-fold out-of-fold"
        assert actual[sid]["stats"]["n_iris"] == len(rural)
        assert actual[sid]["chart_data"] == payload["chart_data"]
        assert small[sid]["stats"]["rf_r2_test"] is None
        assert small[sid]["chart_data"]["empty_reason"]
