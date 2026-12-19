"""Tests for ml_prediction.py — covers a8, d8, g3, g4 on synthetic frames."""

import numpy as np
import pandas as pd
import pytest

from aequitas.analytics.coverage_model import FEATURES
from aequitas.intelligence.engine import InsightEngine
from aequitas.warehouse.stats_builders.ml_prediction import (
    MAX_SCATTER_POINTS,
    build_ml_prediction_stats,
)

SECTIONS = ["a8_coverage_prediction", "d8_feature_importance", "g3_coverage_model", "g4_shap"]


def _frame(n: int = 600, driver: str = "nocar_pct") -> pd.DataFrame:
    rng = np.random.default_rng(0)
    data = {"lsoa_cd": [f"E{i:08d}" for i in range(n)]}
    for name in FEATURES:
        data[name] = rng.uniform(0, 40, n)
    data["trips_per_capita"] = np.expm1(data[driver] / 20 + rng.normal(0, 0.05, n))
    return pd.DataFrame(data)


@pytest.mark.parametrize("section_id", SECTIONS)
def test_stats_come_from_the_supplied_frame(section_id):
    stats = build_ml_prediction_stats(section_id, _frame(driver="elderly_pct"))
    assert stats["r2"] > 0.7
    assert stats["top_feature"] == "elderly_pct"
    assert stats["top_importance"] > 0
    assert stats["n_features"] == len(FEATURES)
    assert stats["n_lsoas"] == 600
    assert stats["features"][0] == {"name": "elderly_pct", "importance": stats["top_importance"]}


def test_only_g3_carries_the_aligned_series():
    frame = _frame()
    g3 = build_ml_prediction_stats("g3_coverage_model", frame)
    assert len(g3["y_true"]) == len(g3["y_pred"]) == 600
    assert g3["y_true"][0] == pytest.approx(frame["trips_per_capita"].iloc[0], abs=1e-4)
    assert "y_true" not in build_ml_prediction_stats("g4_shap", frame)


def test_large_series_is_capped_deterministically_and_stays_aligned():
    frame = _frame(MAX_SCATTER_POINTS + 500)
    first = build_ml_prediction_stats("g3_coverage_model", frame)
    second = build_ml_prediction_stats("g3_coverage_model", frame)
    assert first["n_lsoas"] == MAX_SCATTER_POINTS + 500
    assert len(first["y_true"]) == len(first["y_pred"]) == MAX_SCATTER_POINTS
    assert first["y_true"] == second["y_true"]
    assert np.corrcoef(first["y_true"], first["y_pred"])[0, 1] > 0.8


@pytest.mark.parametrize("section_id", SECTIONS)
def test_small_frame_is_null_with_a_reason(section_id):
    stats = build_ml_prediction_stats(section_id, _frame(40))
    assert stats["insufficient_data"] is True
    assert stats["n_lsoas"] == 40
    assert "at least" in stats["reason"]
    assert stats["r2"] is None and stats["top_feature"] is None
    if section_id == "g3_coverage_model":
        assert stats["y_true"] is None and stats["y_pred"] is None


def test_national_constants_are_never_a_fallback():
    shap_df = pd.DataFrame({"feature": ["nocar_pct"], "mean_abs_shap": [0.083]})
    stats = build_ml_prediction_stats("a8_coverage_prediction", shap_df=shap_df, r2=0.4719)
    assert stats["insufficient_data"] is True
    assert stats["r2"] is None and stats["top_feature"] is None


def _narrative(section_id: str, stats: dict) -> str:
    result = InsightEngine().generate(section_id=section_id, stats=stats)
    assert not result["suppressed"]
    return result["narrative"]


@pytest.mark.parametrize("section_id", SECTIONS)
def test_narrative_prints_the_fitted_unexplained_share(section_id):
    stats = {"r2": 0.3, "top_feature": "nocar_pct", "top_importance": 0.1, "n_features": 7,
             "n_lsoas": 1234}
    text = _narrative(section_id, stats)
    assert "70.0%" in text
    assert "1,234" in text
    for banned in ("53–72", "33,755", "policy choices", "policy-driven", "nearly half", "None"):
        assert banned not in text


@pytest.mark.parametrize("section_id", SECTIONS)
def test_narrative_states_why_there_is_no_model(section_id):
    text = _narrative(section_id, build_ml_prediction_stats(section_id, _frame(40)))
    assert "Insufficient data" in text
    assert "at least" in text
    assert "None" not in text


@pytest.mark.parametrize("section_id", SECTIONS)
def test_narrative_does_not_claim_explanation_when_r2_is_not_positive(section_id):
    stats = {"r2": -0.08, "top_feature": "nocar_pct", "top_importance": 0.01, "n_features": 7,
             "n_lsoas": 600}
    text = _narrative(section_id, stats)
    assert "no better than" in text
    assert "-8.0%" not in text and "108" not in text


@pytest.mark.parametrize("section_id", SECTIONS)
def test_narrative_attaches_explained_percent_to_log1p_trips_per_capita(section_id):
    stats = {"r2": 0.268, "top_feature": "nocar_pct", "top_importance": 0.1, "n_features": 7,
             "n_lsoas": 600}
    text = _narrative(section_id, stats)
    assert "**26.8%** of the variation in log1p(trips per capita)" in text
    assert "26.8%** of the variation in bus trips per capita" not in text
    assert "26.8%** of the variation in BODS trips per capita" not in text


@pytest.mark.parametrize("section_id", SECTIONS)
@pytest.mark.parametrize("r2_value", [0.0, -0.08])
def test_narrative_omits_percent_for_non_positive_r2_and_null_fits(section_id, r2_value):
    non_positive = _narrative(
        section_id,
        {"r2": r2_value, "top_feature": "nocar_pct", "top_importance": 0.01, "n_features": 7, "n_lsoas": 600},
    )
    null_fit = _narrative(section_id, build_ml_prediction_stats(section_id, _frame(40)))
    assert "%" not in non_positive
    assert "%" not in null_fit
