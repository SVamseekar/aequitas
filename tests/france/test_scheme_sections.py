"""France scheme inputs reach the published section payloads."""

import json
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import make_feed, mock_pack_demographics, write_census, write_pinned_grid

from aequitas.analytics import france_prices
from aequitas.analytics.appraisal import AnnualInputs, Scheme, appraise, parameters
from aequitas.analytics.france_prices import carbon_unit_price
from aequitas.core.config import PipelineConfig
from aequitas.france import demographics, pipeline, reach, sections
from aequitas.france.feed_selection import select_nap_feeds
from aequitas.france.schemes import (
    SCHEME_METADATA,
    appraisal_method_sha256,
    load_france_scheme_data,
    scheme_service_sha256,
    section_rows,
)


def _write_scheme_parquet(rows: pd.DataFrame, path: Path, metadata: dict | None = None) -> None:
    table = pa.Table.from_pandas(rows)
    if metadata is None:
        metadata = {"appraisal_method_sha256": appraisal_method_sha256()}
    table = table.replace_schema_metadata({SCHEME_METADATA: json.dumps(metadata).encode()})
    pq.write_table(table, path)


@pytest.fixture
def areas() -> pd.DataFrame:
    return pd.DataFrame({
        "iris_code": ["350010001", "350010002", "350010003"],
        "com": ["35001"] * 3,
        "region": ["bretagne"] * 3,
        "urban_rural": ["urban"] * 3,
        "population": [100, 200, 300],
        "lat": [48.0, 48.1, 48.2],
        "lon": [-1.0, -1.1, -1.2],
        "trips_per_capita": [0.1, 0.2, 0.3],
        "fedi_decile": [1, 2, 3],
        "within_400m": [True, True, True],
        "headway_min": [30.0, 10.0, 10.0],
        "scheduled_km": [100.0, 25.0, 25.0],
        "baseline_boardings": [200.0, 100.0, 100.0],
        "aom_id": ["123"] * 3,
        "aom_name": ["Fixture AOM"] * 3,
        "aom_outturn": [[{"aom_id": "123", "source_file": "fixture.pdf"}]] * 3,
    })


def _stats(areas: pd.DataFrame, extras: dict) -> dict[str, dict]:
    rows = sections.precompute_france(areas, extras)
    return {row["section_id"]: row["stats"] for row in rows
            if row["region"] == "all" and row["urban_rural"] == "all"}


def _tax_study(year: int, **inputs: object) -> Scheme:
    return Scheme(
        country="france", scenario="ps1", region="all", urban_rural="all",
        opening_year=year, price_year=2022, capital_cost=100, residual_value=0,
        public_contract=True, externalities_assessed_locally=True,
        source_title="Fixture appraisal", url="https://example.test/study", table_page="Table 1",
        annual=AnnualInputs.model_validate({
            "baseline_passengers": 100, "intervention_passengers": 120, "time_saved_hours": 0.1,
            "local_fare_per_trip": 1, "local_operating_cost": 50, "net_tonnes_saved": 2,
            "net_other_external_benefits": 0,
            "fr_fuel_quantities_saved": [], "fr_general_vat_base_change_ht": 0,
            "fr_pt_vat_base_change_ht": 0, "fr_electricity_fixed_base_change_ht": 0,
            "fr_electricity_usage_base_change_ht": 0, "fr_household_transport_spend_change_ttc": 0,
            "fr_other_tax_receipts_change": 0, **inputs,
        }),
    )


@pytest.mark.parametrize(("asset", "years"), [(None, 15), ("electric_new", 20)])
def test_evaluation_date_fuel_tax_completes_lifetime_appraisal(
    areas: pd.DataFrame, asset: str | None, years: int,
) -> None:
    scheme = _tax_study(
        2030, fr_fuel_tax_basis="ams",
        fr_fuel_quantities_saved=[{
            "fuel": "petrol", "quantity_saved": 10, "pre_duty_price_per_unit": 0.8,
        }],
    ).model_copy(update={"fr_asset_type": asset, "fr_fuel_tax_evaluation_year": 2018})
    result = appraise("france", "ps1", scheme)
    assert result["appraisal_years"] == years
    anchor = 10 * (1.02 + 0.39) * 1.1201
    # DGITM V.8 pp. 1, 15. Apply VAT to the evaluation price including duty.
    constant = 10 * (0.6829 + 0.20 * (0.8 + 0.6829)) * 112.01 / 103.09
    tax_pv = anchor / 1.034 + sum(constant / 1.034 ** t for t in range(2, years + 1))
    assert result["public_tax_loss"] == pytest.approx(anchor)
    for case in result["sensitivity"].values():
        for field in ("pv_costs", "pv_net_public_expenditure", "npv", "bcr"):
            assert case[field] is not None
            assert field not in case["unavailable"]
        assert case["pv_net_public_expenditure"] == pytest.approx(
            100 + sum(30 / 1.034 ** t for t in range(1, years + 1)) + tax_pv,
        )
    stats = _stats(areas, {"bus_appraisals": {("all", "all", "bus", "ps1"): scheme}})
    assert stats["j2_bcr"]["bcr"] == result["bcr"]
    assert stats["ps5_scenario_comparison"]["rows"][0]["appraisal"]["bcr"] == result["bcr"]


def test_fuel_tax_still_requires_evaluation_evidence_between_unequal_anchors() -> None:
    scheme = _tax_study(
        2030, fr_fuel_tax_basis="ams",
        fr_fuel_quantities_saved=[{"fuel": "petrol", "quantity_saved": 10}],
    )
    result = appraise("france", "ps1", scheme)
    assert result["public_tax_loss"] is not None  # 2030 anchor.
    assert result["bcr"] is None
    assert "fiscal evaluation year for petrol in 2031" in result["unavailable"]["bcr"]
    with_year = scheme.model_copy(update={"fr_fuel_tax_evaluation_year": 2018})
    result = appraise("france", "ps1", with_year)
    assert result["bcr"] is None
    assert "2031 pre-duty petrol price in 2018 euros for VAT" in result["unavailable"]["bcr"]


@pytest.mark.parametrize("duty", [None, 0.65])
def test_fuel_tax_needs_duty_evidence_for_evaluation_year(duty: float | None) -> None:
    scheme = _tax_study(
        2031, fr_fuel_tax_basis="ams",
        fr_fuel_quantities_saved=[{
            "fuel": "petrol", "quantity_saved": 10, "pre_duty_price_per_unit": 0.8,
            "evaluation_duty_per_unit": duty,
        }],
    ).model_copy(update={"fr_fuel_tax_evaluation_year": 2020})
    result = appraise("france", "ps1", scheme)
    if duty is None:
        assert result["public_tax_loss"] is None
        reason = result["unavailable"]["public_tax_loss"]
        assert "statutory petrol duty for the tax zone in 2020" in reason
    else:
        index_2020 = parameters("france")["indices"].value["2020"]
        before_rebase = 10 * (0.65 + (0.8 + 0.65) * 0.2)
        assert result["public_tax_loss"] == pytest.approx(before_rebase * 112.01 / index_2020)


@pytest.mark.parametrize(
    ("year", "fixed", "reduced", "expected"),
    [(2024, 100, None, -11.5), (2025, 100, None, None), (2025, 100, 40, -20.2),
     (2025, 100, 0, -26.), (2026, 100, None, -26.), (2025, 0, None, None),
     (2025, 0, -100, -20.5), (2025, 0, 100, 8.5), (2025, 0, 0, -6.)],
)
def test_electricity_vat_by_subscription_period(
    year: int, fixed: float, reduced: float | None, expected: float | None,
) -> None:
    scheme = _tax_study(
        year, fr_electricity_fixed_base_change_ht=fixed, fr_electricity_usage_base_change_ht=30,
        fr_electricity_fixed_reduced_base_change_ht=reduced,
    )
    result = appraise("france", "ps1", scheme)
    if expected is None:
        assert result["public_tax_loss"] is None
        reason = result["unavailable"]["public_tax_loss"]
        assert "5.5% and 20%" in reason
        assert "01 August 2025" in reason
        assert result["bcr"] is None
    else:
        assert result["public_tax_loss"] == pytest.approx(expected)


def test_quinet_2025_plateau(areas: pd.DataFrame) -> None:
    profile = parameters("france")
    plateau = 771.3 * 112.01 / 117.47  # CS ESE avis 2025-2, p. 1, €2023.
    assert carbon_unit_price(2059, profile) == pytest.approx(256 * 1.032 ** 34 * 112.01 / 117.47)
    for year in (2060, 2061, 2070):
        assert carbon_unit_price(year, profile) == pytest.approx(plateau)
    stats = sections.build_j3_stats(areas, sections.PolicyParameters(), scheme=_tax_study(2070))
    assert stats["carbon_price"] == pytest.approx(plateau)


