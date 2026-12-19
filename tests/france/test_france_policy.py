"""FR-5 policy / governance / economics tests on tiny hand-built frames.

Fixture (8 IRIS), columns: iris pop decile tpc evening density elderly w400 aom region ur
    i1 1000  1    2.0  T  6 30  T  A1   R1 rural
    i2 2000  1    4.0  F  3 20  T  A1   R1 urban
    i3  500  2    1.0  T  7 26  F  A2   R1 rural
    i4 1500  NaN  3.0  F  5 28  T  A2   R2 rural     (no F-EDI: never in ps1)
    i5 3000  10   8.0  F  1 15  T  A3   R2 urban
    i6  800  1    0.0  T  6 22  F  A3   R2 rural
    i7  700  5    2.0  T  2 31  T  IDFM R3 urban
    i8 1200  3    1.0  F  5 35  F  IDFM R3 rural
Total population 10,700; people beyond 400 m = 500+800+1200 = 2,500.

Test-fixture parameters (NOT official values; stand-ins to exercise the arithmetic):
    uplift 0.2, elasticity 0.5, baseline 100 trips/person/yr, shift fraction 0.25,
    10 km per trip, 0.5 h per trip, bus 100 / car 200 gCO2e/pkm, VoT 10 EUR/h,
    cost 3 EUR/trip, Quinet VAC 256 EUR/tCO2e (repo default).
    new_trips = pop * 100 * 0.5 * 0.2 = pop * 10.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from aequitas.france import policy as P
from aequitas.france import policy_sources as S

T, F = True, False

AREAS = pd.DataFrame(
    {
        "iris_code": [f"i{k}" for k in range(1, 9)],
        "population": [1000, 2000, 500, 1500, 3000, 800, 700, 1200],
        "fedi_decile": [1, 1, 2, np.nan, 10, 1, 5, 3],
        "trips_per_capita": [2.0, 4.0, 1.0, 3.0, 8.0, 0.0, 2.0, 1.0],
        "evening_isolated": [T, F, T, F, F, T, T, F],
        "density": [6, 3, 7, 5, 1, 6, 2, 5],
        "elderly_share": [30, 20, 26, 28, 15, 22, 31, 35],
        "within_400m": [T, T, F, T, T, F, T, F],
        "aom_id": ["A1", "A1", "A2", "A2", "A3", "A3", "IDFM", "IDFM"],
        "region": ["R1", "R1", "R1", "R2", "R2", "R2", "R3", "R3"],
        "urban_rural": ["rural", "urban", "rural", "rural", "urban", "rural", "urban", "rural"],
    }
)

AOM = pd.DataFrame(
    {
        "aom_id": ["A1", "A2", "A3", "IDFM"],
        "aom_name": ["Métropole Un", "CA Deux", "CC Trois", "Île-de-France Mobilités"],
        "forme_juridique": [
            "Métropole",
            "Communauté d'agglomération",
            "Communauté de communes",
            "Établissement public local",
        ],
        "vm_taux": [2.0, 1.0, np.nan, 3.0],
        "region": ["R1", "R1", "R2", "R3"],
    }
)

PARAMS = P.PolicyParameters(
    vot_eur_per_hour=10.0, vot_price_year=2023, vot_year=2025, vot_source_url="https://example.test/vot",
    bus_gco2e_per_pkm=100.0, car_gco2e_per_pkm=200.0, ademe_year=2025,
    cost_per_trip_eur=3.0, cost_price_year=2023, cost_year=2025, cost_source_url="https://example.test/cost",
    uplift_pct=0.2, frequency_elasticity=0.5, modal_shift_fraction=0.25, avg_trip_km=10.0,
    avg_trip_duration_h=0.5, baseline_annual_trips_per_capita=100.0,
)
EMPTY_PARAMS = P.PolicyParameters()


# ---------------------------------------------------------------- parameters


def test_official_values_need_citation():
    with pytest.raises(ValueError):
        P.PolicyParameters(vot_eur_per_hour=10.0)  # no url / year
    with pytest.raises(ValueError):
        P.PolicyParameters(bus_gco2e_per_pkm=100.0)  # ademe_year missing
    with pytest.raises(ValueError):
        P.PolicyParameters(cost_per_trip_eur=3.0, cost_source_url="https://x.test")


def test_defaults_have_no_vot_or_ademe_numbers():
    assert EMPTY_PARAMS.vot_eur_per_hour is None
    assert EMPTY_PARAMS.bus_gco2e_per_pkm is None and EMPTY_PARAMS.car_gco2e_per_pkm is None
    assert EMPTY_PARAMS.vac_eur_per_tco2e == 256.0 and EMPTY_PARAMS.vac_price_year == 2023


# ---------------------------------------------------------------- scopes


def test_scopes():
    """ps1: decile==1 -> i1,i2,i6 = 3,800. ps2: evening -> i1,i3,i6,i7 = 3,000.
    ps3 (threshold 25): density 5-7 and 65+>25 -> i1,i3,i4,i8 = 4,200 (i6 22% out)."""
    s1, _ = P.ps1_scope(AREAS)
    s2, _ = P.ps2_scope(AREAS)
    s3, _ = P.ps3_scope(AREAS, 25.0)
    assert list(s1["iris_code"]) == ["i1", "i2", "i6"]
    assert list(s2["iris_code"]) == ["i1", "i3", "i6", "i7"]
    assert list(s3["iris_code"]) == ["i1", "i3", "i4", "i8"]


def test_elderly_threshold_is_q3():
    """sorted 15,20,22,26,28,30,31,35 -> pos 0.75*7=5.25 -> 30 + 0.25*(31-30) = 30.25."""
    assert P.elderly_q3_threshold(AREAS) == pytest.approx(30.25)


def test_scope_missing_column_is_none_not_zero():
    scope, reason = P.ps1_scope(AREAS.drop(columns=["fedi_decile"]))
    assert scope is None and "fedi_decile" in reason
    sc = P.build_scenario("ps1", scope, reason, PARAMS)
    assert sc["population_affected"] is None and "population_affected" in sc["unavailable"]
    scope, reason = P.ps3_scope(AREAS, None)
    assert scope is None


def test_top_underserved_aoms_excludes_idfm():
    """Population-weighted national median tpc over IRIS with population > 0.
    Sorted tpc (pop): 0 (800), 1 (500), 1 (1200), 2 (1000), 2 (700), 3 (1500), 4, 8.
    Cumulative population passes 10,700 / 2 = 5,350 at tpc 3.0.
    Deficit = sum(pop*max(0,3-tpc)): A1 1000*1=1000; A2 500*2=1000; A3 800*3=2400;
    IDFM excluded. Ties break on aom_id -> [A3, A1, A2]."""
    assert P.population_weighted_median_tpc(AREAS) == 3.0
    top, _ = P.top_underserved_aoms(AREAS, AOM, n=5)
    assert list(top["aom_id"]) == ["A3", "A1", "A2"]
    assert list(top["deficit_trips"]) == [2400.0, 1000.0, 1000.0]
    top1, _ = P.top_underserved_aoms(AREAS, AOM, n=1)
    assert list(top1["aom_id"]) == ["A3"]
    none, reason = P.top_underserved_aoms(AREAS, None)
    assert none is None and "Île-de-France" in reason


# ---------------------------------------------------------------- ps1..ps4 / g5 / ps5


def test_ps_scenarios_numbers():
    """ps1: pop 3,800 -> new trips 38,000 and car diversions 9,500.
    Avoided car emissions are 19 t and added bus emissions are 38 t.
    Net savings are -19 t and their value is -4,864 EUR. Cost is 0.114 mEUR.
    ps2: pop 3,000 -> 30,000 trips, cost 0.09 m. ps3: 4,200 -> 42,000.
    ps4: A3+A1+A2 = 3,800+3,000+2,000 = 8,800 -> 88,000 trips."""
    sc = P.build_ps_scenarios(AREAS, AREAS, AOM, PARAMS, elderly_threshold=25.0)
    ps1 = sc["ps1"]
    assert ps1["population_affected"] == 3800 and ps1["n_iris"] == 3
    assert ps1["annual_additional_trips"] == 38000
    assert ps1["co2_saving_t_yr"] == pytest.approx(-19)
    assert ps1["co2_value"] == pytest.approx(-4864.0)
    assert ps1["time_benefit_eur"] is None  # trip duration is not a saving
    assert ps1["estimated_annual_cost_m"] == pytest.approx(0.114)
    assert sc["ps2"]["population_affected"] == 3000
    assert sc["ps2"]["estimated_annual_cost_m"] == pytest.approx(0.09)
    assert sc["ps3"]["population_affected"] == 4200
    assert sc["ps3"]["co2_saving_t_yr"] == pytest.approx(-21)
    assert sc["ps4"]["population_affected"] == 8800
    assert sc["ps4"]["annual_additional_trips"] == 88000
    assert sc["ps4"]["aom_ids"] == ["A3", "A1", "A2"]


def test_ps_null_propagation_without_inputs():
    sc = P.build_ps_scenarios(AREAS, AREAS, AOM, EMPTY_PARAMS, elderly_threshold=25.0)
    ps1 = sc["ps1"]
    assert ps1["population_affected"] == 3800  # people count needs no assumptions
    for key in ("annual_additional_trips", "estimated_annual_cost_m", "co2_saving_t_yr", "co2_value",
                "time_benefit_eur"):
        assert ps1[key] is None, key
    assert "annual_additional_trips" in ps1["unavailable"]
    assert "co2_saved_tonnes" in ps1["unavailable"]
    assert ps1["currency"] == "EUR"


def test_ps_partial_inputs_only_null_dependents():
    """Demand inputs but no ADEME factors: trips + cost exist, CO2 is None."""
    p = P.PolicyParameters(
        uplift_pct=0.2, frequency_elasticity=0.5, baseline_annual_trips_per_capita=100.0,
        modal_shift_fraction=0.25, avg_trip_km=10.0,
        cost_per_trip_eur=3.0, cost_price_year=2023, cost_year=2025, cost_source_url="https://example.test/c",
    )
    ps1 = P.build_ps_scenarios(AREAS, AREAS, AOM, p, elderly_threshold=25.0)["ps1"]
    assert ps1["annual_additional_trips"] == 38000
    assert ps1["estimated_annual_cost_m"] == pytest.approx(0.114)
    assert ps1["co2_saving_t_yr"] is None and ps1["co2_value"] is None
    assert "co2_saved_tonnes" in ps1["unavailable"]


def test_ps4_needs_aom_table():
    sc = P.build_ps_scenarios(AREAS, AREAS, None, PARAMS, elderly_threshold=25.0)
    assert sc["ps4"]["population_affected"] is None
    stats = P.build_ps_stats(sc["ps4"], PARAMS)
    assert stats["insufficient_data"] is True


def test_ps5_matches_ps1_to_ps4_and_g5():
    stats = P.build_policy_section_stats(AREAS, AREAS, AOM, PARAMS, min_areas=1)
    ps1, ps2, ps3, ps4 = (
        stats[k]["scenario"]
        for k in ("ps1_freq_restoration", "ps2_evening_extension", "ps3_drt_rural", "ps4_franchise")
    )
    ps5 = stats["ps5_scenario_comparison"]
    assert ps5["rows"][0] == ps1  # the 28.7M vs 0.0 conflict cannot recur
    assert [r["id"] for r in ps5["rows"]] == ["ps1", "ps2", "ps3", "ps4"]
    for item, sc in zip(ps5["scenarios"], (ps1, ps2, ps3, ps4)):
        assert item["population"] == sc["population_affected"]
        assert item["cost_m"] == sc["estimated_annual_cost_m"]
        assert item["co2_t"] == sc["co2_saving_t_yr"]
    assert stats["g5_scenario_model"]["scenario"] == ps1


def test_ps5_lowest_cost_per_person():
    """cost/person: ps1 114,000/3,800 = 30; ps2 with uplift 0.1 -> 45,000/3,000 = 15 (lowest)."""
    p = P.PolicyParameters(
        uplift_pct=0.2, uplift_pct_by_scenario={"ps2": 0.1}, frequency_elasticity=0.5,
        baseline_annual_trips_per_capita=100.0,
        cost_per_trip_eur=3.0, cost_price_year=2023, cost_year=2025, cost_source_url="https://example.test/c",
    )
    sc = P.build_ps_scenarios(AREAS, AREAS, AOM, p, elderly_threshold=25.0)
    ps5 = P.build_ps5_stats(sc, p)
    assert sc["ps2"]["estimated_annual_cost_m"] == pytest.approx(0.045)
    assert ps5["lowest_cost_per_person_scenario"] == sc["ps2"]["name"]


def test_ps5_no_cost_no_lowest() -> None:
    sc = P.build_ps_scenarios(AREAS, AREAS, None, EMPTY_PARAMS, elderly_threshold=25.0)
    ps5 = P.build_ps5_stats(sc, EMPTY_PARAMS)
    assert ps5["lowest_cost_per_person_scenario"] is None
    assert ps5["price_year"] is None
    assert all(s["cost_m"] is None for s in ps5["scenarios"])
    for block in (ps5, *ps5["scenarios"], *ps5["rows"]):
        for field, value in block.items():
            if value is None:
                assert block.get("unavailable", {}).get(field), field


@pytest.mark.parametrize("price_years,population", [((2022, 2023), 100), ((2022, 2022), 0)])
def test_ps5_distinguishes_price_year_and_population_requirements(
    price_years: tuple[int, int], population: int,
) -> None:
    all_scenarios = P.build_ps_scenarios(AREAS, AREAS, AOM, PARAMS)
    scenarios = {key: all_scenarios[key] for key in ("ps1", "ps2")}
    for scenario, year in zip(scenarios.values(), price_years, strict=True):
        scenario.update(estimated_annual_cost_m=1, price_year=year, population_affected=population)
    comparison = P.build_ps5_stats(scenarios, PARAMS)
    assert comparison["lowest_cost_per_person_scenario"] is None
    reasons = comparison["unavailable"]
    if population:
        assert comparison["price_year"] is None
        assert "different price years" in reasons["price_year"]
        assert reasons["lowest_cost_per_person_scenario"] == reasons["price_year"]
    else:
        assert comparison["price_year"] == 2022
        assert "positive population" in reasons["lowest_cost_per_person_scenario"]
        assert "price_year" not in reasons


def test_policy_stats_carry_reasons_for_unavailable_fields() -> None:
    scoped = AREAS.assign(within_400m=None, trips_per_capita=10.0)
    readiness = P.build_aom_readiness(AOM.assign(vm_taux=np.nan), scoped)
    stats = P.build_policy_section_stats(scoped, AREAS, AOM, EMPTY_PARAMS, min_areas=1)
    gap = stats["a7_investment_gap"]
    assert gap["mean_gap"] is None and "below" in gap["unavailable"]["mean_gap"]
    for block in (
        gap, stats["ps1_freq_restoration"], stats["ps1_freq_restoration"]["appraisal"],
        stats["j1_economic_value"], P.build_bsa3_stats(readiness, EMPTY_PARAMS),
    ):
        for field, value in block.items():
            if value is None and field != "reason":
                assert block.get("unavailable", {}).get(field), field


# ---------------------------------------------------------------- a7


def test_a7_gap_to_target():
    """target = national median tpc = 2.0. Below target: i3 (gap 1), i6 (gap 2), i8 (gap 1)
    -> n_below 3, pct_below 3/8 = 37.5, mean_gap 4/3, gap_trips 500+1600+1200 = 3,300,
    cost 3,300*3 = 9,900 EUR = 0.0099 m."""
    s = P.build_a7_stats(AREAS, AREAS, PARAMS, min_areas=1)
    assert s["insufficient_data"] is False
    assert s["target"] == 2.0 and s["n_below"] == 3
    assert s["pct_below"] == pytest.approx(37.5)
    assert s["mean_gap"] == pytest.approx(4 / 3)
    assert s["gap_trips"] == 3300.0
    assert s["total_annual_cost_m"] == pytest.approx(0.0099)
    assert s["n_lsoas"] == s["n_iris"] == 8
    assert s["people_gap"] == 0.0  # whole nation vs itself


def test_a7_people_gap_region():
    """R3 (i7,i8): 700/1,900 within 400 m vs national 8,200/10,700.
    gap = 1,900 * 8,200/10,700 - 700 = 756.0748."""
    r3 = AREAS[AREAS["region"] == "R3"]
    s = P.build_a7_stats(r3, AREAS, EMPTY_PARAMS, min_areas=1)
    assert s["people_gap"] == pytest.approx(1900 * 8200 / 10700 - 700)
    assert s["total_annual_cost_m"] is None  # no official cost supplied -> null, not 0
    assert "total_annual_cost_m" in s["unavailable"]


def test_a7_insufficient_and_nulls():
    assert P.build_a7_stats(AREAS, AREAS, PARAMS)["insufficient_data"] is True  # 8 < 30
    s = P.build_a7_stats(AREAS.drop(columns=["trips_per_capita"]), AREAS, PARAMS, min_areas=1)
    assert s["insufficient_data"] is True
    nulls = AREAS.copy()
    nulls.loc[0, "trips_per_capita"] = np.nan  # i1 skipped, not zero-filled
    s = P.build_a7_stats(nulls, AREAS, PARAMS, min_areas=1)
    assert s["n_iris_null_tpc"] == 1 and s["n_iris_scored"] == 7


# ---------------------------------------------------------------- j1 / j2 / j3


def test_j1_needs_scheme_evidence_even_when_population_and_trip_duration_are_known():
    s = P.build_j1_stats(AREAS, PARAMS, "France")
    assert s["annual_benefit"] is None and s["by_region"] == []
    assert s["people_beyond_400m"] == 2500.0
    assert s["parameter_sources"]["vot"]["url"].startswith("https://")


def test_j1_null_without_value_of_time():
    s = P.build_j1_stats(AREAS, EMPTY_PARAMS)
    assert s["annual_benefit"] is None and s["vot"] is None and s["price_year"] == 2022
    assert s["by_region"] == []
    assert "annual_benefit" in s["unavailable"]
    assert s["people_beyond_400m"] == 2500.0


def test_j2_bcr_always_null():
    extra = AREAS.assign(pv_benefits=100.0, pv_costs=10.0, appraisal_source="x", appraisal_years=60)
    for frame in (AREAS, extra, AREAS.iloc[0:0]):
        s = P.build_j2_stats(frame)
        assert s["bcr"] is None
        assert "Requires complete scheme benefits" in s["reason"]
    assert P.build_j2_stats(AREAS)["people_gap"] == 2500.0  # 500 + 800 + 1200
    assert P.policy_chart("j2_bcr", P.build_j2_stats(AREAS)) == {}


def test_j3_legacy_passenger_factors_preserve_trips_but_cannot_value_emissions() -> None:
    s = P.build_j3_stats(AREAS, PARAMS, "France")
    assert s["co2_saving_tonnes"] is None and s["co2_value_k"] is None
    assert "added bus vehicle-km" in s["unavailable"]["co2_saving_tonnes"]
    assert s["modal_shift_trips"] == pytest.approx(26750.0)
    assert s["carbon_price"] == pytest.approx(256 * 112.01 / 117.47)
    assert s["price_year"] == 2022
    assert s["factors_kg_per_vehicle_km"]["bus"] is None
    assert any(p["url"] == P.DGITM_EMISSIONS_URL for p in s["provenance"])


def test_j3_null_without_ademe_factors():
    s = P.build_j3_stats(AREAS, EMPTY_PARAMS)
    assert s["co2_saving_tonnes"] is None and s["co2_value_k"] is None
    assert s["carbon_price"] == pytest.approx(256 * 112.01 / 117.47)
    assert "co2_saving_tonnes" in s["unavailable"]
    assert "cited bus fleet emissions factor" in s["unavailable"]["co2_value_k"]


# ---------------------------------------------------------------- bsa1 / bsa3


@pytest.mark.parametrize(
    "form,name,idfm,tier",
    [
        ("Métropole", None, False, 1),
        ("METRO", None, False, 1),
        ("CU", None, False, 1),
        ("CA", None, False, 2),
        ("CC", None, False, 3),
        ("PETR", None, False, 3),
        ("POLEM", None, False, 3),
        ("Syndicat SRU", None, False, 3),
        ("Établissement Public", "SYTRAL Mobilités", False, None),
        ("Association régionale", None, False, None),
        ("Communauté urbaine", None, False, 1),
        ("Autre", "Île-de-France Mobilités", False, 1),
        ("Établissement public", None, True, 1),
        ("Communauté d'agglomération", None, False, 2),
        ("Communauté de communes", None, False, 3),
        ("Syndicat mixte", None, False, 3),
        ("Région", None, False, 3),
        ("Association ad hoc", None, False, None),
        (None, None, False, None),
    ],
)
def test_governance_tier(form, name, idfm, tier):
    assert P.governance_tier(form, name, idfm) == tier


def test_aom_readiness_scores():
    """coverage: A1 3,000/3,000=100; A2 1,500/2,000=75; A3 3,000/3,800=78.947; IDFM 700/1,900=36.842.
    vm percentile (A1 2.0, A2 1.0, IDFM 3.0; A3 null): A2 33.33, A1 66.67, IDFM 100.
    tier points: tier1 100, tier2 66.67, tier3 33.33.
    A1 (100+66.67+100)/3 = 88.889; A2 (66.67+33.33+75)/3 = 58.333;
    A3 two components (33.33+78.947)/2 = 56.140 (vm null not zero); IDFM (100+100+36.842)/3 = 78.947."""
    r = P.build_aom_readiness(AOM, AREAS).set_index("aom_id")
    assert r.loc["A1", "franchising_readiness"] == pytest.approx(88.8889, abs=1e-3)
    assert r.loc["A2", "franchising_readiness"] == pytest.approx(58.3333, abs=1e-3)
    assert r.loc["A3", "franchising_readiness"] == pytest.approx(56.1404, abs=1e-3)
    assert r.loc["IDFM", "franchising_readiness"] == pytest.approx(78.9474, abs=1e-3)
    assert np.isnan(r.loc["A3", "vm_percentile"])
    assert r.loc["A3", "n_components"] == 2


def test_rodez_readiness_uses_cerema_ca_tier() -> None:
    # Cerema's metropolitan VM cohort has 175 lower rates, 50 tied including
    # Rodez, and 93 higher rates. The bus IRIS snapshot covers 52,988 of 56,175.
    rodez_id = "241200187"
    aoms = pd.DataFrame({
        "aom_id": [rodez_id, *[f"peer{i}" for i in range(317)]],
        "aom_name": ["Rodez Agglomération", *[None] * 317],
        "forme_juridique": ["CA", *["CC"] * 317],
        "vm_taux": [0.8, *[0.7] * 175, *[0.8] * 49, *[0.9] * 93],
    })
    areas = pd.DataFrame({
        "aom_id": [rodez_id, rodez_id],
        "population": [52_988, 56_175 - 52_988],
        "within_400m": [True, False],
    })
    rodez = P.build_aom_readiness(aoms, areas).set_index("aom_id").loc[rodez_id]
    assert rodez["franchising_readiness"] == pytest.approx(74.681213, abs=1e-6, rel=0)
    assert rodez["governance_tier"] == 2
    assert rodez["n_components"] == 3


def test_aom_readiness_null_when_one_component():
    only_tier = AOM.assign(vm_taux=np.nan)
    r = P.build_aom_readiness(only_tier, AREAS.drop(columns=["within_400m"]))
    assert r["franchising_readiness"].isna().all()  # a single component is not a score


def test_bsa1_ranking():
    """Région means: R1 (88.889+58.333)/2 = 73.611; R2 56.140; R3 78.947; national mean 69.566."""
    readiness = P.build_aom_readiness(AOM, AREAS)
    s = P.build_bsa1_stats(readiness, PARAMS)
    assert s["best"]["name"] == "R3" and s["worst"]["name"] == "R2"
    scores = readiness.groupby("region")["franchising_readiness"].mean()
    assert s["best"]["value"] == scores["R3"]
    assert s["worst"]["value"] == scores["R2"]
    assert s["national_avg"] == scores.mean()
    assert s["provenance"][0]["url"] == S.CEREMA_AOM_URL and s["provenance"][0]["year"] == 2026
    single = P.build_bsa1_stats(readiness, PARAMS, region="R1", region_name="R1")
    assert single["value"] == scores["R1"]
    assert single["national_avg"] == scores.mean()
    rows = P.readiness_chart_rows(readiness)
    assert rows[0]["label"] == "R3"
    chart = P.policy_chart("bsa1_franchising_readiness", {"chart_rows": rows})
    assert {row["label"]: row["value"] for row in chart["data"]} == scores.to_dict()


def test_bsa1_insufficient_with_one_region():
    readiness = P.build_aom_readiness(AOM[AOM["region"] == "R1"], AREAS)
    assert P.build_bsa1_stats(readiness, PARAMS)["insufficient_data"] is True


def test_bsa3_tier_distribution():
    """A1 and IDFM tier 1, A2 tier 2, A3 tier 3; top score A1 (88.889)."""
    readiness = P.build_aom_readiness(AOM, AREAS)
    s = P.build_bsa3_stats(readiness, PARAMS, urban_rural="rural")
    assert (s["n_total"], s["n_tier1"], s["n_tier2"], s["n_tier3"], s["n_unclassified"]) == (4, 2, 1, 1, 0)
    assert s["top_lad"] == "Métropole Un" and s["top_score"] == pytest.approx(88.8889, abs=1e-3)
    assert s["is_lad_level_unfiltered"] is True
    unknown = AOM.copy()
    unknown.loc[0, "forme_juridique"] = "Association ad hoc"
    unknown_readiness = P.build_aom_readiness(unknown, AREAS)
    assert pd.isna(unknown_readiness.loc[0, "governance_tier"])
    assert "Association ad hoc" in unknown_readiness.loc[0, "governance_tier_reason"]
    s2 = P.build_bsa3_stats(unknown_readiness, PARAMS)
    assert s2["n_unclassified"] == 1 and s2["n_tier1"] == 1  # unknown form is not forced into a tier


def test_missing_aom_table_marks_bsa_insufficient():
    stats = P.build_policy_section_stats(AREAS, AREAS, None, PARAMS, min_areas=1)
    assert stats["bsa1_franchising_readiness"]["insufficient_data"] is True
    assert stats["bsa3_tier_distribution"]["insufficient_data"] is True
    assert set(stats) == {
        "a7_investment_gap", "g5_scenario_model", "j1_economic_value", "j2_bcr", "j3_carbon",
        "bsa1_franchising_readiness", "bsa3_tier_distribution", "ps1_freq_restoration",
        "ps2_evening_extension", "ps3_drt_rural", "ps4_franchise", "ps5_scenario_comparison",
    }


# ---------------------------------------------------------------- charts


def test_charts_non_empty_where_data_exists():
    stats = P.build_policy_section_stats(AREAS, AREAS, AOM, PARAMS, min_areas=1)
    for sid in ("ps1_freq_restoration", "g5_scenario_model", "ps5_scenario_comparison",
                "a7_investment_gap",
                "bsa1_franchising_readiness", "bsa3_tier_distribution"):
        assert P.policy_chart(sid, stats[sid]), sid
    assert P.policy_chart("j3_carbon", stats["j3_carbon"]) == {}
    assert P.policy_chart("j2_bcr", stats["j2_bcr"]) == {}


def test_charts_empty_not_zero_when_inputs_missing():
    stats = P.build_policy_section_stats(AREAS, AREAS, AOM, EMPTY_PARAMS, min_areas=1)
    assert P.policy_chart("j1_economic_value", stats["j1_economic_value"]) == {}
    assert P.policy_chart("j3_carbon", stats["j3_carbon"]) == {}


# ---------------------------------------------------------------- policy_sources


def test_normalise_aom_table():
    raw = pd.DataFrame(
        {
            "ID_AOM": [" 200000172 ", "5"],
            "Nom de l'AOM": ["Alpha", "Beta"],
            "Forme juridique": ["Métropole", "Syndicat"],
            "VM_taux": ["1,5", ""],
            "Région": ["Bretagne", "Occitanie"],
            "unrelated": [1, 2],
        }
    )
    out = S.normalise_aom_table(raw)
    assert list(out.columns) == ["aom_id", "aom_name", "forme_juridique", "vm_taux", "region"]
    assert out["aom_id"].tolist() == ["200000172", "5"]
    assert out["vm_taux"].iloc[0] == 1.5 and np.isnan(out["vm_taux"].iloc[1])  # blank -> NaN, not 0


def test_parse_ademe_factor_exactly_one_match():
    lines = pd.DataFrame(
        {
            "Nom_base_français": ["Autobus urbain", "Voiture", "Autobus urbain"],
            "Unité_français": ["passager.km", "passager.km", "véhicule.km"],
            "Total_poste_non_décomposé": [0.1, 0.2, 1.0],
        }
    )
    assert S.parse_ademe_factor(lines, name_contains="autobus", unit_contains="passager.km") == pytest.approx(100.0)
    assert S.parse_ademe_factor(lines, name_contains="autobus", unit_contains="passager.km", to_grams=False) == 0.1
    assert S.parse_ademe_factor(lines, name_contains="u", unit_contains="passager.km") is None  # ambiguous: Autobus + Voiture
    assert S.parse_ademe_factor(lines, name_contains="tramway", unit_contains="passager.km") is None  # none
    assert S.parse_ademe_factor(lines.drop(columns=["Unité_français"]), name_contains="voiture",
                                unit_contains="passager.km") is None


# ---------------------------------------------------------------- FR-12 labels


def test_a7_chart_title_names_the_departure_gap() -> None:
    stats = P.build_a7_stats(AREAS, AREAS, PARAMS, min_areas=1)
    chart = P.policy_chart("a7_investment_gap", stats)
    assert chart["title"] == "Gap to national median weekday service"


@pytest.mark.parametrize("region", ["R1", "R3"])
def test_ps4_population_is_labelled_national_in_regional_scopes(region: str) -> None:
    regional = P.build_ps_scenarios(AREAS[AREAS["region"] == region], AREAS, AOM, PARAMS)
    national = P.build_ps_scenarios(AREAS, AREAS, AOM, PARAMS)
    ps4 = regional["ps4"]
    assert ps4["population_affected"] == national["ps4"]["population_affected"]
    assert ps4["population_geography"] == "national"
    assert "national" in ps4["name"] and ps4["scope"].startswith("National")
    assert all("population_geography" not in regional[sid] for sid in ("ps1", "ps2", "ps3"))
