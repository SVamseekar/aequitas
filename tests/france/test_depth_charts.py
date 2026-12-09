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
    assert stats["best_cell"] == {"label": "Decile 9, rural", "value": 90.0}
    assert stats["worst_cell"] == {"label": "Decile 1, urban", "value": 10.0}
    matrix = stats["coverage_by_cell"]
    assert matrix["x_labels"] == ["Urbain", "Rural"] and len(matrix["values"]) == 10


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