def test_2016_cpi_matches_insee_ensemble_series() -> None:
    indices = parameters("france")["indices"]
    assert "https://www.insee.fr/fr/statistiques/3307808" in indices.table_page
    assert indices.value["2016"] == 100.18  # INSEE, tableau 1, Ensemble, IPC 2015=100.


def test_unreviewed_j3_values_both_carbon_cases_in_screen_year(areas: pd.DataFrame) -> None:
    screen = {
        "value": 2, "annual_carbon_benefit_eur": 600, "opening_year": 2030,
        "price_year": 2022, "reason": None, "unavailable": {},
    }
    extras = {"scheme_screens": {("all", "all", "bus", "j3"): screen}}
    stats, _, _ = sections._carbon_exhibit(areas, "all", "all", "bus", "France", extras)
    alternative = stats["carbon_sensitivity"]["quinet_2019"]
    assert stats["carbon_valuation_year"] == alternative["carbon_valuation_year"] == 2030
    assert stats["price_year"] == alternative["price_year"] == 2022
    assert stats["co2_value_k"] == 0.6
    assert stats["carbon_price"] == 300
    assert alternative["co2_value_k"] == pytest.approx(2 * 246 * 1.1201 / 1000)


def test_j3_exhibit_omits_internal_screen_observation(areas: pd.DataFrame) -> None:
    screen = {
        "reason": "No scoped demand.",
        "unavailable": {},
        "hypothetical_modal_transfer_percent_low": 2.4,
        "hypothetical_modal_transfer_percent_high": 3.8,
        "hypothetical_modal_transfer_note": "The TCSP 393 study does not identify the prior mode.",
        "car_diversion_sources": [
            {"source_title": "IGEDD Bilan LOTI Métro 8 and TCSP 393"},
            {"source_title": "ADEME Base Carbone"},
        ],
    }
    extras = {"scheme_screens": {("all", "all", "bus", "j3"): screen}}
    stats, chart, narrative = sections._carbon_exhibit(areas, "all", "all", "bus", "France", extras)
    exhibit = json.dumps((stats, chart, narrative))
    assert "hypothetical_modal_transfer" not in exhibit
    assert "TCSP 393" not in exhibit
    assert stats["scheme_screen"]["car_diversion_sources"] == [
        {"source_title": "ADEME Base Carbone"},
    ]


@pytest.mark.parametrize("tonnes", [None, 0., 2.])
def test_unreviewed_j3_computes_central_quinet_price_for_2027(
    areas: pd.DataFrame, tonnes: float | None,
) -> None:
    screen = {
        "value": tonnes, "annual_carbon_benefit_eur": None, "carbon_price": None,
        "opening_year": 2027, "price_year": 2022, "reason": None, "unavailable": {},
    }
    extras = {"scheme_screens": {("all", "all", "bus", "j3"): screen}}
    stats, _, _ = sections._carbon_exhibit(areas, "all", "all", "bus", "France", extras)
    central = 256 * 1.032 ** 2 * 112.01 / 117.47
    assert stats["carbon_price"] == pytest.approx(central)
    assert "carbon_price" not in stats["unavailable"]
    if tonnes is None:
        assert stats["co2_value_k"] is None and stats["unavailable"]["co2_value_k"]
    else:
        assert stats["co2_value_k"] == pytest.approx(tonnes * central / 1000)
        assert "co2_value_k" not in stats["unavailable"]


def test_unreviewed_j3_values_quinet_2019_without_central_benefit(areas: pd.DataFrame) -> None:
    reason = "The central carbon trajectory starts in 2025."
    screen = {
        "value": 2, "annual_carbon_benefit_eur": None, "opening_year": 2024,
        "price_year": 2022, "reason": None, "unavailable": {"annual_carbon_benefit_eur": reason},
    }
    extras = {"scheme_screens": {("all", "all", "bus", "j3"): screen}}
    stats, _, _ = sections._carbon_exhibit(areas, "all", "all", "bus", "France", extras)
    alternative = stats["carbon_sensitivity"]["quinet_2019"]
    assert stats["co2_value_k"] is None
    assert stats["unavailable"]["co2_value_k"] == reason
    assert stats["carbon_price"] is None and stats["unavailable"]["carbon_price"]
    assert alternative["carbon_valuation_year"] == 2024
    assert alternative["price_year"] == 2022
    assert round(alternative["co2_value_k"] * 1000, 2) == 334.91
    assert not alternative["unavailable"]


@pytest.mark.parametrize(("bus_km", "has_factor"), [(250, False), (250, True), (0, False)])
def test_reviewed_j3_screen_keeps_vehicle_activity_and_valuation(
    areas: pd.DataFrame, bus_km: int, has_factor: bool,
) -> None:
    factor = {
        "kg_co2e_per_vehicle_km": 0.4 * 3.10,
        "source_title": "Fixture fleet consumption and ADEME Base Carbone",
        "url": "https://data.ademe.fr/datasets/base-carboner", "table_page": "ADEME B7 ID 43013",
    }
    study = _tax_study(
        2027, net_tonnes_saved=None, removed_car_km=1000,
        service_km_before=500, service_km_after=500 + bus_km, added_bus_passenger_km=10_000,
        fr_bus_emission_factor=factor if has_factor else None,
    )
    studies = {("all", "all", "bus", "ps1"): study}
    row = next(
        row for row in section_rows(areas, 2030, studies)
        if (row["region"], row["urban_rural"], row["section_id"]) == ("all", "all", "j3")
    )
    screen = {**json.loads(row["stats_json"]), **{key: row[key] for key in (
        "value", "opening_year", "price_year", "reason",
    )}}
    stats, _, _ = sections._carbon_exhibit(areas, "all", "all", "bus", "France", {
        "bus_appraisals": studies, "scheme_screens": {("all", "all", "bus", "j3"): screen},
    })
    assert screen["opening_year"] == stats["carbon_valuation_year"] == 2027
    assert screen["carbon_price"] == stats["carbon_price"] == pytest.approx(
        256 * 1.032 ** 2 * 112.01 / 117.47
    )
    assert screen["incremental_bus_vehicle_km"] == stats["incremental_bus_vehicle_km"] == bus_km
    assert stats["factors_kg_per_vehicle_km"]["car"] == pytest.approx(0.0532 + 0.161)
    assert any(item.get("url", "").endswith("IV.6.pdf#page=2") for item in stats["provenance"])
    if has_factor:
        assert screen["incremental_bus_factor"] == factor
    if has_factor or bus_km == 0:
        gross = bus_km * factor["kg_co2e_per_vehicle_km"] / 1000
        assert screen["gross_bus_tonnes"] == stats["incremental_bus_co2_tonnes"]
        assert screen["gross_bus_tonnes"] == pytest.approx(gross)
        assert screen["value"] == stats["co2_saving_tonnes"] == pytest.approx(.2142 - gross)
        assert screen["annual_carbon_benefit_eur"] == pytest.approx(stats["co2_value_k"] * 1000)
        assert "gross_bus_tonnes" not in screen["unavailable"]
        assert "incremental_bus_co2_tonnes" not in stats["unavailable"]
    else:
        for field in ("value", "gross_bus_tonnes", "annual_carbon_benefit_eur"):
            assert screen[field] is None
            assert "cited emissions factor" in screen["unavailable"][field]


