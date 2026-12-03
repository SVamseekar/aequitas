"""Arithmetic fixtures are hypothetical authority studies, never production forecasts."""
from __future__ import annotations

import json

import pandas as pd
import pytest
import yaml
from pydantic import ValidationError

from aequitas.analytics.appraisal import CASES, PRICE_YEAR, SCENARIOS, AnnualInputs, Scheme, appraise, load_schemes, parameters
from aequitas.warehouse.stats_builders.economic import apply_country_appraisals, build_economic_stats


def study(country, scenario="ps1", annual=None, **overrides):
    inputs = dict(baseline_passengers=100, intervention_passengers=120, time_saved_hours=0.1,
                  local_operating_cost=60, local_fare_per_trip=1, net_tonnes_saved=0,
                  net_other_external_benefits=10, public_tax_loss=0)
    inputs.update(annual or {})
    fields = dict(country=country, scenario=scenario, region="all", urban_rural="all", years=1,
                  opening_year=PRICE_YEAR[country], price_year=PRICE_YEAR[country], capital_cost=10,
                  residual_value=0, purpose="commute", public_contract=True, externalities_assessed_locally=True,
                  source_title="Test-only authority schedule", table_page="Fixture 1", url="https://example.test/study",
                  annual=inputs)
    return Scheme.model_validate(fields | overrides)


# Opening year: (100 existing + 20 / 2 new) * 0.1 = 11 benefit hours.
# Capital is at t=0. Resource costs, funding transfers and the denominator
# differ by country even when the same physical project is appraised.
@pytest.mark.parametrize("country,benefits,costs,bcr", [
    ("england", (11 * 15.5126 + 10) / 1.035, 12 + 40 / 1.035,
     (11 * 15.5126 + 10) / (12 * 1.035 + 40)),
    ("ireland", (11 * 8.90 + 10) / 1.04, 13 + 52 / 1.04,
     (11 * 8.90 + 10) / (13 * 1.04 + 52)),
    ("netherlands", (11 * 7.62 + 10) / 1.028, 10 + 60 / 1.028,
     (11 * 7.62 + 10) / (10 * 1.028 + 60)),
    ("france", (11 * 10.9 + 10) / 1.034, 12 + 68 / 1.034,
     1 + (11 * 10.9 + 10 - 12 * 1.034 - 68) / (10 * 1.034 + 40)),
])
def test_hand_appraised_year(country, benefits, costs, bcr):
    r = appraise(country, "ps1", study(country))
    assert (r["pv_benefits"], r["pv_costs"], r["npv"], r["bcr"]) == pytest.approx(
        (benefits, costs, benefits - costs, bcr))
    assert r["vfm_band"] == ("High" if country == "england" else None)
    assert r["wider_impact_pv"] is None
    assert set(r["sensitivity"]) == set(CASES)
    json.dumps(r, allow_nan=False)


@pytest.mark.parametrize("country", PRICE_YEAR)
def test_all_parameters_have_complete_citations(country):
    for name, record in parameters(country).items():
        assert record.url.startswith("https://") and record.url.split("/")[2], name
        assert record.table_page and record.unit and record.price_base and record.source_title, name


@pytest.mark.parametrize("year,market,factor", [
    (2010, (138.74, 277.49, 416.23), (116.59, 233.18, 349.77)),
    (2023, (169.45, 338.90, 508.35), (142.40, 284.79, 427.19)),
    (2050, (254.27, 508.53, 762.80), (213.67, 427.34, 641.01)),
    (2075, (368.93, 737.85, 1106.78), (310.02, 620.05, 930.07)),
    (2100, (535.29, 1070.59, 1605.88), (449.83, 899.65, 1349.48)),
])
def test_england_tag_carbon_accounts(year, market, factor):
    profile = parameters("england")
    years = {str(y) for y in range(2010, 2101)}
    assert profile["carbon"].value.keys() == profile["carbon_factor_cost"].value.keys() == years
    assert profile["carbon_factor_cost"].value[str(year)] == dict(zip(CASES, factor, strict=True))
    scheme = study("england", opening_year=year, annual={"net_tonnes_saved": 1})
    cases = appraise("england", "ps1", scheme)["sensitivity"]
    assert tuple(cases[case]["carbon_benefit"] for case in CASES) == market


