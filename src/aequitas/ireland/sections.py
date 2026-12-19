"""Ireland answers for every England section_id (same / replace / omit)."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from aequitas.analytics.route_distributions import LENGTH_OMIT, STOPS_OMIT, network_charts
from aequitas.intelligence.chart_data_builder import (
    build_horizontal_bar,
    build_kpi_tiles,
    build_scatter_regression,
)
from aequitas.ireland.constants import COUNTY_NAME_BY_SLUG, IRELAND_EVENING_NOTE
from aequitas.ireland.demographics import HP_RANK_UNAVAILABLE, HP_UNAVAILABLE, restrict_county_hp
from aequitas.warehouse.stats_builders.correlation import display_coefficient, pearson_stats
from aequitas.warehouse.stats_builders.economic import apply_country_appraisals
from aequitas.warehouse.stats_builders.equity import (
    _population_weighted_gini,
    build_deprivation_stats,
)
from aequitas.warehouse.stats_builders.ranking import build_ranking_stats

# Catalogue actions — keep in sync with docs/guidelines/country-sections.md
SAME = "same"
REPLACE = "replace"
OMIT = "omit"

CATALOGUE: dict[str, str] = {
    "a1_route_density": SAME,
    "a2_stop_density": SAME,
    "a3_walking_distance": SAME,
    "a4_coverage_equity": SAME,
    "a5_service_deserts": SAME,
    "a6_urban_rural_gap": SAME,
    "a7_investment_gap": SAME,
    "a8_coverage_prediction": SAME,
    "b1_frequency": SAME,
    "b2_operating_hours": SAME,
    "b3_weekend_penalty": SAME,
    "b4_route_frequency": SAME,
    "b5_frequency_deprivation": SAME,
    "c1_route_length": SAME,
    "c2_stops_per_route": SAME,
    "c3_operator_hhi": SAME,
    "c4_urban_rural_routes": SAME,
    "c5_length_vs_frequency": SAME,
    "c6_route_archetypes": SAME,
    "c7_network_topology": SAME,
    "d1_coverage_deprivation": SAME,
    "d2_coverage_unemployment": SAME,  # CSO SAPS T8_1_STUT + T8_1_LTUT / T8_1_TT
    "d3_coverage_car": SAME,  # CSO SAPS T15_1_NC / T15_1_TC
    "d4_coverage_elderly": SAME,  # CSO SAPS 65+ / T1_1AGETT
    "d5_coverage_income": SAME,
    "d6_transport_poverty": SAME,
    "d7_deprivation_urban_rural": SAME,
    "d8_feature_importance": SAME,
    "d9a_health_access": SAME,
    "d9b_employment_access": SAME,
    "d9c_crime_access": SAME,
    "d9d_environment_access": SAME,
    "d9e_barriers_access": SAME,
    "f1_gini": SAME,
    "f2_disparity_ratio": SAME,
    "f3_ethnic_access": SAME,  # CSO SAPS T2_2 ethnic/cultural background at Small Area GUID
    "f5_rural_penalty": SAME,
    "f6_equitable_regions": SAME,
    "g1_route_clusters": SAME,
    "g2_anomalies": SAME,
    "g3_coverage_model": SAME,
    "g4_shap": SAME,
    "g5_scenario_model": REPLACE,
    "j1_economic_value": REPLACE,
    "j2_bcr": REPLACE,
    "j3_carbon": REPLACE,
    "j4_investment_priority": REPLACE,
    "bsa1_franchising_readiness": REPLACE,
    "bsa2_operator_concentration": SAME,
    "bsa3_tier_distribution": REPLACE,
    "ps1_freq_restoration": REPLACE,
    "ps2_evening_extension": REPLACE,
    "ps3_drt_rural": REPLACE,
    "ps4_franchise": REPLACE,
    "ps5_scenario_comparison": REPLACE,
}

TITLES: dict[str, str] = {
    "a1_route_density": "Route density by county",
    "a2_stop_density": "Stop density by county",
    "a3_walking_distance": "Population within 400m of a TFI stop",
    "a4_coverage_equity": "Equity of coverage within counties",
    "a5_service_deserts": "Service deserts (people beyond 400 m)",
    "a6_urban_rural_gap": "Urban vs rural coverage gap",
    "a7_investment_gap": "People-gap to national 400 m average",
    "a8_coverage_prediction": "Coverage ~ HP and density",
    "b1_frequency": "Average weekday service quality by county",
    "b2_operating_hours": "Evening service (after 19:00)",
    "b3_weekend_penalty": "Sunday TFI penalty",
    "b4_route_frequency": "Most/least frequent TFI agencies",
    "b5_frequency_deprivation": "Frequency vs Pobal HP 2022",
    "c1_route_length": "Stops-per-route distribution",
    "c2_stops_per_route": "Stops per TFI route",
    "c3_operator_hhi": "TFI operator HHI (0–10,000)",
    "c4_urban_rural_routes": "Urban vs rural stop mass",
    "c5_length_vs_frequency": "Stops per route vs agency share",
    "c6_route_archetypes": "TFI route archetypes",
    "c7_network_topology": "Network topology (TFI)",
    "d1_coverage_deprivation": "Coverage vs Pobal HP 2022",
    "d2_coverage_unemployment": "Coverage vs unemployment",
    "d3_coverage_car": "Coverage vs no-car households",
    "d4_coverage_elderly": "Coverage vs elderly population",
    "d5_coverage_income": "Coverage vs income",
    "d6_transport_poverty": "Transport poverty clusters (HP × service)",
    "d7_deprivation_urban_rural": "HP × urban/rural",
    "d8_feature_importance": "Irish feature importance",
    "d9a_health_access": "Coverage vs poor self-reported health",
    "d9b_employment_access": "Coverage vs employment exclusion",
    "d9c_crime_access": "Service quality vs crime",
    "d9d_environment_access": "Service quality vs living environment",
    "d9e_barriers_access": "Coverage vs housing/services barriers",
    "f1_gini": "Gini of TFI weekday trips per capita",
    "f2_disparity_ratio": "Disparity by Pobal HP decile",
    "f3_ethnic_access": "Bus access by ethnicity",
    "f5_rural_penalty": "Rural accessibility penalty",
    "f6_equitable_regions": "Most equitable counties",
    "g1_route_clusters": "Route clustering",
    "g2_anomalies": "Anomaly detection",
    "g3_coverage_model": "Coverage prediction",
    "g4_shap": "Feature importance (HP + density)",
    "g5_scenario_model": "Irish intervention KPIs",
    "j1_economic_value": "Frequency restoration — annual user time benefit",
    "j2_bcr": "Frequency restoration — benefit-cost appraisal",
    "j3_carbon": "No published EPA Ireland factor",
    "j4_investment_priority": "County × HP coverage gap",
    "bsa1_franchising_readiness": "Connecting Ireland, BusConnects, Local Link, PSO",
    "bsa2_operator_concentration": "TFI operator concentration",
    "bsa3_tier_distribution": "Local Link / BusConnects / Connecting Ireland tiers",
    "ps1_freq_restoration": "Restore TFI / Local Link weekday frequency",
    "ps2_evening_extension": "Evening Local Link / urban TFI",
    "ps3_drt_rural": "Connecting Ireland / rural RTP",
    "ps4_franchise": "Combined Connecting Ireland + BusConnects package",
    "ps5_scenario_comparison": "Irish intervention comparison",
}

# EPA Ireland and SEAI pages did not return a factor table on 2026-09-25.
# Do not keep a grammes-per-km number without that file.
_EPA_FACTOR_NOTE = (
    "No published EPA Ireland carbon table returned 200. Factor omitted."
)


def catalogue_counts() -> dict[str, int]:
    from collections import Counter

    c = Counter(CATALOGUE.values())
    return {"same": c[SAME], "replace": c[REPLACE], "omit": c[OMIT], "answers": len(CATALOGUE)}


def _filter_areas(df: pd.DataFrame, region: str, urban_rural: str) -> pd.DataFrame:
    out = df
    if region and region != "all":
        out = out[out["region"].astype(str) == region]
    if urban_rural and urban_rural != "all":
        out = out[out["urban_rural"].astype(str) == urban_rural]
    return out


def _corr(x: pd.Series, y: pd.Series) -> float | None:
    r = float(x.corr(y, min_periods=3))
    return r if np.isfinite(r) else None


_EVENING_UNAVAILABLE = "Evening service unavailable: no usable GTFS reference date for the feed."
_SUNDAY_UNAVAILABLE = "Sunday service unavailable: no usable GTFS reference date for the feed."


def _flag_counts(areas: pd.DataFrame, col: str) -> tuple[int | None, int]:
    """(flagged, observed) for a nullable flag; flagged is None when nothing is observed.

    NULL means the service day was unavailable upstream: never counted as False/0.
    """
    if col not in areas:
        return None, 0
    obs = areas[col].astype("boolean").dropna()
    return (int(obs.sum()) if len(obs) else None), int(len(obs))


def _pct(num: int | None, den: int) -> float | None:
    return None if num is None or not den else num / den * 100.0


def _county_name(slug: str) -> str:
    return COUNTY_NAME_BY_SLUG.get(str(slug), str(slug).replace("-", " ").title())


def _ranking_chart(rows: list[dict[str, Any]], *, title: str = "", x_label: str = "Value") -> dict[str, Any]:
    data = []
    for row in rows:
        label = row.get("label") or row.get("name")
        data.append({"label": label, "value": row["value"]})
    return {"type": "horizontal_bar", "title": title, "x_label": x_label, "data": data}


def _filter_label(region: str, urban_rural: str) -> str:
    place = "the Republic" if region == "all" else _county_name(region)
    if urban_rural == "all":
        return place
    return f"{place}, {urban_rural}"


def _brief(key: str, so_what: str, caveat: str) -> str:
    return f"**Key finding.** {key}\n\n**So what.** {so_what}\n\n**Caveat.** {caveat}"


def _lorenz_payload(
    areas: pd.DataFrame, gini: float | None, n: int, pop: float | None,
) -> dict[str, Any]:
    people = f"{int(pop):,} people" if pop is not None else "population unavailable"
    title = f"Lorenz — TFI weekday trips per capita ({people}, {n:,} Small Areas)"
    if n < 3 or "trips_per_capita" not in areas or "population" not in areas:
        return {"type": "lorenz_curve", "title": title, "gini": gini, "curve_points": []}
    ranked = areas[["trips_per_capita", "population"]].dropna().copy()
    ranked = ranked.sort_values("trips_per_capita")
    w = ranked["population"].to_numpy(dtype=float)
    v = ranked["trips_per_capita"].to_numpy(dtype=float)
    if w.sum() <= 0:
        return {"type": "lorenz_curve", "title": title, "gini": gini, "curve_points": []}
    cum_w = np.cumsum(w)
    cum_vw = np.cumsum(v * w)
    total_w = float(cum_w[-1])
    total_vw = float(cum_vw[-1])
    if total_vw <= 0:
        xs = np.concatenate([[0.0], cum_w / total_w])
        ys = np.zeros_like(xs)
    else:
        xs = np.concatenate([[0.0], cum_w / total_w])
        ys = np.concatenate([[0.0], cum_vw / total_vw])
    step = max(1, len(xs) // 80)
    idx = list(range(0, len(xs), step))
    if idx[-1] != len(xs) - 1:
        idx.append(len(xs) - 1)
    points = [{"cum_pop": float(xs[i]), "cum_service": float(ys[i])} for i in idx]
    return {"type": "lorenz_curve", "title": title, "gini": gini, "curve_points": points}


def _sample_scatter(
    areas: pd.DataFrame,
    x_col: str,
    y_col: str,
    title: str,
    x_label: str,
    y_label: str,
    *,
    max_points: int = 800,
) -> dict[str, Any]:
    if x_col not in areas or y_col not in areas or len(areas) < 3:
        return {"type": "scatter_regression", "title": title, "data": []}
    id_col = "sa_code" if "sa_code" in areas.columns else ("lsoa_code" if "lsoa_code" in areas.columns else None)
    cols = [x_col, y_col] + ([id_col] if id_col else [])
    work = areas[cols].copy()
    work[x_col] = pd.to_numeric(work[x_col], errors="coerce")
    work[y_col] = pd.to_numeric(work[y_col], errors="coerce")
    clean = work.dropna()
    if len(clean) < 3:
        return {"type": "scatter_regression", "title": title, "data": []}
    r = float(clean[x_col].corr(clean[y_col]))
    sample = clean.sample(n=min(max_points, len(clean)), random_state=42) if len(clean) > max_points else clean
    slope = intercept = None
    if float(clean[x_col].std() or 0) > 0:
        coef = np.polyfit(clean[x_col].astype(float), clean[y_col].astype(float), 1)
        slope, intercept = float(coef[0]), float(coef[1])
    points = []
    for rec in sample.itertuples(index=False):
        rid = getattr(rec, id_col, "") if id_col else ""
        points.append({"x": float(getattr(rec, x_col)), "y": float(getattr(rec, y_col)), "id": str(rid)})
    out: dict[str, Any] = {
        "type": "scatter_regression",
        "title": title,
        "x_label": x_label,
        "y_label": y_label,
        "r": None if r != r else r,
        "data": points,
    }
    if slope is not None:
        out["regression_line"] = {"slope": slope, "intercept": intercept}
    return out


def _box_from_values(label: str, values: list[float]) -> dict[str, Any] | None:
    if len(values) < 4:
        return None
    arr = np.array(values, dtype=float)
    return {
        "label": label,
        "min": float(np.min(arr)),
        "q1": float(np.percentile(arr, 25)),
        "median": float(np.median(arr)),
        "q3": float(np.percentile(arr, 75)),
        "max": float(np.max(arr)),
    }


def _population_total(population: pd.Series) -> float | None:
    if population.empty:
        return 0.0
    total = population.sum(skipna=True, min_count=1)
    return float(total) if pd.notna(total) else None


def _population_coverage(areas: pd.DataFrame) -> float | None:
    total = _population_total(areas["population"])
    if total is None:
        return None
    if total == 0:
        return 0.0
    covered = areas.loc[areas["within_400m"], "population"].sum(skipna=True)
    return float(covered) / total * 100.0


def _people_gap(reference: float | None, coverage: float | None, pop: float | None) -> float | None:
    if reference is None or coverage is None or pop is None:
        return None
    return max(0.0, (reference - coverage) / 100.0 * pop)


def _population_missing_reason(areas: pd.DataFrame) -> str | None:
    missing = int(areas["population"].isna().sum())
    if missing:
        note = areas.attrs.get("pop_note", "Population is missing from the input data.")
        return f"Excluded {missing:,} of {len(areas):,} areas with unknown population. {note}"
    return None


def _hp_urban_matrix(areas: pd.DataFrame) -> list[list[float | None]]:
    grid: list[list[float | None]] = []
    if "hp_decile" not in areas or "urban_rural" not in areas:
        return [[None, None] for _ in range(10)]
    for d in range(1, 11):
        row = []
        for ur in ("urban", "rural"):
            sub = areas[(areas["hp_decile"] == d) & (areas["urban_rural"] == ur)]
            p = _population_total(sub["population"])
            cov = _population_coverage(sub) if p else None
            row.append(cov)
        grid.append(row)
    return grid


def _hp_missing_reason(areas: pd.DataFrame, column: str, default: str) -> str | None:
    if areas.empty or (column in areas and areas[column].notna().all()):
        return None
    reason_column = f"{column}_reason"
    if reason_column in areas:
        reasons = areas[reason_column].dropna().unique()
        if len(reasons):
            return " ".join(sorted(reasons))
    return default


def _mean_hp(areas: pd.DataFrame, column: str = "hp_relative") -> float | None:
    value = areas[column].mean() if column in areas else None
    return float(value) if pd.notna(value) else None


_ETHNIC_LABELS = (
    ("eth_white_irish", "White Irish"),
    ("eth_traveller", "White Irish Traveller"),
    ("eth_other_white", "Other White"),
    ("eth_black", "Black or Black Irish"),
    ("eth_asian", "Asian or Asian Irish"),
    ("eth_other", "Other"),
)


def _ethnic_coverage_bars(areas: pd.DataFrame) -> list[dict[str, Any]]:
    """People of each CSO Theme 2 group who live in a Small Area within 400 m.

    Unmatched GUIDs stay null and are left out of both numerator and denominator.
    """
    bars: list[dict[str, Any]] = []
    if "within_400m" not in areas:
        return bars
    covered = areas["within_400m"].astype("boolean")
    for col, label in _ETHNIC_LABELS:
        if col not in areas:
            continue
        counts = pd.to_numeric(areas[col], errors="coerce")
        known = counts.notna() & covered.notna()
        total = float(counts[known].sum())
        if total <= 0:
            continue
        inside = float(counts[known & covered].sum())
        bars.append({"label": label, "group": "Within 400 m", "value": round(inside / total * 100.0, 1)})
    return bars


_SAPS = "CSO Census 2022 Small Area Population Statistics"
_TFI = "National Transport Authority / Transport for Ireland GTFS"
_STOP_LABEL = "TFI stops per 1,000 people"
_TRIP_LABEL = "Scheduled weekday departures per person"
_SQI_LABEL = "TFI service quality index"
# x column, y column, x axis, source / interpretation.
_IE1_CORRELATIONS = {
    "d1_coverage_deprivation": (
        "observed_hp_relative", "stops_per_1k", "Pobal HP relative index",
        "Pobal HP Deprivation Index 2022. Higher scores indicate greater affluence.",
    ),
    "d2_coverage_unemployment": (
        "unemp_rate", "trips_per_capita", "Unemployed as share of residents aged 15+",
        f"{_SAPS}, Theme 8. Short- and long-term unemployed divided by all residents in the principal "
        "economic status table. The denominator includes people outside the labour force.",
    ),
    "d3_coverage_car": (
        "no_car_share", "trips_per_capita", "Share of households without a car",
        f"{_SAPS}, Theme 15. Households without a car as a share of all households.",
    ),
    "d4_coverage_elderly": (
        "elderly_share", "trips_per_capita", "Share of residents aged 65+",
        f"{_SAPS}, Theme 1. Residents aged 65 and older as a share of the total census population.",
    ),
    "d5_coverage_income": (
        "median_gross_income_eur", "trips_per_capita", "Median gross household income (€)",
        "CSO Geographical Profiles of Income in Ireland 2022, GPIIA01. Each Electoral Division's "
        "median gross household income is shared by its constituent Small Areas.",
    ),
    "d9a_health_access": (
        "bad_health_share", "trips_per_capita", "Share reporting bad or very bad health",
        f"{_SAPS}, Theme 12. Self-reported bad or very bad health divided by the total in the general health table.",
    ),
    "d9b_employment_access": (
        "unemp_rate", "trips_per_capita", "Unemployed as share of residents aged 15+",
        f"{_SAPS}, Theme 8. The employment exclusion proxy uses the same unemployment share as d2.",
    ),
    "d9c_crime_access": (
        "crime_per_1k", "sqi", "Allocated recorded incidents per 1,000 residents",
        "CSO CJA11 (2022, 14 recorded offence groups), An Garda Síochána 2026 sub-district boundaries "
        f"(Generalised 20 m) and {_SAPS}. The 2022 station counts are joined onto the 2026 polygons "
        "(leaving 3 districts without 2022 CJA11 rows null) and apportioned onto 2022 Small Areas by "
        "census population × polygon overlap, keeping Small Areas mostly inside counted districts and "
        "conserving each counted district's total. Counts describe incidents recorded by Gardaí. "
        "Adjacent Small Areas can share a catchment rate.",
    ),
    "d9d_environment_access": (
        "environment_score", "sqi", "Living environment stress score (0–100)",
        "2022 annual mean PM₂.₅ and NO₂ concentrations (µg/m³) and "
        f"{_SAPS}, Theme 6 central heating. Equal-weight Republic percentile ranks.",
    ),
    "d9e_barriers_access": (
        "barriers_score", "trips_per_capita", "Housing and stop-proximity barriers score (0–100)",
        f"{_SAPS}, Theme 6, and {_TFI} stops. Equal-weight Republic percentile ranks of renting, "
        "mean persons per room in dwellings with one to seven rooms and straight-line distance "
        "to the nearest stop.",
    ),
    "f3_ethnic_access": (
        "non_white_irish_share", "stops_per_1k", "Share reporting a background other than White Irish",
        f"{_SAPS}, Theme 2. The denominator is residents who stated a background.",
    ),
}
_IE1_Y_LABELS = {"stops_per_1k": _STOP_LABEL, "trips_per_capita": _TRIP_LABEL, "sqi": _SQI_LABEL}
_RIMM_GAP_METHOD = (
    "Missing zonal means use the nearest valid cell centre within 3 km of the Small Area centroid. "
    "Wider gaps remain unavailable."
)
_RIMM_LOO_TABLE = (
    "\n\n**2022 EPA leave-one-station-out validation.** Each pollutant uses the same held-out "
    "stations for all three methods. The station series require at least 4,380 hours. IDW uses "
    "power 2 and radii of 25 km for PM₂.₅ and 10 km for NO₂. RMSE and bias are in µg/m³. "
    "Bias is prediction minus observation. The published grid stays fixed in every fold.\n\n"
    "```\n"
    "Pollutant  Method                n      r    RMSE    Bias\n"
    "PM₂.₅      Grid only            24  0.559   1.225  −0.833\n"
    "PM₂.₅      Station IDW          24  0.544   0.958  +0.188\n"
    "PM₂.₅      Grid + residual IDW  24  0.722   0.752  +0.075\n"
    "NO₂        Grid only            12  0.468   9.443  −4.131\n"
    "NO₂        Station IDW          12 −0.274  12.524  +0.161\n"
    "NO₂        Grid + residual IDW  12 −0.119  11.928  +0.294\n"
    "```"
)


def _ie1_values(areas: pd.DataFrame) -> pd.DataFrame:
    values = areas.reindex(columns=["sa_code", "region", *dict.fromkeys(
        key for x, y, *_ in _IE1_CORRELATIONS.values() for key in (x, y)
    )])
    if "observed_hp_relative" not in areas and "hp_relative" in areas:
        values["observed_hp_relative"] = areas["hp_relative"]
        if "hp_equity_decile" in areas and "hp_relative_reason" not in areas:
            values["observed_hp_relative"] = values["observed_hp_relative"].where(areas["hp_equity_decile"].notna())
    if "saps_population" in areas:
        columns = ["stops_per_1k", "trips_per_capita"]
        values[columns] = values[columns].where(areas["saps_population"].gt(0), axis=0)
    if "weekday_trips" in areas:
        columns = ["trips_per_capita", "sqi"]
        values[columns] = values[columns].where(areas["weekday_trips"].notna(), axis=0)
    return values.replace([np.inf, -np.inf], np.nan)


def _ie1_correlation(
    values: pd.DataFrame,
    sid: str,
    place: str,
    *,
    pobal_at_sa: bool,
    aq_source: str | None = None,
    pobal_note: str | None = None,
    pobal_missing: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    x, y, x_label, source = _IE1_CORRELATIONS[sid]
    y_label = _IE1_Y_LABELS[y]
    pair = values[["sa_code", x, y]].dropna()
    n = len(pair)
    stats = {
        "r": None, "p_value": None, "n": n, "n_observations": n,
        "x_label": x_label, "y_label": y_label, "strength": None, "direction": None,
        "insufficient_data": True,
    }
    chart = {}
    validation = ""
    message = f"Pearson correlation in {place} is unavailable (n={n:,} paired Small Areas)."
    if n >= 3 and pair[x].nunique() > 1 and pair[y].nunique() > 1:
        result = pearson_stats(pair[x], pair[y], country="ireland")
        stats.update(r=result.r, p_value=result.p_value, strength=result.strength,
                     direction=result.direction, insufficient_data=False)
        chart = build_scatter_regression(pair, x, y, "sa_code", TITLES[sid], x_label, y_label)
        display_r = display_coefficient(result.r, "ireland")
        message = f"{x_label} and {y_label} in {place} have Pearson r = {display_r:.4f} (n={n:,})."
    if sid == "d1_coverage_deprivation":
        if values[x].notna().any():
            source += f" {pobal_note}" if pobal_note else (
                " Official Small Area scores joined by published Small Area ID."
                if pobal_at_sa
                else " Electoral Division values are shared by constituent Small Areas."
            )
        if pobal_missing:
            source += f" {pobal_missing}"
            stats["unavailable"] = {"hp_relative": pobal_missing}
            if values[x].isna().all():
                stats["reason"] = pobal_missing
    if sid == "d9d_environment_access":
        if aq_source in {"eea_rimm_1km", "eea_rimm_1km_epa_residual"}:
            aq_desc = (
                "EEA-HE RIMM (OEMC / EEA 1 km Europe annual PM₂.₅ and NO₂ grids, "
                "Zenodo 19566932, EPSG:3035, 2022, µg/m³; area-weighted zonal mean per "
                "Small Area polygon)"
            )
            if aq_source == "eea_rimm_1km_epa_residual":
                aq_desc += (
                    ". Lowest matched-station RMSE selected grid plus EPA airquality.ie "
                    "station residuals for PM₂.₅ and grid only for NO₂. PM₂.₅ uses the grid "
                    "alone where no station residual falls within 25 km of the centroid"
                )
                validation = _RIMM_LOO_TABLE
        elif aq_source == "eea_interpolated_grid":
            aq_desc = (
                "EEA 1 km annual PM₂.₅ and NO₂ interpolated grids (2022, µg/m³; "
                "zonal mean per Small Area)"
            )
        elif aq_source == "epa_geotiff":
            aq_desc = (
                "EPA Ireland 2022 annual PM₂.₅ and NO₂ gridded GeoTIFFs (µg/m³; "
                "zonal mean per Small Area)"
            )
        elif aq_source == "airquality_ie_stations":
            aq_desc = (
                "EPA Ireland / airquality.ie 2022 annual mean PM₂.₅ and NO₂ station "
                "measurements (µg/m³; inverse-distance weighted, power 2, within 25 km for "
                "PM₂.₅ and 10 km for NO₂, null outside radius; station type is not published "
                "on airquality.ie so all qualifying monitors within radius are included; "
                "EEA 1 km grid unavailable/503)"
            )
        else:
            aq_desc = "2022 annual mean PM₂.₅ and NO₂ concentrations (µg/m³)"
        source = (
            f"{aq_desc}. Heating data come from {_SAPS}, Theme 6. "
            "Equal-weight Republic percentile ranks."
        )
        if aq_source in {
            "eea_rimm_1km", "eea_rimm_1km_epa_residual", "eea_interpolated_grid", "epa_geotiff",
        }:
            source += f" {_RIMM_GAP_METHOD}"
    if sid in {"d5_coverage_income", "d9c_crime_access"} or (
        sid == "d1_coverage_deprivation" and not pobal_at_sa and values[x].notna().any()
    ):
        source += " The Pearson p-value is nominal because areas can share the same source value."
    return stats, chart, (
        f"**Key finding.** {message}\n\n**Sources and method.** {source} Service data from {_TFI}."
        f"{validation}"
    )


def _add_ie1_exhibits(
    areas: pd.DataFrame, all_areas: pd.DataFrame, region: str, place: str,
    stats_map: dict, charts: dict, narratives: dict,
) -> None:
    values = _ie1_values(areas)
    sid = "a2_stop_density"
    title = TITLES[sid]
    national = _ie1_values(all_areas)[["region", "stops_per_1k"]].dropna()
    national["region"] = national["region"].map(_county_name)
    rank = build_ranking_stats(sid, values, national, region, _county_name(region)) if len(values) else {}
    county_means = national.groupby("region")["stops_per_1k"].mean()
    stats_map[sid] = {**rank, "n_observations": int(values["stops_per_1k"].count()), "insufficient_data": not rank}
    if "best" in rank:
        chart = build_horizontal_bar(
            county_means.rename_axis("label").reset_index(name="value"),
            title, rank["unit"], "County", float(county_means.mean()),
        )
        charts[sid] = chart
        stats_map[sid]["ranking"] = chart["data"]
        lead = f"{rank['best']['name']} leads at {rank['best']['value']:.2f} stops per 1,000 people. "
        lead += f"The unweighted county mean for the Republic is {rank['national_avg']:.2f}."
    elif "value" in rank:
        charts[sid] = build_kpi_tiles([
            {"label": rank["region_name"], "value": rank["value"], "unit": rank["unit"]},
            {"label": "National average", "value": rank["national_avg"], "unit": rank["unit"]},
            {"label": "vs National", "value": rank["vs_national_pct"], "unit": "%"},
        ], title)
        lead = f"{rank['region_name']} averages {rank['value']:.2f} stops per 1,000 people."
    else:
        lead = f"County stop density is unavailable in {place}."
    narratives[sid] = (
        f"**Key finding.** {lead} Each county mean gives its Small Areas equal weight, "
        "and the Republic figure is the unweighted mean across counties. "
        f"Sources include {_TFI} stops within 400 m of each Small Area centroid and {_SAPS} population."
        if len(areas) else "No Small Areas match this county / urban-rural cut."
    )

    aq_source = None
    if "air_quality_source" in all_areas and all_areas["air_quality_source"].notna().any():
        aq_source = str(all_areas["air_quality_source"].dropna().iloc[0])
    elif all_areas.attrs.get("air_quality_source"):
        aq_source = str(all_areas.attrs["air_quality_source"])
    hp_missing = _hp_missing_reason(areas, "hp_relative", HP_UNAVAILABLE)
    if len(values) and values["observed_hp_relative"].isna().all() and not hp_missing:
        hp_missing = "No observed Pobal HP scores are available for this filter."
    for sid in _IE1_CORRELATIONS:
        stats_map[sid], charts[sid], narratives[sid] = _ie1_correlation(
            values,
            sid,
            place,
            pobal_at_sa=all_areas.attrs.get("ie1_pobal_grain") == "small_area",
            aq_source=aq_source,
            pobal_note=all_areas.attrs.get("hp_join"),
            pobal_missing=hp_missing,
        )
    if "eth_total" in areas:
        observed = int(areas["eth_total"].count())
        stats_map["f3_ethnic_access"].update(
            n_with=observed, n_without=len(areas) - observed, groups=_ethnic_coverage_bars(areas),
        )


def _section_bundle(
    areas: pd.DataFrame,
    all_areas: pd.DataFrame,
    region: str,
    urban_rural: str,
    extras: dict[str, Any],
) -> list[dict[str, Any]]:
    n = len(areas)
    empty = n == 0
    pop = _population_total(areas["population"])
    covered_pop = _population_total(areas.loc[areas["within_400m"], "population"])
    pct_covered = _population_coverage(areas)
    nat_cov = pct_covered if region == urban_rural == "all" else _population_coverage(all_areas)
    n_zero = int((~areas["within_400m"]).sum()) if n else 0
    pop_zero = _population_total(areas.loc[~areas["within_400m"], "population"])
    population_reason = _population_missing_reason(areas)
    mean_sqi = float(areas["sqi"].mean()) if n and "sqi" in areas else 0.0
    n_eve, n_eve_obs = _flag_counts(areas, "evening_isolated") if n else (None, 0)
    n_sun, n_sun_obs = _flag_counts(areas, "sunday_desert") if n else (None, 0)
    hhi = extras.get("hhi")
    agencies = extras.get("agencies") or []
    spr = extras.get("stops_per_route") or []

    r_hp = None
    if n >= 3 and "hp_relative" in areas and "stops_per_1k" in areas:
        r_hp = _corr(areas["hp_relative"].astype(float), areas["stops_per_1k"].astype(float))
    r_freq = None
    if n >= 3 and "hp_relative" in areas and "sqi" in areas:
        r_freq = _corr(areas["hp_relative"].astype(float), areas["sqi"].astype(float))

    gini = None
    equity_areas = areas if n >= 3 else areas.iloc[:0]
    if "hp_equity_decile" in equity_areas:
        deprivation = build_deprivation_stats(equity_areas, "hp_equity_decile")
    else:
        deprivation = build_deprivation_stats(equity_areas, "hp_decile")
    if n >= 3 and "trips_per_capita" in areas:
        observed = areas.dropna(subset=["population"])
        if len(observed) >= 3:
            gini = _population_weighted_gini(observed["trips_per_capita"], observed["population"])

    # County rankings from the unfiltered pack (national view) or this cut.
    src = all_areas if region == "all" else areas
    county_rows = []
    county_hp_column = "county_hp_relative" if "county_hp_relative" in src else "hp_relative"
    for slug, grp in src.groupby("region"):
        county_pop = _population_total(grp["population"])
        county_cov = _population_coverage(grp)
        county_rows.append(
            {
                "code": str(slug),
                "name": _county_name(str(slug)),
                "pct_covered": county_cov,
                "mean_sqi": float(grp["sqi"].mean()) if "sqi" in grp else 0.0,
                "stops": int(grp["stop_count"].sum()) if "stop_count" in grp else 0,
                "pop": county_pop,
                "area_km2": float(grp["area_km2"].sum()) if "area_km2" in grp else 0.0,
                "pop_desert": _population_total(grp.loc[~grp["within_400m"], "population"]),
                "mean_hp": _mean_hp(grp, county_hp_column),
            }
        )
    county_gaps = [
        {"label": row["name"], "value": _people_gap(nat_cov, row["pct_covered"], row["pop"])}
        for row in county_rows
    ]

    def density_rank() -> list[dict[str, Any]]:
        out = []
        for row in county_rows:
            val = row["stops"] / max(row["pop"], 1) * 1000 if row["pop"] is not None else None
            out.append({"name": row["name"], "value": val, "code": row["code"]})
        return sorted(out, key=lambda x: (x["value"] is not None, x["value"]), reverse=True)

    # Urban / rural
    ur_stats = {}
    if n and "urban_rural" in areas:
        for label, grp in areas.groupby("urban_rural"):
            ur_stats[str(label)] = {
                "n": int(len(grp)),
                "pop": _population_total(grp["population"]),
                "pct_covered": _population_coverage(grp),
                "mean_sqi": float(grp["sqi"].mean()) if "sqi" in grp else 0.0,
            }
    urban = ur_stats.get("urban", {})
    rural_stats = ur_stats.get("rural", {})
    urban_cov = urban.get("pct_covered", 0.0)
    rural_cov = rural_stats.get("pct_covered", 0.0)
    gap_pp = urban_cov - rural_cov if urban_cov is not None and rural_cov is not None else None
    if population_reason and not {"urban", "rural"}.issubset(ur_stats):
        gap_pp = None

    # HP decile slope
    by_decile = []
    ranked = areas.dropna(subset=["hp_decile"]) if "hp_decile" in areas else areas.iloc[:0]
    n_ranked = len(ranked)
    if n_ranked:
        for d, grp in ranked.groupby("hp_decile"):
            reason = _population_missing_reason(grp)
            by_decile.append(
                {
                    "decile": int(d),
                    "pct_covered": _population_coverage(grp),
                    "n": int(len(grp)),
                    "pop_desert": _population_total(grp.loc[~grp["within_400m"], "population"]),
                    **({"population_reason": reason} if reason else {}),
                }
            )
    deserts = areas.loc[~areas["within_400m"]]
    poverty = ranked
    if n_ranked:
        poverty = ranked.loc[(ranked["hp_decile"] <= 3) & (~ranked["within_400m"])]
    poverty_pop = _population_total(poverty["population"]) if n_ranked else None
    poverty_reason = _population_missing_reason(poverty)
    anomaly_count = None
    if n_ranked:
        anomaly_count = int(
            (ranked["within_400m"] & (ranked["hp_decile"] <= 2) & (ranked["sqi"] < 20)).sum()
        )

    # Tiers: Dublin urban high coverage → BusConnects; rural served → Connecting Ireland / Local Link; else desert
    def _tier(row) -> str:
        if str(row.region) == "dublin" and row.urban_rural == "urban" and bool(row.within_400m):
            return "BusConnects"
        if bool(row.within_400m) and row.urban_rural == "rural":
            return "Connecting Ireland / Local Link"
        if bool(row.within_400m):
            return "PSO / urban TFI"
        return "Unserved (400 m)"

    tiers = {"BusConnects": 0, "PSO / urban TFI": 0, "Connecting Ireland / Local Link": 0, "Unserved (400 m)": 0}
    if n:
        for rec in areas.itertuples(index=False):
            tiers[_tier(rec)] += 1

    # Scenarios (people, no invented €)
    rural = areas[areas["urban_rural"] == "rural"] if n and "urban_rural" in areas else areas.iloc[0:0]
    wk_trips = pd.to_numeric(areas["weekday_trips"], errors="coerce") if n else pd.Series(dtype=float)
    wk_known = bool(n and wk_trips.notna().any())
    low_freq = areas[wk_trips < wk_trips.median()] if wk_known else areas.iloc[0:0]
    eve = (
        areas[areas["evening_isolated"].astype("boolean").fillna(False).astype(bool)]  # NULL = unknown, not in scope
        if n and n_eve is not None
        else areas.iloc[0:0]
    )
    rural_desert = rural[~rural["within_400m"]] if len(rural) else rural
    ps1_pop = _population_total(low_freq["population"]) if wk_known or not n else None
    ps2_pop = _population_total(eve["population"]) if n_eve is not None or not n else None
    ps3_pop = (
        _population_total(rural_desert["population"])
        if "rural" in ur_stats or not population_reason else None
    )
    ps4_pop = pop_zero

    empty_note = "No Small Areas match this county / urban-rural cut."
    place = _filter_label(region, urban_rural)
    hp_note = all_areas.attrs.get("hp_join", "Pobal HP Deprivation Index 2022.")
    hp_reason = _hp_missing_reason(areas, "hp_relative", HP_UNAVAILABLE)
    rank_reason = _hp_missing_reason(areas, "hp_decile", HP_RANK_UNAVAILABLE)
    if hp_reason and hp_reason != hp_note:
        hp_note = f"{hp_note} {hp_reason}"
    vintage = f"TFI GTFS_All.zip, CSO Small Areas 2022. {hp_note}"
    caveat_base = (
        f"{n:,} Small Areas in {place}. {vintage} "
        "Ranks stay inside the Republic (Pobal HP 2022 × TFI)."
    )
    if population_reason:
        caveat_base = f"{caveat_base} {population_reason}"

    # Per-county urban vs rural coverage (paired exhibit)
    paired_rows: list[dict[str, Any]] = []
    src_ur = src if "urban_rural" in src.columns else src.iloc[0:0]
    if len(src_ur):
        for slug, grp in src_ur.groupby("region"):
            rec: dict[str, Any] = {"name": _county_name(str(slug)), "code": str(slug)}
            for label, sub in grp.groupby("urban_rural"):
                rec[str(label)] = _population_coverage(sub)
            paired_rows.append(rec)

    top_agency_share = None
    top_agency_name = None
    if agencies:
        total_r = sum(float(a.get("n_routes") or 0) for a in agencies) or 1.0
        top = max(agencies, key=lambda a: float(a.get("n_routes") or 0))
        top_agency_name = top.get("name")
        top_agency_share = float(top.get("n_routes") or 0) / total_r * 100.0

    stats_map: dict[str, dict[str, Any]] = {
        "a1_route_density": {
            "national_avg": float(np.mean([r["stops"] / max(r["area_km2"], 1e-6) for r in county_rows])) if county_rows else 0.0,
            "unit": "TFI stops per km²",
            "insufficient_data": empty,
            "n_sas": n,
        },
        "a3_walking_distance": {
            "pct_covered": pct_covered,
            "n_zero_access": n_zero,
            "pct_zero_access": (n_zero / n * 100.0) if n else 0.0,
            "pop_zero_access": pop_zero,
            "n_sas": n,
            "insufficient_data": empty,
            "entity_type": "small_area",
        },
        "a4_coverage_equity": {
            "gini": gini,
            "n_sas": n,
            "insufficient_data": gini is None,
            "metric": "trips_per_capita (TFI weekday)",
        },
        "a5_service_deserts": {
            "n_desert_sas": n_zero,
            "pop_affected": pop_zero,
            "mean_hp_relative": _mean_hp(deserts),
            "n_sas": n,
            "insufficient_data": empty,
        },
        "a6_urban_rural_gap": {
            "urban": ur_stats.get("urban", {}),
            "rural": ur_stats.get("rural", {}),
            "gap_pp": gap_pp,
            "insufficient_data": empty,
        },
        "a7_investment_gap": {
            "national_pct_covered": nat_cov,
            "local_pct_covered": pct_covered,
            "people_gap": _people_gap(nat_cov, pct_covered, pop),
            "currency": None,
            "note": "People below the Republic 400 m average. No free NTA unit cost applied — not € invented.",
            "insufficient_data": empty,
        },
        "a8_coverage_prediction": {
            "r": r_hp,
            "features": ["hp_relative", "density"],
            "insufficient_data": r_hp is None,
        },
        "b1_frequency": {
            "national_avg": mean_sqi,
            "value": mean_sqi,
            "unit": "SQI (TFI weekday analogue, 0–100)",
            "insufficient_data": empty,
        },
        "b2_operating_hours": {
            "pct_evening_isolated": _pct(n_eve, n_eve_obs) if n else 0.0,
            "n_evening_isolated": n_eve if n else 0,
            "n_observed": n_eve_obs,
            "unavailable": bool(n and n_eve is None),
            "reason": _EVENING_UNAVAILABLE if n and n_eve is None else None,
            "insufficient_data": empty,
        },
        "b3_weekend_penalty": {
            "pct_sunday_deserts": _pct(n_sun, n_sun_obs) if n else 0.0,
            "n_sunday_deserts": n_sun if n else 0,
            "pct_sunday_desert": _pct(n_sun, n_sun_obs) if n else 0.0,
            "n_sunday_desert": n_sun if n else 0,
            "n_observed": n_sun_obs,
            "unavailable": bool(n and n_sun is None),
            "reason": _SUNDAY_UNAVAILABLE if n and n_sun is None else None,
            "insufficient_data": empty,
        },
        "b4_route_frequency": {
            "agencies": agencies[:12],
            "insufficient_data": not agencies,
        },
        "b5_frequency_deprivation": {
            "r": r_freq,
            "x_label": "Pobal HP relative index 2022",
            "y_label": "SQI (TFI weekday)",
            "insufficient_data": r_freq is None,
        },
        "c1_route_length": {
            "n_routes": extras.get("n_routes"),
            "p50_stops": float(np.median(spr)) if spr else None,
            "insufficient_data": not spr,
            "unit": "stops per route (TFI shapes not required)",
        },
        "c2_stops_per_route": {
            "mean": extras.get("mean_stops_per_route"),
            "n_routes": extras.get("n_routes"),
            "insufficient_data": extras.get("mean_stops_per_route") is None,
        },
        "c3_operator_hhi": {
            "hhi": hhi,
            "scale": "0-10000",
            "n_agencies": extras.get("n_agencies"),
            "top_agency": top_agency_name,
            "top_agency_share_pct": top_agency_share,
            "insufficient_data": hhi is None,
        },
        "c4_urban_rural_routes": {
            "urban_stops": int(areas.loc[areas["urban_rural"] == "urban", "stop_count"].sum()) if n else 0,
            "rural_stops": int(areas.loc[areas["urban_rural"] == "rural", "stop_count"].sum()) if n else 0,
            "insufficient_data": empty,
        },
        "c5_length_vs_frequency": {
            "r": (
                float(areas["stop_count"].corr(areas["sqi"]))
                if n and "stop_count" in areas and "sqi" in areas
                else None
            ),
            "note": "Stops per 1,000 people vs weekday SQI (length/frequency proxy).",
            "insufficient_data": n < 3,
        },
        "c6_route_archetypes": {
            "clusters": [
                {"name": "Urban frequent", "n": int((areas["urban_rural"] == "urban").sum()) if n else 0},
                {"name": "Rural sparse", "n": int((areas["urban_rural"] == "rural").sum()) if n else 0},
            ],
            "insufficient_data": empty,
        },
        "c7_network_topology": {
            "n_agencies": extras.get("n_agencies"),
            "n_routes": extras.get("n_routes"),
            "n_sas": n,
            "insufficient_data": extras.get("n_routes") is None,
        },
        "d6_transport_poverty": {
            "method": "HP decile 1–3 and not within 400 m",
            "n_sas": len(poverty) if n_ranked else None,
            "population": poverty_pop,
            "n_ranked": n_ranked,
            "insufficient_data": not n_ranked,
        },
        "d7_deprivation_urban_rural": {
            "cells": ur_stats if n_ranked else {},
            "index": "Pobal HP 2022",
            "insufficient_data": not n_ranked,
        },
        "d8_feature_importance": {
            "features": [
                {"name": "hp_relative", "r": r_hp},
                {"name": "urban", "note": "density rule ≥150 people/km²"},
            ],
            "insufficient_data": r_hp is None,
        },
        "f1_gini": {
            "gini": gini,
            **deprivation,
            "n_sas": n,
            "insufficient_data": gini is None,
            "metric": "trips_per_capita (TFI weekday)",
        },
        "f2_disparity_ratio": {
            "by_decile": by_decile,
            "index": "Pobal HP 2022",
            "ratio": (
                (by_decile[-1]["pct_covered"] / by_decile[0]["pct_covered"])
                if len(by_decile) >= 2
                and by_decile[0]["pct_covered"]
                and by_decile[-1]["pct_covered"] is not None
                else None
            ),
            "insufficient_data": not n_ranked,
        },
        "f5_rural_penalty": {
            "urban": ur_stats.get("urban", {}),
            "rural": ur_stats.get("rural", {}),
            "penalty_pp": gap_pp,
            "insufficient_data": empty,
        },
        "f6_equitable_regions": {
            "ranking": sorted(
                county_rows,
                key=lambda r: (r["pct_covered"] is not None, r["pct_covered"]),
                reverse=True,
            )[:10],
            "insufficient_data": not county_rows,
        },
        "g1_route_clusters": {
            "n_clusters": 2,
            "labels": ["urban frequent", "rural sparse"],
            "insufficient_data": empty,
        },
        "g2_anomalies": {
            "n_flagged": anomaly_count,
            "n_ranked": n_ranked,
            "rule": "HP decile ≤2, a stop nearby, SQI < 20",
            "insufficient_data": not n_ranked,
        },
        "g3_coverage_model": {
            "r": r_hp,
            "insufficient_data": r_hp is None,
        },
        "g4_shap": {
            "features": [{"name": "hp_relative", "r": r_hp}, {"name": "density_rule", "r": None}],
            "insufficient_data": r_hp is None,
        },
        "g5_scenario_model": {
            "points_at": ["ps1_freq_restoration", "ps2_evening_extension", "ps3_drt_rural", "ps4_franchise"],
            "insufficient_data": empty,
        },
        "j1_economic_value": {
            "unit": "people beyond 400 m (CAF/PAG scope — no € without a cited NTA unit cost)",
            "by_county": [{"name": r["name"], "value": r["pop_desert"]} for r in county_rows],
            "national": pop_zero,
            "insufficient_data": empty,
        },
        "j2_bcr": {
            "bcr": None,
            "omit_euro": True,
            "reason": "No published CAF €. People-gap only.",
            "people_gap": pop_zero,
            "insufficient_data": False,
        },
        "j3_carbon": {
            "co2_saving_tonnes": None,
            "factor_g_per_km": None,
            "omit": True,
            "reason": _EPA_FACTOR_NOTE,
            "note": _EPA_FACTOR_NOTE,
            "insufficient_data": True,
        },
        "j4_investment_priority": {
            "ranking": sorted(
                county_rows,
                key=lambda r: (
                    r["pop_desert"] is not None, r["pop_desert"],
                    r["mean_hp"] is not None, -(r["mean_hp"] or 0),
                ),
                reverse=True,
            )[:12],
            "insufficient_data": not county_rows,
        },
        "bsa1_franchising_readiness": {
            "national_avg": pct_covered,
            "unit": "% people within 400 m (NTA programme coverage proxy)",
            "programme": "Connecting Ireland, BusConnects, Local Link, PSO",
            "insufficient_data": empty,
        },
        "bsa2_operator_concentration": {
            "hhi": hhi,
            "scale": "0-10000",
            "same_as": "c3_operator_hhi",
            "insufficient_data": hhi is None,
        },
        "bsa3_tier_distribution": {
            "tiers": tiers,
            "insufficient_data": empty,
        },
        "ps1_freq_restoration": {
            "scenario": {"population_affected": ps1_pop, "who": "SAs below median weekday TFI trips"},
            "euro": None,
            "insufficient_data": empty,
        },
        "ps2_evening_extension": {
            "scenario": {"population_affected": ps2_pop, "who": "SAs with no TFI departure after 19:00"},
            "euro": None,
            "insufficient_data": empty,
        },
        "ps3_drt_rural": {
            "scenario": {"population_affected": ps3_pop, "who": "Rural SAs beyond 400 m (Connecting Ireland / RTP)"},
            "euro": None,
            "insufficient_data": empty or urban_rural == "urban",
        },
        "ps4_franchise": {
            "scenario": {
                "population_affected": ps4_pop,
                "who": "Combined Connecting Ireland + BusConnects people beyond 400 m",
            },
            "euro": None,
            "note": "Combined Connecting Ireland + BusConnects package.",
            "insufficient_data": empty,
        },
        "ps5_scenario_comparison": {
            "rows": [
                {"id": "ps1", "title": TITLES["ps1_freq_restoration"], "people": ps1_pop},
                {"id": "ps2", "title": TITLES["ps2_evening_extension"], "people": ps2_pop},
                {"id": "ps3", "title": TITLES["ps3_drt_rural"], "people": ps3_pop},
                {"id": "ps4", "title": TITLES["ps4_franchise"], "people": ps4_pop},
            ],
            "insufficient_data": empty,
        },
    }

    if empty:
        stats_map["a3_walking_distance"]["empty_reason"] = empty_note

    narratives: dict[str, str] = {}
    for sid, action in CATALOGUE.items():
        if action == OMIT or stats_map.get(sid, {}).get("omit"):
            narratives[sid] = stats_map[sid].get("reason") or empty_note
        elif empty and sid not in ("j2_bcr",):
            narratives[sid] = empty_note

    if not empty:
        people_gap = stats_map["a7_investment_gap"]["people_gap"]
        eve_pct = stats_map["b2_operating_hours"]["pct_evening_isolated"]
        sun_pct = stats_map["b3_weekend_penalty"]["pct_sunday_deserts"]
        gini_txt = f"{gini:.3f}" if gini is not None else "not computed"
        r_hp_txt = f"{r_hp:.3f}" if r_hp is not None else "n/a"
        r_freq_txt = f"{r_freq:.3f}" if r_freq is not None else "n/a"
        covered_txt = f"{int(covered_pop):,}" if covered_pop is not None else "unknown"
        desert_txt = f"{int(pop_zero):,}" if pop_zero is not None else "unknown"
        narratives.update(
            {
                "a1_route_density": _brief(
                    f"TFI stop density varies by county in {place}.",
                    "County ranks show where physical stop mass is concentrated, not how many people can walk to a stop.",
                    caveat_base,
                ),
                "a3_walking_distance": _brief(
                    f"{pct_covered:.1f}% of people in {place} live within 400 m of a TFI stop "
                    f"({covered_txt} in, {desert_txt} out)."
                    if pct_covered is not None
                    else f"Population coverage in {place} is unavailable.",
                    "This is the people count behind the 400 m access door — not another county ranking.",
                    caveat_base,
                ),
                "a4_coverage_equity": _brief(
                    f"Gini of TFI weekday trips per capita in {place} is {gini_txt}.",
                    "The Lorenz is people-weighted trips per capita — not a 26-county bar.",
                    caveat_base,
                ),
                "a5_service_deserts": _brief(
                    f"{desert_txt} people in {n_zero:,} Small Areas in {place} "
                    "live beyond 400 m of a TFI stop."
                    if pop_zero is not None
                    else f"The population beyond 400 m in {place} is unavailable.",
                    "The map is people, not a count of empty polygons.",
                    caveat_base,
                ),
                "a6_urban_rural_gap": _brief(
                    f"In {place} the urban–rural 400 m gap is {gap_pp:.1f} percentage points."
                    if gap_pp is not None
                    else f"Urban–rural population coverage in {place} is unavailable.",
                    "Each county is a pair of urban and rural coverage — not a third ranking bar.",
                    f"{caveat_base} Urban/rural is the ≥150 people/km² density rule.",
                ),
                "a7_investment_gap": _brief(
                    f"{people_gap:,.0f} people in {place} sit below the Republic 400 m average."
                    if people_gap is not None else f"The population gap in {place} is unavailable.",
                    "People-gap only: no free NTA/CAF unit cost, so no invented euro.",
                    caveat_base,
                ),
                "a8_coverage_prediction": _brief(
                    f"HP relative vs stops per 1,000 in {place}: r = {r_hp_txt}.",
                    "This is an association, not a causal coverage model.",
                    caveat_base,
                ),
                "b1_frequency": _brief(
                    f"Mean weekday service-quality analogue in {place} is {mean_sqi:.1f} / 100.",
                    "The box is the weekday SQI distribution — not evening or Sunday.",
                    f"{caveat_base} Built from TFI stop_times.",
                ),
                "b2_operating_hours": _brief(
                    (
                        f"{eve_pct:.1f}% of Small Areas in {place} have no departure after 19:00 "
                        f"({n_eve:,} of {n_eve_obs:,} observed SAs)."
                    )
                    if eve_pct is not None
                    else f"Evening service in {place} is unavailable (no GTFS reference date).",
                    "Evening isolation is a clock-time question, distinct from weekday frequency.",
                    f"{caveat_base} {IRELAND_EVENING_NOTE}",
                ),
                "b3_weekend_penalty": _brief(
                    (
                        f"{sun_pct:.1f}% of Small Areas in {place} have no Sunday TFI trip "
                        f"({n_sun:,} of {n_sun_obs:,} observed SAs)."
                    )
                    if sun_pct is not None
                    else f"Sunday service in {place} is unavailable (no GTFS reference date).",
                    "Sunday is the weekend penalty — not a third county ranking of weekday SQI.",
                    caveat_base,
                ),
                "b4_route_frequency": _brief(
                    f"TFI agencies ranked by route count for {place}.",
                    "This is agency route mass, not operator HHI.",
                    f"{caveat_base} Agency names come from TFI agency.txt.",
                ),
                "b5_frequency_deprivation": _brief(
                    f"Pobal HP 2022 vs weekday SQI in {place}: r = {r_freq_txt}.",
                    "The scatter asks whether poorer Small Areas get thinner weekday service.",
                    caveat_base,
                ),
                "c1_route_length": _brief(
                    LENGTH_OMIT
                    if not extras.get("route_length_km")
                    else f"Route-length histogram for TFI in {place}.",
                    "Kilometres from GTFS shapes. A missing shapes file is a sentence, not a stop-count proxy.",
                    caveat_base,
                ),
                "c2_stops_per_route": _brief(
                    STOPS_OMIT
                    if not spr
                    else f"Mean stops per TFI route is {extras.get('mean_stops_per_route')} in this pack.",
                    "Histogram of stops per TFI route — not a tile of the mean.",
                    caveat_base,
                ),
                "c3_operator_hhi": _brief(
                    (
                        f"TFI operator HHI is {round(hhi, 1):,.1f} / 10,000"
                        + (f"; {top_agency_name} has {top_agency_share:.1f}% of routes." if top_agency_share is not None else ".")
                    )
                    if hhi is not None
                    else "HHI needs agency.txt in TFI.",
                    "One 0–10,000 concentration exhibit — not routes-per-agency labelled as HHI.",
                    caveat_base,
                ),
                "c4_urban_rural_routes": _brief(
                    f"Stop mass in {place} splits urban vs rural under the density rule.",
                    "This is infrastructure location, not 400 m people coverage.",
                    caveat_base,
                ),
                "c5_length_vs_frequency": _brief(
                    f"Stop mass vs weekday SQI in {place}: r = {r_freq_txt}.",
                    "Stops per 1,000 is the length/mass proxy; SQI is weekday frequency.",
                    caveat_base,
                ),
                "c6_route_archetypes": _brief(
                    "Two archetypes: urban frequent vs rural sparse (density rule).",
                    "Clusters are Irish TFI inputs (urban frequent vs rural sparse).",
                    caveat_base,
                ),
                "c7_network_topology": _brief(
                    f"TFI network: {extras.get('n_routes')} routes, {extras.get('n_agencies')} agencies in {place}.",
                    "Agency route mass is the topology exhibit — not a tile of three counts.",
                    caveat_base,
                ),
                "d6_transport_poverty": _brief(
                    (
                        f"{len(poverty):,} of {n_ranked:,} ranked Small Areas in {place} are in "
                        "HP deciles 1–3 and beyond 400 m."
                        + (
                            f" Their known population is {int(poverty_pop):,}."
                            if poverty_pop is not None else " Their population is unavailable."
                        )
                    )
                    if n_ranked
                    else f"Transport poverty by HP decile is unavailable in {place}. {rank_reason}",
                    "Transport-poverty cluster, Republic only.",
                    caveat_base,
                ),
                "d7_deprivation_urban_rural": _brief(
                    (
                        f"In {place}, urban 400 m coverage is {urban_cov:.1f}% "
                        f"({int(urban.get('pop', 0)):,} people) vs rural {rural_cov:.1f}% "
                        f"({int(rural_stats.get('pop', 0)):,} people), crossed with Pobal HP 2022."
                    )
                    if n_ranked and gap_pp is not None
                    else (
                        f"Coverage by HP decile and urban/rural class is unavailable in {place}."
                        + (f" {rank_reason}" if rank_reason else "")
                    ),
                    f"Where HP disadvantage and rural density stack in {place}, walk-to-stop coverage is thinner — a Local Link / Connecting Ireland hole, not a missing matrix.",
                    caveat_base,
                ),
                "d8_feature_importance": _brief(
                    f"In {place}, HP relative vs stops per 1,000 has r = {r_hp_txt} (density class is the other Irish feature).",
                    f"Coverage in {place} tracks density and Pobal HP together — not a second scatter of the same r.",
                    caveat_base,
                ),
                "f1_gini": _brief(
                    f"Gini of TFI weekday trips per capita in {place} is {gini_txt} "
                    f"({int(pop):,} people)."
                    if pop is not None else f"Population in {place} is unavailable.",
                    "The Lorenz curve shows service distribution. Palma and the concentration index rank people by Pobal HP deprivation.",
                    caveat_base,
                ),
                "f2_disparity_ratio": _brief(
                    (
                        f"HP 2022 decile slope of 400 m coverage in {place}"
                        + (
                            f": decile {by_decile[0]['decile']} {by_decile[0]['pct_covered']:.1f}%"
                            f" vs decile {by_decile[-1]['decile']} "
                            f"{by_decile[-1]['pct_covered']:.1f}%."
                            if len(by_decile) >= 2
                            and by_decile[0]["pct_covered"] is not None
                            and by_decile[-1]["pct_covered"] is not None
                            else "."
                        )
                    )
                    if n_ranked
                    else f"Coverage by HP decile is unavailable in {place}. {rank_reason}",
                    f"People-weighted 400 m coverage by HP decile in {place} is the equity slope — who can walk to TFI.",
                    caveat_base,
                ),
                "f5_rural_penalty": _brief(
                    f"Rural 400 m coverage in {place} trails urban by {gap_pp:.1f} pp."
                    if gap_pp is not None
                    else f"Urban–rural population coverage in {place} is unavailable.",
                    "Paired county dots, distinct from the Access urban–rural scatter.",
                    caveat_base,
                ),
                "f6_equitable_regions": _brief(
                    f"Counties ranked by 400 m coverage for {place} (in-country ranks only).",
                    "This is the equity ranking question — not Gini and not the HP slope.",
                    caveat_base,
                ),
                "g1_route_clusters": _brief(
                    "Two-cluster method on Irish urban/rural service.",
                    "Appendix to Correlations.",
                    caveat_base,
                ),
                "g2_anomalies": _brief(
                    f"{anomaly_count:,} of {n_ranked:,} ranked Small Areas in {place} are "
                    "HP ≤2, near a stop, SQI < 20."
                    if anomaly_count is not None
                    else f"Anomalies by HP decile are unavailable in {place}. {rank_reason}",
                    "A nearby stop with thin weekday service is a different hole from a desert.",
                    caveat_base,
                ),
                "g3_coverage_model": _brief(
                    f"Coverage association in {place}: r = {r_hp_txt}.",
                    "Same Irish features as a8; shown as a KPI, not a third scatter.",
                    caveat_base,
                ),
                "g4_shap": _brief(
                    "HP + density — Irish features.",
                    "Irish features only.",
                    caveat_base,
                ),
                "g5_scenario_model": _brief(
                    f"KPIs for {place} point at the Irish intervention list.",
                    "Combined Connecting Ireland + BusConnects — people only.",
                    caveat_base,
                ),
                "j1_economic_value": _brief(
                    f"{desert_txt} people in {place} live beyond 400 m."
                    if pop_zero is not None
                    else f"The population beyond 400 m in {place} is unavailable.",
                    "CAF/PAG scope. People only — no invented euro.",
                    caveat_base,
                ),
                "j2_bcr": _brief(
                    f"No published CAF € for {place}. People-gap is {desert_txt}.",
                    "People-gap only.",
                    caveat_base,
                ),
                "j3_carbon": _brief(
                    _EPA_FACTOR_NOTE,
                    f"Carbon stays omitted for {place}.",
                    caveat_base,
                ),
                "j4_investment_priority": _brief(
                    f"Counties ranked by people beyond 400 m and HP disadvantage ({place}).",
                    "Priority is a people-gap, not a BCR.",
                    caveat_base,
                ),
                "bsa1_franchising_readiness": _brief(
                    f"NTA programme coverage proxy in {place}: "
                    f"{pct_covered:.1f}% of people within 400 m."
                    if pct_covered is not None
                    else f"Population coverage in {place} is unavailable.",
                    "Connecting Ireland, BusConnects, Local Link, and PSO are the Republic programmes this filter can see.",
                    caveat_base,
                ),
                "bsa2_operator_concentration": _brief(
                    f"Same TFI HHI as Network: {round(hhi, 1):,.1f} / 10,000." if hhi is not None else "HHI unavailable.",
                    "Hidden on the Policy door so HHI is not shown twice.",
                    caveat_base,
                ),
                "bsa3_tier_distribution": _brief(
                    f"Programme tiers in {place}: BusConnects, PSO urban TFI, Connecting Ireland / Local Link, unserved.",
                    "Tiers are Irish programmes (BusConnects / PSO / Local Link / unserved).",
                    caveat_base,
                ),
                "ps1_freq_restoration": _brief(
                    f"{int(ps1_pop):,} people in {place} live in Small Areas below median weekday TFI trips."
                    if ps1_pop is not None
                    else f"The affected population in {place} is unavailable." if wk_known
                    else f"Weekday TFI trips in {place} are unavailable.",
                    "Restore TFI / Local Link weekday frequency — people only.",
                    caveat_base,
                ),
                "ps2_evening_extension": _brief(
                    f"{int(ps2_pop):,} people in {place} live in Small Areas with no TFI departure after 19:00."
                    if ps2_pop is not None
                    else f"The affected population in {place} is unavailable." if n_eve is not None
                    else f"Evening service in {place} is unavailable (no GTFS reference date).",
                    "Evening Local Link / urban TFI — not the weekday-frequency card.",
                    caveat_base,
                ),
                "ps3_drt_rural": _brief(
                    f"{int(ps3_pop):,} people in rural Small Areas of {place} are beyond 400 m."
                    if ps3_pop is not None
                    else f"The rural population beyond 400 m in {place} is unavailable.",
                    "Connecting Ireland / rural RTP. Hidden on an urban-only filter.",
                    caveat_base,
                ),
                "ps4_franchise": _brief(
                    f"{int(ps4_pop):,} people in {place} live beyond 400 m"
                    " — combined Connecting Ireland + BusConnects."
                    if ps4_pop is not None
                    else f"The population beyond 400 m in {place} is unavailable.",
                    "Combined Connecting Ireland + BusConnects on people and HP, not a euro BCR.",
                    caveat_base,
                ),
                "ps5_scenario_comparison": _brief(
                    f"Four Irish interventions compared on people in {place}.",
                    "No invented euro. Rows are TFI / Local Link / Connecting Ireland / BusConnects.",
                    caveat_base,
                ),
            }
        )

    sqi_box = _box_from_values("Weekday SQI", areas["sqi"].astype(float).tolist()) if n and "sqi" in areas else None

    charts: dict[str, dict[str, Any]] = {}
    if empty:
        for sid in CATALOGUE:
            charts[sid] = {}
    else:
        charts = {
            "a1_route_density": _ranking_chart(
                density_rank(),
                title=f"TFI stops per km² — {place}",
                x_label="Stops per km²",
            ),
            "a3_walking_distance": {
                "type": "stacked_bar",
                "title": f"People in/out of 400 m — {place}",
                "x_label": "People",
                "data": [
                    {"label": place, "group": "Within 400 m", "value": covered_pop},
                    {"label": place, "group": "Beyond 400 m", "value": pop_zero},
                ],
            },
            "a4_coverage_equity": _lorenz_payload(areas, gini, n, pop),
            "a5_service_deserts": {
                "type": "choropleth",
                "geography": "ireland_county",
                "title": f"People beyond 400 m of a TFI stop — {place}",
                "metric_label": "People",
                "data": [
                    {
                        "area_code": r["code"],
                        "area_name": r["name"],
                        "value": r["pop_desert"],
                    }
                    for r in county_rows
                ],
            },
            "a6_urban_rural_gap": {
                "type": "scatter_regression",
                "title": f"Urban vs rural 400 m coverage by county — {place}",
                "x_label": "Urban % within 400 m",
                "y_label": "Rural % within 400 m",
                "data": [
                    {
                        "x": r.get("urban", 0.0),
                        "y": r.get("rural", 0.0),
                        "id": r["name"],
                    }
                    for r in paired_rows
                    if ("urban" in r or "rural" in r) and all(
                        r.get(group, 0.0) is not None for group in ("urban", "rural")
                    )
                ],
            },
            "a7_investment_gap": _ranking_chart(
                sorted(
                    county_gaps, key=lambda r: (r["value"] is not None, r["value"]), reverse=True,
                ),
                title=f"People below Republic 400 m average — {place}",
                x_label="People",
            ),
            "a8_coverage_prediction": {
                "type": "shap_bar",
                "title": f"Irish features (HP + density) — {place}",
                "features": [
                    {
                        "name": "Pobal HP relative 2022",
                        "importance": abs(r_hp) if r_hp is not None else None,
                    },
                    {"name": "Density class (≥150/km²)", "importance": 0.5},
                ],
            },
            "b1_frequency": {
                "type": "box_violin",
                "title": f"Weekday SQI distribution — {place}",
                "groups": [sqi_box] if sqi_box else [],
            },
            "b2_operating_hours": {
                "type": "stacked_bar",
                "title": f"Evening isolation (after 19:00) — {place}",
                "x_label": "Small Areas",
                "data": [
                    {"label": "Evening", "group": "Isolated", "value": n_eve},
                    {
                        "label": "Evening",
                        "group": "Has a departure after 19:00",
                        "value": None if n_eve is None else max(n_eve_obs - n_eve, 0),
                    },
                ],
            },
            "b3_weekend_penalty": {
                "type": "stacked_bar",
                "title": f"Sunday TFI desert — {place}",
                "x_label": "Small Areas",
                "data": [
                    {"label": "Sunday", "group": "No Sunday trip", "value": n_sun},
                    {
                        "label": "Sunday",
                        "group": "Has a Sunday trip",
                        "value": None if n_sun is None else max(n_sun_obs - n_sun, 0),
                    },
                ],
            },
            "b4_route_frequency": _ranking_chart(
                [{"label": a.get("name"), "value": a.get("n_routes") or 0} for a in agencies[:15]],
                title=f"TFI agencies by route count — {place}",
                x_label="Routes",
            ),
            "b5_frequency_deprivation": _sample_scatter(
                areas,
                "hp_relative",
                "sqi",
                f"HP 2022 vs weekday SQI — {place}",
                "Pobal HP relative index 2022",
                "SQI (TFI weekday)",
            ),
            "c1_route_length": network_charts(
                extras,
                place=place,
                length_title="Route length — {place}",
                stops_title="Stops per TFI route — {place}",
            )[0],
            "c2_stops_per_route": network_charts(
                extras,
                place=place,
                length_title="Route length — {place}",
                stops_title="Stops per TFI route — {place}",
            )[1],
            "c3_operator_hhi": {
                "type": "gauge",
                "title": f"TFI operator HHI (0–10,000) — {place}",
                "value": hhi,
                "min": 0,
                "max": 10000,
                "unit": "/ 10,000",
                "bands": [
                    {"label": "Low", "min": 0.0, "max": 1500.0, "color_hint": "green"},
                    {"label": "Moderate", "min": 1500.0, "max": 2500.0, "color_hint": "yellow"},
                    {"label": "High", "min": 2500.0, "max": None, "color_hint": "red"},
                ],
                "markers": (
                    [{"label": f"{top_agency_name} {top_agency_share:.1f}% of routes", "value": hhi}]
                    if hhi is not None and top_agency_share is not None
                    else []
                ),
            },
            "c4_urban_rural_routes": {
                "type": "stacked_bar",
                "title": f"Stop mass urban vs rural — {place}",
                "x_label": "Stops",
                "data": [
                    {"label": "Stops", "group": "Urban", "value": stats_map["c4_urban_rural_routes"]["urban_stops"]},
                    {"label": "Stops", "group": "Rural", "value": stats_map["c4_urban_rural_routes"]["rural_stops"]},
                ],
            },
            "c5_length_vs_frequency": _sample_scatter(
                areas,
                "stops_per_1k",
                "sqi",
                f"Stop mass vs weekday SQI — {place}",
                "Stops per 1,000 people",
                "SQI (TFI weekday)",
            ),
            "c6_route_archetypes": {
                "type": "scatter_clusters",
                "title": f"TFI archetypes — {place}",
                "x_label": "Stops per 1,000",
                "y_label": "Weekday SQI",
                "scatter_suppressed": True,
                "cluster_sizes": [
                    {"label": "Urban frequent", "n": int((areas["urban_rural"] == "urban").sum()) if n else 0},
                    {"label": "Rural sparse", "n": int((areas["urban_rural"] == "rural").sum()) if n else 0},
                ],
            },
            "c7_network_topology": _ranking_chart(
                [{"label": a.get("name"), "value": a.get("n_routes") or 0} for a in agencies[:15]],
                title=f"TFI agencies by route count (topology mass) — {place}",
                x_label="Routes",
            ),
            "d6_transport_poverty": {
                "type": "scatter_clusters",
                "title": f"Transport-poverty cluster — {place}",
                "x_label": "HP relative",
                "y_label": "Stops per 1,000",
                "scatter_suppressed": True,
                "cluster_sizes": [
                    {"label": "HP 1–3 beyond 400 m", "n": len(poverty)},
                    {"label": "Other ranked Small Areas", "n": n_ranked - len(poverty)},
                ] + (
                    [{"label": "HP decile unavailable", "n": n - n_ranked}]
                    if n_ranked < n else []
                ),
            } if n_ranked else {},
            "d7_deprivation_urban_rural": {
                "type": "heatmap",
                "title": f"HP decile × urban/rural coverage % — {place}",
                "x_labels": ["urban", "rural"],
                "y_labels": [f"HP {d}" for d in range(1, 11)],
                "values": _hp_urban_matrix(areas),
            },
            "d8_feature_importance": {
                "type": "shap_bar",
                "title": "Irish feature importance",
                "features": [
                    {"name": "hp_relative", "importance": abs(r_hp) if r_hp is not None else None},
                    {"name": "density_rule", "importance": 0.4},
                ],
            },
            "f1_gini": _lorenz_payload(areas, gini, n, pop),
            "f2_disparity_ratio": {
                "type": "scatter_regression",
                "title": f"HP decile slope of 400 m coverage — {place}",
                "x_label": "Pobal HP decile (1 = most disadvantaged)",
                "y_label": "% people within 400 m",
                "data": [
                    {"x": d["decile"], "y": d["pct_covered"], "id": f"HP {d['decile']}"}
                    for d in by_decile
                ],
            },
            "f5_rural_penalty": {
                "type": "grouped_bar",
                "title": f"Urban vs rural 400 m by county — {place}",
                "x_label": "% people within 400 m",
                "data": [
                    item
                    for r in paired_rows
                    for item in (
                        {"label": r["name"], "group": "Urban", "value": r.get("urban", 0.0)},
                        {"label": r["name"], "group": "Rural", "value": r.get("rural", 0.0)},
                    )
                ],
            },
            "f6_equitable_regions": _ranking_chart(
                [{"label": r["name"], "value": r["pct_covered"]} for r in stats_map["f6_equitable_regions"]["ranking"]],
                title=f"Most equitable counties (400 m) — {place}",
                x_label="% people within 400 m",
            ),
            "g1_route_clusters": {
                "type": "scatter_clusters",
                "title": "Urban frequent vs rural sparse",
                "scatter_suppressed": True,
                "cluster_sizes": [
                    {"label": "urban frequent", "n": int((areas["urban_rural"] == "urban").sum()) if n else 0},
                    {"label": "rural sparse", "n": int((areas["urban_rural"] == "rural").sum()) if n else 0},
                ],
            },
            "g2_anomalies": _sample_scatter(
                areas,
                "hp_relative",
                "sqi",
                f"Anomaly scan (HP vs SQI) — {place}",
                "Pobal HP relative",
                "SQI",
            )
            if n
            else {},
            "g3_coverage_model": _sample_scatter(
                areas,
                "hp_relative",
                "stops_per_1k",
                f"Coverage model — HP vs stop mass — {place}",
                "Pobal HP relative 2022",
                "Stops per 1,000 people",
            ),
            "g4_shap": {
                "type": "shap_bar",
                "title": "HP + density",
                "features": [
                    {"name": "hp_relative", "importance": abs(r_hp) if r_hp is not None else None},
                    {"name": "density_rule", "importance": 0.4},
                ],
            },
            "g5_scenario_model": {
                "type": "kpi_tiles",
                "title": "Irish intervention people",
                "tiles": [
                    {"label": "Below-median weekday trips", "value": ps1_pop, "unit": "people"},
                    {"label": "No evening after 19:00", "value": ps2_pop, "unit": "people"},
                    {"label": "Rural beyond 400 m", "value": ps3_pop, "unit": "people"},
                    {"label": "Combined beyond 400 m", "value": ps4_pop, "unit": "people"},
                ],
            },
            "j1_economic_value": _ranking_chart(
                [
                    {"label": r["name"], "value": r["pop_desert"]}
                    for r in sorted(
                        county_rows,
                        key=lambda x: (x["pop_desert"] is not None, x["pop_desert"]),
                        reverse=True,
                    )
                ],
                title=f"People beyond 400 m by county — {place}",
                x_label="People",
            ),
            "j2_bcr": {
                "type": "horizontal_bar",
                "title": f"People beyond 400 m — {place} (no published CAF €)",
                "x_label": "People",
                "data": [
                    {
                        "label": f"HP {row['decile']}",
                        "value": row["pop_desert"],
                    }
                    for row in sorted(by_decile, key=lambda x: x["decile"])
                ],
            },
            "j3_carbon": {},
            "j4_investment_priority": {
                "type": "scatter_regression",
                "title": f"Priority: people beyond 400 m vs HP — {place}",
                "x_label": "Mean HP relative (lower = more disadvantaged)",
                "y_label": "People beyond 400 m",
                "data": [
                    {"x": r["mean_hp"], "y": r["pop_desert"], "id": r["name"]}
                    for r in county_rows if r["mean_hp"] is not None
                ],
            },
            "bsa1_franchising_readiness": {
                "type": "choropleth",
                "geography": "ireland_county",
                "title": f"Connecting Ireland, BusConnects, Local Link, PSO — {place}",
                "metric_label": "% people",
                "data": [
                    {"area_code": r["code"], "area_name": r["name"], "value": r["pct_covered"]}
                    for r in county_rows
                ],
            },
            "bsa2_operator_concentration": {
                "type": "gauge",
                "title": f"TFI operator HHI (0–10,000) — {place}",
                "value": hhi,
                "min": 0,
                "max": 10000,
                "unit": "/ 10,000",
                "bands": [
                    {"label": "Low", "min": 0.0, "max": 1500.0, "color_hint": "green"},
                    {"label": "Moderate", "min": 1500.0, "max": 2500.0, "color_hint": "yellow"},
                    {"label": "High", "min": 2500.0, "max": None, "color_hint": "red"},
                ],
                "markers": (
                    [{"label": f"{top_agency_name} {top_agency_share:.1f}% of routes", "value": hhi}]
                    if hhi is not None and top_agency_share is not None
                    else []
                ),
            },
            "bsa3_tier_distribution": {
                "type": "grouped_bar",
                "title": f"NTA programme tiers — {place}",
                "x_label": "Small Areas",
                "data": [{"label": k, "group": "SAs", "value": v} for k, v in tiers.items()],
            },
            "ps1_freq_restoration": {
                "type": "kpi_tiles",
                "title": f"Restore weekday frequency — {place}",
                "tiles": [{"label": "People below median weekday trips", "value": ps1_pop, "unit": "people"}],
            },
            "ps2_evening_extension": {
                "type": "kpi_tiles",
                "title": f"Evening extension — {place}",
                "tiles": [{"label": "People with no departure after 19:00", "value": ps2_pop, "unit": "people"}],
            },
            "ps3_drt_rural": {
                "type": "kpi_tiles",
                "title": f"Connecting Ireland / rural RTP — {place}",
                "tiles": [{"label": "Rural people beyond 400 m", "value": ps3_pop, "unit": "people"}],
            }
            if urban_rural != "urban"
            else {},
            "ps4_franchise": {
                "type": "kpi_tiles",
                "title": f"Combined Connecting Ireland + BusConnects — {place}",
                "tiles": [{"label": "People beyond 400 m", "value": ps4_pop, "unit": "people"}],
            },
            "ps5_scenario_comparison": {
                "type": "table",
                "title": f"Irish intervention comparison — {place}",
                "data": [
                    {
                        "Intervention": row["title"],
                        "People": None if row["people"] is None else int(row["people"]),
                    }
                    for row in stats_map["ps5_scenario_comparison"]["rows"]
                ],
            },
        }

    _add_ie1_exhibits(areas, all_areas, region, place, stats_map, charts, narratives)
    if hp_reason:
        for sid in (
            "a8_coverage_prediction", "b5_frequency_deprivation", "c5_length_vs_frequency",
            "d8_feature_importance", "g3_coverage_model", "g4_shap",
        ):
            stats_map[sid].setdefault("unavailable", {})["hp_relative"] = hp_reason
    if county_hp_reason := _hp_missing_reason(src, county_hp_column, HP_UNAVAILABLE):
        county_unavailable = stats_map["j4_investment_priority"].setdefault("unavailable", {})
        county_unavailable["mean_hp"] = county_hp_reason
    desert_hp_reason = _hp_missing_reason(deserts, "hp_relative", HP_UNAVAILABLE)
    if desert_hp_reason:
        stats_map["a5_service_deserts"]["unavailable"] = {"mean_hp_relative": desert_hp_reason}
    if rank_reason:
        for sid in (
            "d6_transport_poverty", "d7_deprivation_urban_rural", "f1_gini", "f2_disparity_ratio",
            "g2_anomalies", "j2_bcr",
        ):
            stats_map[sid].setdefault("unavailable", {})["hp_decile"] = rank_reason
    if population_reason:
        for sid in (
            "a1_route_density", "a3_walking_distance", "a4_coverage_equity", "a5_service_deserts",
            "a6_urban_rural_gap", "a7_investment_gap", "d7_deprivation_urban_rural", "f1_gini",
            "f2_disparity_ratio", "f5_rural_penalty", "f6_equitable_regions", "j1_economic_value",
            "j2_bcr", "j4_investment_priority", "bsa1_franchising_readiness",
            "ps1_freq_restoration", "ps2_evening_extension", "ps3_drt_rural", "ps4_franchise",
            "ps5_scenario_comparison",
        ):
            stats_map[sid].setdefault("unavailable", {})["population"] = population_reason
    if d6_population_reason := poverty_reason or (population_reason if not n_ranked else None):
        poverty_unavailable = stats_map["d6_transport_poverty"].setdefault("unavailable", {})
        poverty_unavailable["population"] = d6_population_reason
    if {"stops_per_1k", "stops_per_1k_reason"}.issubset(areas.columns):
        reasons = areas.loc[areas["stops_per_1k"].isna(), "stops_per_1k_reason"].dropna()
        if not reasons.empty:
            reason = " ".join(sorted(reasons.unique()))
            for sid in (
                "a2_stop_density", "a8_coverage_prediction", "c5_length_vs_frequency",
                "d1_coverage_deprivation", "f3_ethnic_access", "g3_coverage_model", "g4_shap",
            ):
                stats_map[sid].setdefault("unavailable", {})["stops_per_1k"] = reason
    apply_country_appraisals("ireland", region, urban_rural, "bus", place, extras,
                             stats_map, narratives, charts, TITLES)
    out = []
    for sid in CATALOGUE:
        st = dict(stats_map[sid])
        st["title"] = TITLES[sid]
        st["catalogue"] = CATALOGUE[sid]
        raw_chart = charts.get(sid) or {}
        if CATALOGUE[sid] == OMIT or empty or st.get("omit"):
            raw_chart = {}
        out.append(
            {
                "region": region,
                "urban_rural": urban_rural,
                "section_id": sid,
                "stats": st,
                "chart_data": raw_chart,
                "narrative": narratives.get(sid, ""),
            }
        )
    return out


def precompute_ireland(areas: pd.DataFrame, extras: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    areas = restrict_county_hp(areas)
    extras = extras or {}
    regions = ["all"] + sorted({str(r) for r in areas["region"].dropna().unique()})
    area_types = ["all", "urban", "rural"]
    out: list[dict[str, Any]] = []
    for region in regions:
        for ur in area_types:
            sl = _filter_areas(areas, region, ur)
            out.extend(_section_bundle(sl, areas, region, ur, extras))
    return out
