"""Ireland briefing: distinct exhibits, omit has no chart, narratives name the filter."""

import pandas as pd
import pytest

from aequitas.ireland.process import build_ireland_areas
from aequitas.ireland.sections import CATALOGUE, OMIT, precompute_ireland


def _areas():
    rows = []
    for i, (sa, region, urban, pop, hp, trips, lat, lon) in enumerate(
        [
            ("SA001", "cork", "urban", 400, -12.0, 8.0, 51.90, -8.47),
            ("SA002", "cork", "rural", 300, 4.0, 0.0, 51.80, -8.90),
            ("SA003", "dublin", "urban", 500, -20.0, 20.0, 53.35, -6.26),
            ("SA004", "dublin", "urban", 450, 10.0, 0.0, 53.32, -6.30),
            ("SA005", "kerry", "rural", 200, 6.0, 0.0, 52.06, -9.51),
            ("SA006", "kerry", "rural", 180, -4.0, 1.0, 52.10, -9.40),
        ]
    ):
        rows.append(
            {
                "sa_code": sa,
                "name": sa,
                "lat": lat,
                "lon": lon,
                "population": pop,
                "hp_relative": hp,
                "region": region,
                "area_km2": 0.5 if urban == "urban" else 8.0,
            }
        )
    areas = pd.DataFrame(rows)
    stops = pd.DataFrame(
        [
            {"stop_id": "T1", "stop_name": "Cork", "stop_lat": 51.9001, "stop_lon": -8.4701},
            {"stop_id": "T2", "stop_name": "Dublin", "stop_lat": 53.3501, "stop_lon": -6.2601},
        ]
    )
    return build_ireland_areas(areas=areas, stops=stops)


REQUIRED_TYPES = {
    "f1_gini": "lorenz_curve",
    "f2_disparity_ratio": "scatter_regression",
    "a3_walking_distance": "stacked_bar",
    "a4_coverage_equity": "lorenz_curve",
    "a7_investment_gap": "horizontal_bar",
    "c1_route_length": "histogram",
    "c2_stops_per_route": "histogram",
    "c5_length_vs_frequency": "scatter_regression",
    "c7_network_topology": "horizontal_bar",
    "bsa2_operator_concentration": "gauge",
    "a5_service_deserts": "choropleth",
    "a6_urban_rural_gap": "scatter_regression",
    "c3_operator_hhi": "gauge",
    "d1_coverage_deprivation": "scatter_regression",
    "d7_deprivation_urban_rural": "heatmap",
    "b1_frequency": "box_violin",
    "b2_operating_hours": "stacked_bar",
    "b3_weekend_penalty": "stacked_bar",
    "ps5_scenario_comparison": "table",
    "bsa3_tier_distribution": "grouped_bar",
}


