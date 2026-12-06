"""Tests for equity.py — covers f1, a4, f2."""
import math

import pandas as pd
import pytest

from aequitas.warehouse.stats_builders.equity import build_equity_stats


def _equity_df():
    # 30 LSOAs, three per IMD decile, trips_per_capita increasing with affluence
    # (decile 1 = most deprived -> lowest trips; decile 10 = least deprived -> highest)
    deciles = [d for d in range(1, 11) for _ in range(3)]
    return pd.DataFrame({
        "lsoa_cd": [f"E01{i:06d}" for i in range(1, 31)],
        "imd_decile": deciles,
        "trips_per_capita": [float(d) for d in deciles],
        "population": [1000] * 30,
    })


def test_f1_gini_computes_live_distribution_stats():
    stats = build_equity_stats("f1_gini", equity_df=_equity_df())
    assert 0.0 < stats["gini"] < 1.0
    assert stats["palma"] > 0
    assert isinstance(stats["concentration_index"], float)
    assert stats["n_lsoas"] == 30


def test_a4_matches_f1_identical_computation():
    df = _equity_df()
    assert build_equity_stats("a4_coverage_equity", equity_df=df) == build_equity_stats("f1_gini", equity_df=df)


def test_f2_disparity_ratio_least_over_most_deprived():
    stats = build_equity_stats("f2_disparity_ratio", equity_df=_equity_df())
    assert stats["most_deprived_value"] == pytest.approx(1.0)
    assert stats["least_deprived_value"] == pytest.approx(10.0)
    assert stats["ratio"] == pytest.approx(10.0)
    assert stats["unit"] == "trips per capita"
    assert 0.0 < stats["bottom_20_pct"] < 100.0


def test_returns_empty_for_degenerate_single_decile_sample():
    df = _equity_df()
    df["imd_decile"] = 5  # collapse to a single decile -> Gini/ratio undefined
    assert build_equity_stats("f1_gini", equity_df=df) == {}
    assert build_equity_stats("f2_disparity_ratio", equity_df=df) == {}


def test_empty_df_returns_empty():
    empty = pd.DataFrame()
    assert build_equity_stats("f1_gini", equity_df=empty) == {}
    assert build_equity_stats("f2_disparity_ratio", equity_df=empty) == {}


def test_zero_population_does_not_produce_nan():
    df = _equity_df()
    df["population"] = 0
    stats = build_equity_stats("f1_gini", equity_df=df)
    assert stats["concentration_index"] is None
    assert stats["gini"] == 0.0
    assert stats["palma"] is None
    assert not any(isinstance(v, float) and math.isnan(v) for v in stats.values())


def test_f2_disparity_ratio_undefined_when_p10_is_zero():
    """A15: zero baseline in the most-deprived decile must not produce ratio=0."""
    df = _equity_df()
    df.loc[df["imd_decile"] == 1, "trips_per_capita"] = 0.0
    stats = build_equity_stats("f2_disparity_ratio", equity_df=df)
    assert stats["most_deprived_value"] == pytest.approx(0.0)
    assert stats["ratio"] is None
    assert stats["ratio_undefined"] is True


def test_f1_gini_insufficient_data_below_minimum_lsoa_count():
    """A18: small samples (n < 30) must not produce an out-of-range Gini."""
    df = pd.DataFrame({
        "lsoa_cd": [f"E0100000{i}" for i in range(1, 11)],
        "imd_decile": list(range(1, 11)),
        "trips_per_capita": [10.0, 1.0, 9.0, 2.0, 8.0, 3.0, 7.0, 4.0, 6.0, 5.0],
        "population": [1000] * 10,
    })
    stats = build_equity_stats("f1_gini", equity_df=df)
    assert stats == {"insufficient_data": True, "n_lsoas": 10}


