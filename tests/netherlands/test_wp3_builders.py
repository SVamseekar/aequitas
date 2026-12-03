"""WP-3: shared correlation, equity and carbon builders on NL buurt frames."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from aequitas.analytics.appraisal import Scheme, parameters
from aequitas.core.constants import TAG
from aequitas.netherlands.sections import precompute_netherlands
from aequitas.warehouse.stats_builders.correlation import build_correlation_stats
from aequitas.warehouse.stats_builders.economic import build_economic_stats
from aequitas.warehouse.stats_builders.equity import build_deprivation_stats

from .test_sections import _toy_areas

EXTRAS = {"mode": "bus", "hhi": 1333.0, "n_agencies": 26, "n_routes": 3047, "agencies": [], "stops_per_route": [5, 10, 20]}

NL_PAIRS = {
    "b5_frequency_deprivation": ("ses_score", "sqi"),
    "d1_coverage_deprivation": ("ses_score", "stops_per_1k"),
    "d2_coverage_unemployment": ("unemp_rate", "trips_per_capita"),
    "d3_coverage_car": ("no_car_share", "trips_per_capita"),
    "d4_coverage_elderly": ("elderly_share", "trips_per_capita"),
    "d5_coverage_income": ("income", "trips_per_capita"),
    "d9a_health_access": ("wmo_share", "trips_per_capita"),
    "d9b_employment_access": ("non_employment_share", "trips_per_capita"),
    "d9e_barriers_access": ("huur_share", "trips_per_capita"),
    "f3_ethnic_access": ("buiten_europa_share", "stops_per_1k"),
}


def _areas() -> pd.DataFrame:
    areas = _toy_areas()
    rng = np.random.default_rng(3)
    for col in ("unemp_rate", "no_car_share", "elderly_share", "income", "wmo_share", "huur_share",
                "buiten_europa_share", "trips_per_capita", "stops_per_1k"):
        areas[col] = rng.uniform(0.01, 1.0, len(areas))
    areas["labour_part"] = rng.uniform(40, 90, len(areas))
    return areas


def _rows(areas: pd.DataFrame, extras: dict | None = None) -> dict:
    rows = precompute_netherlands(areas, extras or EXTRAS)
    return {(r["region"], r["urban_rural"], r["section_id"]): r for r in rows}


def _scheme(region: str = "all", **annual) -> Scheme:
    values = {
        "real_wage_growth": 0, "time_saved_hours": 0, "net_other_external_benefits": 0,
        "carbon_market_price_factor": 1.2, "removed_car_km": 1_000_000,
        "added_bus_passenger_km": 500_000, "removed_car_passenger_km": 1_400_000,
        "displaced_car_trip_km": 7,
    } | annual
    return Scheme(
        country="netherlands", scenario="ps1", region=region, urban_rural="all", mode="bus",
        opening_year=2030, price_year=2021, years=10, wlo="hoog_snel", annual=values,
        source_title="Test study", url="https://example.org/study", table_page="p. 1",
    )


# ------------------------------------------------------------------ correlation


@pytest.mark.parametrize("sid", NL_PAIRS)
def test_nl_correlation_excludes_null_pairs_and_never_zero_fills(sid: str) -> None:
    x, y = NL_PAIRS[sid]
    df = pd.DataFrame({x: [1.0, 2.0, 3.0, 4.0, None, None], y: [2.0, 4.0, 5.0, 9.0, 100.0, 200.0]})
    stats = build_correlation_stats(sid, df, country="netherlands")
    assert stats["n"] == 4
    assert stats["r"] == pytest.approx(np.corrcoef([1, 2, 3, 4], [2, 4, 5, 9])[0, 1], abs=1e-4)
    assert {"p_value", "strength", "direction"} <= set(stats)
    assert "IMD" not in stats["x_label"] + stats["y_label"]


@pytest.mark.parametrize("values", [[1.0, 2.0, None, None], [5.0, 5.0, 5.0, 5.0]])
def test_nl_correlation_unidentified_is_null_not_nan(values: list) -> None:
    df = pd.DataFrame({"ses_score": values, "stops_per_1k": [1.0, 2.0, 3.0, 4.0]})
    stats = build_correlation_stats("d1_coverage_deprivation", df, country="netherlands")
    assert stats["r"] is None and stats["p_value"] is None
    assert stats["insufficient_data"] is True


def test_england_correlation_columns_are_unchanged() -> None:
    df = pd.DataFrame({"ses_score": [1.0, 2.0, 3.0], "stops_per_1k": [1.0, 2.0, 4.0]})
    assert build_correlation_stats("d1_coverage_deprivation", df) == {"insufficient_data": True, "n_observations": 0}
    england = pd.DataFrame({"imd_score": [1.0, 2.0, 3.0, 4.0], "stops_per_1k": [2.0, 4.0, 5.0, 9.0]})
    stats = build_correlation_stats("d1_coverage_deprivation", england)
    assert stats["n"] == 4
    assert stats["r"] == pytest.approx(np.corrcoef(england["imd_score"], england["stops_per_1k"])[0, 1], abs=1e-4)


# ------------------------------------------------------------------ equity


def test_nl_deprivation_stats_drop_null_ses() -> None:
    n = 40
    df = pd.DataFrame({
        "ses_decile": pd.array([None if i % 4 == 0 else (i % 10) + 1 for i in range(n)], dtype="Int64"),
        "trips_per_capita": [1.0 + i % 7 for i in range(n)],
        "population": [1000] * n,
    })
    stats = build_deprivation_stats(df, "ses_decile")
    assert stats == build_deprivation_stats(df.dropna(subset=["ses_decile"]), "ses_decile")
    assert stats["concentration_index"] is not None


# ------------------------------------------------------------------ carbon


def test_nl_j3_without_scheme_is_null_with_reason_and_cites_factors() -> None:
    legacy = pd.DataFrame({"modal_shift_co2_net_saving_kg": [5000.0], "modal_shift_car_trips_replaced": [10.0]})
    stats = build_economic_stats("j3_carbon", legacy, "Utrecht", country="netherlands")
    assert stats["co2_saving_tonnes"] is stats["co2_value_k"] is None
    assert stats["carbon_price"] is stats["modal_shift_trips"] is None
    assert stats["insufficient_data"] is True and stats["reason"]
    assert stats["currency"] == "EUR" and stats["scope"] == "Utrecht"
    sources = stats["parameter_sources"]
    for key in ("car_factor", "bus_factor", "drt_factor", "carbon", "carbon_growth"):
        assert sources[key] == parameters("netherlands")[key].model_dump()


def test_nl_j3_scheme_uses_yaml_factors_and_wlo_price() -> None:
    stats = build_economic_stats("j3_carbon", None, "Utrecht", country="netherlands", scheme=_scheme())
    tonnes = (1_000_000 * 0.19 - 500_000 * 0.104) / 1000
    # WLO Hoog/Snel: 2025 level EUR 117, 2.8% a year to 2030, basis to market price 1.2.
    price = 117 * 1.028**5 * 1.2
    assert stats["co2_saving_tonnes"] == pytest.approx(tonnes)
    assert stats["carbon_price"] == pytest.approx(price)
    assert stats["co2_value_k"] == pytest.approx(tonnes * price / 1000)
    assert stats["modal_shift_trips"] == pytest.approx(200_000)
    assert stats["price_year"] == 2021 and stats["opening_year"] == 2030
    assert stats["insufficient_data"] is False and stats["reason"] is None


def test_nl_j3_keeps_tonnes_but_no_money_without_market_price_factor() -> None:
    scheme = _scheme(carbon_market_price_factor=None)
    stats = build_economic_stats("j3_carbon", None, "Utrecht", country="netherlands", scheme=scheme)
    assert stats["co2_saving_tonnes"] == pytest.approx(138.0)
    assert stats["co2_value_k"] is stats["carbon_price"] is None
    assert stats["unavailable"]["co2_value_k"]


def test_england_j3_payload_keys_are_unchanged() -> None:
    df = pd.DataFrame({"modal_shift_co2_net_saving_kg": [1000.0], "modal_shift_car_trips_replaced": [2.0]})
    stats = build_economic_stats("j3_carbon", df, "London")
    assert set(stats) == {"co2_saving_tonnes", "co2_value_k", "scope", "carbon_price", "modal_shift_trips"}
    price = TAG().carbon_value_central_2025
    assert stats["co2_saving_tonnes"] == 1.0
    assert stats["carbon_price"] == price
    assert stats["co2_value_k"] == pytest.approx(price / 1000)


def test_nl_j3_zero_net_tonnes_keeps_carbon_price() -> None:
    stats = build_economic_stats("j3_carbon", None, "Utrecht", country="netherlands",
                                 scheme=_scheme(net_tonnes_saved=0))
    assert stats["co2_saving_tonnes"] == 0 and stats["co2_value_k"] == 0
    assert stats["carbon_price"] == pytest.approx(117 * 1.028**5 * 1.2)


# ------------------------------------------------------------------ wiring


def test_nl_sections_emit_full_correlation_stats() -> None:
    areas = _areas()
    rows = _rows(areas)
    for sid, (x, y) in NL_PAIRS.items():
        stats = rows[("all", "all", sid)]["stats"]
        frame = areas.assign(non_employment_share=100 - areas["labour_part"])
        expected = build_correlation_stats(sid, frame, country="netherlands")
        assert {k: stats[k] for k in expected} == expected, sid
        assert stats["insufficient_data"] is False
        assert f"n = {expected['n']:,}" in rows[("all", "all", sid)]["narrative"], sid
        chart = rows[("all", "all", sid)]["chart_data"]
        assert chart["type"] == "scatter_regression" and chart["y_label"] == expected["y_label"], sid
    assert rows[("all", "all", "d1_coverage_deprivation")]["stats"]["n"] == int(areas["ses_score"].notna().sum())


def test_nl_sections_unjoined_column_stays_omitted() -> None:
    rows = _rows(_toy_areas())
    stats = rows[("all", "all", "d5_coverage_income")]["stats"]
    assert stats["omit"] is True and "r" not in stats
    assert rows[("all", "all", "d9c_crime_access")]["stats"]["omit"] is True


def test_nl_j3_section_is_empty_with_reason_without_scheme() -> None:
    rows = _rows(_toy_areas())
    for region in ("all", "utrecht"):
        row = rows[(region, "all", "j3_carbon")]
        assert row["stats"]["co2_saving_tonnes"] is None and "omit" not in row["stats"]
        assert row["chart_data"]["empty_reason"] == row["stats"]["reason"]
        assert row["stats"]["reason"] in row["narrative"]
        assert "£" not in row["narrative"]
    assert rows[("all", "all", "j3_carbon")]["chart_data"]["type"] == "horizontal_bar"
    assert rows[("all", "all", "j3_carbon")]["stats"]["title"] == "Carbon reduction from modal shift"


def test_nl_j3_section_renders_verified_schemes() -> None:
    studies = {
        (slug, "all", "bus", "ps1"): _scheme(slug) for slug in ("all", "utrecht", "groningen")
    }
    rows = _rows(_toy_areas(), EXTRAS | {"bus_appraisals": studies})
    national = rows[("all", "all", "j3_carbon")]
    assert national["chart_data"]["type"] == "horizontal_bar"
    assert {d["label"] for d in national["chart_data"]["data"]} == {"Utrecht", "Groningen"}
    assert "138" in national["narrative"] and "€" in national["narrative"]
    local = rows[("utrecht", "all", "j3_carbon")]
    assert local["chart_data"]["type"] == "kpi_tiles"
    assert local["chart_data"]["tiles"][0]["value"] == pytest.approx(138.0)
    assert rows[("limburg", "all", "j3_carbon")]["stats"]["co2_saving_tonnes"] is None


def _utrecht_j3_narrative(**annual) -> str:
    studies = {("utrecht", "all", "bus", "ps1"): _scheme("utrecht", **annual)}
    rows = _rows(_toy_areas(), EXTRAS | {"bus_appraisals": studies})
    return rows[("utrecht", "all", "j3_carbon")]["narrative"]


def test_nl_j3_narrative_reports_a_net_increase_as_an_increase() -> None:
    narrative = _utrecht_j3_narrative(removed_car_km=0)
    assert "adds a net 52.0 t CO₂e" in narrative
    assert "saves a net" not in narrative


def test_nl_j3_charts_do_not_show_a_net_increase_as_saved() -> None:
    studies = {
        (slug, "all", "bus", "ps1"): _scheme(slug, removed_car_km=0) for slug in ("all", "utrecht", "groningen")
    }
    rows = _rows(_toy_areas(), EXTRAS | {"bus_appraisals": studies})
    national = rows[("all", "all", "j3_carbon")]["chart_data"]
    assert "saved" not in national["x_label"] and "negative = added" in national["x_label"]
    assert "reduction" not in national["title"]
    assert [d["value"] for d in national["data"]] == pytest.approx([-52.0, -52.0])
    local = rows[("utrecht", "all", "j3_carbon")]["chart_data"]
    tonnes, money = local["tiles"][:2]
    assert tonnes["label"] == "Net CO₂e added" and tonnes["value"] == pytest.approx(52.0)
    assert money["label"] == "Carbon cost of added emissions" and money["value"] > 0
    assert "reduction" not in local["title"]


def test_nl_j3_narrative_does_not_credit_national_factors_for_scheme_tonnes() -> None:
    narrative = _utrecht_j3_narrative(net_tonnes_saved=42)
    assert "42.0" in narrative
    assert "where the scheme supplies none" in narrative