@pytest.mark.parametrize("year", [2009, 2101])
def test_england_carbon_outside_tag_table(year):
    scheme = study("england", opening_year=year, annual={"net_tonnes_saved": 1})
    for result in appraise("england", "ps1", scheme)["sensitivity"].values():
        assert result["carbon_benefit"] is result["pv_benefits"] is result["bcr"] is None
        assert any(str(year) in note and "TAG A3.4.1" in note for note in result["qualifications"])


@pytest.mark.parametrize("country,adjusted,note,indicative", [
    ("ireland", False, "TAF requires scheme-specific contingency; none available", True),
    ("ireland", True, "TAF scheme-specific contingency included", False),
    ("france", False, "marge pour aléas", False),
    ("netherlands", False, "expected capital costs with implicit risk margins removed", False),
])
def test_capital_risk_treatment(country, adjusted, note, indicative):
    scheme = study(country, capital_risk_adjusted=adjusted)
    appraisal = appraise(country, "ps1", scheme)
    assert appraisal["parameter_sources"]["capital_ob"]["value"] == 0
    for result in (appraisal, *appraisal["sensitivity"].values()):
        assert any(note in qualification for qualification in result["qualifications"])
        assert result["indicative"] is indicative


def test_missing_capital_uplift_is_an_error(monkeypatch):
    monkeypatch.delitem(parameters("ireland"), "capital_ob")
    with pytest.raises(KeyError, match="capital_ob"):
        appraise("ireland", "ps1", study("ireland"))


@pytest.mark.parametrize("country", PRICE_YEAR)
@pytest.mark.parametrize("section,scenario", SCENARIOS.items())
def test_each_section_calls_its_own_country_scenario(country, section, scenario):
    r = build_economic_stats(section, None, "Selected", country=country, scheme=study(country, scenario))
    assert r["country"] == country and r["scenario_id"] == scenario
    assert r["bcr"] is not None
    with pytest.raises(ValueError, match="mismatch"):
        build_economic_stats(section, None, "Selected", country=country,
                             scheme=study(country, "ps2" if scenario == "ps1" else "ps1"))


@pytest.mark.parametrize("country,annual,delta", [
    ("england", dict(gjt_before_minutes=50, gjt_after_minutes=40), 100 * (.8 ** -.58 - 1)),
    ("ireland", dict(frequency_before=2, frequency_after=3), 20),
    ("netherlands", dict(frequency_before=10, frequency_after=11), 1.8),
    ("france", dict(service_km_before=1000, service_km_after=1100), 3.8),
])
def test_demand_equations(country, annual, delta):
    r = appraise(country, "ps1", study(country, annual=annual | {"intervention_passengers": None}))
    assert r["additional_trips"] == pytest.approx(delta)
    if country != "england":
        assert r["indicative"]
    if country == "france":
        assert r["sensitivity"]["high"]["additional_trips"] == pytest.approx(7.4)


def test_partial_evidence_and_zero_are_distinct():
    s = study("ireland", annual={"net_tonnes_saved": None})
    r = appraise("ireland", "ps1", s)
    assert r["time_benefit"] == pytest.approx(97.9)
    assert r["pv_costs"] is not None and r["pv_benefits"] is None
    assert r["bcr"] is None and r["unavailable"]["carbon_benefit"]
    r = appraise("ireland", "ps1", study("ireland", annual={"time_saved_hours": 0, "net_other_external_benefits": 0}))
    assert r["pv_benefits"] == r["bcr"] == 0