def test_catalogue_exhibits_distinct_and_omit_empty():
    extras = {
        "hhi": 896.0,
        "n_agencies": 4,
        "n_routes": 20,
        "mean_stops_per_route": 12.0,
        "stops_per_route": [4, 8, 12, 20, 30],
        "agencies": [
            {"name": "Dublin Bus", "n_routes": 10},
            {"name": "Bus Éireann", "n_routes": 6},
        ],
    }
    rows = precompute_ireland(_areas(), extras)
    national = [r for r in rows if r["region"] == "all" and r["urban_rural"] == "all"]
    by_id = {r["section_id"]: r for r in national}
    assert set(by_id) == set(CATALOGUE)

    for sid, expected in REQUIRED_TYPES.items():
        assert by_id[sid]["chart_data"].get("type") == expected, sid
    assert by_id["j2_bcr"]["chart_data"]["empty_reason"].startswith("Appraisal unavailable:")

    for sid, action in CATALOGUE.items():
        if action == OMIT or by_id[sid]["stats"].get("omit"):
            assert by_id[sid]["chart_data"] == {}
            assert by_id[sid]["stats"].get("omit") is True
            assert by_id[sid]["narrative"]

    # Lorenz has people in the title
    assert "people" in by_id["f1_gini"]["chart_data"]["title"].lower()
    # HHI is a gauge, not routes-per-agency bars
    assert by_id["c3_operator_hhi"]["chart_data"]["type"] != "horizontal_bar"
    # Access encodings are not three county bars
    access_types = {
        by_id[s]["chart_data"].get("type")
        for s in ("a3_walking_distance", "a5_service_deserts", "a6_urban_rural_gap")
    }
    assert "choropleth" in access_types
    assert access_types != {"horizontal_bar"}

    cork = next(r for r in rows if r["section_id"] == "a3_walking_distance" and r["region"] == "cork" and r["urban_rural"] == "all")
    dublin = next(r for r in rows if r["section_id"] == "a3_walking_distance" and r["region"] == "dublin" and r["urban_rural"] == "all")
    assert "Cork" in cork["narrative"]
    assert "Dublin" in dublin["narrative"]
    assert "Key finding" in cork["narrative"]
    assert "n_lsoas" not in cork["stats"]

    f1 = by_id["f1_gini"]
    assert f1["stats"]["palma"] is None
    assert f1["stats"]["concentration_index"] is None

    banned = ("BODS", "IMD", "LSOA", "TAG", "BSA", "DfT", "clone bars", "18 clone")
    for r in (cork, dublin, by_id["d7_deprivation_urban_rural"], by_id["d1_coverage_deprivation"]):
        text = r["narrative"]
        for word in banned:
            assert word not in text, word
        assert "Key finding" in text
        assert any(ch.isdigit() for ch in text)
        assert place_word(r) in text


def place_word(row):
    if row.get("region") == "cork":
        return "Cork"
    if row.get("region") == "dublin":
        return "Dublin"
    return "Republic"


def test_empty_filter_is_one_sentence():
    extras = {"hhi": 100.0}
    rows = precompute_ireland(_areas(), extras)
    empty = [r for r in rows if r["region"] == "dublin" and r["urban_rural"] == "rural"]
    # Dublin fixture is urban-only; rural Dublin should be empty.
    if empty:
        a3 = next(r for r in empty if r["section_id"] == "a3_walking_distance")
        assert a3["chart_data"] == {}
        assert "No Small Areas" in a3["narrative"]


def test_f3_ethnicity_exhibit_names_filter_and_n():
    areas = _areas()
    areas = areas.copy()
    areas["eth_total"] = [100, 80, 120, 90, 40, 30]
    areas["eth_white_irish"] = [70, 60, 40, 50, 30, 20]
    areas["non_white_irish_share"] = 1 - areas["eth_white_irish"] / areas["eth_total"]
    areas["eth_traveller"] = [2, 1, 5, 1, 1, 1]
    areas["eth_other_white"] = [10, 8, 30, 15, 4, 3]
    areas["eth_black"] = [8, 4, 20, 10, 2, 2]
    areas["eth_asian"] = [6, 4, 15, 8, 2, 2]
    areas["eth_other"] = [4, 3, 10, 6, 1, 2]
    rows = precompute_ireland(areas, {"hhi": 896.0, "n_agencies": 2, "n_routes": 10, "agencies": []})
    f3 = next(r for r in rows if r["section_id"] == "f3_ethnic_access" and r["region"] == "all" and r["urban_rural"] == "all")
    assert f3["chart_data"]["type"] == "scatter_regression"
    assert f3["chart_data"]["sample_size"] == 6
    assert "Republic" in f3["narrative"]
    assert "n=6" in f3["narrative"]
    assert f3["stats"]["n_with"] == 6
    assert f3["stats"]["n_without"] == 0
    assert f3["stats"]["r"] is not None
    assert f3["stats"]["groups"]
    text = f3["narrative"]
    for word in ("BODS", "IMD", "LSOA", "TAG", "BSA"):
        assert word not in text


