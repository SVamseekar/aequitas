import pandas as pd
import pytest

from aequitas.analytics.appraisal import AnnualInputs, FranceBusEmissionFactor, Scheme
from aequitas.france.environment import commune_pm25, environment_result
from aequitas.france.policy import PolicyParameters, build_j3_stats
from aequitas.france.sections import _carbon_exhibit, _environment_exhibit


def test_commune_join_prefers_arrondissement_then_parent_and_preserves_null() -> None:
    iris = pd.Series(["751010101", "751020102", "693810101", "132160101", "2A0040000", "010030000"])
    pm25 = pd.Series(
        [10.0, 11.0, 12.0, 13.0, 0.0], index=["75101", "75056", "69123", "13055", "2A004"]
    )
    result = commune_pm25(iris, pm25)
    assert result.iloc[:5].tolist() == [10.0, 11.0, 12.0, 13.0, 0.0]
    assert pd.isna(result.iloc[5])


def test_environment_complete_pairs_and_existing_fedi_deciles() -> None:
    areas = pd.DataFrame(
        {
            "iris_code": ["010010000", "010020000", "010030000", "010040000", "010050000"],
            "pm25_commune_code": ["01001", "01002", "01003", "01004", None],
            "population": [10] * 5,
            "pm25_ug_m3": [0, 10, 20, 30, None],
            "sqi": [0, 1, 2, None, 10],
            "fedi_decile": [1, 1, 10, 10, 1],
        }
    )
    stats, chart = environment_result(
        areas, {"name": "INERIS", "year": 2024, "resolution": "commune"}, "France"
    )
    assert stats["r"] == pytest.approx(1.0) and stats["n"] == 3
    assert stats["median_pm25_by_decile"][0] == {"decile": 1, "median_pm25_ug_m3": 5.0, "n_iris": 2}
    assert stats["median_pm25_by_decile"][1]["median_pm25_ug_m3"] is None
    assert stats["median_pm25_by_decile"][9]["median_pm25_ug_m3"] == 25
    assert chart["type"] == "scatter_regression"
    assert environment_result(areas.drop(columns="pm25_ug_m3"), None, "France")[0]["r"] is None


def test_environment_weights_sqi_and_counts_communes_instead_of_iris() -> None:
    areas = pd.DataFrame({
        "iris_code": [f"01001{i:04}" for i in range(40)] + ["010020000", "010030000"],
        "pm25_commune_code": ["01001"] * 40 + ["01002", "01003"],
        "pm25_ug_m3": [5] * 40 + [10, 15],
        "sqi": [0] * 39 + [40, 20, 30],
        "population": [1] * 39 + [13, 1, 1],
    })
    source = {"name": "INERIS", "year": 2024, "resolution": "commune"}
    stats, _, narrative = _environment_exhibit(areas, source, "France")
    assert stats["n"] == stats["n_communes"] == 3
    assert stats["r"] == pytest.approx(1.0)
    assert stats["n_iris_with_pm25"] == 42
    assert stats["p_value"] is None and stats["unavailable"]["p_value"]
    assert stats["n_iris_unmatched_cog"] is None and stats["unavailable"]["n_iris_unmatched_cog"]
    assert all(
        band["unavailable"]["median_pm25_ug_m3"] for band in stats["median_pm25_by_decile"]
    )
    assert "3 matched communes" in narrative
    one, _ = environment_result(areas.iloc[:40], source, "France")
    assert one["n"] == one["n_communes"] == 1 and one["r"] is None


BUS_FACTOR = FranceBusEmissionFactor(
    kg_co2e_per_vehicle_km=1.24,  # Fixture 0.4 L/km × ADEME B7 factor 3.10 kgCO₂e/L.
    source_title="Reviewed test fleet consumption and ADEME Base Carbone v23.6",
    url="https://data.ademe.fr/datasets/base-carboner",
    table_page="B7 ID 43013, applied to fixture consumption",
)
CAR_FACTOR = 0.0532 + 0.161  # ADEME v23.6 ID 43791 upstream plus combustion.


def _scheme(**inputs: float | FranceBusEmissionFactor | None) -> Scheme:
    return Scheme(
        country="france",
        scenario="ps1",
        region="all",
        urban_rural="all",
        opening_year=2026,
        price_year=2022,
        source_title="Synthetic study",
        url="https://example.test",
        table_page="Table 1",
        annual=AnnualInputs(**inputs),
    )


def test_j3_uses_appraised_displaced_trips_and_documented_vehicle_km() -> None:
    scheme = _scheme(
        baseline_passengers=1000,
        intervention_passengers=3000,
        displaced_car_share=0.5,
        displaced_car_trip_km=10,
        displaced_car_occupancy=2,
        added_bus_passenger_km=999_999,
        additional_vehicle_km=500,
        fr_bus_emission_factor=BUS_FACTOR,
    )
    stats = build_j3_stats(pd.DataFrame(), PolicyParameters(), scheme=scheme)
    tonnes = (1000 * 10 / 2 * CAR_FACTOR - 500 * 1.24) / 1000
    assert stats["modal_shift_trips"] == 1000
    assert stats["co2_saving_tonnes"] == pytest.approx(tonnes)
    assert stats["co2_value_k"] == pytest.approx(tonnes * 264.192 * (112.01 / 117.47) / 1000)
    assert not stats["insufficient_data"]