def test_ireland_rebases_operating_cost_and_revenue_to_2016():
    s = study("ireland", annual={"local_operating_cost": None, "additional_vehicle_km": 100,
                                 "local_fare_per_trip": None})
    r = appraise("ireland", "ps1", s)
    assert r["operating_cost"] == pytest.approx(100 * 737.6 / 126.9 * 100.3 / 121.9)
    assert r["fare_revenue"] == pytest.approx(20 * 289 / 238.9 * 100.3 / 121.9)


def test_rural_discount_and_annual_growth():
    s = study("france", "ps3", years=2)
    r = appraise("france", "ps3", s)
    assert r["pv_benefits"] == pytest.approx((119.9 + 10) / 1.036 + (119.9 * 1.012 ** .7 + 10) / 1.036 ** 2)


@pytest.mark.parametrize("country,boundary,first,second", [
    ("england", 30, .035, .03), ("netherlands", 35, .028, .018),
])
def test_discount_bands_compound_across_boundary(country, boundary, first, second):
    s = study(country, years=boundary + 1, annual={"time_saved_hours": 0, "real_wage_growth": 0})
    r = appraise(country, "ps1", s)
    expected = 10 * (1 - (1 + first) ** -boundary) / first + 10 / ((1 + first) ** boundary * (1 + second))
    assert r["pv_benefits"] == pytest.approx(expected)


def test_missing_forecast_year_does_not_repeat_preceding_year():
    s = study("england", years=2)
    s = s.model_copy(update={"annual": None, "forecasts": {s.opening_year: s.annual}})
    r = appraise("england", "ps1", s)
    assert r["time_benefit"] is not None and r["npv"] is None


def test_positive_population_and_legacy_pvs_cannot_substitute_for_evidence():
    df = pd.DataFrame({"population": [1000], "annual_time_benefit": [1234.], "pv_benefits": [100.],
                       "pv_costs": [20.], "appraisal_source": ["arbitrary"], "appraisal_years": [60]})
    assert build_economic_stats("j1_economic_value", df, "North East")["annual_benefit"] is None
    assert build_economic_stats("j2_bcr", df, "North East")["bcr"] is None


@pytest.mark.parametrize("country", PRICE_YEAR)
@pytest.mark.parametrize("section,metric,reason_text", [
    ("j1_economic_value", "time_benefit", "Needs passenger demand"),
    ("j2_bcr", "bcr", "Requires complete scheme benefits"),
])
def test_null_appraisal_replaces_population_exhibit(country, section, metric, reason_text):
    stats = {sid: {"scenario": {}} for sid in SCENARIOS}
    stats.update(j1_economic_value={}, j2_bcr={})
    charts = {section: {"type": "horizontal_bar", "title": "Population beyond 400 m",
                        "data": [{"label": "People beyond 400 m", "value": 1000}]}}
    narratives = {}

    apply_country_appraisals(country, "all", "all", "bus", "Selected", {}, stats,
                             narratives, charts, {sid: sid for sid in SCENARIOS})

    assert stats[section][metric] is None
    assert stats[section]["insufficient_data"] is True
    reason = stats[section]["unavailable"][metric]
    assert reason_text in reason and stats[section]["reason"] == reason
    assert charts[section]["empty_reason"] == f"Appraisal unavailable: {reason}"
    assert not charts[section].get("data")
    assert "400 m" not in str(charts[section])
    assert reason in narratives[section]


def test_bcr_unavailable_when_scheme_only_supports_time_benefit():
    scheme = study("ireland", annual={"net_tonnes_saved": None})
    stats = build_economic_stats("j2_bcr", None, "Ireland", country="ireland", scheme=scheme)
    assert stats["time_benefit"] == pytest.approx(97.9)
    assert stats["bcr"] is None and stats["insufficient_data"] is True
    assert stats["reason"] == stats["unavailable"]["bcr"]


