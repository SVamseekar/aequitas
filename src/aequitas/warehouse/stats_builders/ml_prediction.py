"""Stats builder for the coverage-model sections.

Covers: a8_coverage_prediction, d8_feature_importance, g4_shap
(ml_prediction.j2) and g3_coverage_model (coverage_model_fit.j2).

The model is refitted on the LSOAs of the active filter. A frame that cannot
support a fit yields null values and a reason. National model figures are
never used as a fallback.
"""

import numpy as np
import pandas as pd

from aequitas.analytics.coverage_model import MIN_ROWS, fit_coverage_model

_SERIES_SECTION = "g3_coverage_model"
MAX_SCATTER_POINTS = 2000


def build_ml_prediction_stats(
    section_id: str,
    frame: pd.DataFrame | None = None,
    *,
    features_df: pd.DataFrame | None = None,
    min_rows: int = MIN_ROWS,
    random_state: int = 42,
    shap_df: pd.DataFrame | None = None,
    r2: float | None = None,
) -> dict:
    """Build stats for a coverage-model section from the filtered frame.

    Args:
        section_id: One of the four sections listed in the module docstring.
        frame: One row per LSOA of the active filter, with trips_per_capita.
        features_df: Optional lsoa_cd-keyed table supplying feature columns.
        min_rows: Fewest complete LSOAs for which a model is fitted.
        random_state: Seed for the fit and the scatter sample.
        shap_df: Ignored. Kept until the caller stops passing national SHAP.
        r2: Ignored. Kept until the caller stops passing the national R².

    Returns:
        Dict with r2, top_feature, top_importance, n_features, n_lsoas and
        features; g3 adds aligned y_true / y_pred (at most
        MAX_SCATTER_POINTS, r2 still uses every LSOA). Without a model the
        values are None, with insufficient_data and reason set.
    """
    fit = fit_coverage_model(
        frame, features_df=features_df, min_rows=min_rows, random_state=random_state,
    )

    if fit.reason is not None:
        stats = {
            "insufficient_data": True,
            "reason": fit.reason,
            "n_lsoas": fit.n_lsoas,
            "r2": None,
            "top_feature": None,
            "top_importance": None,
            "n_features": None,
            "features": None,
        }
        if section_id == _SERIES_SECTION:
            stats.update(y_true=None, y_pred=None)
        return stats

    features = [{"name": name, "importance": round(value, 4)} for name, value in fit.importance]
    stats = {
        "r2": round(fit.r2, 4),
        "top_feature": features[0]["name"],
        "top_importance": features[0]["importance"],
        "n_features": len(features),
        "n_lsoas": fit.n_lsoas,
        "features": features,
    }
    if section_id == _SERIES_SECTION:
        keep = np.arange(fit.n_lsoas)
        if fit.n_lsoas > MAX_SCATTER_POINTS:
            rng = np.random.default_rng(random_state)
            keep = np.sort(rng.choice(fit.n_lsoas, MAX_SCATTER_POINTS, replace=False))
        stats["y_true"] = [round(fit.y_true[i], 4) for i in keep]
        stats["y_pred"] = [round(fit.y_pred[i], 4) for i in keep]
    return stats