@pytest.mark.parametrize("embedded", [False, True])
def test_unsupported_reviewed_price_year_preserves_physical_evidence(
    tmp_path: Path, areas: pd.DataFrame, embedded: bool,
) -> None:
    folder = tmp_path / "france"
    folder.mkdir()
    original = _tax_study(2027, carbon_price=300, additional_vehicle_km=250).model_copy(
        update={"price_year": 2010},
    )
    key = ("all", "all", "bus", "ps1")
    records = section_rows(areas, 2027, {key: original})
    j3_row = next(row for row in records if (
        row["region"], row["urban_rural"], row["mode"], row["section_id"],
    ) == ("all", "all", "bus", "j3"))
    screen = json.loads(j3_row["stats_json"])
    assert j3_row["value"] == 2
    for field in ("carbon_price", "annual_carbon_benefit_eur", "net_carbon_value_low_eur"):
        assert screen[field] is None and "INSEE CPI" in screen["unavailable"][field]

    rows = pd.DataFrame(records).assign(record_type="section")
    if embedded:
        inputs = pd.DataFrame([{
            "region": "all", "urban_rural": "all", "mode": "bus", "section_id": "ps1",
            "record_type": "appraisal_input", "stats_json": original.model_dump_json(),
        }])
        rows = pd.concat([rows, inputs], ignore_index=True)
    else:
        # JSON is valid YAML and preserves the exact same review when loaded from the sidecar.
        (folder / "bus_appraisals.yaml").write_text(f"[{original.model_dump_json()}]")
    _write_scheme_parquet(rows, folder / "schemes.parquet")
    data = load_france_scheme_data(tmp_path)
    reviewed = data["bus_appraisals"][key]
    assert reviewed.price_year == 2022 and reviewed.capital_cost is None
    assert "2010" in reviewed.fr_unavailable_money["capital_cost"]
    assert reviewed.annual.additional_vehicle_km == 250
    assert reviewed.annual.net_tonnes_saved == 2 and reviewed.annual.carbon_price is None
    assert "2010" in reviewed.annual.fr_unavailable_money["carbon_price"]
    stats = _stats(areas, data)
    j1, j3 = stats["j1_economic_value"], stats["j3_carbon"]
    assert j1["annual_benefit"] > 0 and j1["n_trips"] == 20
    assert j3["co2_saving_tonnes"] == 2 and j3["incremental_bus_vehicle_km"] == 250
    assert j3["carbon_price"] is j3["co2_value_k"] is None
    assert "2010" in j3["unavailable"]["co2_value_k"]
    assert j3["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] > 0


@pytest.mark.parametrize("tonnes", [None, 0., 2.])
def test_partial_reviewed_j3_uses_study_valuation_year(
    areas: pd.DataFrame, tonnes: float | None,
) -> None:
    screen = {
        "value": 10., "annual_carbon_benefit_eur": 3000., "opening_year": 2030,
        "carbon_price": 300., "price_year": 2022, "reason": None, "unavailable": {},
    }
    scheme = _tax_study(2040, net_tonnes_saved=tonnes)
    stats, _, _ = sections._carbon_exhibit(areas, "all", "all", "bus", "France", {
        "bus_appraisals": {("all", "all", "bus", "ps1"): scheme},
        "scheme_screens": {("all", "all", "bus", "j3"): screen},
    })
    alternative = stats["carbon_sensitivity"]["quinet_2019"]
    assert stats["scheme_screen"]["opening_year"] == 2030
    assert stats["carbon_valuation_year"] == alternative["carbon_valuation_year"] == 2040
    assert stats["price_year"] == alternative["price_year"] == 2022
    central = 256 * 1.032 ** 15 * 112.01 / 117.47
    assert stats["carbon_price"] == pytest.approx(central)
    assert alternative["carbon_price"] == pytest.approx(491 * 1.1201)
    assert stats["co2_saving_tonnes"] == tonnes
    if tonnes is None:
        reason = stats["unavailable"]["co2_saving_tonnes"]
        assert stats["co2_value_k"] is alternative["co2_value_k"] is None
        assert stats["unavailable"]["co2_value_k"] == reason
        assert alternative["unavailable"]["co2_value_k"] == reason
    else:
        assert stats["co2_value_k"] == pytest.approx(tonnes * central / 1000)
        assert alternative["co2_value_k"] == pytest.approx(tonnes * 491 * 1.1201 / 1000)


def test_reviewed_j3_can_value_quinet_2019_without_a_central_price(areas: pd.DataFrame) -> None:
    scheme = _tax_study(2040)
    stats, _, _ = sections._carbon_exhibit(areas, "all", "all", "bus", "France", {
        "bus_appraisals": {("all", "all", "bus", "ps1"): scheme},
        "carbon_parameters": sections.PolicyParameters(vac_eur_per_tco2e=None),
    })
    assert stats["co2_value_k"] is None
    assert stats["unavailable"]["co2_value_k"]
    alternative = stats["carbon_sensitivity"]["quinet_2019"]
    assert alternative["carbon_valuation_year"] == 2040
    assert alternative["co2_value_k"] == pytest.approx(2 * 491 * 1.1201 / 1000)


@pytest.mark.parametrize("local_carbon", [None, 400])
def test_france_money_decisions_reach_each_scheme_section(
    areas: pd.DataFrame, local_carbon: float | None,
) -> None:
    cpi_2015 = 112.01 / 100
    cpi_2016 = 112.01 / 100.18
    annual = AnnualInputs(
        baseline_passengers=1000, service_km_before=1000, service_km_after=1100,
        additional_vehicle_km=100, local_operating_cost=200, local_fare_per_trip=1,
        fr_time_changes={
            "in_vehicle": 0.1, "wait": 0.02, "walk": 0.03, "transfer": 0.04,
            "reliability": {"measure": "mean_delay", "hours_saved": 0.01},
        },
        removed_car_km=1000, net_tonnes_saved=2, external_real_value_factor=1,
        carbon_price=local_carbon,
        net_other_external_benefits=0,
        fr_noise_segments=[
            {"road": "communal", "density": "urban", "basis": "marginal",
             "capacity_share": 0.85, "urban_road": True, "vl_km_saved": 1000, "pl_km_saved": -100},
            {"road": "national_departmental", "density": "dense", "basis": "mean",
             "capacity_share": 0.5, "vl_km_saved": 1000, "pl_km_saved": 50},
            {"road": "motorway", "density": "interurban", "basis": "marginal",
             "capacity_share": 0.9, "vl_km_saved": 1000, "pl_km_saved": 50},
        ],
        fr_fuel_tax_basis="ams",
        fr_fuel_quantities_saved=[
            {"fuel": "petrol", "quantity_saved": 10},
            {"fuel": "electricity", "quantity_saved": -100},
            {"fuel": "professional_gnv", "quantity_saved": -2},
        ],
        fr_general_vat_base_change_ht=-20, fr_pt_vat_base_change_ht=30,
        fr_electricity_fixed_base_change_ht=10, fr_electricity_usage_base_change_ht=5,
        fr_household_transport_spend_change_ttc=60, fr_other_tax_receipts_change=1,
    )
    study = Scheme(
        country="france", scenario="ps1", region="all", urban_rural="all", opening_year=2030,
        price_year=2016, years=1, purpose_shares={"business": 0.25, "commute": 0.75},
        capital_cost=100, residual_value=0, public_contract=True, geography_class="urban",
        fr_tcu_network_size="intermediate", fr_tcu_tier="a", annual=annual,
        source_title="Fixture appraisal", url="https://example.test/study", table_page="Table 1",
    )
    studies = {
        ("all", "all", "bus", sid): study.model_copy(update={"scenario": sid})
        for sid in ("ps1", "ps2", "ps3", "ps4")
    }
    patterns = pd.DataFrame({
        "iris_code": areas["iris_code"], "feed": "fixture", "route_id": "r", "pattern": 1,
        "weekday_runs": 1, "boardable_stops": 1, "length_km": 4.0,
        "uses_route_parquet": True, "uses_stop_distances": False,
        "cost_mode": "bus", "network_type": "without_tcsp",
    })
    screens = {
        (row["region"], row["urban_rural"], row["mode"], row["section_id"]): {
            **json.loads(row["stats_json"]),
            **{key: row[key] for key in ("value", "unit", "reason", "price_year", "opening_year")},
        }
        for row in section_rows(areas, 2030, studies, boarding_patterns=patterns)
    }
    assert {row["price_year"] for row in screens.values()} == {2022}
    stats = _stats(areas, {"bus_appraisals": studies, "scheme_screens": screens})
    j1, j2, j3 = (stats[key] for key in ("j1_economic_value", "j2_bcr", "j3_carbon"))
    hours = 0.1 + 1.5 * 0.02 + 2 * 0.03 + 2 * 0.04 + 1.1 * 0.01
    vot = (0.25 * 18.6 + 0.75 * 10.6) * cpi_2015 * 1.012 ** (15 * 0.7)
    trips = 1000 * 0.1 * 0.38
    assert j1["annual_benefit"] == pytest.approx((1000 + trips / 2) * hours * vot)
    alternatives = j2["parameter_sensitivity"]
    assert alternatives["igedd_vot"]["vot"] == pytest.approx(10.9 * 1.012 ** (8 * 0.7))
    for bound, elasticity in (("low", 0.3), ("high", 0.7)):
        assert alternatives[f"cour_des_comptes_elasticity_{bound}"]["additional_trips"] == (
            pytest.approx(1000 * 0.1 * elasticity)
        )

    noise = (2.02 * 0.9 - 20.2 * 1.1 / 10 + 9.7 + 68.6 / 20 + 0.03 * 0.7 + 0.1 * 1.3 / 20)
    noise *= cpi_2015 * 1.015 ** 15
    assert j2["noise_benefit"] == pytest.approx(noise)
    duty_and_vat = (10 * (1.02 + 0.39) - 100 * (22.5 / 1000 + 0.03) - 2 * 0.06) * cpi_2015
    local_tax_loss = -(-20 * 0.2 + 30 * 0.1 + 10 * 0.2 + 5 * 0.2) + 60 * 0.137 / 1.137 - 1
    tax_loss = duty_and_vat + local_tax_loss * cpi_2016
    assert j2["public_tax_loss"] == pytest.approx(tax_loss)
    net_public = (200 - trips) * cpi_2016 + tax_loss
    assert j2["pv_net_public_expenditure"] == pytest.approx(100 * cpi_2016 + net_public / 1.034)
    assert j2["pv_costs"] == pytest.approx(
        120 * cpi_2016 + (200 * cpi_2016 + 0.2 * net_public) / 1.034
    )
    assert alternatives["dgitm_discount_non_systemic"]["pv_benefits"] == (
        pytest.approx(j2["pv_benefits"] * 1.034 / 1.04)
    )
    carbon = (
        2 * 256 * 1.032 ** 5 * 112.01 / 117.47 if local_carbon is None
        else 2 * local_carbon * cpi_2016
    )
    assert j2["carbon_benefit"] == pytest.approx(carbon)
    assert j3["co2_value_k"] == pytest.approx(carbon / 1000)
    assert alternatives["quinet_2019_carbon"]["carbon_benefit"] == pytest.approx(2 * 246 * cpi_2015)
    assert j3["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] == (
        pytest.approx(2 * 246 * cpi_2015 / 1000)
    )
    assert j3["scheme_screen"]["car_diversion_share"] is None
    assert "hypothetical_modal_transfer" not in json.dumps(j3)

    a7 = stats["a7_investment_gap"]
    assert a7["opex_low_eur"] == pytest.approx(60 * 2 * cpi_2015)
    assert a7["scheme_screen"]["cerema_growth_sensitivity"]["opex_low_eur"] == (
        pytest.approx(60 * 2 * cpi_2015 * 1.013 ** 15)
    )
    old, recent = a7["scheme_screen"]["tcu_cost_benchmarks"]
    assert old["eur_per_vehicle_km_by_tier"]["a"] == pytest.approx(4.52 * 112.01 / 104.23)
    assert recent["eur_per_vehicle_km_by_tier"]["a"] == pytest.approx(5.06415022176142)
    comparison = stats["ps5_scenario_comparison"]
    for section_id, row in zip(sections.SCENARIOS, comparison["rows"], strict=True):
        scenario = stats[section_id]["scenario"]
        assert scenario["price_year"] == row["price_year"] == 2022
        assert scenario["appraisal"]["operating_cost"] == pytest.approx(200 * cpi_2016)
        assert row["appraisal"]["public_tax_loss"] == pytest.approx(tax_loss)
        assert row["appraisal"]["carbon_benefit"] == pytest.approx(carbon)
        scenario_carbon = row["appraisal"]["parameter_sensitivity"]["quinet_2019_carbon"]
        assert scenario_carbon["carbon_benefit"] == pytest.approx(2 * 246 * cpi_2015)
    assert all(row["price_year"] == 2022 for row in (j1, j2, j3, a7, comparison))
    missing = j2["missing_inputs"]
    for number, (field, reason) in enumerate(missing["unavailable"].items(), start=1):
        assert missing[field] is None and reason.startswith(f"M{number:02d}")


@pytest.mark.parametrize(
    ("asset", "years", "mode", "purpose", "distance", "raw_vot"),
    [
        (None, 15, "car", "business", 80, 31.5),
        ("electric_new", 20, "coach", "holiday", 100, 0.003 * 100 + 8.9),
        ("electric_retrofit", 15, "coach", "unspecified", 400, 12.7),
    ],
)
def test_france_interurban_vot_life_and_opex_sensitivities(
    asset: str | None, years: int, mode: str, purpose: str, distance: float, raw_vot: float,
) -> None:
    annual = AnnualInputs(
        baseline_passengers=1000, intervention_passengers=1100, additional_vehicle_km=100,
        fr_interurban_distance_km=distance, fr_time_changes={
            "wait": 0, "walk": 0, "transfer": 0,
            "crowded_rides": [
                {"hours": 1, "posture": "standing", "standing_passengers_per_m2": 2},
                {"hours": 0.9, "posture": "seated", "standing_passengers_per_m2": 1},
            ],
            "reliability": {"measure": "standard_deviation", "hours_saved": 0.1},
        },
    )
    study = Scheme(
        country="france", scenario="ps2", region="all", urban_rural="all",
        opening_year=2025, price_year=2022, annual=annual, fr_asset_type=asset,
        fr_interurban_mode=mode, purpose=purpose, fr_tcu_tier="a", fr_tcsp_network="with_tcsp",
        source_title="Fixture appraisal", url="https://example.test/study", table_page="Table 1",
    )
    result = appraise("france", "ps2", study)
    assert result["price_year"] == 2022 and result["appraisal_years"] == years
    assert result["vot"] == pytest.approx(raw_vot * 1.1201 * 1.012 ** (10 * 0.7))
    ride = 1.25 + 0.09 * 2 - 0.9 * (1 + 0.08)
    reliability_ratio = 0.8 if mode == "car" else 0.9
    assert result["hours_saved_per_trip"] == pytest.approx(ride + 0.1 * reliability_ratio)
    assert result["operating_cost"] is None and result["unavailable"]["operating_cost"]
    assert result["sensitivity"]["high"]["operating_cost"] == pytest.approx(100 * 2 * 1.1201)
    alternatives = result["parameter_sensitivity"]
    assert alternatives["igedd_vot"]["vot"] == pytest.approx(result["vot"])
    assert alternatives["cerema_growth_cost_high"]["operating_cost"] == (
        pytest.approx(100 * 6 * 1.1201 * 1.019 ** 10)
    )
    assert alternatives["tcu_opex_2022"]["operating_cost"] == pytest.approx(100 * 5.06415022176142)


@pytest.mark.parametrize(
    ("year", "basis", "fuel", "zone", "evaluation_year", "rate_2022"),
    [
        (2018, "statutory", "hgv_after_refund", None, None, 0.4319 * 112.01 / 103.09),
        (2031, "statutory", "hgv_after_refund", None, 2018, 0.4319 * 112.01 / 103.09),
        (2031, "ams", "hgv_after_refund", None, 2018, 0.4319 * 112.01 / 103.09),
        (2023, "statutory", "diesel", "idf", None, 0.6264 * 112.01 / 117.47),
        (2024, "statutory", "e10", "corse", None, 0.6529 * 112.01 / 119.82),
        (2031, "statutory", "e10", "corse", 2024, 0.6529 * 112.01 / 119.82),
        (2050, "ame", "diesel", None, None, (0.73 + 0.36) * 1.1201),
        (2031, "ame", "professional_diesel", None, None, 0.43 * 1.1201),
        (2040, "ame", "electricity", None, None, (0.0225 + 0.03) * 1.1201),
        (2051, "ams", "diesel", None, None, (0.76 + 0.34) * 1.1201),
        (2031, "ams", "diesel", None, None, None),
    ],
)
def test_france_fuel_tax_uses_dated_rates(
    year: int, basis: str, fuel: str, zone: str | None, evaluation_year: int | None,
    rate_2022: float | None,
) -> None:
    study = Scheme(
        country="france", scenario="ps4", region="all", urban_rural="all",
        opening_year=year, price_year=2022, years=1,
        fr_fuel_tax_evaluation_year=evaluation_year,
        annual=AnnualInputs(
            fr_fuel_tax_basis=basis,
            fr_fuel_quantities_saved=[{"fuel": fuel, "quantity_saved": 100, "zone": zone}],
            fr_general_vat_base_change_ht=0, fr_pt_vat_base_change_ht=0,
            fr_electricity_fixed_base_change_ht=0, fr_electricity_usage_base_change_ht=0,
            fr_household_transport_spend_change_ttc=0, fr_other_tax_receipts_change=0,
        ),
        source_title="Fixture appraisal", url="https://example.test/study", table_page="Table 1",
    )
    result = appraise("france", "ps4", study)
    assert result["price_year"] == 2022
    if rate_2022 is None:
        assert result["public_tax_loss"] is None
        assert "2031" in result["unavailable"]["public_tax_loss"]
    else:
        assert result["public_tax_loss"] == pytest.approx(100 * rate_2022)


@pytest.mark.parametrize("mode", ["bus", "all"])
@pytest.mark.parametrize("covered_only", [False, True], ids=["full", "covered"])
def test_scheme_carbon_requires_scoped_car_evidence(
    areas: pd.DataFrame, mode: str, covered_only: bool,
) -> None:
    from aequitas.api.services.section_evidence import field_states

    areas = areas.assign(gtfs_wait_intervals=2)
    if covered_only:
        areas = areas.assign(
            baseline_boardings=None, covered_baseline_boardings=areas["baseline_boardings"],
        )
    rows = {
        row["section_id"]: row
        for row in section_rows(areas, 2027, mode=mode)
        if row["region"] == row["urban_rural"] == "all"
    }
    screens = {section: json.loads(row["stats_json"]) for section, row in rows.items()}
    if covered_only:
        assert screens["ps1"]["additional_trips"] is None
        assert screens["ps1"]["covered_additional_trips"] > 0
    elif mode == "bus":
        assert screens["ps1"]["additional_trips"] > 0
    carbon = screens["j3"]
    assert rows["j2"]["value"] is None
    assert rows["j3"]["value"] is None
    assert carbon["annual_carbon_benefit_eur"] is None
    fields = field_states(carbon)
    assert not any("hypothetical_modal_transfer" in path for path in fields)
    metrics = (
        "car_trips_replaced", "avoided_car_km", "avoided_car_tonnes", "avoided_car_value_eur",
    )
    paths = ("", "/covered_avoided_car") if covered_only else ("",)
    for path in paths:
        for metric in metrics:
            field = fields[f"{path}/{metric}"]
            assert field.state == "null"
            assert "scope-matched published car-diversion evidence" in field.reason


def test_flattened_a7_covered_cost_preserves_partial_field_state() -> None:
    from aequitas.api.services.section_evidence import field_states
    from aequitas.france.sections import _screen_metrics

    reason = "Some IRIS in scope have unknown weekday service."
    screen = {
        "covered_opex_low_eur": 5.0, "covered_opex_high_eur": 10.0,
        "partial": {"covered_opex_low_eur": reason, "covered_opex_high_eur": reason},
    }
    stats = {}
    _screen_metrics(stats, screen, "covered_opex_low_eur", "covered_opex_high_eur")
    cost = field_states(stats)["/covered_opex_eur"]
    assert cost.state == "partial"
    assert cost.reason == reason


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_complete_a7_zero_gap_has_zero_full_and_covered_costs(
    areas: pd.DataFrame, mode: str,
) -> None:
    from aequitas.api.services.section_evidence import field_states

    areas = areas.assign(trips_per_capita=0.25)
    record = next(
        row for row in section_rows(areas, 2027, mode=mode)
        if (row["section_id"], row["region"], row["urban_rural"]) == ("a7", "all", "all")
    )
    assert record["value"] == 0
    screen = {**json.loads(record["stats_json"]), "reason": record["reason"]}
    assert screen["complete_cost_scope"] is True
    for field in ("weekday_departure_gap", "additional_vehicle_runs", "additional_vehicle_km"):
        assert screen[field] == screen[f"covered_{field}"] == 0
    for payload in (screen, screen["cerema_growth_sensitivity"]):
        assert payload["opex_low_eur"] == payload["opex_high_eur"] == 0
    stats = {}
    sections._a7_scheme_stats(stats, screen, areas, mode=mode)
    for payload in (screen, stats):
        covered_cost = field_states(payload)["/covered_opex_eur"]
        assert covered_cost.state == "range"
        assert covered_cost.low == covered_cost.high == 0


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_a7_exhibit_and_api_keep_the_scored_cohort(areas: pd.DataFrame, mode: str) -> None:
    from aequitas.api.models.sections import SectionScope
    from aequitas.api.services.section_evidence import _evidence

    areas.loc[2, "population"] = float("nan")
    record = next(
        row for row in section_rows(areas, 2027, mode=mode)
        if (row["section_id"], row["region"], row["urban_rural"]) == ("a7", "all", "all")
    )
    screen = {
        **json.loads(record["stats_json"]), "reason": record["reason"],
        "price_year": record["price_year"],
    }
    row = next(
        row for row in sections.precompute_france(areas, {
            "mode": mode, "scheme_screens": {("all", "all", mode, "a7"): screen},
        })
        if (row["section_id"], row["region"], row["urban_rural"])
        == ("a7_investment_gap", "all", "all")
    )
    stats = row["stats"]
    assert stats["n_iris_scored"] == stats["n_scored"] == 2
    assert stats["n_iris_null_tpc"] == stats["n_unscored"] == 1
    assert stats["people_gap"] == 100
    assert "scored" in stats["people_gap_label"].lower()
    assert stats["gap_trips"] is None
    assert stats["partial_observed_weekday_departure_gap"] == pytest.approx(10)
    assert stats["insufficient_data"] is False
    assert "scored cohort" in row["chart_data"]["x_label"].lower()

    scope = SectionScope(country="france", region="all", urban_rural="all", mode=mode, pack=None)
    evidence = _evidence({**row, "dimension": "access", "suppressed": False}, scope)
    assert "scored cohort" in evidence.chart_fields["/x_label"].value.lower()
    assert evidence.fields["/people_gap"].state == "partial"
    assert evidence.fields["/people_gap"].value == 100
    for fields in (evidence.fields, evidence.scheme_screen.fields):
        observed = fields["/partial_observed_weekday_departure_gap"]
        assert observed.state == "partial"
        assert observed.value == pytest.approx(10)
        assert "scored cohort" in observed.reason.lower()
        assert "unknown" in observed.reason.lower()
        assert fields["/n_scored"].value == 2
        assert fields["/n_unscored"].value == 1
        assert fields["/opex_eur"].state == "null"
        assert "unknown" in fields["/opex_eur"].reason.lower()
    assert evidence.fields["/gap_trips"].state == "null"
    assert evidence.scheme_screen.fields["/weekday_departure_gap"].state == "null"


@pytest.mark.parametrize(("unknown", "n_scored"), [
    ("population", 29), ("trips_per_capita", 29), ("population", 0),
])
def test_all_mode_a7_fallback_publishes_partial_gap(
    areas: pd.DataFrame, unknown: str, n_scored: int,
) -> None:
    from aequitas.api.models.sections import SectionScope
    from aequitas.api.services.section_evidence import _evidence

    areas = pd.concat([areas] * 10, ignore_index=True)
    areas["iris_code"] = areas.index.astype(str)
    areas[unknown] = areas[unknown].astype(float)
    areas.loc[2 if n_scored else slice(None), unknown] = float("nan")
    row = next(
        row for row in sections.precompute_france(areas, {"mode": "all"})
        if (row["section_id"], row["region"], row["urban_rural"])
        == ("a7_investment_gap", "all", "all")
    )
    scope = SectionScope(country="france", region="all", urban_rural="all", mode="all", pack=None)
    evidence = _evidence({**row, "dimension": "access", "suppressed": False}, scope)
    fields = evidence.fields
    assert fields["/n_scored"].value == n_scored
    assert fields["/n_unscored"].value == len(areas) - n_scored
    observed = fields["/partial_observed_weekday_departure_gap"]
    if n_scored:
        assert observed.state == "partial" and observed.value == pytest.approx(100)
        assert "scored cohort" in observed.reason.lower()
        assert "scored cohort" in evidence.chart_fields["/x_label"].value.lower()
    else:
        assert observed.state == "null" and "unknown" in observed.reason.lower()
    for key in ("gap_trips", "total_annual_cost_m"):
        assert fields[f"/{key}"].state == "null"
        assert "unknown" in fields[f"/{key}"].reason.lower()


def test_published_comparison_reasons_cover_unpriced_scenarios(areas: pd.DataFrame) -> None:
    screen_row = {
        "section_id": "ps2", "low": None, "high": None, "price_year": None,
        "reason": "No scoped evening-service cost.",
        "unavailable": {"price_year": "Evening-service cost has no price year."},
    }
    screen = {
        "value": None, "reason": "No comparable costs.", "rows": [screen_row],
        "lowest_annual_cost_low_eur": None, "lowest_annual_cost_high_eur": None,
        "unavailable": {"value": "No comparable costs."},
    }
    stats = _stats(areas, {"scheme_screens": {("all", "all", "bus", "ps5"): screen}})
    comparison = stats["ps5_scenario_comparison"]
    published_screen = comparison["scheme_screen"]
    for block in (
        comparison, comparison["assumptions"], *comparison["scenarios"], *comparison["rows"],
        published_screen, *published_screen["rows"],
    ):
        for field, value in block.items():
            if value is None:
                assert block.get("unavailable", {}).get(field), field
    assert published_screen["rows"][0]["unavailable"] == {
        **screen_row["unavailable"], "low": screen_row["reason"], "high": screen_row["reason"],
    }
    assert list(screen_row["unavailable"]) == ["price_year"]


@pytest.fixture
def build_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, areas: pd.DataFrame,
) -> PipelineConfig:
    cfg = PipelineConfig(raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed")
    folder = cfg.processed_dir / "france"
    folder.mkdir(parents=True)
    (cfg.raw_dir / "france/nap_gtfs").mkdir(parents=True)
    density = areas[["com"]].drop_duplicates().assign(density_level=1)
    monkeypatch.setattr(pipeline, "FR_MODES", ("bus",))
    mock_pack_demographics(monkeypatch, areas, density)
    monkeypatch.setattr(pipeline, "_load_aoms", lambda _raw, base, _cache: (base, None))
    monkeypatch.setattr(pipeline, "_attach_environment_sources", lambda *_: None)
    monkeypatch.setattr(pipeline, "_network_tables", lambda *_: (None, False))
    monkeypatch.setattr(pipeline, "_service_fingerprint", lambda *_: "fixture")
    # FR-6 requires IRIS scale. Section assertions use the original fixture cohort.
    service = pd.concat([areas.assign(fedi_score=0.5)] * 7_000, ignore_index=True)
    service["iris_code"] = [str(i).zfill(9) for i in service.index]
    service.to_parquet(folder / "iris_table_bus.parquet")
    monkeypatch.setattr(pipeline, "_read_service", lambda *_: (service, pd.DataFrame()))
    return cfg


def test_fr6_pack_passes_parquet_screens_into_section_stats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, areas: pd.DataFrame,
    build_pack: PipelineConfig,
) -> None:
    patterns = pd.DataFrame({
        "iris_code": areas["iris_code"], "feed": "fixture", "route_id": "r", "pattern": 1,
        "weekday_runs": 1, "boardable_stops": 1, "length_km": 4.0,
        "uses_route_parquet": True, "uses_stop_distances": False,
    })
    rural = Scheme(
        country="france", scenario="ps3", region="all", urban_rural="all",
        opening_year=2027, price_year=2022, source_title="Fixture appraisal",
        url="https://example.test/rural", table_page="1",
        annual=AnnualInputs(local_operating_cost=3_000),
    )
    records = section_rows(
        areas, 2027, {("all", "all", "bus", "ps3"): rural}, boarding_patterns=patterns,
    )
    all_areas = areas.assign(
        trips_per_capita=areas["trips_per_capita"] * 2,
        baseline_boardings=None,
        covered_baseline_boardings=areas["baseline_boardings"],
        gtfs_wait_intervals=2,
    )
    mixed_patterns = pd.concat([
        patterns.assign(cost_mode="tram", network_type="with_tcsp"),
        patterns.assign(route_id="train", cost_mode="GTFS route type 2", network_type="unknown"),
    ], ignore_index=True)
    modal_supply = pd.DataFrame({
        "iris_code": ["350010001", "350010001"], "cost_mode": ["tram", "GTFS route type 2"],
        "network_type": ["with_tcsp", "unknown"],
        "scheduled_km": [60.0, 40.0], "untraced_run_share": [0.0, 0.0],
    })
    records += section_rows(
        all_areas, 2027, mode="all", boarding_patterns=mixed_patterns, modal_supply=modal_supply,
    )
    # Inject positive screen outputs to exercise the Parquet adapters without a YAML fallback.
    for row in records:
        if (row["mode"] == "bus" and row["region"] == row["urban_rural"] == "all"
                and row["section_id"] in {"j1", "j3"}):
            row["value"] = {"j1": 1200.0, "j3": 18.0}[row["section_id"]]
            row["reason"] = None
    processed = build_pack.processed_dir / "france"
    service = pd.read_parquet(processed / "iris_table_bus.parquet")
    service_all = service.assign(trips_per_capita=service["trips_per_capita"] * 2)
    monkeypatch.setattr(pipeline, "FR_MODES", ("bus", "all"))
    monkeypatch.setattr(
        pipeline, "_read_service",
        lambda path: (service_all if path.name.startswith("all-") else service, pd.DataFrame()),
    )
    selection = select_nap_feeds(build_pack.raw_dir / "france/nap_gtfs")
    metadata = {
        "appraisal_method_sha256": appraisal_method_sha256(),
        "service_sha256_by_mode": {
            "bus": scheme_service_sha256(service), "all": scheme_service_sha256(service_all),
        },
        "service_snapshot": selection.service_snapshot(),
    }
    table = pa.Table.from_pandas(pd.DataFrame(records).assign(record_type="section"))
    pq.write_table(
        table.replace_schema_metadata({SCHEME_METADATA: json.dumps(metadata).encode()}),
        processed / "schemes.parquet",
    )
    expected = {row["section_id"]: json.loads(row["stats_json"]) for row in records
                if row["mode"] == "bus" and row["region"] == row["urban_rural"] == "all"}
    assert expected["ps1"]["opex_low_eur"] > 0
    seen = {}

    def build_warehouse(
        _by_mode: dict, dest: Path, *, extras_by_mode: dict, **_: object,
    ) -> Path:
        seen.update(_stats(areas, extras_by_mode["bus"]))
        all_stats = _stats(all_areas, {**extras_by_mode["all"], "mode": "all"})
        all_a7 = all_stats["a7_investment_gap"]
        assert all_a7["n_iris_scored"] == 3
        assert all_a7["target"] == pytest.approx(0.5)
        assert all_a7["gap_trips"] == pytest.approx(50.0)
        assert all_a7["covered_opex_low_eur"] == pytest.approx(60 * 6.5 * 1.1201)
        assert all_a7["opex_low_eur"] is None
        assert "GTFS route type 2" in all_a7["unavailable"]["opex_low_eur"]
        for section in (
            "a7_investment_gap", "j1_economic_value", "j2_bcr", "j3_carbon",
            "ps1_freq_restoration", "ps2_evening_extension", "ps3_drt_rural",
            "ps4_franchise", "ps5_scenario_comparison",
        ):
            screen = all_stats[section]["scheme_screen"]
            assert screen["opening_year"] == 2027
            for field, value in screen.items():
                if value is None and field != "reason":
                    assert screen["unavailable"][field], (section, field)
        j1 = all_stats["j1_economic_value"]
        assert j1["annual_benefit"] is None
        assert j1["covered_annual_time_benefit_eur"] > 0
        ps1 = all_stats["ps1_freq_restoration"]["scenario"]
        assert ps1["opex_low_eur"] is None
        assert "GTFS route type 2" in ps1["unavailable"]["opex_low_eur"]
        return dest

    monkeypatch.setattr(pipeline, "build_france_warehouse", build_warehouse)
    pipeline._build_pack(build_pack, tmp_path / "fixture.duckdb", cache_dir=tmp_path / "cache")
    gap = seen["a7_investment_gap"]
    assert gap["people_gap"] == 300
    assert gap["gap_trips"] == expected["a7"]["weekday_departure_gap"]
    assert gap["scheme_screen"]["aom_outturn"] == expected["a7"]["aom_outturn"]
    assert gap["total_annual_cost_m"] is None
    assert gap["opex_high_eur"] == expected["a7"]["opex_high_eur"] > 0
    assert gap["opex_low_eur"] == expected["a7"]["opex_low_eur"] > 0
    j1 = seen["j1_economic_value"]
    assert j1["annual_benefit"] == 1200.0
    assert j1["scheme_screen"]["time_method"] == expected["j1"]["time_method"]
    assert seen["j2_bcr"]["reason"] and seen["j2_bcr"]["bcr"] is None
    assert "hypothetical_modal_transfer" not in json.dumps(seen["j3_carbon"])
    assert seen["j3_carbon"]["co2_saving_tonnes"] == 18.0
    ps1 = seen["ps1_freq_restoration"]["scenario"]
    assert (ps1["opex_low_eur"], ps1["opex_high_eur"]) == (
        expected["ps1"]["opex_low_eur"], expected["ps1"]["opex_high_eur"],
    )
    assert ps1["estimated_annual_cost_m"] is None
    assert ps1["price_year"] == 2022
    assert seen["g5_scenario_model"]["scenario"] == ps1
    assert seen["ps2_evening_extension"]["scenario"]["unavailable"]["estimated_annual_cost_m"]
    benchmark = seen["ps3_drt_rural"]["scenario"]["benchmark"]
    assert benchmark["published_range"] == "€20–44 per TAD trip"
    procurement = seen["ps4_franchise"]["scheme_screen"]
    assert procurement["evidence_label"] == "upper quote observed in Île-de-France"
    assert procurement["published_procurement_high_eur"] == 250_000
    assert seen["bsa1_franchising_readiness"]["scheme_screen"] == procurement
    assert seen["bsa3_tier_distribution"]["scheme_screen"] == procurement
    comparison = seen["ps5_scenario_comparison"]
    assert comparison["scheme_screen"]["ranking"] == expected["ps5"]["ranking"]
    for field in ("lowest_annual_cost_low_eur", "lowest_annual_cost_high_eur"):
        assert comparison[field] == expected["ps5"][field] > 0
    assert comparison["rows"][0] == ps1

    fresh = service_all.assign(trips_per_capita=service_all.trips_per_capita * 2)
    monkeypatch.setattr(
        pipeline, "_read_service",
        lambda path: (fresh if path.name.startswith("all-") else service, pd.DataFrame()),
    )
    with pytest.raises(ValueError, match="Stale France scheme service snapshot"):
        pipeline._build_pack(build_pack, tmp_path / "fixture.duckdb", cache_dir=tmp_path / "cache")


