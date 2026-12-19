"""Tests for correlation.py — covers b5, c5, d1-d5."""
import numpy as np
import pandas as pd
import pytest

from aequitas.warehouse.stats_builders.correlation import (
    build_correlation_stats,
    CORRELATION_CONFIG,
)


def _correlated_df(n=200, seed=0):
    rng = np.random.default_rng(seed)
    x = rng.normal(50, 10, n)
    y = -0.8 * x + rng.normal(0, 5, n) + 100  # strong negative correlation
    return pd.DataFrame({"imd_score": x, "stops_per_1k": y})


def test_correlation_stats_shape():
    df = _correlated_df()
    stats = build_correlation_stats("d1_coverage_deprivation", df)
    assert set(stats.keys()) >= {
        "r", "p_value", "n", "n_observations", "x_label", "y_label", "strength", "direction"
    }
    assert stats["direction"] == "negative"
    assert stats["n"] == 200
    assert stats["n_observations"] == 200
    assert stats["x_label"] == "IMD Decile" or "IMD" in stats["x_label"]
    assert "stops" in stats["y_label"].lower()


def test_correlation_too_few_rows_returns_empty():
    df = pd.DataFrame({"imd_score": [1.0], "stops_per_1k": [2.0]})
    stats = build_correlation_stats("d1_coverage_deprivation", df)
    assert stats == {}


def test_missing_columns_returns_insufficient_data():
    df = pd.DataFrame({"imd_score": [1.0, 2.0, 3.0]})
    stats = build_correlation_stats("d1_coverage_deprivation", df)
    assert stats == {"insufficient_data": True, "n_observations": 0}


def test_empty_complete_case_pair_returns_insufficient_data():
    df = pd.DataFrame({"imd_score": [1.0, 2.0, 3.0], "stops_per_1k": [None, None, None]})
    stats = build_correlation_stats("d1_coverage_deprivation", df)
    assert stats == {"insufficient_data": True, "n_observations": 0}


def test_correlation_config_covers_all_thirteen_sections():
    expected = {
        "d1_coverage_deprivation", "d2_coverage_unemployment", "d3_coverage_car",
        "d4_coverage_elderly", "d5_coverage_income", "b5_frequency_deprivation",
        "c5_length_vs_frequency", "f3_ethnic_access",
        "d9a_health_access", "d9b_employment_access", "d9c_crime_access",
        "d9d_environment_access", "d9e_barriers_access",
    }
    assert set(CORRELATION_CONFIG.keys()) == expected
    for sid, cfg in CORRELATION_CONFIG.items():
        assert "x_col" in cfg and "y_col" in cfg
        assert "x_label" in cfg and "y_label" in cfg


def test_f3_ethnic_access_stats_shape():
    df = pd.DataFrame({
        "nonwhite_pct": [5.0, 10.0, 50.0, 80.0, 95.0],
        "stops_per_1k": [6.0, 5.0, 4.0, 2.0, 1.0],
    })
    stats = build_correlation_stats("f3_ethnic_access", df)
    assert set(stats.keys()) >= {
        "r", "p_value", "n", "n_observations", "x_label", "y_label", "strength", "direction"
    }
    assert stats["n"] == 5
    assert stats["direction"] == "negative"
    assert "non-white" in stats["x_label"].lower()
    assert "stops" in stats["y_label"].lower()


def test_pearson_stats_retain_full_precision() -> None:
    from scipy.stats import pearsonr

    x = [1, 2, 3, 4, 5]
    y = [1, 5, 2, 6, 4]
    expected = pearsonr(x, y)
    for country, column in (("england", "imd_score"), ("netherlands", "ses_score")):
        df = pd.DataFrame({column: x, "stops_per_1k": y})
        stats = build_correlation_stats("d1_coverage_deprivation", df, country=country)
        assert stats["r"] == expected.statistic
        assert stats["p_value"] == expected.pvalue


def _pair_with_r(target_r: float) -> tuple[pd.Series, pd.Series]:
    import math

    a = np.array([-1.0, 0.0, 1.0, 0.0])
    b = np.array([0.0, -1.0, 0.0, 1.0])
    y = target_r * a + math.sqrt(1.0 - target_r * target_r) * b
    return pd.Series(a), pd.Series(y)


@pytest.mark.parametrize(
    ("target_r", "expected_strength", "expected_direction"),
    [
        (0.29996, "weak", "positive"),
        (-0.29996, "weak", "negative"),
        (0.49996, "moderate", "positive"),
        (0.69996, "strong", "positive"),
        (0.89996, "very strong", "positive"),
        (0.01004, "negligible", "none"),
    ],
)
def test_pearson_strength_and_direction_use_rounded_display_r(
    target_r: float, expected_strength: str, expected_direction: str
) -> None:
    from aequitas.warehouse.stats_builders.correlation import pearson_stats

    x, y = _pair_with_r(target_r)
    res = pearson_stats(x, y)
    assert res.r == pytest.approx(target_r, abs=1e-12)
    assert res.strength == expected_strength
    assert res.direction == expected_direction


def test_england_correlation_narrative_classifies_displayed_rounded_r_and_p() -> None:
    from aequitas.intelligence.engine import InsightEngine
    from aequitas.warehouse.precompute import _section_narrative

    engine = InsightEngine()
    text = _section_narrative(
        engine,
        "d1_coverage_deprivation",
        "all",
        "all",
        {
            "r": 0.2996,
            "p_value": 0.00096,
            "n": 100,
            "n_observations": 100,
            "x_label": "IMD Score",
            "y_label": "Stops",
            "strength": "negligible",
            "direction": "positive",
        },
    )
    assert "r = 0.3" in text
    assert "**weak positive correlation**" in text
    assert "negligible" not in text
    assert "p = 0.001" in text
    assert "p < 0.001" not in text


@pytest.mark.parametrize(
    ("country", "column"), [("england", "imd_score"), ("netherlands", "ses_score")]
)
def test_correlation_pack_labels_use_three_display_decimals(country: str, column: str) -> None:
    x, y = _pair_with_r(0.2996)
    df = pd.DataFrame({column: x, "stops_per_1k": y})
    stats = build_correlation_stats("d1_coverage_deprivation", df, country=country)
    assert stats["r"] == pytest.approx(0.2996)
    assert stats["strength"] == "weak"


def test_correlation_classifier_rounds_before_using_cutoffs() -> None:
    from aequitas.warehouse.stats_builders.correlation import classify_correlation

    assert classify_correlation(0.29996, 0.04996) == ("weak", "positive", False)