def test_scheme_input_and_country_scope(tmp_path):
    scheme = study("ireland")
    folder = tmp_path / "ireland"
    folder.mkdir()
    path = folder / "bus_appraisals.yaml"
    path.write_text(yaml.safe_dump([scheme.model_dump()]))
    lookup = load_schemes(tmp_path, "ireland")
    for region, applicable in [("all", True), ("dublin", False)]:
        st = {sid: {"scenario": {"population_affected": 10}} for sid in SCENARIOS}
        st.update(j1_economic_value={}, j2_bcr={})
        narratives, charts = {}, {}
        apply_country_appraisals("ireland", region, "all", "bus", region, {"bus_appraisals": lookup}, st,
                                 narratives, charts, {k: k for k in SCENARIOS})
        assert (st["j1_economic_value"]["annual_benefit"] is not None) == applicable
        assert (st["ps1_freq_restoration"]["scenario"]["bcr"] is not None) == applicable
        assert st["ps2_evening_extension"]["scenario"]["bcr"] is None
        assert "None" not in narratives["j1_economic_value"]
        if applicable:
            assert "EUR" in narratives["j1_economic_value"] and scheme.url in narratives["j2_bcr"]
    path.write_text(yaml.safe_dump([scheme.model_dump()] * 2))
    with pytest.raises(ValueError, match="duplicate"):
        load_schemes(tmp_path, "ireland")
    with pytest.raises(ValidationError):
        Scheme.model_validate(scheme.model_dump() | {"url": ""})
    with pytest.raises(ValidationError):
        AnnualInputs(time_saved_hours=float("nan"))


@pytest.mark.parametrize(
    "scenario,quantity,cost",
    [
        ("ps1", {"additional_vehicle_km": 1}, 4.3316),  # £3.64 × 1.19
        ("ps2", {}, 3.0821),  # £2.59 × 1.19 for one additional boarding
    ],
)
def test_bus04_provider_account_in_2025_26_prices(
    scenario: str, quantity: dict[str, int], cost: float
) -> None:
    scheme = study(
        "england",
        scenario,
        price_year="2025/26",
        england_cost_area="outside_london",
        annual=quantity
        | {
            "local_operating_cost": None,
            "local_fare_per_trip": None,
            "intervention_passengers": 101,
        },
    )
    result = appraise("england", scenario, scheme)
    assert result["price_year"] == "2025/26"
    assert result["operating_cost"] == pytest.approx(cost)
    # Provider receipts in BUS04bii and BUS05aii use the same unit as provider costs.
    assert result["fare_revenue"] == pytest.approx(1.88 * 3506 / 6716 * 1.19)