def test_missing_scheme_screens_have_explicit_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, areas: pd.DataFrame,
    build_pack: PipelineConfig,
) -> None:
    rows = {}

    def build_warehouse(
        _by_mode: dict, dest: Path, *, extras_by_mode: dict, **_: object,
    ) -> Path:
        assert not extras_by_mode["bus"]["scheme_screens_built"]
        rows.update(_stats(areas, extras_by_mode["bus"]))
        return dest

    monkeypatch.setattr(pipeline, "build_france_warehouse", build_warehouse)
    pipeline._build_pack(build_pack, tmp_path / "fixture.duckdb", cache_dir=tmp_path / "cache")
    reason = "scheme screen not built"
    for section, field in [
        ("a7_investment_gap", "people_gap"),
        ("j1_economic_value", "annual_benefit"),
        ("j2_bcr", "bcr"),
        ("j3_carbon", "co2_saving_tonnes"),
        ("ps5_scenario_comparison", "lowest_annual_cost_low_eur"),
    ]:
        assert rows[section][field] is None
        assert rows[section]["unavailable"][field] == reason
        assert rows[section]["scheme_screen"]["reason"] == reason
    scenario = rows["ps1_freq_restoration"]["scenario"]
    assert scenario["unavailable"]["estimated_annual_cost_m"] == reason