def test_j3_keeps_observed_zero_vehicle_activity() -> None:
    scheme = _scheme(removed_car_km=0, additional_vehicle_km=0, fr_bus_emission_factor=BUS_FACTOR)
    stats = build_j3_stats(pd.DataFrame(), PolicyParameters(), scheme=scheme)
    assert stats["co2_saving_tonnes"] == stats["co2_value_k"] == 0
    assert stats["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] == 0


def test_j3_opening_year_quinet_price_and_vehicle_factor_provenance() -> None:
    scheme = _scheme(
        removed_car_km=10_000, service_km_before=5000, service_km_after=5500,
        fr_bus_emission_factor=BUS_FACTOR,
    )
    stats, _, narrative = _carbon_exhibit(pd.DataFrame(), "all", "all", "bus", "France", {
        "bus_appraisals": {("all", "all", "bus", "ps1"): scheme},
    })
    tonnes = (10_000 * CAR_FACTOR - 500 * 1.24) / 1000
    assert stats["co2_saving_tonnes"] == pytest.approx(tonnes)
    assert stats["incremental_bus_vehicle_km"] == 500
    assert stats["incremental_bus_co2_tonnes"] == pytest.approx(500 * 1.24 / 1000)
    assert stats["carbon_price"] == pytest.approx(264.192 * (112.01 / 117.47))
    assert stats["co2_value_k"] * 1000 == pytest.approx(tonnes * stats["carbon_price"])
    assert stats["price_year"] == 2022 and stats["carbon_valuation_year"] == 2026
    assert "2025 value in 2023 euros" in narrative
    assert "1.24 kgCO₂e per vehicle-km" in narrative
    assert stats["factors_kg_per_vehicle_km"] == pytest.approx({"bus": 1.24, "car": CAR_FACTOR})
    assert any(
        entry["url"] == BUS_FACTOR.url and entry.get("table_page") == BUS_FACTOR.table_page
        for entry in stats["provenance"]
    )
    assert any(
        entry["url"] == "https://data.ademe.fr/datasets/base-carboner"
        and entry.get("table_page", "").startswith("ID 43791")
        for entry in stats["provenance"]
    )
    assert any(entry["url"].endswith("/IV.6.pdf#page=2") for entry in stats["provenance"])


def test_j3_reports_missing_carbon_valuation_and_source_reasons() -> None:
    params = PolicyParameters(vac_eur_per_tco2e=None)
    scheme = _scheme(removed_car_km=1000, additional_vehicle_km=1000)
    stats, _, _ = _carbon_exhibit(pd.DataFrame(), "all", "all", "bus", "France", {
        "carbon_parameters": params,
        "bus_appraisals": {("all", "all", "bus", "ps1"): scheme},
    })
    for field in ("price_year", "carbon_valuation_year", "source"):
        assert stats[field] is None and stats["unavailable"][field]
    factors = stats["factors_kg_per_vehicle_km"]
    assert factors["bus"] is None and factors["unavailable"]["bus"]
    assert factors["car"] == pytest.approx(CAR_FACTOR)


@pytest.mark.parametrize(("missing", "reason"), [
    ("displaced_car_occupancy", "documented car occupancy"),
    ("additional_vehicle_km", "added bus vehicle-km"),
    ("fr_bus_emission_factor", "cited emissions factor"),
])
def test_j3_passenger_km_do_not_fill_missing_vehicle_evidence(missing: str, reason: str) -> None:
    inputs = {
        "removed_car_passenger_km": 10_000, "displaced_car_occupancy": 2,
        "added_bus_passenger_km": 10_000, "additional_vehicle_km": 500,
        "fr_bus_emission_factor": BUS_FACTOR,
    }
    inputs.pop(missing)
    params = PolicyParameters(bus_gco2e_per_pkm=100, car_gco2e_per_pkm=200, ademe_year=2026)
    stats = build_j3_stats(pd.DataFrame(), params, scheme=_scheme(**inputs))
    for field in ("co2_saving_tonnes", "co2_value_k"):
        assert stats[field] is None and reason in stats["unavailable"][field]


def test_j3_uses_exact_filter_and_keeps_negative_net_savings() -> None:
    scheme = _scheme(
        baseline_passengers=1000, intervention_passengers=3000,
        removed_car_passenger_km=5000, displaced_car_trip_km=5, displaced_car_occupancy=2,
        additional_vehicle_km=1600, fr_bus_emission_factor=BUS_FACTOR,
    )
    scheme = scheme.model_copy(update={"region": "occitanie", "urban_rural": "urban"})
    extras = {
        "bus_appraisals": {("occitanie", "urban", "bus", "ps1"): scheme},
    }
    areas = pd.DataFrame({"population": [100]})
    stats, chart, _ = _carbon_exhibit(areas, "occitanie", "urban", "bus", "Occitanie", extras)
    assert stats["modal_shift_trips"] == 1000
    assert stats["co2_saving_tonnes"] == pytest.approx((2500 * CAR_FACTOR - 1600 * 1.24) / 1000)
    assert chart["tiles"][1]["unit"] == "€k/yr"
    national, chart, _ = _carbon_exhibit(areas, "all", "all", "bus", "France", extras)
    assert national["co2_saving_tonnes"] is None
    assert chart["empty_reason"] == national["reason"]