@pytest.mark.parametrize("country", PRICE_YEAR)
def test_missing_public_funds_parameter_is_an_error(
    country: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(parameters(country), "mcpf", raising=False)
    with pytest.raises(KeyError, match="mcpf"):
        appraise(country, "ps1", study(country))


def test_random_arrivals_needs_a_cited_wait_weight_only_when_inferring_time() -> None:
    annual = dict(
        random_arrivals=True, frequency_before=2, frequency_after=4, time_saved_hours=None
    )
    result = appraise("ireland", "ps1", study("ireland", annual=annual))
    for case in result["sensitivity"].values():
        assert case["hours_saved_per_trip"] is case["time_benefit"] is case["bcr"] is None
        assert "wait weight" in case["unavailable"]["time_benefit"]
        assert case["pv_costs"] is not None
    for inputs in ({"time_saved_hours": 0}, {"gjt_before_minutes": 60, "gjt_after_minutes": 60}):
        result = appraise("ireland", "ps1", study("ireland", annual=annual | inputs))
        assert result["time_benefit"] == 0
        assert "time_benefit" not in result["unavailable"]


def test_missing_later_wait_weight_explains_lifetime_result() -> None:
    scheme = study("ireland", years=2)
    later = scheme.annual.model_copy(
        update={
            "time_saved_hours": None,
            "random_arrivals": True,
            "frequency_before": 2,
            "frequency_after": 4,
        }
    )
    scheme = scheme.model_copy(update={"forecasts": {scheme.opening_year + 1: later}})
    result = appraise("ireland", "ps1", scheme)
    assert result["time_benefit"] == pytest.approx(97.9)
    assert "time_benefit" not in result["unavailable"]
    assert result["bcr"] is None and "wait weight" in result["reason"]


@pytest.mark.parametrize(
    "opening,years,first_price", [(2061, 37, 308 * 1.028), (2065, 1, 308 * 1.028**5)]
)
def test_wlo_project_start_after_table_horizon(
    opening: int, years: int, first_price: float
) -> None:
    # WLO table 2.1: 2060 Hoog/Snel is €308/t at 2021 prices. Initial capital
    # occurs in opening-1. Growth and discounting step together at period 36.
    scheme = study(
        "netherlands",
        opening_year=opening,
        price_year=2021,
        years=years,
        wlo="hoog_snel",
        annual={
            "real_wage_growth": 0,
            "net_tonnes_saved": 1,
            "time_saved_hours": 0,
            "net_other_external_benefits": 0,
            "carbon_market_price_factor": 1.2,
        },
    )
    result = appraise("netherlands", "ps1", scheme)
    assert result["carbon_benefit"] == pytest.approx(first_price * 1.2)
    assert result["pv_benefits"] == pytest.approx(years * first_price * 1.2 / 1.028)


@pytest.mark.parametrize("capital", [0, None])
def test_wlo_first_project_impact_distinguishes_zero_and_unknown_capital(
    capital: int | None,
) -> None:
    scheme = study(
        "netherlands",
        opening_year=2061,
        price_year=2021,
        years=36,
        capital_cost=capital,
        wlo="hoog_snel",
        annual={
            "real_wage_growth": 0,
            "net_tonnes_saved": 1,
            "time_saved_hours": 0,
            "net_other_external_benefits": 0,
            "carbon_market_price_factor": 1,
        },
    )
    result = appraise("netherlands", "ps1", scheme)
    assert result["carbon_benefit"] == pytest.approx(308 * 1.028)
    if capital is None:
        # In 2096, the rate depends on whether there was a cost in 2060.
        assert result["pv_benefits"] is None
        assert "first project cost or benefit" in result["unavailable"]["pv_benefits"]
    else:
        assert result["pv_benefits"] == pytest.approx(36 * 308)


def test_french_residual_is_valued_at_the_terminal_date() -> None:
    scheme = study("france", years=2, residual_value=30)
    result = appraise("france", "ps1", scheme)
    # France Stratégie, complément F, eq. (2). Funding costs are distinct from salvage.
    assert result["pv_costs"] == pytest.approx(12 + 68 / 1.034 + (68 - 30) / 1.034**2)
    assert result["pv_net_public_expenditure"] == pytest.approx(10 + 40 / 1.034 + 40 / 1.034**2)
    source = result["parameter_sources"]["capital_ob"]
    assert source["value"] == 0 and "France Stratégie" in source["source_title"]
    assert "165–166" in source["table_page"]


@pytest.mark.parametrize(
    "country,discount,vot,growth",
    [
        ("england", 1.035, 15.5126, 1.015),
        ("france", 1.034, 10.9, 1.012**0.7),
    ],
)
def test_trl593_short_and_long_run_demand_in_lifetime_benefits(
    country: str, discount: float, vot: float, growth: float
) -> None:
    scheme = study(
        country,
        years=11,
        annual={
            "intervention_passengers": None,
            "service_km_before": 100,
            "service_km_after": 110,
            "net_other_external_benefits": 0,
        },
    )
    cases = appraise(country, "ps1", scheme)["sensitivity"]
    for case, short, long in [("low", 0.10, 0.22), ("central", 0.38, 0.66), ("high", 0.74, 1.04)]:
        result = cases[case]
        assert result["additional_trips"] == pytest.approx(10 * short)
        assert result["pv_benefits"] == pytest.approx(
            sum(
                (100 + 5 * (short if t < 10 else long))
                * 0.1
                * vot
                * growth ** (t - 1)
                / discount**t
                for t in range(1, 12)
            )
        )
        if country == "france":
            assert result["indicative"]
            assert any("UK TRL593" in note for note in result["qualifications"])