def test_legacy_bus_screen_preserves_all_mode_a7_service_gap(areas: pd.DataFrame) -> None:
    areas = pd.concat([areas] * 10, ignore_index=True)
    areas["iris_code"] = [f"35001{i:04d}" for i in areas.index]
    result = _stats(areas, {"mode": "all", "scheme_screens_built": True})["a7_investment_gap"]
    assert result["n_iris_scored"] == 30
    assert result["target"] == pytest.approx(0.2)
    assert result["gap_trips"] == pytest.approx(100.0)
    assert result["opex_low_eur"] is None
    assert result["unavailable"]["opex_low_eur"] == "No scheme screen for this filter."


def test_fr6_pack_rejects_2sfca_from_another_service_snapshot(
    tmp_path: Path, build_pack: PipelineConfig,
) -> None:
    processed = build_pack.processed_dir / "france"
    service = pd.read_parquet(processed / "iris_table_bus.parquet")
    scores = service[["iris_code"]].assign(sfca_score_norm=0.5)
    scores.attrs.update(
        demand_sha256=reach._sfca_demand_sha256(service),
        service_snapshot={"weekday": "2026-08-19", "feeds": {}},
    )
    scores.to_parquet(processed / "iris_2sfca.parquet")
    with pytest.raises(ValueError, match="Stale France 2SFCA snapshot"):
        pipeline._build_pack(build_pack, tmp_path / "fixture.duckdb", cache_dir=tmp_path / "cache")