def test_ie1_uses_england_exhibit_shapes_and_excludes_unknown_pairs():
    from aequitas.ireland.sections import _IE1_CORRELATIONS

    areas = _areas()
    areas["weekday_trips"] = [1, 2, 3, None, 8, 0]
    areas["trips_per_capita"] = [1, 2, 3, 0, 4, 0]
    areas["sqi"] = [1, 2, 3, 0, 4, 0]
    for x, _, _, _ in _IE1_CORRELATIONS.values():
        areas[x] = [1, 3, 2, 6, 4, None]
    rows = precompute_ireland(areas)
    national = {r["section_id"]: r for r in rows if r["region"] == r["urban_rural"] == "all"}
    for sid, (_, y, _, _) in _IE1_CORRELATIONS.items():
        row = national[sid]
        stats, chart = row["stats"], row["chart_data"]
        n = 5 if y == "stops_per_1k" else 4
        assert stats["n"] == stats["n_observations"] == chart["sample_size"] == n
        assert round(stats["r"], 4) == chart["r"] and round(stats["p_value"], 6) == chart["p_value"]
        assert chart["type"] == "scatter_regression" and chart["regression_line"]
        assert {"strength", "direction", "x_label", "y_label"} <= stats.keys()
        assert "Sources" in row["narrative"]
    density = national["a2_stop_density"]
    assert {"best", "worst", "ranking", "national_avg", "unit"} <= density["stats"].keys()
    assert density["chart_data"]["type"] == "horizontal_bar"
    assert [row["rank"] for row in density["chart_data"]["data"]] == [1, 2, 3]
    county = next(r for r in rows if r["section_id"] == "a2_stop_density"
                  and r["region"] == "cork" and r["urban_rural"] == "all")
    assert county["chart_data"]["type"] == "kpi_tiles"
    assert county["stats"]["national_avg"] == density["stats"]["national_avg"]


def test_ie1_undefined_pearson_is_null():
    areas = _areas()
    areas["median_gross_income_eur"] = 60_000
    areas["weekday_trips"] = 1
    areas["trips_per_capita"] = areas["weekday_trips"] / areas["population"]
    rows = precompute_ireland(areas)
    income = next(r for r in rows if r["section_id"] == "d5_coverage_income"
                  and r["region"] == r["urban_rural"] == "all")
    assert income["stats"]["n"] == 6
    assert income["stats"]["insufficient_data"]
    assert income["stats"]["r"] is income["stats"]["p_value"] is None
    assert income["chart_data"] == {}


def test_a2_narrative_states_unweighted_county_mean_and_d9d_cites_source():
    areas = _areas()
    areas["weekday_trips"] = [1, 2, 3, 4, 5, 6]
    areas["trips_per_capita"] = areas["weekday_trips"] / areas["population"]
    areas["sqi"] = [10, 20, 30, 40, 50, 60]
    areas["environment_score"] = [20.0, 40.0, 60.0, 80.0, 10.0, 30.0]
    areas["air_quality_source"] = "airquality_ie_stations"
    rows = precompute_ireland(areas)
    national = {r["section_id"]: r for r in rows if r["region"] == r["urban_rural"] == "all"}
    a2_text = national["a2_stop_density"]["narrative"]
    assert "unweighted" in a2_text.lower()
    assert "each county mean gives its small areas equal weight" in a2_text.lower()

    d9d_text = national["d9d_environment_access"]["narrative"]
    assert "airquality.ie" in d9d_text
    assert "µg/m³" in d9d_text
    assert "25 km" in d9d_text
    assert "10 km" in d9d_text
    assert "inverse-distance" in d9d_text.lower()
    assert "station type is not published" in d9d_text.lower()

    areas["air_quality_source"] = "eea_interpolated_grid"
    rows_eea = precompute_ireland(areas)
    d9d_eea = next(
        r for r in rows_eea if r["section_id"] == "d9d_environment_access" and r["region"] == r["urban_rural"] == "all"
    )
    assert "EEA 1 km" in d9d_eea["narrative"]

    areas["air_quality_source"] = "eea_rimm_1km_epa_residual"
    rows_rimm = precompute_ireland(areas)
    d9d_rimm = next(
        r for r in rows_rimm if r["section_id"] == "d9d_environment_access" and r["region"] == r["urban_rural"] == "all"
    )
    rimm_text = d9d_rimm["narrative"]
    for expected in ("EEA-HE RIMM", "19566932", "1 km", "2022", "EPSG:3035", "zonal mean"):
        assert expected in rimm_text
    assert "grid only for NO₂" in rimm_text
    assert "Grid + residual IDW  24  0.722   0.752" in rimm_text
    assert "within 3 km" in rimm_text


