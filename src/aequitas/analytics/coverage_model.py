"""Coverage model refitted on one geographic filter.

Random Forest on country-specific predictors (by default IMD 2025 and Census
2021), with target log1p(trips_per_capita) and the hyperparameters of
``analytics.ml_prediction``. Predictions are out-of-fold, so every area is
predicted by a model that did not see it. When the frame cannot support a fit,
the result is null with a reason; no national figure is substituted.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import r2_score
from sklearn.model_selection import KFold

from aequitas.analytics.ml_prediction import compute_shap_importance, fit_jobs

TARGET = "trips_per_capita"
FEATURES = (
    "imd_score",
    "income_score",
    "unemployment_rate",
    "nocar_pct",
    "elderly_pct",
    "disability_pct",
    "nonwhite_pct",
)
MIN_FEATURES = 3
# Ten times the minimum leaf size, so each tree has room to split more than once.
MIN_LEAF = 50
MIN_ROWS = 10 * MIN_LEAF
N_FOLDS = 5


def shap_importance_reason(values: Iterable[float]) -> str | None:
    """An all-zero SHAP profile has no highest contributing feature."""
    if not any(value > 0 for value in values):
        return "All mean absolute SHAP values are zero."
    return None


@dataclass(frozen=True)
class CoverageFit:
    """Result of one fit. All model fields are empty when ``reason`` is set."""

    n_lsoas: int
    reason: str | None = None
    r2: float | None = None
    importance: tuple[tuple[str, float], ...] = ()
    y_true: tuple[float, ...] | None = None
    y_pred: tuple[float, ...] | None = None


def fit_coverage_model(
    frame: pd.DataFrame | None,
    *,
    features_df: pd.DataFrame | None = None,
    features: Sequence[str] = FEATURES,
    min_rows: int = MIN_ROWS,
    random_state: int = 42,
) -> CoverageFit:
    """Fit the coverage model on the areas in ``frame``.

    Args:
        frame: One row per LSOA or IRIS of the active filter, with ``trips_per_capita``.
        features_df: Optional table keyed on ``lsoa_cd`` (or ``lsoa_code``, as
            returned by ``build_master_lsoa_table``) supplying any feature
            columns that ``frame`` lacks.
        features: Predictor columns to consider (defaults to England ``FEATURES``).
        min_rows: Fewest complete areas for a fit, with a floor of N_FOLDS * MIN_LEAF.
        random_state: Seed for folds, forest and SHAP sampling.

    Returns:
        CoverageFit. ``r2`` is out-of-fold, in log1p space. ``y_true`` and
        ``y_pred`` are aligned, in trips per capita.
    """
    if frame is None:
        return CoverageFit(0, reason="no LSOA frame was supplied")
    if TARGET not in frame.columns:
        return CoverageFit(len(frame), reason=f"the frame has no {TARGET} column")
    is_iris = "iris_code" in frame.columns
    areas = "IRIS" if is_iris else "LSOAs"
    minimum = max(min_rows, N_FOLDS * MIN_LEAF)
    too_small = f"a fit needs at least {minimum} complete {areas}, this filter has "
    if len(frame) < min_rows:
        return CoverageFit(len(frame), reason=f"{too_small}{len(frame)}")

    candidate_features = tuple(features)
    if "lsoa_cd" not in frame.columns and "lsoa_code" in frame.columns:
        frame = frame.rename(columns={"lsoa_code": "lsoa_cd"})
    if features_df is not None and "lsoa_cd" in frame.columns:
        if "lsoa_cd" not in features_df.columns and "lsoa_code" in features_df.columns:
            features_df = features_df.rename(columns={"lsoa_code": "lsoa_cd"})
        if "lsoa_cd" in features_df.columns:
            missing = [
                c for c in candidate_features if c not in frame.columns and c in features_df.columns
            ]
            if missing:
                frame = frame.merge(
                    features_df[["lsoa_cd", *missing]], on="lsoa_cd", how="left",
                    validate="many_to_one",
                )

    features = [c for c in candidate_features if c in frame.columns and frame[c].notna().any()]
    if len(features) < MIN_FEATURES:
        feature_type = "demographic or geographic" if is_iris else "IMD or Census"
        return CoverageFit(
            len(frame),
            reason=(
                f"the model needs at least {MIN_FEATURES} {feature_type} features, "
                f"found {len(features)}"
            ),
        )

    if "lsoa_cd" in frame.columns:
        frame = frame.sort_values("lsoa_cd")
    elif is_iris:
        frame = frame.sort_values("iris_code")
    rows = frame[[TARGET, *features]].apply(pd.to_numeric, errors="coerce")
    rows = rows.replace([np.inf, -np.inf], np.nan).dropna()
    n = len(rows)
    if n < minimum:
        return CoverageFit(n, reason=f"{too_small}{n}")
    if rows[TARGET].nunique() < 2:
        return CoverageFit(n, reason=f"{TARGET} does not vary across this filter")

    r2, importance, y_pred = _fit(
        rows[features].to_numpy(float).tobytes(),
        rows[TARGET].to_numpy(float).tobytes(),
        tuple(features),
        random_state,
    )
    return CoverageFit(
        n,
        r2=r2,
        importance=importance,
        y_true=tuple(rows[TARGET].astype(float)),
        y_pred=y_pred,
    )


@lru_cache(maxsize=4)
def _fit(
    x_bytes: bytes, y_bytes: bytes, features: tuple[str, ...], random_state: int,
) -> tuple[float, tuple[tuple[str, float], ...], tuple[float, ...]]:
    """Fit once per distinct input; a8, d8, g3 and g4 share the same filter data."""
    X = pd.DataFrame(np.frombuffer(x_bytes).reshape(-1, len(features)), columns=list(features))
    y_log = np.log1p(np.frombuffer(y_bytes))
    folds = KFold(n_splits=N_FOLDS, shuffle=True, random_state=random_state)
    predicted_log = np.empty(len(X), dtype=float)
    shap_totals = dict.fromkeys(features, 0.0)
    for fold_idx, (train_idx, val_idx) in enumerate(folds.split(X)):
        fold_forest = RandomForestRegressor(
            n_estimators=200, max_depth=10, min_samples_leaf=MIN_LEAF,
            n_jobs=fit_jobs(), random_state=random_state,
        )
        fold_forest.fit(X.iloc[train_idx], y_log[train_idx])
        # Fitting is exact under threads: every tree's seed is drawn before the work starts.
        # Threaded predict adds tree outputs in completion order, so it runs on one thread
        # to keep predictions, R² and SHAP bit-identical from run to run.
        fold_forest.set_params(n_jobs=1)
        X_val = X.iloc[val_idx]
        predicted_log[val_idx] = fold_forest.predict(X_val)
        fold_shap = compute_shap_importance(
            fold_forest, X_val, random_state=random_state + fold_idx,
        )
        for row in fold_shap.itertuples():
            shap_totals[str(row.feature)] += float(row.mean_abs_shap)

    importance = tuple(
        sorted(
            ((name, total / N_FOLDS) for name, total in shap_totals.items()),
            key=lambda item: item[1],
            reverse=True,
        )
    )
    return (
        float(r2_score(y_log, predicted_log)),
        importance,
        tuple(float(v) for v in np.expm1(predicted_log)),
    )
