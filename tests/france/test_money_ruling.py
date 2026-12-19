"""FR-03c money ruling: bus capex, residual value, fares, bus CO2 and local-only rates."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from aequitas.analytics.appraisal import AnnualInputs, Scheme, appraise, parameters
from aequitas.france import schemes
from tests.france.test_schemes import _scheme_areas

CPI = {"2022": 112.01, "2024": 119.82}
TO_2022 = CPI["2022"] / CPI["2024"]


def _study(annual: dict | None = None, **fields: object) -> Scheme:
    base = {
        "country": "france", "scenario": "ps1", "region": "all", "urban_rural": "all",
        "opening_year": 2027, "price_year": 2022, "years": 2, "capital_cost": 100,
        "source_title": "Fixture study", "url": "https://example.org/study", "table_page": "1",
        "public_contract": True, "externalities_assessed_locally": True,
        "annual": {
            "baseline_passengers": 1000, "intervention_passengers": 1100,
            "local_operating_cost": 50, "public_tax_loss": 0, **(annual or {}),
        },
    }
    return Scheme(**{**base, **fields})


def _rows(mode: str = "bus") -> dict[tuple[str, str], dict]:
    return {
        (row["section_id"], row["region"]): json.loads(row["stats_json"])
        for row in schemes.section_rows(_scheme_areas(), 2027, mode=mode)
        if row["urban_rural"] == "all"
    }


def test_missing_local_fare_uses_the_provincial_benchmark() -> None:
    result = appraise("france", "ps1", _study())
    assert result["fare_revenue"] == pytest.approx(100 * 0.522)
    assert any("provincial" in note for note in result["qualifications"])


def test_local_fare_replaces_the_benchmark() -> None:
    assert appraise("france", "ps1", _study({"local_fare_per_trip": 2}))["fare_revenue"] == 200


@pytest.mark.parametrize("fields", [{"ile_de_france": True}, {"fr_interurban_mode": "coach"}])
def test_provincial_fare_does_not_leave_its_scope(fields: dict) -> None:
    result = appraise("france", "ps1", _study(**fields))
    assert result["fare_revenue"] is None
    assert "provincial" in result["unavailable"]["fare_revenue"]


def test_unconverted_local_fare_is_not_replaced_by_the_benchmark() -> None:
    annual = AnnualInputs(
        baseline_passengers=1000, intervention_passengers=1100, local_operating_cost=50,
        fr_unavailable_money={"local_fare_per_trip": "No CPI conversion."},
    )
    scheme = _study().model_copy(update={"annual": annual})
    assert appraise("france", "ps1", scheme)["fare_revenue"] is None


@pytest.mark.parametrize("asset, life", [("electric_new", 20), ("electric_retrofit", 15)])
def test_residual_is_straight_line_over_the_remaining_life(asset: str, life: int) -> None:
    derived = appraise("france", "ps1", _study(fr_asset_type=asset, years=5))
    explicit = appraise(
        "france", "ps1",
        _study(fr_asset_type=asset, years=5, residual_value=100 * (1 - 5 / life)),
    )
    assert explicit["pv_costs"] is not None
    assert derived["pv_costs"] == pytest.approx(explicit["pv_costs"])
    # The funding account has no residual value (DGITM VI.1).
    assert derived["pv_net_public_expenditure"] == explicit["pv_net_public_expenditure"]


def test_residual_stays_unknown_without_an_asset_life() -> None:
    assert appraise("france", "ps1", _study())["pv_costs"] is None


def test_j2_capex_residual_and_fare_evidence() -> None:
    stats = _rows()["j2", "all"]
    capex = stats["capex_benchmark"]
    assert capex["central"]["motorisation"] == "electric"
    assert capex["central"]["published_eur_per_bus"] == 474500
    assert capex["central"]["eur_per_bus"] == pytest.approx(474500 * TO_2022)
    assert capex["central"]["asset_life_years"] == 20
    assert {k: v["published_eur_per_bus"] for k, v in capex["sensitivity"].items()} == {
        "diesel": 213400, "gnv": 230300,
    }
    assert {v["asset_life_years"] for v in capex["sensitivity"].values()} == {15}
    assert capex["price_year"] == 2022 and capex["published_price_base"] == 2024
    assert stats["residual_value_rule"]["financial_residual_value_eur"] == 0
    assert stats["fare_benchmark"]["eur_per_trip"] == pytest.approx(0.522)
    assert "fleet" in stats["unavailable"].get("value", "")


def test_j2_fare_benchmark_is_null_in_ile_de_france_and_for_all_modes() -> None:
    for mode, region in (("bus", "ile-de-france"), ("all", "all")):
        rows = _rows(mode)
        stats = rows.get(("j2", region))
        if stats is None:
            continue
        assert stats["fare_benchmark"] is None
        assert stats["unavailable"]["fare_benchmark"]
    assert _rows("all")["j2", "all"]["capex_benchmark"] is None
    assert _rows("all")["j2", "all"]["unavailable"]["capex_benchmark"]


def test_bus_co2_central_and_agglomeration_sensitivity() -> None:
    assert parameters("france")["bus_vehicle_km_factor"].value == 1.135
    stats = _rows()["j3", "all"]
    km, bounds = stats["incremental_bus_vehicle_km"], stats["bus_factor_sensitivity"]
    assert bounds["kg_co2e_per_vehicle_km"] == {
        "over_250k": 1.599, "from_100k_to_250k": 1.557, "under_100k_or_interurban": 1.384,
    }
    if km is None:
        assert bounds["gross_bus_tonnes_low"] is None
        assert bounds["unavailable"]["gross_bus_tonnes_low"]
    else:
        assert bounds["gross_bus_tonnes_low"] == pytest.approx(km * 1.384 / 1000)
        assert bounds["gross_bus_tonnes_high"] == pytest.approx(km * 1.599 / 1000)


def test_ps4_bus_change_stays_null_with_its_search_trail() -> None:
    entry = parameters("france")["ps4_opex_change_after_retender"]
    assert entry.value is None
    assert "rail" in entry.table_page and "qSEQ260508692" in entry.url
    reason = _rows()["ps4", "all"]["unavailable"]["operating_cost_change_eur"]
    assert "No published" in reason and "rail" in reason


@pytest.mark.parametrize("mode, word", [
    ("GTFS route type 2", "train-km"), ("GTFS route type 200", "coach"),
])
def test_rail_and_coach_values_are_local_only(mode: str, word: str) -> None:
    band = schemes.operating_cost_band(1000, 2027, mode)
    assert band["opex_low_eur"] is None and band["opex_high_eur"] is None
    reason = band["unavailable"]["opex_low_eur"]
    assert mode in reason and "local" in reason and word in reason
    key = f"opex_rate_route_type_{mode.rsplit(' ', 1)[1]}"
    entry = parameters("france")[key]
    assert entry.value["national"] is None and entry.value["local"]
    assert all(row["scope"] and row["eur"] > 0 for row in entry.value["local"])


def test_catp_study_is_stored_with_its_receipt() -> None:
    folder = Path(__file__).parents[2] / "data/raw/france/schemes/j2"
    if not folder.exists():
        pytest.skip("raw scheme sources are not on this machine")
    receipt = next(
        row for row in json.loads((folder / "SOURCE.json").read_text())["files"]
        if row["file"].startswith("catp")
    )
    assert hashlib.sha256((folder / receipt["file"]).read_bytes()).hexdigest() == receipt["sha256"]
    assert all(receipt[key] for key in ("url", "edition", "licence", "fetch_date"))