def test_ie1_correlation_stores_full_precision_and_keeps_narrative_display() -> None:
    from scipy.stats import pearsonr
    from aequitas.ireland.sections import _ie1_correlation, _ie1_values

    areas = pd.DataFrame({
        "sa_code": ["S1", "S2", "S3", "S4", "S5"],
        "region": ["dublin"] * 5,
        "saps_population": [100] * 5,
        "weekday_trips": [10] * 5,
        "hp_relative": [1.0, 2.0, 3.0, 4.0, 5.0],
        "stops_per_1k": [1.0, 5.0, 2.0, 6.0, 4.0],
    })
    expected = pearsonr(areas["hp_relative"], areas["stops_per_1k"])
    stats, chart, narrative = _ie1_correlation(
        _ie1_values(areas), "d1_coverage_deprivation", "Dublin", pobal_at_sa=True,
    )
    assert stats["r"] == expected.statistic
    assert stats["p_value"] == expected.pvalue
    assert f"Pearson r = {round(expected.statistic, 4):.4f}" in narrative
    assert chart["r"] == round(expected.statistic, 4)


def test_ie1_correlation_strength_matches_rounded_r_and_hhi_narrative_matches_display() -> None:
    import math
    import numpy as np
    from aequitas.ireland.sections import _ie1_correlation, _ie1_values, precompute_ireland

    target_r = 0.29996
    a = np.array([-1.0, 0.0, 1.0, 0.0])
    b = np.array([0.0, -1.0, 0.0, 1.0])
    y = target_r * a + math.sqrt(1.0 - target_r * target_r) * b
    areas = pd.DataFrame({
        "sa_code": ["S1", "S2", "S3", "S4"],
        "region": ["dublin"] * 4,
        "urban_rural": ["urban"] * 4,
        "within_400m": [True] * 4,
        "population": [100.0] * 4,
        "saps_population": [100] * 4,
        "weekday_trips": [10] * 4,
        "trips_per_capita": [0.1, 0.2, 0.3, 0.4],
        "sqi": [50.0] * 4,
        "stop_count": [2] * 4,
        "area_km2": [1.0] * 4,
        "hp_decile": [5] * 4,
        "hp_relative": a,
        "stops_per_1k": y,
    })
    stats, _, narrative = _ie1_correlation(
        _ie1_values(areas), "d1_coverage_deprivation", "Dublin", pobal_at_sa=True,
    )
    assert stats["r"] == pytest.approx(target_r, abs=1e-12)
    assert stats["strength"] == "weak"
    assert "Pearson r = 0.3000" in narrative

    rows = precompute_ireland(areas, {"hhi": 1500.4, "n_agencies": 2, "n_routes": 10, "agencies": []})
    by_id = {row["section_id"]: row for row in rows if row["region"] == "all" and row["urban_rural"] == "all"}
    assert "1,500.4" in by_id["c3_operator_hhi"]["narrative"]
    assert "1,500.4" in by_id["bsa2_operator_concentration"]["narrative"]
