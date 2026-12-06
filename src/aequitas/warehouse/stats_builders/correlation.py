"""Stats builder for correlation.j2 — Pearson correlation between two variables.

Covers: d1_coverage_deprivation, d2_coverage_unemployment, d3_coverage_car,
d4_coverage_elderly, d5_coverage_income, b5_frequency_deprivation,
c5_length_vs_frequency, f3_ethnic_access, d9a_health_access,
d9b_employment_access, d9c_crime_access, d9d_environment_access,
d9e_barriers_access.

Computes unrounded Pearson statistics for warehouse storage.
"""

from typing import Literal

import pandas as pd
from scipy.stats import pearsonr

from aequitas.intelligence.calculators import _STRENGTH_THRESHOLDS, CorrelationResult

CORRELATION_CONFIG: dict[str, dict] = {
    "d1_coverage_deprivation": {
        # stops_per_1k (stop density) matches the locked ground-truth
        # IMD-stop Pearson correlation (ST-001, -0.0644 — see
        # docs/figures-registry.md), not trips_per_capita.
        "x_col": "imd_score", "y_col": "stops_per_1k",
        "x_label": "IMD Score", "y_label": "Bus Stops per 1,000 Population",
    },
    "d2_coverage_unemployment": {
        "x_col": "unemployment_rate", "y_col": "trips_per_capita",
        "x_label": "Unemployment Rate", "y_label": "Trips per Capita",
    },
    "d3_coverage_car": {
        "x_col": "nocar_pct", "y_col": "trips_per_capita",
        "x_label": "Car-Free Household %", "y_label": "Trips per Capita",
    },
    "d4_coverage_elderly": {
        "x_col": "elderly_pct", "y_col": "trips_per_capita",
        "x_label": "Elderly Population %", "y_label": "Trips per Capita",
    },
    "d5_coverage_income": {
        "x_col": "income_score", "y_col": "trips_per_capita",
        "x_label": "Income Score", "y_label": "Trips per Capita",
    },
    "b5_frequency_deprivation": {
        "x_col": "imd_score", "y_col": "service_quality_index",
        "x_label": "IMD Score", "y_label": "Service Quality Index",
    },
    "f3_ethnic_access": {
        # nonwhite_pct is derived in precompute.py::_build_correlation_df from
        # master_lsoa_table's ts021-sourced eth_white/eth_total columns
        # (1 - eth_white / eth_total) * 100. stops_per_1k matches d1's access
        # metric (bus stop density) for cross-section consistency.
        "x_col": "nonwhite_pct", "y_col": "stops_per_1k",
        "x_label": "Non-White Population %", "y_label": "Bus Stops per 1,000 Population",
    },
    "c5_length_vs_frequency": {
        # stop_count is used as a frequency proxy here: no per-route
        # departure-frequency column exists in any audit parquet, so
        # stops-per-route is the closest available proxy for service
        # frequency along a route.
        "x_col": "length_km", "y_col": "stop_count",
        "x_label": "Route Length (km)", "y_label": "Stops per Route (frequency proxy)",
    },
    "d9a_health_access": {
        "x_col": "health_score", "y_col": "trips_per_capita",
        "x_label": "IMD Health & Disability Score", "y_label": "Trips per Capita",
    },
    "d9b_employment_access": {
        "x_col": "employment_score", "y_col": "trips_per_capita",
        "x_label": "IMD Employment Deprivation Score", "y_label": "Trips per Capita",
    },
    "d9c_crime_access": {
        "x_col": "crime_score", "y_col": "service_quality_index",
        "x_label": "IMD Crime Score", "y_label": "Service Quality Index",
    },
    "d9d_environment_access": {
        "x_col": "living_env_score", "y_col": "service_quality_index",
        "x_label": "IMD Living Environment Score", "y_label": "Service Quality Index",
    },
    "d9e_barriers_access": {
        "x_col": "barriers_score", "y_col": "trips_per_capita",
        "x_label": "IMD Barriers to Housing & Services Score", "y_label": "Trips per Capita",
    },
}


def _pair(x_col: str, x_label: str, y_col: str = "trips_per_capita") -> dict:
    y_label = {
        "trips_per_capita": "Weekday Trips per Capita",
        "stops_per_1k": "Stops per 1,000 People",
        "sqi": "Service Quality Index (weekday)",
    }[y_col]
    return {"x_col": x_col, "y_col": y_col, "x_label": x_label, "y_label": y_label}


# CBS buurt frame (netherlands/sections.py). Sections whose official series is
# not joined yet (d9c, d9d) have no entry.
NL_CORRELATION_CONFIG: dict[str, dict] = {
    "b5_frequency_deprivation": _pair("ses_score", "SES-WOA 2023 Score", "sqi"),
    "d1_coverage_deprivation": _pair("ses_score", "SES-WOA 2023 Score", "stops_per_1k"),
    "d2_coverage_unemployment": _pair("unemp_rate", "WW Benefit Recipients per Inhabitant"),
    "d3_coverage_car": _pair("no_car_share", "Low-Car Share (1 - cars per household)"),
    "d4_coverage_elderly": _pair("elderly_share", "Share Aged 65+"),
    "d5_coverage_income": _pair("income", "Average Income per Inhabitant"),
    "d9a_health_access": _pair("wmo_share", "Wmo Client Share (care use)"),
    "d9b_employment_access": _pair("non_employment_share", "Not in Paid Work % (100 - net participation)"),
    "d9e_barriers_access": _pair("huur_share", "Rental Housing Share"),
    "f3_ethnic_access": _pair("buiten_europa_share", "Origin Outside Europe Share", "stops_per_1k"),
}


