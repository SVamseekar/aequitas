"""Equity analytics — Gini, Palma, Concentration Index, vulnerability index.

Ported from Phase 0 notebook 04c.
NumPy 2.x guard: uses trapezoid with fallback to trapz.
"""

import numpy as np
import pandas as pd

# NumPy 2.x uses np.trapezoid; 1.x used np.trapz (removed in 2.x)
_trapezoid = getattr(np, "trapezoid", getattr(np, "trapz", None))
if _trapezoid is None:
    raise ImportError("NumPy has neither 'trapezoid' nor 'trapz' — unsupported version")


def compute_gini(values: np.ndarray, weights: np.ndarray) -> float:
    """Population-weighted Gini coefficient via Lorenz curve area.

    Args:
        values: Service levels per unit (e.g. trips per LSOA).
        weights: Population weights per unit.

    Returns:
        Gini coefficient in [0, 1]. 0 = perfect equality, 1 = maximum inequality.
    """
    # Sort by values ascending
    order = np.argsort(values)
    values = values[order]
    weights = weights[order]

    # Cumulative population and service shares
    cum_pop = np.cumsum(weights) / weights.sum()
    cum_service = np.cumsum(values * weights) / (values * weights).sum()

    # Insert origin (0, 0)
    cum_pop = np.concatenate([[0], cum_pop])
    cum_service = np.concatenate([[0], cum_service])

    # Gini = 1 - 2 * area under Lorenz curve
    lorenz_area = _trapezoid(cum_service, cum_pop)
    return float(1 - 2 * lorenz_area)


DEPRIVATION_RANK_ORDER = "most_to_least_deprived"
PALMA_FORMULA = "service share of the least-deprived 10% / service share of the most-deprived 40%"
CI_FORMULA = "2 × cov(service, fractional population rank from most to least deprived) / mean service"


def _deprivation_groups(
    service: np.ndarray, rank: np.ndarray, population: np.ndarray,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Pool ties in ascending deprivation rank across the ranked population."""
    ranked = np.isfinite(rank) & (population != 0)
    service = service[ranked]
    population = population[ranked]
    if (
        not np.isfinite(service).all() or not np.isfinite(population).all()
        or (service < 0).any() or (population < 0).any()
    ):
        return None

    ranks, groups = np.unique(rank[ranked], return_inverse=True)
    if ranks.size < 2:
        return None
    return np.bincount(groups, weights=population), np.bincount(groups, weights=service * population)


def compute_palma_ratio(
    service: np.ndarray, rank: np.ndarray, population: np.ndarray,
) -> float | None:
    """Service share of the least-deprived 10% divided by the most-deprived 40%.

    Rank increases from most to least deprived. For each boundary, allocate
    a tied group's service in proportion to its population inside the band.
    """
    groups = _deprivation_groups(service, rank, population)
    if groups is None:
        return None
    weights, service_totals = groups
    ends = np.cumsum(weights) / weights.sum()
    starts = np.r_[0.0, ends[:-1]]
    widths = ends - starts
    bottom_fraction = np.maximum(0, np.minimum(ends, 0.4) - starts) / widths
    top_fraction = np.maximum(0, ends - np.maximum(starts, 0.9)) / widths
    bottom_service = np.dot(bottom_fraction, service_totals)
    top_service = np.dot(top_fraction, service_totals)
    return float(top_service / bottom_service) if bottom_service > 0 else None


def compute_concentration_index(
    service: np.ndarray, rank: np.ndarray, population: np.ndarray,
) -> float | None:
    """Wagstaff CI using population mid-ranks from most to least deprived.

    Tied areas share the population mid-rank of their group. A negative
    index means service is concentrated among more deprived people.
    """
    groups = _deprivation_groups(service, rank, population)
    if groups is None:
        return None
    weights, service_totals = groups
    total_service = service_totals.sum()
    if total_service == 0:
        return None
    mid_ranks = (np.cumsum(weights) - weights / 2) / weights.sum()
    # Equivalent to 2 × weighted covariance(service, rank) / mean service.
    # Centre service at its population mean so equal service gives exact zero.
    centred = service_totals - weights * (total_service / weights.sum())
    return float(2 * np.dot(centred, mid_ranks - 0.5) / total_service)


def compute_vulnerability_index(df: pd.DataFrame) -> pd.Series:
    """5-factor vulnerability index (0-100, higher = more vulnerable).

    Factors: IMD score, % no-car, % elderly, % disability, unemployment rate.
    Each factor min-max normalised to 0-100, then equal-weighted average.

    Args:
        df: DataFrame with columns: imd_score, nocar_pct, elderly_pct,
            disability_pct, unemployment_rate.

    Returns:
        Series of vulnerability scores (0-100).
    """
    factors = ["imd_score", "nocar_pct", "elderly_pct", "disability_pct", "unemployment_rate"]
    normalised = pd.DataFrame(index=df.index)
    for col in factors:
        mn, mx = df[col].min(), df[col].max()
        normalised[col] = (df[col] - mn) / (mx - mn) * 100 if mx > mn else 0.0
    return normalised.mean(axis=1).round(2)


def identify_triple_deprived(df: pd.DataFrame) -> pd.Series:
    """Flag LSOAs in the worst tertile on 3+ deprivation dimensions.

    Dimensions: IMD score (top tertile = most deprived), no-car % (top tertile),
    elderly % (top tertile).

    Args:
        df: Master LSOA table with columns imd_score, nocar_pct, elderly_pct.

    Returns:
        Boolean Series — True if LSOA is triple-deprived.
    """
    imd_thresh = df["imd_score"].quantile(2 / 3)
    nocar_thresh = df["nocar_pct"].quantile(2 / 3)
    elderly_thresh = df["elderly_pct"].quantile(2 / 3)

    return (
        (df["imd_score"] >= imd_thresh)
        & (df["nocar_pct"] >= nocar_thresh)
        & (df["elderly_pct"] >= elderly_thresh)
    )
