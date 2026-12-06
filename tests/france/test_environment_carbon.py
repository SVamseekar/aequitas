import pandas as pd
import pytest

from aequitas.analytics.appraisal import AnnualInputs, Scheme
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


def _scheme(**inputs: float | None) -> Scheme:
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


def test_j3_uses_appraised_displaced_trips_and_paired_distances() -> None:
    params = PolicyParameters(bus_gco2e_per_pkm=100, car_gco2e_per_pkm=200, ademe_year=2026)
    scheme = _scheme(
        baseline_passengers=1000,
        intervention_passengers=3000,
        displaced_car_share=0.5,
        displaced_car_trip_km=10,
        bus_trip_km=8,
    )
    stats = build_j3_stats(pd.DataFrame(), params, scheme=scheme)
    assert stats["modal_shift_trips"] == 1000
    assert stats["co2_saving_tonnes"] == pytest.approx(1.2)
    assert stats["co2_value_k"] == pytest.approx(1.2 * 264.192 * (112.01 / 117.47) / 1000)
    assert not stats["insufficient_data"]


def test_j3_opening_year_quinet_price_and_fetched_labels() -> None:
    params = PolicyParameters(bus_gco2e_per_pkm=100, car_gco2e_per_pkm=200, ademe_year=2026)
    scheme = _scheme(removed_car_passenger_km=10_000, displaced_car_trip_km=10, bus_trip_km=10)
    extras = {
        "carbon_parameters": params,
        "carbon_source": {"factor_labels": {"43739": "Renamed bus", "43807": "Renamed car"}},
        "bus_appraisals": {("all", "all", "bus", "ps1"): scheme},
    }
    stats, _, narrative = _carbon_exhibit(pd.DataFrame(), "all", "all", "bus", "France", extras)
    assert stats["co2_saving_tonnes"] == pytest.approx(1)
    assert stats["carbon_price"] == pytest.approx(264.192 * (112.01 / 117.47))
    assert stats["co2_value_k"] * 1000 == pytest.approx(stats["carbon_price"])
    assert stats["price_year"] == 2022 and stats["carbon_valuation_year"] == 2026
    assert "2025 value in 2023 euros" in narrative
    assert "Renamed bus" in narrative and "Renamed car" in narrative


def test_j3_reports_missing_carbon_valuation_and_source_reasons() -> None:
    params = PolicyParameters(vac_eur_per_tco2e=None)
    scheme = _scheme(removed_car_passenger_km=10_000, displaced_car_trip_km=10, bus_trip_km=10)
    stats, _, _ = _carbon_exhibit(pd.DataFrame(), "all", "all", "bus", "France", {
        "carbon_parameters": params,
        "bus_appraisals": {("all", "all", "bus", "ps1"): scheme},
    })
    for field in ("price_year", "carbon_valuation_year", "source"):
        assert stats[field] is None and stats["unavailable"][field]
    for field in ("bus", "car"):
        factors = stats["factors_g_per_pkm"]
        assert factors[field] is None and factors["unavailable"][field]


@pytest.mark.parametrize(
    "share, bus_km, expected", [(None, 8, None), (0.5, None, None), (0, None, 0)]
)
def test_j3_missing_inputs_and_observed_zero(
    share: float | None,
    bus_km: float | None,
    expected: float | None,
) -> None:
    params = PolicyParameters(bus_gco2e_per_pkm=100, car_gco2e_per_pkm=200, ademe_year=2026)
    stats = build_j3_stats(
        pd.DataFrame(),
        params,
        scheme=_scheme(
            baseline_passengers=1000,
            intervention_passengers=3000,
            displaced_car_share=share,
            displaced_car_trip_km=10,
            bus_trip_km=bus_km,
        ),
    )
    assert stats["co2_saving_tonnes"] == expected
    assert bool(stats["unavailable"]) == (expected is None)


def test_j3_uses_exact_filter_and_keeps_negative_net_savings() -> None:
    params = PolicyParameters(bus_gco2e_per_pkm=120, car_gco2e_per_pkm=200, ademe_year=2026)
    scheme = _scheme(removed_car_passenger_km=5000, displaced_car_trip_km=5, bus_trip_km=10)
    scheme = scheme.model_copy(update={"region": "occitanie", "urban_rural": "urban"})
    extras = {
        "carbon_parameters": params,
        "bus_appraisals": {("occitanie", "urban", "bus", "ps1"): scheme},
    }
    areas = pd.DataFrame({"population": [100]})
    stats, chart, _ = _carbon_exhibit(areas, "occitanie", "urban", "bus", "Occitanie", extras)
    assert stats["modal_shift_trips"] == 1000
    assert stats["co2_saving_tonnes"] == pytest.approx(-0.2)
    assert chart["tiles"][1]["unit"] == "€k/yr"
    national, chart, _ = _carbon_exhibit(areas, "all", "all", "bus", "France", extras)
    assert national["co2_saving_tonnes"] is None
    assert chart["empty_reason"] == national["reason"]