@pytest.mark.parametrize("source", ["raw", "processed"])
@pytest.mark.parametrize("drift", ["service_snapshot", "missing_metadata"])
def test_legacy_build_rejects_unpinned_schemes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, areas: pd.DataFrame, source: str, drift: str,
) -> None:
    cfg = PipelineConfig(
        project_root=tmp_path, raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed",
    )
    raw = cfg.raw_dir / "france"
    processed = cfg.processed_dir / "france"
    processed.mkdir(parents=True)
    make_feed(raw / "nap_gtfs/1.zip", trips=2)
    write_pinned_grid(raw, areas.iris_code)
    write_census(raw, areas)
    monkeypatch.setattr(demographics, "IGN_IRIS_FEATURES", len(areas))
    monkeypatch.setattr(demographics, "POPULATION_REFERENCE_2023", areas.population.sum())
    selection = select_nap_feeds(raw / "nap_gtfs")
    service = areas.assign(sqi=50.0, evening_isolated=False, fedi_score=0.5, stops_per_1k=1.0)
    service.to_parquet(processed / "iris_table_bus.parquet")
    areas.to_parquet(raw / "iris_centroids.parquet")
    monkeypatch.setattr(pipeline, "_load_fedi", lambda *_: service[["iris_code", "fedi_score"]])
    for loader in ("_load_density", "_load_iris_pop", "_load_filosofi"):
        monkeypatch.setattr(pipeline, loader, lambda *_: pd.DataFrame())
    monkeypatch.setattr(pipeline, "FR_MODES", ("bus",))
    monkeypatch.setattr(pipeline, "load_nap_network", lambda *_, **__: {})
    monkeypatch.setattr(pipeline, "merge_nap_feeds", lambda *_, **__: (None, None, None))
    monkeypatch.setattr(pipeline, "build_fr_areas", lambda **_: service)
    monkeypatch.setattr(pipeline, "_attach_environment_sources", lambda *_: None)
    monkeypatch.setattr(pipeline, "build_france_warehouse", lambda _areas, dest, **_: dest)
    build = pipeline._build_legacy_raw if source == "raw" else pipeline._rebuild_legacy_processed
    dest = tmp_path / "fixture.duckdb"
    path = processed / "schemes.parquet"
    table = pa.table({"record_type": ["fixture"]})
    metadata = {
        "appraisal_method_sha256": appraisal_method_sha256(),
        "bus_service_sha256": scheme_service_sha256(service),
        "service_snapshot": selection.service_snapshot(),
    }

    pq.write_table(
        table.replace_schema_metadata({SCHEME_METADATA: json.dumps(metadata).encode()}), path,
    )
    assert build(cfg, dest) == dest

    if drift == "service_snapshot":
        metadata["service_snapshot"]["weekday"] = "2026-08-18"
    else:
        metadata.pop("bus_service_sha256")
        metadata.pop("service_snapshot")
    table = table.replace_schema_metadata({SCHEME_METADATA: json.dumps(metadata).encode()})
    pq.write_table(table, path)
    with pytest.raises(ValueError, match="Stale France scheme service snapshot"):
        build(cfg, dest)