def display_coefficient(r: float, country: str) -> float:
    """Return Pearson's r at the section's display precision."""
    if country in {"netherlands", "france"}:
        # Preserve the published precision of charts built with a four-place r.
        r = round(r, 4)
    return round(r, 4 if country == "ireland" else 3)


def correlation_display_values(r: float, p_value: float, country: str) -> tuple[float, float]:
    return display_coefficient(r, country), round(p_value, 3 if country == "netherlands" else 4)


def classify_correlation(
    r: float, p_value: float, *, country: str = "england",
) -> tuple[str, Literal["positive", "negative", "none"], bool]:
    """Classify Pearson correlation from the rounded values shown to users."""
    rounded_r, rounded_p = correlation_display_values(r, p_value, country)
    strength = next(
        (label for threshold, label in _STRENGTH_THRESHOLDS if abs(rounded_r) >= threshold),
        "negligible",
    )
    direction: Literal["positive", "negative", "none"] = (
        "positive" if rounded_r > 0.01 else "negative" if rounded_r < -0.01 else "none"
    )
    return strength, direction, rounded_p < 0.05


def pearson_stats(x: pd.Series, y: pd.Series, *, country: str = "england") -> CorrelationResult:
    """Compute Pearson statistics for an already filtered complete-case pair."""
    coefficient, probability = pearsonr(x.to_numpy(), y.to_numpy())
    r, p_value = float(coefficient), float(probability)
    strength, direction, significant = classify_correlation(r, p_value, country=country)
    return CorrelationResult(
        r=r,
        p_value=p_value,
        n=len(x),
        significant=significant,
        strength=strength,
        direction=direction,
    )


def _build_national(cfg: dict, df: pd.DataFrame) -> dict:
    """Complete-case Pearson r for a non-England frame.

    Rows with a null on either side are excluded, never zero-filled. An
    unidentified correlation (under 3 rows, or a constant column) is null.
    """
    cols = [cfg["x_col"], cfg["y_col"]]
    if set(cols) <= set(df.columns):
        pair = df[cols].apply(pd.to_numeric, errors="coerce").astype(float)
        pair = pair.replace([float("inf"), float("-inf")], float("nan")).dropna()
    else:
        pair = pd.DataFrame(columns=cols)
    labels = {"x_label": cfg["x_label"], "y_label": cfg["y_label"]}
    n = int(len(pair))
    if n < 3 or (pair.nunique() < 2).any():
        return {"r": None, "p_value": None, "n": n, "n_observations": n, **labels,
                "strength": None, "direction": None, "insufficient_data": True}
    result = pearson_stats(pair[cfg["x_col"]], pair[cfg["y_col"]], country="netherlands")
    return {"r": result.r, "p_value": result.p_value, "n": result.n, "n_observations": result.n,
            **labels, "strength": result.strength, "direction": result.direction}


def build_correlation_stats(section_id: str, df: pd.DataFrame, *, country: str = "england") -> dict:
    """Build stats for any correlation.j2-backed section.

    `country="netherlands"` reads NL_CORRELATION_CONFIG (in-country SES-WOA
    and CBS columns) and returns null statistics, with
    `insufficient_data: True`, whenever r is unidentified. The notes below
    describe the default England contract.

    Computes a Pearson correlation between the two columns configured for
    `section_id` in CORRELATION_CONFIG and stores r and p-value at full precision.

    Args:
        section_id: One of the keys in CORRELATION_CONFIG. The caller is
            expected to have already filtered/joined `df` so that it
            contains both the configured x_col and y_col for that section.
        df: DataFrame containing at least the configured x_col and y_col.
            For c5_length_vs_frequency, `stop_count` (stops per route) is
            used as a frequency proxy — no per-route departure-frequency
            column exists in any audit parquet.

    Returns:
        A dict with keys {r, p_value, n, n_observations, x_label, y_label,
        strength, direction} ready for correlation.j2 rendering. Returns
        `{"insufficient_data": True, "n_observations": 0}` if either
        configured column is missing from `df`, or if there are zero
        complete-case rows (non-null in both columns) — e.g. London's
        route_geometries rows, which are 100% null for length_km. Returns
        `{}` if there are 1-2 complete-case rows (too few to correlate but
        not a clean "no data" case).
    """
    if country == "netherlands":
        return _build_national(NL_CORRELATION_CONFIG[section_id], df)
    cfg = CORRELATION_CONFIG[section_id]
    x_col, y_col = cfg["x_col"], cfg["y_col"]

    if x_col not in df.columns or y_col not in df.columns:
        return {"insufficient_data": True, "n_observations": 0}

    pair = df[[x_col, y_col]].dropna()
    if pair.empty:
        return {"insufficient_data": True, "n_observations": 0}
    if len(pair) < 3:
        return {}

    result = pearson_stats(pair[x_col], pair[y_col], country="england")

    return {
        "r": result.r,
        "p_value": result.p_value,
        "n": result.n,
        "n_observations": result.n,
        "x_label": cfg["x_label"],
        "y_label": cfg["y_label"],
        "strength": result.strength,
        "direction": result.direction,
    }
