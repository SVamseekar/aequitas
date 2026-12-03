"""Stats builders for equity.j2 and equity_decile.j2.

Covers: f1_gini, a4_coverage_equity (identical computation — same underlying
Gini/Palma/CI analysis surfaced under two policy-dimension categories),
f2_disparity_ratio.

Fixes ISSUES.md §2.3: equity_summary.json's regional_equity dict has only one
key ("Unknown") — it cannot supply real per-region breakdowns. Instead, Gini,
Palma, and Concentration Index are computed LIVE from the filtered
lsoa_equity_metrics slice, so every region/area-type combination produces its
own real, traceable distribution statistics rather than one national figure
repeated 30 times.
"""

import numpy as np
import pandas as pd

from aequitas.analytics.equity import (
    DEPRIVATION_RANK_ORDER,
    compute_concentration_index,
    compute_palma_ratio,
)

_MIN_DISTINCT_DECILES = 2
_MIN_LSOAS_FOR_GINI = 30


def _population_weighted_gini(values: pd.Series, weights: pd.Series) -> float | None:
    """Population-weighted Gini coefficient via the Lorenz-curve trapezoid method."""
    service = values.to_numpy(dtype=float, na_value=np.nan)
    population = weights.to_numpy(dtype=float, na_value=np.nan)
    if not len(service) or not np.isfinite(service).all() or not np.isfinite(population).all():
        return None
    order = np.argsort(service)
    v = service[order]
    w = population[order]

    cum_w = np.cumsum(w)
    cum_vw = np.cumsum(v * w)
    total_w = cum_w[-1]
    total_vw = cum_vw[-1]
    if total_w == 0 or total_vw == 0:
        return 0.0

    lorenz_x = np.concatenate([[0.0], cum_w / total_w])
    lorenz_y = np.concatenate([[0.0], cum_vw / total_vw])

    area_under_lorenz = np.trapezoid(lorenz_y, lorenz_x) if hasattr(np, "trapezoid") else np.trapz(lorenz_y, lorenz_x)
    return float(1 - 2 * area_under_lorenz)


def build_deprivation_stats(df: pd.DataFrame, rank_col: str) -> dict:
    """Compute Palma and CI for a single country and filter.

    IMD, Pobal HP, SES-WOA and F-EDI stored deciles all put the most
    deprived areas at decile 1. Unranked areas contribute to neither metric.
    """
    palma = ci = None
    if rank_col in df and "trips_per_capita" in df:
        ranks = pd.to_numeric(df[rank_col], errors="coerce")
        ranks = ranks.where(ranks.between(1, 10)).to_numpy(dtype=float, na_value=np.nan)
        service = df["trips_per_capita"].to_numpy(dtype=float, na_value=np.nan)
        population = df["population"].to_numpy(dtype=float, na_value=np.nan)
        palma = compute_palma_ratio(service, ranks, population)
        ci = compute_concentration_index(service, ranks, population)
    return {
        "palma": round(palma, 3) if palma is not None else None,
        "concentration_index": round(ci, 4) if ci is not None else None,
        "deprivation_rank_order": DEPRIVATION_RANK_ORDER,
    }


def _build_distribution(equity_df: pd.DataFrame) -> dict:
    if equity_df.empty or equity_df["imd_decile"].nunique() < _MIN_DISTINCT_DECILES:
        return {}

    n_lsoas = int(len(equity_df))
    if n_lsoas < _MIN_LSOAS_FOR_GINI:
        return {"insufficient_data": True, "n_lsoas": n_lsoas}

    gini = _population_weighted_gini(equity_df["trips_per_capita"], equity_df["population"])
    return {
        "gini": round(gini, 4) if gini is not None else None,
        **build_deprivation_stats(equity_df, "imd_decile"),
        "n_lsoas": n_lsoas,
    }


def _build_disparity_ratio(equity_df: pd.DataFrame) -> dict:
    if equity_df.empty or equity_df["imd_decile"].nunique() < _MIN_DISTINCT_DECILES:
        return {}

    if equity_df[["trips_per_capita", "population"]].isna().any().any():
        return {}
    by_decile = equity_df.groupby("imd_decile")["trips_per_capita"].mean()
    most_deprived_value = float(by_decile.loc[by_decile.index.min()])
    least_deprived_value = float(by_decile.loc[by_decile.index.max()])

    bottom_20 = equity_df[equity_df["imd_decile"] <= 2]
    total_trips = float((equity_df["trips_per_capita"] * equity_df["population"]).sum())
    bottom_20_trips = float((bottom_20["trips_per_capita"] * bottom_20["population"]).sum())
    bottom_20_pct = (bottom_20_trips / total_trips * 100) if total_trips > 0 else 0.0

    # If the most-deprived decile has zero baseline service, the ratio is
    # mathematically undefined (division by zero) — surface a sentinel
    # rather than a misleading 0 or raising.
    ratio: float | None = (
        round(least_deprived_value / most_deprived_value, 2) if most_deprived_value > 0 else None
    )

    return {
        "most_deprived_value": round(most_deprived_value, 2),
        "least_deprived_value": round(least_deprived_value, 2),
        "ratio": ratio,
        "ratio_undefined": ratio is None,
        "bottom_20_pct": round(bottom_20_pct, 1),
        "unit": "trips per capita",
    }


def build_equity_stats(section_id: str, equity_df: pd.DataFrame) -> dict:
    """Build stats for f1_gini, a4_coverage_equity, or f2_disparity_ratio.

    Args:
        section_id: One of "f1_gini", "a4_coverage_equity", "f2_disparity_ratio".
        equity_df: lsoa_equity_metrics rows filtered to the active region/
            area-type combo. Must retain lsoa_cd, imd_decile, trips_per_capita,
            population columns.

    Returns:
        Dict matching equity.j2's contract (f1/a4) or equity_decile.j2's
        contract (f2), or {} when the filtered slice is empty or spans fewer
        than 2 distinct IMD deciles (distribution statistics undefined).

        f1/a4 dicts include "insufficient_data": True (with only "n_lsoas")
        instead of gini/palma/concentration_index when the slice has fewer
        than _MIN_LSOAS_FOR_GINI LSOAs — small samples produce out-of-[0,1]
        Gini artifacts.

        f2 dicts include "ratio": None and "ratio_undefined": True when the
        most-deprived decile's mean trips-per-capita is zero (division by
        zero would otherwise be masked as a misleading 0).
    """
    if section_id in ("f1_gini", "a4_coverage_equity"):
        return _build_distribution(equity_df)
    if section_id == "f2_disparity_ratio":
        return _build_disparity_ratio(equity_df)
    return {}