def test_appraisal_method_hash_changes_with_quinet_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_hash = appraisal_method_sha256()
    original_source = Path(france_prices.__file__).read_text(encoding="utf-8")
    source_path = tmp_path / "france_prices.py"
    source_path.write_text(original_source, encoding="utf-8")
    monkeypatch.setattr(france_prices, "__file__", str(source_path))
    assert appraisal_method_sha256() == original_hash

    changed_source = original_source.replace("if year > 2060:", "if year > 2061:", 1)
    assert changed_source != original_source
    source_path.write_text(changed_source, encoding="utf-8")
    assert appraisal_method_sha256() != original_hash


@pytest.mark.parametrize("legacy_metadata", [False, True])
def test_loader_rejects_old_prices_with_matching_service_and_euro_year(
    tmp_path: Path, areas: pd.DataFrame, monkeypatch: pytest.MonkeyPatch, legacy_metadata: bool,
) -> None:
    path = tmp_path / "france" / "schemes.parquet"
    path.parent.mkdir()
    metadata = {"service_sha256_by_mode": {"all": scheme_service_sha256(areas)}}
    profile = parameters("france")
    with monkeypatch.context() as patch:
        old_growth = profile["opex_growth"].model_copy(update={"value": .013})
        patch.setitem(profile, "opex_growth", old_growth)
        old_method = appraisal_method_sha256()
    if not legacy_metadata:
        metadata["appraisal_method_sha256"] = old_method
    rows = pd.DataFrame([{
        "record_type": "section", "region": "pays-de-la-loire", "urban_rural": "all",
        "mode": "all", "section_id": "a7", "opening_year": 2027, "price_year": 2022,
        "unit": "EUR/year", "value": None, "reason": "Partial scope",
        "stats_json": json.dumps({"covered_opex_low_eur": 16606.42}),
    }])
    _write_scheme_parquet(rows, path, metadata)
    error = r"Stale France scheme appraisal method.*Rebuild schemes.parquet"
    for matching_service in (None, {"all": areas}):
        with pytest.raises(ValueError, match=error):
            load_france_scheme_data(tmp_path, areas_by_mode=matching_service)


def test_a7_region_bars_only_cover_known_regions(tmp_path: Path, areas: pd.DataFrame) -> None:
    areas["region"] = ["bretagne", "unknown", "nan"]
    folder = tmp_path / "france"
    folder.mkdir()
    rows = pd.DataFrame(section_rows(areas, 2027)).assign(record_type="section")
    _write_scheme_parquet(rows, folder / "schemes.parquet")
    gap = _stats(areas, load_france_scheme_data(tmp_path))["a7_investment_gap"]
    assert gap["people_gap"] == 300
    assert gap["chart_rows"] == [{"label": "Bretagne", "value": pytest.approx(15.0)}]


