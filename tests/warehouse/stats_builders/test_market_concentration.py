"""Tests for market_concentration.py — covers c3, bsa2."""
import pandas as pd
import pytest

from aequitas.warehouse.stats_builders.market_concentration import build_market_concentration_stats


def _routes_df():
    # 3 operators in one region: shares 60%, 30%, 10% -> HHI = 3600+900+100 = 4600
    rows = (
        [{"primary_region": "London", "agency_name": "Big Co"}] * 6
        + [{"primary_region": "London", "agency_name": "Mid Co"}] * 3
        + [{"primary_region": "London", "agency_name": "Small Co"}] * 1
    )
    return pd.DataFrame(rows)


def test_c3_computes_hhi_and_top_operator_from_routes():
    stats = build_market_concentration_stats(
        "c3_operator_hhi", routes_df=_routes_df(),
        region_name="London",
    )
    assert stats["hhi"] == pytest.approx(4600.0, abs=0.1)
    assert stats["region_name"] == "London"
    assert stats["top_operator"] == "Big Co"
    assert stats["top_operator_share"] == pytest.approx(60.0, abs=0.1)


def test_bsa2_uses_same_route_based_hhi_as_c3():
    stats = build_market_concentration_stats(
        "bsa2_operator_concentration", routes_df=_routes_df(),
        region_name="London",
    )
    assert stats["hhi"] == pytest.approx(4600.0, abs=0.1)
    assert stats["region_name"] == "London"
    assert stats["top_operator"] == "Big Co"
    assert stats["top_operator_share"] == pytest.approx(60.0, abs=0.1)


def test_empty_inputs_return_empty():
    assert build_market_concentration_stats("c3_operator_hhi", routes_df=pd.DataFrame(), region_name="London") == {}
    assert build_market_concentration_stats("bsa2_operator_concentration", routes_df=pd.DataFrame(), region_name="London") == {}


@pytest.mark.parametrize("section_id", ["c3_operator_hhi", "bsa2_operator_concentration"])
def test_hhi_keeps_full_precision(section_id: str) -> None:
    routes = pd.DataFrame({"agency_name": ["Alpha", "Alpha", "Beta"]})
    stats = build_market_concentration_stats(section_id, routes, "Grand Est")
    assert stats["hhi"] == pytest.approx(10_000 * (4 + 1) / 9, abs=1e-10, rel=0)


@pytest.mark.parametrize("section_id", ["c3_operator_hhi", "bsa2_operator_concentration"])
def test_top_operator_breaks_equal_counts_by_label(section_id: str) -> None:
    routes = pd.DataFrame({"agency_name": ["Zulu", "Alpha", "Aardvark", "Zulu", "Alpha"]})
    stats = build_market_concentration_stats(section_id, routes, "Grand Est")
    assert stats["top_operator"] == "Alpha"
    assert stats["top_operator_share"] == 40.0


@pytest.mark.parametrize("section_id", ["c3_operator_hhi", "bsa2_operator_concentration"])
def test_hhi_narrative_and_band_use_same_rounded_value(section_id: str) -> None:
    from aequitas.intelligence.engine import InsightEngine
    from aequitas.warehouse.precompute import _section_narrative

    engine = InsightEngine()
    border_low = _section_narrative(
        engine,
        section_id,
        "all",
        "all",
        {"hhi": 1500.01, "region_name": "England", "top_operator": "Alpha", "top_operator_share": 70.01},
    )
    assert "**1,500**" in border_low
    assert "**competitive**" in border_low
    assert "moderately concentrated" not in border_low
    assert "**70.0%**" in border_low
    assert "At over 70% market share" not in border_low

    border_high = _section_narrative(
        engine,
        section_id,
        "all",
        "all",
        {"hhi": 2500.01, "region_name": "England", "top_operator": "Alpha", "top_operator_share": 40.0},
    )
    assert "**2,500**" in border_high
    assert "**moderately concentrated**" in border_high
    assert "highly concentrated" not in border_high

    displayed_moderate = _section_narrative(
        engine,
        section_id,
        "all",
        "all",
        {"hhi": 1500.4, "region_name": "England", "top_operator": "Alpha", "top_operator_share": 40.0},
    )
    assert "**moderately concentrated**" in displayed_moderate
    assert "**1,500.4**" in displayed_moderate
    assert "moderately competitive" not in displayed_moderate
    assert "**competitive**" not in displayed_moderate

    displayed_high = _section_narrative(
        engine,
        section_id,
        "all",
        "all",
        {"hhi": 2500.4, "region_name": "England", "top_operator": "Alpha", "top_operator_share": 40.0},
    )
    assert "**highly concentrated**" in displayed_high
    assert "**2,500.4**" in displayed_high
    assert "moderately concentrated" not in displayed_high
