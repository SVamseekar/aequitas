"""France national charts take England's shape (depth contract, FR-D2)."""

from __future__ import annotations

import pandas as pd
import pytest

from aequitas.france.sections import precompute_france
from tests.france.test_sections_nulls import EXTRAS, _base, _row


def _areas() -> pd.DataFrame:
    # i2 joins decile 2 so decile 2 has urban (sqi 20) and rural (sqi 80) IRIS.
    areas = _base()
    areas.loc[areas["iris_code"].eq("i2"), "fedi_decile"] = 2
    return areas.assign(sunday_trips=areas["weekday_trips"] // 2)


def test_d7_is_england_gap_bar_with_cells_and_keeps_coverage_matrix() -> None:
    row = _row(_areas(), "d7_deprivation_urban_rural")
    chart, stats = row["chart_data"], row["stats"]
    assert chart["type"] == "horizontal_bar"
    assert chart["data"] == [{"label": "Decile 2", "value": pytest.approx(-60.0)}]
    assert stats["x_dimension"] == "F-EDI decile"
    assert stats["y_dimension"] == "INSEE density (urban/rural)"
    assert stats["metric_name"] == "service quality index"
    assert stats["best_cell"] == {"label": "Decile 9, Rural", "value": 90.0}
    assert stats["worst_cell"] == {"label": "Decile 1, Urban", "value": 10.0}
    matrix = stats["coverage_by_cell"]
    assert matrix["x_labels"] == ["Urbain", "Rural"] and len(matrix["values"]) == 10


def _row_at(areas: pd.DataFrame, section: str, urban_rural: str) -> dict:
    rows = precompute_france(areas, EXTRAS)
    return next(
        r for r in rows
        if r["section_id"] == section and r["region"] == "all" and r["urban_rural"] == urban_rural
    )


@pytest.mark.parametrize("urban_rural", ["urban", "rural"])
def test_d7_gap_bar_uses_whole_region_not_area_type_filter(urban_rural: str) -> None:
    # England (chart_dispatch._build_heatmap) draws the gap from region_df, unfiltered by type.
    chart = _row_at(_areas(),"d7_deprivation_urban_rural", urban_rural)["chart_data"]
    assert chart["data"] == [{"label": "Decile 2", "value": pytest.approx(-60.0)}]


def test_missing_scope_d7_matrix_carries_scope_reason() -> None:
    from aequitas.france.sections import _missing_scope_sections

    sections = _missing_scope_sections(_base().iloc[0:0], "No IRIS input for X.")
    matrix = sections["d7_deprivation_urban_rural"]["stats"]["coverage_by_cell"]
    assert matrix["unavailable"] == {"values": "No IRIS input for X."}


def test_b3_chart_means_each_column_over_its_own_observed_iris() -> None:
    # England means weekday and Sunday separately; a NULL Sunday does not drop the weekday.
    areas = _areas()
    areas["sunday_trips"] = pd.array([5, None, 0, 15, None, 20], dtype="Int64")
    chart = _row(areas, "b3_weekend_penalty")["chart_data"]
    weekday, sunday = (s["values"] for s in chart["series"])
    assert weekday == [50.0, 70.0, 20.0]  # Bretagne (20+80)/2, Normandie (90+50)/2, Occitanie
    assert sunday == [5.0, 20.0, 7.5]


def test_f2_by_decile_plain_as_england_with_weighted_series_beside_it() -> None:
    areas = _base()
    areas.loc[areas["iris_code"].eq("i3"), "fedi_decile"] = 2  # decile 2: i1 (pop 400), i3 (500)
    areas.loc[areas["iris_code"].eq("i3"), "trips_per_capita"] = 1.0
    stats = _row(areas, "f2_disparity_ratio")["stats"]
    d2 = next(d for d in stats["by_decile"] if d["decile"] == 2)
    w2 = next(d for d in stats["by_decile_weighted"] if d["decile"] == 2)
    assert d2["trips_per_capita"] == pytest.approx((0.2 + 1.0) / 2)
    assert w2["trips_per_capita"] == pytest.approx((0.2 * 400 + 1.0 * 500) / 900)
    plain = {d["decile"]: d["trips_per_capita"] for d in stats["by_decile"]}
    assert stats["most_deprived_value"] == pytest.approx(plain[min(plain)])
    assert stats["least_deprived_value"] == pytest.approx(plain[max(plain)])
    weighted = {d["decile"]: d["trips_per_capita"] for d in stats["by_decile_weighted"]}
    expected = weighted[max(weighted)] / weighted[min(weighted)]
    assert stats["ratio_weighted"] == pytest.approx(expected)


def test_access_reach_mean_is_population_weighted_with_unweighted_kept() -> None:
    reach = pd.DataFrame(
        {
            "iris_code": ["i1", "i2"],
            "dest_type": ["gp", "gp"],
            "t_15": [10.0, 40.0],
            "t_30": [20.0, 80.0],
            "t_45": [30.0, 120.0],
        }
    )
    stats = _row_with(_base(), "a3_walking_distance", reach=reach)["stats"]
    band = stats["reach"]["gp"]["t_15"]
    assert band["mean"] == pytest.approx((10 * 400 + 40 * 300) / 700)
    assert band["mean_unweighted"] == pytest.approx(25.0)
    assert band["n_observed"] == 2
    assert "population-weighted" in stats["reach_weighting"]


def _row_with(areas: pd.DataFrame, section: str, **extras: object) -> dict:
    rows = precompute_france(areas, {**EXTRAS, **extras})
    return next(
        r for r in rows
        if r["section_id"] == section and r["region"] == "all" and r["urban_rural"] == "all"
    )


@pytest.mark.parametrize(
    ("r", "strength", "says"),
    [
        (0.95, "very strong", "very strong positive correlation (|r| ≥ 0.9)"),
        (0.75, "strong", "strong positive correlation (0.7 ≤ |r| < 0.9)"),
        (0.6, "moderate", "moderate positive correlation (0.5 ≤ |r| < 0.7)"),
        (0.4, "weak", "weak positive correlation (0.3 ≤ |r| < 0.5)"),
        (0.2, "negligible", "negligible positive correlation (|r| < 0.3)"),
    ],
)
def test_correlation_band_text_matches_calculator_bands(r: float, strength: str, says: str) -> None:
    from aequitas.intelligence.calculators import _STRENGTH_THRESHOLDS
    from aequitas.intelligence.engine import InsightEngine

    assert next(label for cut, label in _STRENGTH_THRESHOLDS if r >= cut) == strength
    stats = {
        "r": r, "p_value": 0.0001, "n": 500, "n_observations": 500, "strength": strength,
        "direction": "positive", "x_label": "X", "y_label": "Y",
    }
    text = InsightEngine().generate("b5_frequency_deprivation", stats=stats)["narrative"]
    assert says in text
    assert "|r| > 0.5" not in text


def test_d7_without_paired_deciles_or_sqi_gives_reasons() -> None:
    row = _row(_base(), "d7_deprivation_urban_rural")
    assert row["chart_data"]["type"] == "horizontal_bar"
    assert "both urban and rural" in row["chart_data"]["empty_reason"]
    stats = _row(_base().assign(sqi=None), "d7_deprivation_urban_rural")["stats"]
    assert stats["best_cell"] is None and stats["unavailable"]["best_cell"]
    assert stats["worst_cell"] is None and stats["unavailable"]["worst_cell"]


def test_b2_is_grouped_bar_and_first_last_service_are_reasoned_nulls() -> None:
    row = _row(_areas(), "b2_operating_hours")
    chart, stats = row["chart_data"], row["stats"]
    assert chart["type"] == "grouped_bar"
    assert {"categories", "series", "empty_reason"} <= set(chart)
    for field in ("median_first_service", "median_last_service"):
        assert stats[field] is None
        assert "first and last departure times" in stats["unavailable"][field]
    assert [r["name"] for r in stats["by_région"]] == ["Bretagne", "Normandie", "Occitanie"]


def test_b3_is_grouped_bar_of_weekday_and_sunday_departures() -> None:
    row = _row(_areas(), "b3_weekend_penalty")
    chart, stats = row["chart_data"], row["stats"]
    assert chart["type"] == "grouped_bar"
    assert chart["categories"] == ["Bretagne", "Normandie", "Occitanie"]
    assert [s["name"] for s in chart["series"]] == ["Weekday departures", "Sunday departures"]
    assert chart["series"][0]["values"] == [50.0, 70.0, 20.0]
    assert stats["sunday_pct_drop"] == pytest.approx(50.0)
    assert stats["saturday_pct_drop"] is None
    assert "Saturday" in stats["unavailable"]["saturday_pct_drop"]


def test_b3_without_sunday_counts_gives_reasons() -> None:
    row = _row(_base(), "b3_weekend_penalty")
    assert row["stats"]["sunday_pct_drop"] is None
    assert row["stats"]["unavailable"]["sunday_pct_drop"]
    assert row["chart_data"]["empty_reason"]


def test_j3_national_is_horizontal_bar_even_without_regional_values() -> None:
    rows = precompute_france(_areas(), EXTRAS)
    for row in rows:
        if row["section_id"] != "j3_carbon":
            continue
        chart = row["chart_data"]
        if row["region"] == "all":
            assert chart["type"] == "horizontal_bar"
            assert "data" in chart or chart["empty_reason"]
        else:
            assert chart["type"] == "kpi_tiles"


def test_a3_is_england_stacked_bar_of_shares() -> None:
    chart = _row(_areas(), "a3_walking_distance")["chart_data"]
    assert chart["type"] == "stacked_bar" and chart["categories"] == ["Population"]
    within, beyond = (s["values"][0] for s in chart["series"])
    assert within + beyond == pytest.approx(100.0)


def test_every_grouped_and_stacked_bar_carries_categories_and_series() -> None:
    for row in precompute_france(_areas(), EXTRAS):
        chart = row["chart_data"]
        if chart.get("type") in ("grouped_bar", "stacked_bar") and not chart.get("empty_reason"):
            assert {"categories", "series"} <= set(chart), row["section_id"]
            assert all(len(s["values"]) == len(chart["categories"]) for s in chart["series"])


def _scoped(areas: pd.DataFrame, section: str, region: str, ur: str) -> dict:
    return next(
        r for r in precompute_france(areas, EXTRAS)
        if r["section_id"] == section and r["region"] == region and r["urban_rural"] == ur
    )


def _many() -> pd.DataFrame:
    """36 IRIS (six copies of the base rows) so equity statistics are defined."""
    frames = [_areas().assign(iris_code=_areas()["iris_code"] + f"_{k}") for k in range(6)]
    return pd.concat(frames, ignore_index=True)


def test_a4_and_f1_carry_lorenz_points_in_stats() -> None:
    areas = _many()
    for sid in ("a4_coverage_equity", "f1_gini"):
        row = _row(areas, sid)
        lorenz = row["stats"]["lorenz"]
        assert lorenz == row["chart_data"]["curve_points"]
        assert lorenz[0] == {"cum_pop": 0.0, "cum_service": 0.0}
        assert lorenz[-1]["cum_pop"] == pytest.approx(1.0)


def test_lorenz_is_reasoned_null_when_equity_is_insufficient() -> None:
    for sid in ("a4_coverage_equity", "f1_gini"):
        stats = _row(_areas(), sid)["stats"]
        assert stats["lorenz"] is None and stats["unavailable"]["lorenz"]


def test_a5_mean_fedi_score_of_deserts_and_of_scope() -> None:
    # Only i5 (F-EDI score 9) is beyond 400 m; the scope's scores 2,8,1,3,9,5 average 4.7.
    stats = _row(_areas(), "a5_service_deserts")["stats"]
    assert stats["mean_imd_score"] == pytest.approx(9.0)
    assert stats["national_mean_imd"] == pytest.approx(4.7)


def test_a5_without_deserts_gives_reason_for_mean_score() -> None:
    stats = _row(_areas().assign(within_400m=True), "a5_service_deserts")["stats"]
    assert stats["mean_imd_score"] is None and stats["unavailable"]["mean_imd_score"]
    assert stats["national_mean_imd"] == pytest.approx(4.7)


def test_correlation_without_enough_points_keeps_direction_and_strength_reasons() -> None:
    stats = _scoped(_areas(), "d1_coverage_deprivation", "bretagne", "rural")["stats"]
    for field in ("direction", "strength"):
        assert field in stats and stats[field] is None and stats["unavailable"][field]


def test_b2_reads_first_and_last_departures_when_present() -> None:
    areas = _areas().assign(
        first_departure_min=[300, 360, 420, 330, None, 390],
        last_departure_min=[1200, 1260, 1320, 1230, None, 1290],
    )
    row = _row(areas, "b2_operating_hours")
    stats, chart = row["stats"], row["chart_data"]
    assert stats["median_first_service"] == "06:00"
    assert stats["median_last_service"] == "21:00"
    assert "median_first_service" not in stats.get("unavailable", {})
    assert chart["categories"] == ["Bretagne", "Normandie", "Occitanie"]
    assert chart["series"][0]["values"] == [330.0, 390.0, 375.0]
    assert not chart.get("empty_reason")


def test_b3_saturday_drop_from_saturday_trips_when_present() -> None:
    areas = _areas().assign(saturday_trips=_areas()["weekday_trips"] * 0.75)
    stats = _row(areas, "b3_weekend_penalty")["stats"]
    assert stats["saturday_pct_drop"] == pytest.approx(25.0)
    assert "saturday_pct_drop" not in stats["unavailable"]


def test_g2_counts_england_anomaly_types_or_gives_reasons() -> None:
    stats = _row(_areas(), "g2_anomalies")["stats"]
    for field in ("n_positive", "n_inefficiency", "n_policy_failure"):
        assert field in stats
        assert stats[field] is not None or stats["unavailable"][field]


def test_route_clusters_without_enough_routes_emit_england_chart_keys() -> None:
    for sid in ("c6_route_archetypes", "g1_route_clusters"):
        row = _row(_areas(), sid)
        chart, stats = row["chart_data"], row["stats"]
        assert chart["type"] == "scatter_clusters"
        assert {"type", "title", "data", "clusters", "empty_reason"} <= set(chart)
        assert stats["clusters"] == [] and stats["unavailable"]["clusters"]


def test_j3_car_vehicle_km_avoided_is_present_or_reasoned() -> None:
    for row in precompute_france(_areas(), EXTRAS):
        if row["section_id"] == "j3_carbon":
            stats = row["stats"]
            assert "car_vehicle_km_avoided" in stats
            assert stats["car_vehicle_km_avoided"] is not None or (
                stats["unavailable"]["car_vehicle_km_avoided"]
            )


def test_bsa1_region_scope_uses_england_kpi_tiles() -> None:
    from aequitas.france.sections import _single_region_tiles

    chart = _single_region_tiles(
        "bsa1_franchising_readiness",
        {
            "region_name": "Corse", "value": 36.5, "national_avg": 40.0,
            "vs_national_pct": -8.75, "unit": "readiness score (0-100)",
        },
    )
    assert chart["type"] == "kpi_tiles"
    assert [t["label"] for t in chart["tiles"]] == ["Corse", "National average", "vs National"]
    assert chart["tiles"][2] == {"label": "vs National", "value": -8.75, "unit": "%"}