def test_null_scenario_money_has_no_price_year(tmp_path: Path, areas: pd.DataFrame) -> None:
    folder = tmp_path / "france"
    folder.mkdir()
    rows = pd.DataFrame(section_rows(areas, 2027)).assign(record_type="section")
    _write_scheme_parquet(rows, folder / "schemes.parquet")
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    for section in ("ps2_evening_extension", "ps3_drt_rural", "ps4_franchise"):
        scenario = stats[section]["scenario"]
        assert scenario["estimated_annual_cost_m"] is None
        assert scenario["price_year"] is None
        assert scenario["unavailable"]["price_year"]
    for row in stats["ps5_scenario_comparison"]["scenarios"]:
        assert row["cost_m"] is None
        assert row["price_year"] is None
        assert row["unavailable"]["price_year"]
    ps4 = stats["ps4_franchise"]["scenario"]
    ps3 = stats["ps3_drt_rural"]["scenario"]
    assert "unspecified" in ps4["unavailable"]["price_year"]
    assert "price year" in ps3["unavailable"]["price_year"]


def test_missing_scenario_effects_have_field_specific_reasons(
    tmp_path: Path, areas: pd.DataFrame,
) -> None:
    areas["baseline_boardings"] = float("nan")
    folder = tmp_path / "france"
    folder.mkdir()
    records = section_rows(areas, 2027)
    for row in records:
        if row["section_id"] == "ps1" and row["region"] == row["urban_rural"] == "all":
            old_stats = json.loads(row["stats_json"])
            old_stats["unavailable"]["additional_trips"] = row["reason"]
            row["stats_json"] = json.dumps(old_stats)
    rows = pd.DataFrame(records).assign(record_type="section")
    _write_scheme_parquet(rows, folder / "schemes.parquet")
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    ps1 = stats["ps1_freq_restoration"]
    assert ps1["scenario"]["annual_additional_trips"] is None
    assert "demand" in ps1["scenario"]["unavailable"]["annual_additional_trips"]
    assert "demand" in ps1["scheme_screen"]["unavailable"]["additional_trips"]
    ps4 = stats["ps4_franchise"]["scenario"]
    for field, cause in {
        "annual_additional_trips": "demand",
        "time_benefit_eur": "travel-time",
        "annual_time_benefit": "travel-time",
        "co2_saving_t_yr": "emissions",
        "co2_value_eur": "carbon valuation",
    }.items():
        assert ps4[field] is None
        assert cause in ps4["unavailable"][field]


def test_reviewed_yaml_overrides_embedded_appraisal(tmp_path: Path, areas: pd.DataFrame) -> None:
    folder = tmp_path / "france"
    folder.mkdir()
    embedded = Scheme.model_validate({
        "country": "france", "scenario": "ps1", "region": "all", "urban_rural": "all",
        "opening_year": 2027, "price_year": 2022, "source_title": "Embedded review",
        "url": "https://example.test/embedded", "table_page": "1",
        "annual": {"local_operating_cost": 1000},
    })
    records = section_rows(areas, 2027, {("all", "all", "bus", "ps1"): embedded})
    parquet = pd.DataFrame(records).assign(record_type="section")
    inputs = pd.DataFrame([{
        "region": "all", "urban_rural": "all", "mode": "bus", "section_id": "ps1",
        "stats_json": embedded.model_dump_json(), "record_type": "appraisal_input",
    }])
    rows = pd.concat([parquet, inputs], ignore_index=True)
    _write_scheme_parquet(rows, folder / "schemes.parquet")
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    assert stats["ps1_freq_restoration"]["scenario"]["estimated_annual_cost_m"] == 0.001
    (folder / "bus_appraisals.yaml").write_text(
        """- country: france
  scenario: ps1
  region: all
  urban_rural: all
  opening_year: 2027
  price_year: 2022
  source_title: Authoritative review
  url: https://example.test/yaml
  table_page: '2'
  annual: {local_operating_cost: 2000}
""",
        encoding="utf-8",
    )
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    scenario = stats["ps1_freq_restoration"]["scenario"]
    assert scenario["estimated_annual_cost_m"] == 0.002
    assert scenario["appraisal"]["scheme_evidence"]["url"] == "https://example.test/yaml"
    assert (stats["ps1_freq_restoration"]["scheme_screen"]["reason"]
            == "scheme screen uses a superseded reviewed appraisal")
    assert stats["ps5_scenario_comparison"]["scenarios"][0]["cost_m"] == 0.002
    (folder / "schemes.parquet").unlink()
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    assert stats["ps1_freq_restoration"]["scenario"]["estimated_annual_cost_m"] == 0.002


def test_reviewed_yaml_supersedes_screens_without_an_embedded_appraisal(
    tmp_path: Path, areas: pd.DataFrame,
) -> None:
    folder = tmp_path / "france"
    folder.mkdir()
    rows = pd.DataFrame(section_rows(areas, 2027)).assign(record_type="section")
    _write_scheme_parquet(rows, folder / "schemes.parquet")
    yaml_path = folder / "bus_appraisals.yaml"
    evening = """- country: france
  scenario: ps2
  region: all
  urban_rural: all
  opening_year: 2027
  price_year: 2022
  source_title: Reviewed evening service
  url: https://example.test/evening
  table_page: '1'
  annual: {local_operating_cost: 100}
"""
    yaml_path.write_text(evening, encoding="utf-8")
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    comparison = stats["ps5_scenario_comparison"]
    assert comparison["lowest_annual_cost_low_eur"] == 100
    assert comparison["lowest_annual_cost_high_eur"] == 100
    ps1, ps2, *_ = comparison["scheme_screen"]["rows"]
    assert ps1["low"] > 0
    assert ps2["low"] == ps2["high"] == 100
    assert ps2["reason"] is None
    assert comparison["scenarios"][1]["cost_m"] == 0.0001
    assert comparison["scenarios"][1]["price_year"] == 2022

    frequency = """- country: france
  scenario: ps1
  region: all
  urban_rural: all
  opening_year: 2027
  price_year: 2022
  source_title: Reviewed frequency restoration
  url: https://example.test/frequency
  table_page: '1'
  annual: {time_saved_hours: 0.1, net_tonnes_saved: 2}
"""
    yaml_path.write_text(evening + frequency, encoding="utf-8")
    stats = _stats(areas, load_france_scheme_data(tmp_path))
    scenario = stats["ps1_freq_restoration"]["scenario"]
    assert scenario["opex_low_eur"] is None
    assert scenario["opex_high_eur"] is None
    assert "incremental service quantity" in scenario["unavailable"]["opex_low_eur"]
    assert scenario["co2_saving_t_yr"] == 2
    assert scenario["co2_value_eur"] is not None
    assert scenario["price_year"] == 2022
    comparison = stats["ps5_scenario_comparison"]
    assert comparison["lowest_annual_cost_low_eur"] is None
    ps1, ps2, *_ = comparison["scheme_screen"]["rows"]
    assert ps1["low"] is ps1["high"] is None
    assert "incremental service quantity" in ps1["reason"]
    assert ps1["price_year"] is None
    assert ps2["low"] == ps2["high"] == 100

    yaml_path.write_text(
        evening + frequency.replace(", net_tonnes_saved: 2", ""), encoding="utf-8",
    )
    scenario = _stats(areas, load_france_scheme_data(tmp_path))["ps1_freq_restoration"]["scenario"]
    assert scenario["price_year"] is None
    assert scenario["unavailable"]["price_year"]


@pytest.mark.parametrize("trips_reason", [None, "Needs scoped passenger demand."])
def test_j3_modal_shift_trips_cites_car_diversion_not_emissions(
    areas: pd.DataFrame, trips_reason: str | None,
) -> None:
    from aequitas.france.schemes import CAR_DIVERSION_REASON

    unavailable = {}
    if trips_reason:
        unavailable["car_trips_replaced_low"] = f"{CAR_DIVERSION_REASON} {trips_reason}"
    screen = {
        "reason": "Needs reviewed emissions covering the added service mix.",
        "unavailable": unavailable,
    }
    extras = {"scheme_screens": {("all", "all", "bus", "j3"): screen}}
    stats, _, _ = sections._carbon_exhibit(areas, "all", "all", "bus", "France", extras)
    assert stats["modal_shift_trips"] is None
    # The car-diversion prerequisite alone: the screen's demand detail is
    # cohort-specific and belongs to the endpoint fields.
    assert stats["unavailable"]["modal_shift_trips"] == CAR_DIVERSION_REASON
