"""Tests for the filter-scoped coverage model (synthetic frames only)."""

import numpy as np
import pandas as pd
import pytest

import aequitas.analytics.coverage_model as coverage_model_mod
from aequitas.analytics.coverage_model import (
    FEATURES,
    MIN_LEAF,
    MIN_ROWS,
    N_FOLDS,
    fit_coverage_model,
)
from aequitas.analytics.ml_prediction import compute_shap_importance, train_coverage_model


def _frame(n: int = 600, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    data = {"lsoa_cd": [f"E{i:08d}" for i in range(n)]}
    for name in FEATURES:
        data[name] = rng.uniform(0, 40, n)
    data["trips_per_capita"] = np.expm1(data["nocar_pct"] / 20 + rng.normal(0, 0.05, n))
    return pd.DataFrame(data)


def test_fit_recovers_the_driving_feature():
    fit = fit_coverage_model(_frame())
    assert fit.reason is None
    assert fit.n_lsoas == 600
    assert fit.r2 > 0.7
    assert fit.importance[0][0] == "nocar_pct"
    assert len(fit.importance) == len(FEATURES)


def test_predictions_are_aligned_with_observed_values():
    frame = _frame()
    fit = fit_coverage_model(frame)
    assert fit.y_true == pytest.approx(frame["trips_per_capita"].to_numpy())
    assert len(fit.y_pred) == len(fit.y_true)
    assert np.corrcoef(fit.y_true, fit.y_pred)[0, 1] > 0.8


def test_predictions_are_out_of_sample():
    """Pure noise must not look explained, as an in-sample fit would."""
    frame = _frame()
    frame["trips_per_capita"] = np.random.default_rng(7).uniform(0, 1, len(frame))
    assert fit_coverage_model(frame).r2 < 0.05


def test_rows_missing_a_value_are_dropped_not_zero_filled():
    frame = _frame()
    frame.loc[:9, "trips_per_capita"] = np.nan
    frame.loc[10:19, "nocar_pct"] = np.nan
    fit = fit_coverage_model(frame)
    assert fit.n_lsoas == 580
    assert len(fit.y_true) == 580


def test_same_input_same_output_regardless_of_row_order():
    frame = _frame()
    first = fit_coverage_model(frame)
    second = fit_coverage_model(frame.sample(frac=1, random_state=3))
    assert second.r2 == pytest.approx(first.r2)
    assert second.y_pred == pytest.approx(first.y_pred)
    assert [name for name, _ in second.importance] == [name for name, _ in first.importance]


def test_features_can_be_joined_from_a_second_table():
    full = _frame()
    slim = full[["lsoa_cd", "imd_score", "trips_per_capita"]]
    fit = fit_coverage_model(slim, features_df=full.drop(columns="trips_per_capita"))
    assert len(fit.importance) == len(FEATURES)
    assert fit.importance[0][0] == "nocar_pct"


def test_england_default_fit_matches_explicit_features() -> None:
    full = _frame()
    slim = full[["lsoa_cd", "imd_score", "trips_per_capita"]]
    predictors = full.drop(columns="trips_per_capita")
    default = fit_coverage_model(slim, features_df=predictors)
    assert default.r2 is not None and default.r2 > 0.7
    assert default == fit_coverage_model(slim, features_df=predictors, features=FEATURES)


def test_features_join_accepts_lsoa_code_key_from_master_table():
    full = _frame()
    policy_frame = full[["lsoa_cd", "trips_per_capita"]]
    master_like = full.drop(columns="trips_per_capita").rename(columns={"lsoa_cd": "lsoa_code"})
    fit = fit_coverage_model(policy_frame, features_df=master_like)
    assert fit.reason is None
    assert len(fit.importance) == len(FEATURES)
    assert fit.importance[0][0] == "nocar_pct"


def test_features_join_without_key_returns_null_with_reason():
    full = _frame()
    policy_frame = full[["lsoa_cd", "trips_per_capita"]]
    keyless = full.drop(columns=["lsoa_cd", "trips_per_capita"])
    fit = fit_coverage_model(policy_frame, features_df=keyless)
    assert fit.r2 is None
    assert "at least 3" in fit.reason


def test_compute_shap_importance_threads_random_state():
    frame = _frame(150, seed=11)
    X = frame[list(FEATURES)]
    model, _ = train_coverage_model(X, frame["trips_per_capita"].to_numpy(), min_samples_leaf=10)
    first = compute_shap_importance(model, X, max_samples=15, random_state=1)
    second = compute_shap_importance(model, X, max_samples=15, random_state=2)
    assert not first["mean_abs_shap"].equals(second["mean_abs_shap"])


def test_fit_averages_fold_wise_held_out_shap_with_caller_random_state(monkeypatch):
    calls: list[tuple[set[int], int | None]] = []
    real_compute = compute_shap_importance

    def spy_shap(model, X_val, max_samples=1000, random_state=42):
        calls.append((set(X_val.index), random_state))
        return real_compute(model, X_val, max_samples=max_samples, random_state=random_state)

    monkeypatch.setattr(coverage_model_mod, "compute_shap_importance", spy_shap)
    frame = _frame(MIN_ROWS + 100, seed=5)
    fit = fit_coverage_model(frame, random_state=17)

    assert fit.reason is None
    assert len(calls) == N_FOLDS
    seen_indices: set[int] = set()
    for fold_indices, seed in calls:
        assert len(fold_indices) == len(frame) // N_FOLDS
        assert seen_indices.isdisjoint(fold_indices)
        seen_indices.update(fold_indices)
    assert seen_indices == set(range(len(frame)))
    assert [seed for _, seed in calls] == [17 + i for i in range(N_FOLDS)]


@pytest.mark.parametrize("frame, expected", [
    (None, "no LSOA frame"),
    (pd.DataFrame(), "trips_per_capita"),
    (_frame(MIN_ROWS - 1), f"at least {MIN_ROWS}"),
    (_frame().iloc[:0], f"at least {MIN_ROWS} complete LSOAs, this filter has 0"),
    (_frame()[["lsoa_cd", "imd_score", "trips_per_capita"]], "at least 3"),
    (_frame().assign(trips_per_capita=1.0), "does not vary"),
])
def test_unfittable_input_gives_null_with_a_reason(frame, expected):
    fit = fit_coverage_model(frame)
    assert fit.r2 is None
    assert fit.importance == ()
    assert fit.y_true is None and fit.y_pred is None
    assert expected in fit.reason


@pytest.mark.parametrize("n", [N_FOLDS - 1, N_FOLDS + 1])
def test_min_rows_below_fold_count_returns_reason_when_too_few_complete(n: int) -> None:
    frame = _frame(n)
    frame.loc[N_FOLDS - 1:, "nocar_pct"] = np.nan
    fit = fit_coverage_model(frame, min_rows=N_FOLDS - 1)
    assert fit.n_lsoas == N_FOLDS - 1
    assert fit.r2 is fit.y_true is fit.y_pred is None
    assert fit.importance == ()
    assert fit.reason and f"at least {N_FOLDS * MIN_LEAF}" in fit.reason


def test_low_min_rows_cannot_bypass_fold_training_minimum() -> None:
    fold_minimum = N_FOLDS * MIN_LEAF
    frame = _frame(fold_minimum)
    frame.loc[0, "nocar_pct"] = np.nan
    fit = fit_coverage_model(frame, min_rows=1)
    assert fit.n_lsoas == fold_minimum - 1
    assert fit.r2 is fit.y_true is fit.y_pred is None
    assert fit.importance == ()
    assert fit.reason and f"at least {fold_minimum}" in fit.reason

    fit_at_minimum = fit_coverage_model(_frame(fold_minimum), min_rows=1)
    assert fit_at_minimum.reason is None
    assert fit_at_minimum.r2 is not None


def test_fit_accepts_custom_features_and_iris_code() -> None:
    rng = np.random.default_rng(19)
    n = 600
    cols = ("fedi_score", "elderly_share", "unemp_rate", "no_car_share", "urban_rural")
    frame = pd.DataFrame({
        "iris_code": [f"75000{i:04d}" for i in range(n)],
        "fedi_score": rng.normal(0, 1, n),
        "elderly_share": rng.uniform(0.05, 0.35, n),
        "unemp_rate": rng.uniform(0.03, 0.2, n),
        "no_car_share": rng.uniform(0.05, 0.75, n),
        "urban_rural": rng.integers(0, 2, n).astype(float),
    })
    frame["trips_per_capita"] = np.expm1(2.0 * frame["no_car_share"] + rng.normal(0, 0.05, n))
    fit = fit_coverage_model(frame.sample(frac=1, random_state=3), features=cols)
    assert fit.reason is None
    assert fit.n_lsoas == n
    assert fit.r2 > 0.7
    assert fit.importance[0][0] == "no_car_share"
    assert {name for name, _ in fit.importance} == set(cols)