def test_f1_gini_normal_case_unaffected_by_min_lsoa_guard():
    """Sanity: n >= 30, p10 > 0 still returns full distribution stats as before."""
    df = pd.DataFrame({
        "lsoa_cd": [f"E0100{i:04d}" for i in range(30)],
        "imd_decile": [(i % 10) + 1 for i in range(30)],
        "trips_per_capita": [float((i % 10) + 1) for i in range(30)],
        "population": [1000] * 30,
    })
    stats = build_equity_stats("f1_gini", equity_df=df)
    assert "insufficient_data" not in stats
    assert 0.0 <= stats["gini"] <= 1.0
    assert stats["n_lsoas"] == 30


@pytest.mark.parametrize("country", ["england", "ireland", "netherlands", "france"])
def test_country_decile_orientation(country: str) -> None:
    """Ten equally populated deciles with service falling from 10 to 1 give CI -0.3."""
    from aequitas.france.process import fedi_decile_from_score
    from aequitas.france.sections import precompute_france
    from aequitas.ireland.process import hp_decile_from_relative
    from aequitas.ireland.sections import precompute_ireland
    from aequitas.netherlands.process import ses_decile_from_score
    from aequitas.netherlands.sections import precompute_netherlands

    service = pd.Series(range(10, 0, -1), dtype=float)
    areas = pd.DataFrame({
        "population": 100.0, "trips_per_capita": service,
        "within_400m": True, "urban_rural": "urban", "sqi": 50.0,
        "stop_count": 2, "stops_per_1k": 20.0, "area_km2": 1.0,
        "weekday_trips": service * 100, "evening_isolated": False,
        "sunday_desert": False, "sunday_trips": 10,
        "lat": 52.0, "lon": 4.5, "name": [f"test {i}" for i in range(10)],
    })
    if country == "england":
        # load_imd copies the source decile column (1 = most deprived).
        areas["imd_decile"] = range(1, 11)
        stats = build_equity_stats("f1_gini", pd.concat([areas] * 3, ignore_index=True))
    else:
        rank_col, score_col, score, make_decile, area_col, region, precompute = {
            "ireland": ("hp_decile", "hp_relative", -service, hp_decile_from_relative,
                        "sa_code", "dublin", precompute_ireland),
            "netherlands": ("ses_decile", "ses_score", -service, ses_decile_from_score,
                            "buurt_code", "noord-holland", precompute_netherlands),
            "france": ("fedi_decile", "fedi_score", service, fedi_decile_from_score,
                       "iris_code", "ile-de-france", precompute_france),
        }[country]
        areas[score_col] = score
        areas[rank_col] = make_decile(score)
        areas[area_col] = areas["name"]
        areas["region"] = region
        assert areas[rank_col].tolist() == list(range(1, 11))
        stats = next(
            row["stats"] for row in precompute(areas)
            if (row["section_id"], row["region"], row["urban_rural"]) == ("f1_gini", "all", "all")
        )
    assert stats["concentration_index"] == pytest.approx(-0.3)
    assert stats["palma"] == pytest.approx(1 / (10 + 9 + 8 + 7))


def test_equity_stats_keep_more_precision_than_narrative() -> None:
    from aequitas.intelligence.engine import InsightEngine
    from aequitas.warehouse.precompute import _section_narrative

    df = _equity_df()
    df.loc[df["imd_decile"] == 1, "trips_per_capita"] = 3.1
    stats = build_equity_stats("f2_disparity_ratio", df)
    assert stats["ratio"] == pytest.approx(10 / 3.1)
    narrative = _section_narrative(InsightEngine(), "f2_disparity_ratio", "all", "all", stats)
    assert "**3.2:1**" in narrative


def test_f2_narrative_band_matches_rounded_ratio() -> None:
    from aequitas.intelligence.engine import InsightEngine
    from aequitas.warehouse.precompute import _section_narrative

    narrative = _section_narrative(
        InsightEngine(),
        "f2_disparity_ratio",
        "all",
        "all",
        {
            "most_deprived_value": 1.0,
            "least_deprived_value": 3.01,
            "ratio": 3.01,
            "ratio_undefined": False,
            "bottom_20_pct": 15.01,
            "unit": "trips per capita",
        },
    )
    assert "**3.0:1**" in narrative
    assert "a stark gap" not in narrative
    assert "**15.0%**" in narrative
    assert "underrepresentation of over 5 percentage points" not in narrative
