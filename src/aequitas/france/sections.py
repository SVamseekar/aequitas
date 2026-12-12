"""Build scoped analytical exhibits from France-native sources."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from functools import partial
from typing import Any

import numpy as np
import pandas as pd
from joblib import parallel_config
from loguru import logger

from aequitas.analytics.appraisal import SCENARIOS, parameters
from aequitas.analytics.france_prices import carbon_unit_price
from aequitas.france import demographics, ml, policy
from aequitas.france.carbon_evidence import public_carbon_evidence
from aequitas.france.constants import REGION_NAME_BY_SLUG
from aequitas.france.environment import PM25_SECTION, environment_result
from aequitas.france.network import NetworkTables, topology_stats
from aequitas.france.network import section_stats as network_stats
from aequitas.france.policy import PolicyParameters, build_j3_stats, policy_chart
from aequitas.france.schemes import CAR_DIVERSION_REASON, bus_factor_sensitivity
from aequitas.intelligence import chart_data_builder as chart
from aequitas.intelligence.chart_data_builder import build_kpi_tiles
from aequitas.intelligence.section_registry import SECTION_REGISTRY
from aequitas.warehouse.chart_dispatch import (
    _chart_kpi_tiles_from_single_region,
    build_chart_data,
)
from aequitas.warehouse.precompute import SectionResult, _filter_routes_by_urban_rural, _Sources
from aequitas.warehouse.stats_builders.correlation import (
    classify_correlation,
    display_coefficient,
)
from aequitas.warehouse.stats_builders.equity import build_deprivation_stats, build_equity_stats
from aequitas.warehouse.stats_builders.market_concentration import build_market_concentration_stats
from aequitas.warehouse.stats_builders.misc import _minutes_to_hhmm
from aequitas.warehouse.stats_builders.ranking import build_ranking_stats

SAME = "same"
REPLACE = "replace"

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
    "d2_coverage_unemployment": SAME,
    "d3_coverage_car": SAME,
    "d4_coverage_elderly": SAME,
    "d5_coverage_income": SAME,
    "d6_transport_poverty": SAME,
    "d7_deprivation_urban_rural": SAME,
    "d8_feature_importance": SAME,
    "d9a_health_access": SAME,
    "d9b_employment_access": SAME,
    "d9c_crime_access": SAME,
    PM25_SECTION: REPLACE,
    "d9e_barriers_access": SAME,
    "f1_gini": SAME,
    "f2_disparity_ratio": SAME,
    "f3_ethnic_access": SAME,
    "f5_rural_penalty": SAME,
    "f6_equitable_regions": SAME,
    "g1_route_clusters": SAME,
    "g2_anomalies": SAME,
    "g3_coverage_model": SAME,
    "g4_shap": SAME,
    "g5_scenario_model": REPLACE,
    "j1_economic_value": REPLACE,
    "j2_bcr": REPLACE,
    "j3_carbon": SAME,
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
    "a1_route_density": "Route density by région",
    "a2_stop_density": "Stop density by région",
    "a3_walking_distance": "Population within 400 m of an NAP stop",
    "a4_coverage_equity": "Equity of coverage within régions",
    "a5_service_deserts": "Service deserts (people beyond 400 m)",
    "a6_urban_rural_gap": "Urban vs rural coverage (INSEE density)",
    "a7_investment_gap": "Gap to national median weekday service",
    "a8_coverage_prediction": "Coverage prediction",
    "b1_frequency": "Average weekday service quality by région",
    "b2_operating_hours": "Evening service (after 19:00)",
    "b3_weekend_penalty": "Sunday NAP penalty",
    "b4_route_frequency": "Most and least frequent NAP routes",
    "b5_frequency_deprivation": "Frequency vs F-EDI",
    "c1_route_length": "Route length distribution",
    "c2_stops_per_route": "Stops per NAP route",
    "c3_operator_hhi": "NAP operator HHI (0–10,000)",
    "c4_urban_rural_routes": "Urban, rural and mixed NAP routes",
    "c5_length_vs_frequency": "Route length vs stop count",
    "c6_route_archetypes": "NAP route archetypes",
    "c7_network_topology": "Network topology (NAP)",
    "d1_coverage_deprivation": "Coverage vs F-EDI",
    "d2_coverage_unemployment": "Coverage vs unemployment",
    "d3_coverage_car": "Coverage vs households without a car",
    "d4_coverage_elderly": "Coverage vs elderly population",
    "d5_coverage_income": "Coverage vs median disposable income",
    "d6_transport_poverty": "Transport poverty clusters (F-EDI × service)",
    "d7_deprivation_urban_rural": "F-EDI × INSEE density",
    "d8_feature_importance": "French feature importance",
    "d9a_health_access": "Coverage vs access to general practitioners",
    "d9b_employment_access": "Coverage vs employment",
    "d9c_crime_access": "Service quality vs crime",
    PM25_SECTION: "Service quality vs PM₂.₅",
    "d9e_barriers_access": "Coverage vs local essential services and social housing",
    "f1_gini": "Gini of NAP weekday trips per capita",
    "f2_disparity_ratio": "Disparity by F-EDI decile",
    "f3_ethnic_access": "Access by immigrés share (origin, not ethnicity)",
    "f5_rural_penalty": "Rural accessibility penalty",
    "f6_equitable_regions": "Most equitable régions",
    "g1_route_clusters": "Route clustering",
    "g2_anomalies": "Anomaly detection",
    "g3_coverage_model": "Coverage prediction",
    "g4_shap": "Feature importance",
    "g5_scenario_model": "France scenario model",
    "j1_economic_value": "Frequency restoration — annual user time benefit",
    "j2_bcr": "Frequency restoration — benefit-cost appraisal",
    "j3_carbon": "Carbon reduction from modal shift",
    "j4_investment_priority": "Région × F-EDI coverage gap",
    "bsa1_franchising_readiness": "AOM governance readiness",
    "bsa2_operator_concentration": "NAP operator concentration",
    "bsa3_tier_distribution": "AOM governance tiers",
    "ps1_freq_restoration": "Restore NAP weekday frequency",
    "ps2_evening_extension": "Evening NAP",
    "ps3_drt_rural": "Rural demand-responsive transport",
    "ps4_franchise": "Combined AOM package",
    "ps5_scenario_comparison": "French intervention comparison",
}


def catalogue_counts() -> dict[str, int]:
    return {
        "same": sum(value == SAME for value in CATALOGUE.values()),
        "replace": sum(value == REPLACE for value in CATALOGUE.values()),
        "omit": 0,
        "answers": len(CATALOGUE),
    }


def _filter_areas(df: pd.DataFrame, region: str, urban_rural: str) -> pd.DataFrame:
    out = df
    if region and region != "all":
        out = out[out["region"].astype(str) == region]
    if urban_rural and urban_rural != "all":
        out = out[out["urban_rural"].astype(str) == urban_rural]
    return out


_EVENING_UNAVAILABLE = "Evening service unavailable: no usable GTFS reference date for the feed."
_SUNDAY_UNAVAILABLE = "Sunday service unavailable: no usable GTFS reference date for the feed."
_FIRST_LAST_UNAVAILABLE = (
    "The France IRIS service table (process.py) keeps departure counts by day type, not "
    "first and last departure times, so median first and last service are not computed."
)
_SATURDAY_UNAVAILABLE = (
    "The France IRIS service table (process.py) counts weekday and Sunday departures only; "
    "Saturday departures per IRIS are not computed."
)
_WEEKEND_COUNTS_UNAVAILABLE = (
    "Weekday and Sunday departure counts are both needed and are not observed for this filter."
)
_SATURDAY_COUNTS_UNAVAILABLE = (
    "Weekday and Saturday departure counts are both needed and are not observed for this filter."
)
_SPAN_COLUMNS = ("first_departure_min", "last_departure_min")
_FIRST_LAST_COUNTS_UNAVAILABLE = "No IRIS in this filter has an observed departure time."


def _paired_departures(areas: pd.DataFrame) -> pd.DataFrame:
    """IRIS with both weekday and Sunday departure counts observed (NULL = unknown day)."""
    cols = ["weekday_trips", "sunday_trips"]
    if not set(cols) <= set(areas.columns):
        return pd.DataFrame(columns=cols, dtype="Float64")
    return areas[cols].astype("Float64").dropna()


def _day_drop(areas: pd.DataFrame, day_col: str) -> float | None:
    """1 - day / weekday departures over IRIS with both counts observed (NULL = unknown)."""
    paired = areas[["weekday_trips", day_col]].astype("Float64").dropna()
    weekday, day = float(paired["weekday_trips"].sum()), float(paired[day_col].sum())
    return (1 - day / weekday) * 100 if weekday else None


def _weekend_drop(areas: pd.DataFrame) -> dict:
    """England's weekend penalty (misc._build_weekend_penalty): 1 - Sunday / weekday departures.

    Saturday uses the same formula when process.py supplies saturday_trips.
    """
    paired = _paired_departures(areas)
    weekday, sunday = float(paired["weekday_trips"].sum()), float(paired["sunday_trips"].sum())
    drop = (1 - sunday / weekday) * 100 if weekday else None
    has_saturday = "saturday_trips" in areas
    saturday = _day_drop(areas, "saturday_trips") if has_saturday else None
    unavailable = {}
    if saturday is None:
        unavailable["saturday_pct_drop"] = (
            _SATURDAY_COUNTS_UNAVAILABLE if has_saturday else _SATURDAY_UNAVAILABLE
        )
    if drop is None:
        unavailable["sunday_pct_drop"] = _WEEKEND_COUNTS_UNAVAILABLE
    return {"saturday_pct_drop": saturday, "sunday_pct_drop": drop, "unavailable": unavailable}


def _service_span(areas: pd.DataFrame) -> dict:
    """England's b2 (misc._build_operating_hours): median IRIS first and last departure."""
    fields = ("median_first_service", "median_last_service")
    if not set(_SPAN_COLUMNS) <= set(areas.columns):
        reasons = dict.fromkeys(fields, _FIRST_LAST_UNAVAILABLE)
        return {**dict.fromkeys(fields), "unavailable": reasons}
    out: dict[str, Any] = {"unavailable": {}}
    for field, col in zip(fields, _SPAN_COLUMNS, strict=True):
        out[field] = _minutes_to_hhmm(areas[col].astype("Float64").median())
        if out[field] is None:
            out["unavailable"][field] = _FIRST_LAST_COUNTS_UNAVAILABLE
    return out


def _span_chart(local: list[tuple[str, pd.DataFrame]], title: str) -> dict:
    """England's b2 chart (chart_dispatch._build_operating_hours): median minutes per région."""
    if not all(set(_SPAN_COLUMNS) <= set(group.columns) for _, group in local):
        return {**chart.build_grouped_bar([], [], title), "empty_reason": _FIRST_LAST_UNAVAILABLE}
    medians = [
        (slug, group[list(_SPAN_COLUMNS)].astype("Float64").median()) for slug, group in local
    ]
    rows = [(slug, m) for slug, m in medians if not m.isna().all()]
    names = ("First service (min)", "Last service (min)")
    out = chart.build_grouped_bar(
        categories=[_reg_name(slug) for slug, _ in rows],
        series=[
            {
                "name": name,
                "values": [None if pd.isna(m[col]) else round(float(m[col]), 1) for _, m in rows],
            }
            for name, col in zip(names, _SPAN_COLUMNS, strict=True)
        ],
        title=title,
    )
    if not rows:
        out["empty_reason"] = _FIRST_LAST_COUNTS_UNAVAILABLE
    return out


def _weekend_chart(local: list[tuple[str, pd.DataFrame]], title: str) -> dict:
    """England's b3 chart (chart_dispatch._build_weekend_penalty): each column's own mean."""
    cols = ["weekday_trips", "sunday_trips"]
    means = [
        (slug, group[cols].astype("Float64").mean())
        for slug, group in local
        if set(cols) <= set(group.columns)
    ]
    rows = [(slug, m) for slug, m in means if not m.isna().all()]
    if not any(pd.notna(m["sunday_trips"]) for _, m in rows):
        rows = []  # England: no Sunday reference date means no chart, not zeros.
    out = chart.build_grouped_bar(
        categories=[_reg_name(slug) for slug, _ in rows],
        series=[
            {
                "name": name,
                "values": [None if pd.isna(m[col]) else round(float(m[col]), 1) for _, m in rows],
            }
            for name, col in (
                ("Weekday departures", "weekday_trips"), ("Sunday departures", "sunday_trips"),
            )
        ],
        title=title,
    )
    if not rows:
        out["empty_reason"] = _WEEKEND_COUNTS_UNAVAILABLE
    return out


def _flag_counts(areas: pd.DataFrame, col: str) -> tuple[int | None, int]:
    """(flagged, observed) for a nullable flag; flagged is None when nothing is observed.

    NULL means the service day was unavailable upstream: never counted as False/0.
    """
    if col not in areas:
        return None, 0
    obs = areas[col].astype("boolean").dropna()
    return (int(obs.sum()) if len(obs) else None), int(len(obs))


def _pct(num: float | None, den: float | None) -> float | None:
    return None if num is None or not den else num / den * 100.0


def _mean_sqi(areas: pd.DataFrame) -> float | None:
    mean = areas["sqi"].mean() if "sqi" in areas else None
    return float(mean) if pd.notna(mean) and np.isfinite(mean) else None


def _reg_name(slug: str) -> str:
    return "France" if slug == "all" else REGION_NAME_BY_SLUG.get(slug, slug)


def _ranking_chart(
    rows: list[dict[str, Any]], *, title: str = "", x_label: str = "Value", note: str | None = None,
    unavailable_reason: str | None = None,
) -> dict[str, Any]:
    data = [{"label": row.get("label") or row.get("name"), "value": row["value"]} for row in rows]
    if unavailable_reason:
        for row in data:
            _add_null_reasons(row, unavailable_reason)
    out: dict[str, Any] = {
        "type": "horizontal_bar",
        "title": title,
        "x_label": x_label,
        "data": data,
    }
    if note:
        out["note"] = note
    return out


def _single_region_tiles(sid: str, stats: dict) -> dict:
    """England's region-scope ranking chart (chart_dispatch._chart_kpi_tiles_from_single_region)."""
    tiles = _chart_kpi_tiles_from_single_region(sid, stats)
    return {**tiles, "title": TITLES[sid]} if tiles else {}


def _filter_label(region: str, urban_rural: str, mode: str) -> str:
    place = "metropolitan France" if region == "all" else _reg_name(region)
    mode_lab = "bus only" if mode == "bus" else "all public transport"
    if urban_rural == "all":
        return f"{place} ({mode_lab})"
    return f"{place}, {urban_rural} ({mode_lab})"


def _brief(key: str, so_what: str, caveat: str) -> str:
    return f"**Key finding.** {key}\n\n**So what.** {so_what}\n\n**Caveat.** {caveat}"


def _scheme_screen(extras: dict, scope: tuple[str, str, str], section: str) -> dict:
    screen = extras.get("scheme_screens", {}).get((*scope, section))
    if screen is not None:
        if section == "ps5":
            screen = screen.copy()
            reason = screen.get("reason") or "No comparable scoped annual costs."
            _add_null_reasons(screen, reason)
            if rows := screen.get("rows"):
                screen["rows"] = [row.copy() for row in rows]
                for row in screen["rows"]:
                    row_reason = row.get("reason") or "No scoped scenario cost is available."
                    _add_null_reasons(row, row_reason)
        return screen
    reason = (
        "No scheme screen for this filter."
        if extras.get("scheme_screens_built")
        else "scheme screen not built"
    )
    return {"value": None, "reason": reason, "unavailable": {"value": reason}}


def _screen_metrics(stats: dict, screen: dict, *fields: str) -> None:
    for field in fields:
        _screen_metric(stats, field, screen, field)


def _screen_metric(
    stats: dict, field: str, screen: dict, key: str = "value", *, divisor: int = 1,
    reviewed: bool = False, use_screen_reason: bool = True,
) -> None:
    unavailable = stats.setdefault("unavailable", {})
    if stats.get(field) is not None:
        unavailable.pop(field, None)
        return
    value = screen.get(key)
    if value is not None:
        stats[field] = value if divisor == 1 else value / divisor
        unavailable.pop(field, None)
        if partial := screen.get("partial", {}).get(key):
            stats.setdefault("partial", {})[field] = partial
    else:
        stats[field] = None
        reason = screen["unavailable"].get(key)
        if not use_screen_reason and reason == screen["reason"]:
            reason = None
        if not reviewed or not unavailable.get(field):
            unavailable[field] = (
                reason or (screen["reason"] if use_screen_reason else None)
                or unavailable.get(field) or "This field is unavailable in the scheme screen."
            )


def _carbon_exhibit(
    areas: pd.DataFrame,
    region: str,
    urban_rural: str,
    mode: str,
    place: str,
    extras: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], str]:
    params = extras.get("carbon_parameters") or PolicyParameters()
    source = extras.get("carbon_source")
    studies = extras.get("bus_appraisals", {})
    scheme = studies.get((region, urban_rural, mode, "ps1"))
    stats = build_j3_stats(areas if scheme else areas.iloc[:0], params, place, scheme=scheme)
    screen = public_carbon_evidence(_scheme_screen(extras, (region, urban_rural, mode), "j3"))
    stats["scheme_screen"] = screen
    _screen_metrics(
        stats, screen,
        "net_tonnes_saved_low", "net_tonnes_saved_high",
        "net_carbon_value_low_eur", "net_carbon_value_high_eur",
    )
    if scheme is not None:
        # England's j3 (economic.build_j3_stats): the appraisal's removed car vehicle-km.
        annual = scheme.forecasts.get(scheme.opening_year, scheme.annual)
        stats["car_vehicle_km_avoided"] = None if annual is None else annual.removed_car_km
        if stats["car_vehicle_km_avoided"] is None:
            stats.setdefault("unavailable", {})["car_vehicle_km_avoided"] = (
                "The reviewed appraisal reports no removed car vehicle-km for its opening year."
            )
    else:
        # The screen publishes a car-diversion range; the field takes its low end.
        _screen_metric(stats, "car_vehicle_km_avoided", screen, "avoided_car_km_low")
        _screen_metric(stats, "car_vehicle_km_avoided_high", screen, "avoided_car_km_high")
    if scheme is None:
        _screen_metric(stats, "co2_saving_tonnes", screen)
        _screen_metric(stats, "co2_value_k", screen, "annual_carbon_benefit_eur", divisor=1000)
        if stats.get("modal_shift_trips") is None:
            # Displaced car trips need published car-diversion evidence; the
            # screen's emissions reason does not explain a trips field.
            stats["modal_shift_trips"] = None
            stats["unavailable"]["modal_shift_trips"] = CAR_DIVERSION_REASON
        _screen_metric(stats, "incremental_bus_vehicle_km", screen, "incremental_bus_vehicle_km")
        _screen_metric(stats, "incremental_bus_co2_tonnes", screen, "gross_bus_tonnes")
    stats["insufficient_data"] = stats["co2_saving_tonnes"] is None
    if scheme is None:
        for field, key in (("price_year", "price_year"), ("carbon_valuation_year", "opening_year")):
            stats[field] = screen.get(key)
            if stats[field] is not None:
                stats["unavailable"].pop(field, None)
            else:
                stats["unavailable"][field] = (
                    f"The carbon screen has no documented {key.replace('_', ' ')}."
                )
        price = screen.get("carbon_price")
        tonnes, benefit = stats["co2_saving_tonnes"], stats["co2_value_k"]
        valuation_year, price_year = stats["carbon_valuation_year"], stats["price_year"]
        price_reason = screen["unavailable"].get("carbon_price")
        if price is None and not price_reason and benefit is not None and tonnes:
            price = benefit * 1000 / tonnes
        if (price is None and not price_reason
                and valuation_year is not None and price_year is not None):
            price = carbon_unit_price(valuation_year, parameters("france"), target_year=price_year)
        stats["carbon_price"] = price
        if price is None:
            reason = (
                price_reason
                or "No cited central carbon price for the screen's valuation year."
            )
            stats["unavailable"]["carbon_price"] = reason
            if tonnes is not None and benefit is None:
                stats["unavailable"]["co2_value_k"] = (
                    screen["unavailable"].get("annual_carbon_benefit_eur") or reason
                )
        else:
            stats["unavailable"].pop("carbon_price", None)
            if tonnes is not None and benefit is None:
                stats["co2_value_k"] = tonnes * price / 1000
                stats["unavailable"].pop("co2_value_k", None)
        stats["carbon_sensitivity"]["quinet_2019"] = policy.quinet_2019_sensitivity(
            stats["co2_saving_tonnes"], stats["carbon_valuation_year"], stats["price_year"],
            tonnes_reason=stats["unavailable"].get("co2_saving_tonnes"),
        )
    stats["reason"] = stats["unavailable"].get("co2_saving_tonnes")
    if mode == "bus":
        stats["bus_factor_sensitivity"] = bus_factor_sensitivity(
            stats.get("incremental_bus_vehicle_km"),
            stats["unavailable"].get("incremental_bus_vehicle_km")
            or "Needs scoped additional bus vehicle-km.",
        )
    snapshot = screen.get("ademe_snapshot") or source
    stats["source"] = {**snapshot, "selected_factor_ids": {"car": "43791"}} if snapshot else None
    if stats["source"] is None:
        stats["unavailable"]["source"] = "No ADEME snapshot is attached to this exhibit."
    if region == "all":
        for slug in REGION_NAME_BY_SLUG:
            regional = studies.get((slug, urban_rural, mode, "ps1"))
            value = (
                _scheme_screen(extras, (slug, urban_rural, mode), "j3")["value"]
                if regional is None
                else build_j3_stats(
                    areas, params, _reg_name(slug), scheme=regional,
                )["co2_saving_tonnes"]
            )
            if value is not None:
                stats["by_region"].append({"name": _reg_name(slug), "value": value})

    annual = stats["co2_saving_tonnes"]
    chart = policy_chart("j3_carbon", stats)
    if region == "all" and not chart:
        # England's national j3 is always a région bar (chart_dispatch._build_carbon).
        chart = {
            "type": "horizontal_bar",
            "title": TITLES["j3_carbon"],
            "empty_reason": stats["reason"]
            or "No région has an appraised or screened net CO₂e saving for this filter.",
        }
    if not chart and annual is not None:
        chart = build_kpi_tiles(
            [
                {"label": "Net CO₂e saved", "value": annual, "unit": "t/yr"},
                {"label": "Carbon value", "value": stats["co2_value_k"], "unit": "€k/yr"},
                {
                    "label": "Car passenger trips replaced",
                    "value": stats["modal_shift_trips"],
                    "unit": "trips/yr",
                },
            ],
            TITLES["j3_carbon"],
        )
    if not chart and stats["reason"]:
        chart = {"type": "kpi_tiles", "title": TITLES["j3_carbon"], "empty_reason": stats["reason"]}
    finding = (
        stats["reason"]
        if annual is None
        else f"Annual net CO₂e savings from frequency restoration in {place} "
        f"are {annual:,.2f} tonnes."
    )
    factors = stats["factors_kg_per_vehicle_km"]
    source_note = (
        f"The ADEME average car operating factor is {factors['car']:g} kgCO₂e per vehicle-km."
    )
    if factors["bus"] is not None:
        source_note += (
            f" The cited added bus fleet factor is {factors['bus']:g} kgCO₂e per vehicle-km."
        )
    value_note = (
        f" Monetary values use {stats['carbon_valuation_year']} carbon prices "
        f"in {stats['price_year']} euros. The national trajectory starts from the Quinet "
        "2025 value in 2023 euros and is flat from 2060."
        if stats["co2_value_k"] is not None and stats["carbon_valuation_year"] is not None
        else " The Quinet anchor is the 2025 value in 2023 euros."
    )
    narrative = _brief(
        finding,
        (
            "The screen compares avoided car emissions with emissions from added service."
            if mode == "all"
            else "The screen compares avoided car emissions with emissions from added bus service."
        ),
        source_note + value_note,
    )
    return stats, chart, narrative


def _environment_exhibit(
    areas: pd.DataFrame,
    source: dict[str, Any] | None,
    place: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    stats, chart = environment_result(areas, source, place)
    for field, reason in (
        ("source", "No validated annual PM₂.₅ source snapshot."),
        ("resolution", "No validated annual PM₂.₅ source snapshot."),
        ("n_iris_unmatched_cog", "No IRIS-level commune crosswalk diagnostic is available."),
        ("p_value", stats["reason"] or "The commune-level PM₂.₅ correlation is descriptive."),
    ):
        if stats.get(field) is None:
            stats.setdefault("unavailable", {}).setdefault(field, reason)
    if stats["reason"]:
        _add_null_reasons(stats, stats["reason"])
    for band in stats["median_pm25_by_decile"]:
        _add_null_reasons(band, "No observed annual PM₂.₅ concentrations in this F-EDI decile.")
    source_note = (
        f"Source: {source['name']} {source['year']} annual mean PM₂.₅ "
        f"({source['resolution']}{', interim' if source.get('interim') else ''}). "
        if source
        else ""
    )
    finding = (
        f"Weekday SQI and PM₂.₅ in {place} have Pearson r = {_france_display_r(stats):.3f} "
        f"across {stats['n_communes']:,} matched communes."
        if stats["r"] is not None
        else f"{stats['n_communes']:,} matched communes in {place}. {stats['reason']}"
    )
    return (
        stats,
        chart,
        _brief(
            finding,
            "Air quality and scheduled service are compared at commune level.",
            source_note + stats["caveat"],
        ),
    )


_EQUITY_SECTIONS = ("a4_coverage_equity", "f1_gini", "f2_disparity_ratio")
_COVERAGE_SECTIONS = {
    "a8_coverage_prediction", "d8_feature_importance", "g3_coverage_model", "g4_shap"
}
_HHI_SECTIONS = {"c3_operator_hhi", "bsa2_operator_concentration"}
_DISTRIBUTION_FIELDS = (
    "mean", "median", "std", "cv", "iqr", "p10", "p90", "n_outliers", "n_observed",
)
_ROUTE_FIELDS = {
    "a1_route_density": ("regions", "national_routes_per_km2"),
    "b4_route_frequency": ("n_routes", "top_routes", "bottom_routes", "on_demand_routes"),
    "c1_route_length": _DISTRIBUTION_FIELDS,
    "c2_stops_per_route": _DISTRIBUTION_FIELDS,
    "c3_operator_hhi": ("hhi", "by_region"),
    "c4_urban_rural_routes": ("n_urban", "n_rural", "n_mixed", "n_cross_la", "pct_cross_la"),
    "c5_length_vs_frequency": ("r", "n"),
    "c7_network_topology": ("n_cross_la", "pct_cross_la", "mean_length", "cross_aom_by_region"),
    "bsa2_operator_concentration": ("hhi", "by_region"),
}
_ROUTE_CHART_FIELDS = {
    "c1_route_length": ("groups", "bins"),
    "c2_stops_per_route": ("groups", "bins"),
}


def _payload(stats: dict, exhibit: dict | None = None, narrative: str = "") -> dict:
    if stats.get("reason"):
        _add_null_reasons(stats, stats["reason"])
    return {"stats": stats, "chart_data": exhibit or {}, "narrative": narrative}


def _add_null_reasons(payload: dict, message: str, **nested_reasons: str) -> None:
    reasons = {
        field: message for field, value in payload.items()
        if value is None and field != "reason" and not field.endswith("_reason")
    }
    existing = payload.get("unavailable")
    if isinstance(existing, dict):
        reasons.update({key: reason for key, reason in existing.items() if reason})
    reasons.update(nested_reasons)
    if reasons:
        payload["unavailable"] = reasons


def _unavailable(message: str, **stats: object) -> dict:
    stats.update(insufficient_data=True, reason=message)
    return _payload(stats, {"empty_reason": message}, message)


def _unavailable_route(sid: str, message: str, **stats: object) -> dict:
    result = _unavailable(message, **{**dict.fromkeys(_ROUTE_FIELDS[sid]), **stats})
    exhibit = result["chart_data"]
    exhibit.update(dict.fromkeys(_ROUTE_CHART_FIELDS.get(sid, ())))
    _add_null_reasons(exhibit, message)
    return result


def _number(value: float | int | None) -> float | None:
    return float(value) if pd.notna(value) and np.isfinite(value) else None


def _proximity(areas: pd.DataFrame) -> dict:
    observed = areas.loc[areas["within_400m"].notna() & areas["population"].notna()]
    covered = observed["within_400m"].astype(bool)
    pop = _number(observed["population"].sum(min_count=1))
    in_pop = float(observed.loc[covered, "population"].sum()) if pop is not None else None
    beyond = float(observed.loc[~covered, "population"].sum()) if pop is not None else None
    return {
        "pct_covered": _pct(in_pop, pop),
        "pop_covered": in_pop,
        "pop_zero_access": beyond,
        "pop_total": pop,
        "n_zero_access": int((~covered).sum()) if len(observed) else None,
        "pct_zero_access": _pct(int((~covered).sum()), len(observed)),
        "n_lsoas": len(areas),
        "n_sas": len(areas),
        "entity_type": "IRIS",
    }


def _most_desert_iris(areas: pd.DataFrame) -> tuple[str | None, int | None, str | None]:
    """Région with the most observed IRIS beyond 400 m, as (name, count, null reason)."""
    observed = areas.loc[areas["within_400m"].notna() & areas["population"].notna()]
    beyond = observed.loc[~observed["within_400m"].astype(bool)]
    if beyond.empty:
        reason = (
            "No IRIS with observed stop proximity in this filter."
            if observed.empty
            else "No observed IRIS is beyond 400 m of a stop in this filter."
        )
        return None, None, reason
    counts = beyond.groupby("region").size()
    slug = counts.idxmax()
    return _reg_name(str(slug)), int(counts.loc[slug]), None


def _coverage_comparison(areas: pd.DataFrame) -> tuple[dict, list[dict]]:
    both = {ur: _proximity(_filter_areas(areas, "all", ur)) for ur in ("urban", "rural")}
    urban, rural = (both[ur]["pct_covered"] for ur in both)
    paired = []
    for slug, group in areas.groupby("region"):
        pair = [_proximity(_filter_areas(group, "all", ur))["pct_covered"] for ur in both]
        if all(value is not None for value in pair):
            paired.append({"id": _reg_name(slug), "x": pair[0], "y": pair[1]})
    return {
        **both,
        "urban_value": urban,
        "rural_value": rural,
        "n_urban": both["urban"]["n_lsoas"],
        "n_rural": both["rural"]["n_lsoas"],
        "gap_pp": urban - rural if urban is not None and rural is not None else None,
        # England's relative gap (urban_rural_gap.py): (urban - rural) / urban x 100.
        "gap_pct": (urban - rural) / urban * 100 if urban and rural is not None else None,
        "unit": "% of population within 400 m",
        "insufficient_data": urban is None or rural is None,
    }, paired


def _ranking(section: str, rows: list[dict], region: str, metric: str, unit: str) -> dict:
    """Adapt a native France ranking to the shared best/worst and regional KPI contracts."""
    records = [row for row in rows if row["value"] is not None]
    if not records:
        return _unavailable(f"No observed {unit} for this filter.", value=None)
    areas = pd.DataFrame(records)
    name = _reg_name(region)
    # The ranking builder's generic shape is independent of its source column.
    frame = areas.rename(columns={"label": "region", "value": "stops_per_1k"})
    stats = build_ranking_stats("a2_stop_density", frame, frame, region, name)
    stats.update(unit=unit, metric=metric, ranking=records)
    if region == "all":
        display = _ranking_chart(records, title=TITLES[section], x_label=unit)
    else:
        value = next((row["value"] for row in records if row["label"] == name), None)
        if value is None:
            return _unavailable(f"No observed {unit} in {name}.", value=None)
        display = build_kpi_tiles(
            [
                {"label": name, "value": value, "unit": unit},
                {
                    "label": "France regional mean",
                    "value": float(areas["value"].mean()),
                    "unit": unit,
                },
            ],
            TITLES[section],
        )
    detail = stats.get("best") if region == "all" else {"name": name, "value": value}
    if detail is None:
        detail = {"name": records[0]["label"], "value": records[0]["value"]}
    return _payload(stats, display, f"{detail['name']} records {detail['value']:,.2f} {unit}.")


def _area_sections(
    areas: pd.DataFrame, regions: pd.DataFrame, region_df: pd.DataFrame, region: str
) -> dict:
    proximity = _proximity(areas)
    in_pct = proximity["pct_covered"]
    away = proximity["pop_zero_access"]
    top_region, top_count, top_reason = _most_desert_iris(areas)
    proximity["worst_region"] = top_region
    if top_reason:
        proximity["unavailable"] = {"worst_region": top_reason}
    coverage = _unavailable("Population with observed stop proximity is unavailable.", **proximity)
    if in_pct is not None:
        # England's shape (chart_dispatch._build_walking_distance_chart): shares of population.
        coverage = _payload(
            proximity,
            chart.build_stacked_bar(
                categories=["Population"],
                series=[
                    {"name": "Within 400 m of a stop", "values": [round(in_pct, 1)]},
                    {"name": "Not within 400 m", "values": [round(100 - in_pct, 1)]},
                ],
                title=TITLES["a3_walking_distance"],
            ),
            f"{in_pct:.1f}% of residents are within 400 m of a scheduled NAP stop, "
            "measured from IRIS origins.",
        )
    region_rows = [
        {
            "code": slug,
            "label": _reg_name(slug),
            **_proximity(group),
            "sqi": _mean_sqi(group),
            "stop_density": _number(group["stops_per_1k"].mean()),
        }
        for slug, group in regions.groupby("region")
    ]
    local_rows = [row for row in region_rows if region == "all" or row["code"] == region]
    desert_chart = {
        "type": "choropleth",
        "geography": "france_region",
        "title": TITLES["a5_service_deserts"],
        "metric": "pop_zero_access",
        "metric_label": "People beyond 400 m",
        "data": [
            {"area_code": row["code"], "area_name": row["label"], "value": row["pop_zero_access"]}
            for row in local_rows
        ],
    }
    for row in desert_chart["data"]:
        _add_null_reasons(row, "No observed stop proximity for this région.")
    # England's a5 (misc._build_service_deserts): mean deprivation score of desert areas and
    # of the whole filter, here the F-EDI 2021 score of IRIS beyond 400 m.
    scores = pd.to_numeric(areas["fedi_score"], errors="coerce")
    observed = areas["within_400m"].notna() & areas["population"].notna()
    in_desert = observed & ~areas["within_400m"].astype("boolean").fillna(True)
    desert_score, scope_score = _number(scores.loc[in_desert].mean()), _number(scores.mean())
    desert_stats = {
        "pop_affected": away,
        "n_desert_lsoas": proximity["n_zero_access"],
        "n_lsoas": len(areas),
        "mean_imd_score": None if desert_score is None else round(desert_score, 1),
        "national_mean_imd": None if scope_score is None else round(scope_score, 1),
        "largest_region": top_region,
        "largest_region_count": top_count,
    }
    desert_reasons: dict[str, str] = {}
    if top_reason:
        desert_reasons.update(dict.fromkeys(("largest_region", "largest_region_count"), top_reason))
    if desert_score is None:
        desert_reasons["mean_imd_score"] = top_reason or "No IRIS beyond 400 m has an F-EDI score."
    if scope_score is None:
        desert_reasons["national_mean_imd"] = "No IRIS in this filter has an F-EDI score."
    if desert_reasons:
        desert_stats["unavailable"] = desert_reasons
    deserts = (
        _payload(
            desert_stats,
            desert_chart,
            f"{away:,.0f} residents are beyond 400 m of a scheduled stop.",
        )
        if away is not None
        else _unavailable("Stop proximity observations are unavailable.", **desert_stats)
    )
    gap, paired = _coverage_comparison(region_df)
    # England's shape (chart_dispatch): one category per région, Urban and Rural series.
    gap_chart = {
        "type": "grouped_bar",
        "title": TITLES["a6_urban_rural_gap"],
        "y_label": "Population within 400 m (%)",
        "categories": [row["id"] for row in paired],
        "series": [
            {"name": "Urban", "values": [row["x"] for row in paired]},
            {"name": "Rural", "values": [row["y"] for row in paired]},
        ],
    }
    if not paired:
        gap_chart["empty_reason"] = "No région has both urban and rural observed proximity."
    gap_reason = "Both urban and rural population with observed stop proximity are required."
    gap_narrative = (
        f"Urban coverage is {gap['urban_value']:.1f}% "
        f"and rural coverage is {gap['rural_value']:.1f}%."
        if gap["gap_pp"] is not None
        else gap_reason
    )
    gap.update(reason=gap_reason if gap["gap_pp"] is None else None, penalty_pp=gap["gap_pp"])
    for area_type in ("urban", "rural"):
        _add_null_reasons(gap[area_type], f"No observed stop proximity for {area_type} IRIS.")
    if gap["gap_pct"] is None and gap["gap_pp"] is not None:
        gap.setdefault("unavailable", {})["gap_pct"] = (
            "Urban coverage is 0%, so a relative gap is undefined."
        )
    out = {
        "a3_walking_distance": coverage,
        "a5_service_deserts": deserts,
        "a6_urban_rural_gap": _payload(gap, gap_chart, gap_narrative),
        "f5_rural_penalty": _payload(
            gap, {**gap_chart, "title": TITLES["f5_rural_penalty"]}, gap_narrative
        ),
    }
    for sid, field, metric, unit in (
        ("a2_stop_density", "stop_density", "Mean IRIS stop density", "stops per 1,000 residents"),
        ("b1_frequency", "sqi", "Mean NAP weekday SQI", "SQI points"),
        ("f6_equitable_regions", "pct_covered", "Stop proximity", "% of population within 400 m"),
        (
            "j4_investment_priority",
            "pop_zero_access",
            "Population beyond 400 m",
            "residents beyond 400 m",
        ),
    ):
        rows = [
            {"code": row["code"], "label": row["label"], "value": row[field]} for row in region_rows
        ]
        rows.sort(
            key=lambda row: row["value"] if row["value"] is not None else -np.inf, reverse=True
        )
        out[sid] = _ranking(sid, rows, region, metric, unit)
        if sid == "b1_frequency":
            value = _mean_sqi(areas)
            stats = out[sid]["stats"]
            stats.update(
                value=value,
                by_région=[{"name": row["label"], "value": row["value"]} for row in rows],
            )
            reason = "Mean weekday SQI is unavailable."
            for row in stats["by_région"]:
                _add_null_reasons(row, reason)
            if value is None:
                stats.update(national_avg=None, reason=reason)
                out[sid]["chart_data"] = _ranking_chart(
                    rows, title=TITLES[sid], x_label=unit, unavailable_reason=reason,
                )
                out[sid]["narrative"] = reason
            if any(row["value"] is None for row in rows):
                _add_null_reasons(stats, reason, by_région="A région has no observed weekday SQI.")
            else:
                _add_null_reasons(stats, reason)

    for sid, flag, stem, reason in (
        ("b2_operating_hours", "evening_isolated", "evening_isolated", _EVENING_UNAVAILABLE),
        ("b3_weekend_penalty", "sunday_desert", "sunday_deserts", _SUNDAY_UNAVAILABLE),
    ):
        count, observed = _flag_counts(areas, flag)
        pct = _pct(count, observed)
        stats = {
            f"pct_{stem}": pct,
            f"n_{stem}": count,
            "n_observed": observed,
            "insufficient_data": not observed,
            "reason": reason if pct is None else None,
        }
        local = [
            (slug, group) for slug, group in regions.groupby("region")
            if region == "all" or slug == region
        ]
        # The per-région share stays in stats; the chart takes England's grouped shape.
        stats["by_région"] = [
            {"name": _reg_name(slug), "value": _pct(*_flag_counts(group, flag))}
            for slug, group in local
        ]
        for row in stats["by_région"]:
            _add_null_reasons(row, reason)
        if sid == "b2_operating_hours":
            stats.update(_service_span(areas))
            display = _span_chart(local, TITLES[sid])
        else:
            stats.update(pct_sunday_desert=pct, n_sunday_desert=count)
            stats.update(_weekend_drop(areas))
            display = _weekend_chart(local, TITLES[sid])
        departure = "departure from 19:00" if flag == "evening_isolated" else "Sunday departure"
        finding = (
            reason
            if pct is None
            else (
                f"{pct:.1f}% of measured IRIS have no {departure} "
                f"({count:,} of {observed:,} observed)."
            )
        )
        out[sid] = _payload(stats, display, finding)

    heat = (
        areas.assign(covered_pct=areas["within_400m"].astype("Float64") * 100)
        .groupby(["fedi_decile", "urban_rural"])["covered_pct"]
        .mean()
    )
    labels = ("urban", "rural")
    values = [[_number(heat.get((d, ur), np.nan)) for ur in labels] for d in range(1, 11)]
    sid = "d7_deprivation_urban_rural"
    # Coverage matrix stays in stats; chart and cells follow England (misc.py, chart_dispatch).
    matrix: dict[str, Any] = {
        "values": values,
        "x_labels": ["Urbain", "Rural"],
        "y_labels": [f"D{d}" for d in range(1, 11)],
        "unit": "% of observed IRIS within 400 m",
    }
    if not heat.notna().any():
        matrix["unavailable"] = {
            "values": "No IRIS with both F-EDI and observed stop proximity in this filter."
        }
    elif any(value is None for row in values for value in row):
        matrix["unavailable"] = {"values": "A cell has no observed IRIS stop proximity."}
    sqi = areas.groupby(["fedi_decile", "urban_rural"])["sqi"].mean().dropna()
    stats: dict[str, Any] = {
        "index": "F-EDI 2021",
        "n_with_fedi": int(areas["fedi_decile"].notna().sum()),
        "n_without_fedi": int(areas["fedi_decile"].isna().sum()),
        "x_dimension": "F-EDI decile",
        "y_dimension": "INSEE density (urban/rural)",
        "metric_name": "service quality index",
        "best_cell": None,
        "worst_cell": None,
        "coverage_by_cell": matrix,
    }

    def _cell(idx: tuple) -> dict:
        decile, area_type = idx
        value = round(float(sqi.loc[idx]), 1)
        return {"label": f"Decile {int(decile)}, {str(area_type).capitalize()}", "value": value}

    if sqi.empty:
        stats["unavailable"] = dict.fromkeys(
            ("best_cell", "worst_cell"), "No IRIS with both F-EDI and an observed weekday SQI."
        )
    else:
        stats.update(best_cell=_cell(sqi.idxmax()), worst_cell=_cell(sqi.idxmin()))
    # England (chart_dispatch._build_heatmap) draws the gap from the whole région (region_df).
    by_decile = region_df.groupby(["fedi_decile", "urban_rural"])["sqi"].mean().dropna().unstack()
    gap = (
        (by_decile["urban"] - by_decile["rural"]).dropna().sort_index()
        if {"urban", "rural"} <= set(by_decile.columns)
        else pd.Series(dtype=float)
    )
    bar = {
        "type": "horizontal_bar",
        "title": f"{TITLES[sid]} — urban minus rural SQI gap by F-EDI decile",
        "x_label": "Urban − rural SQI gap (positive = urban better-served)",
        "y_label": "F-EDI decile (1 = most deprived)",
        "data": [
            {"label": f"Decile {int(d)}", "value": round(float(v), 4)} for d, v in gap.items()
        ],
    }
    if gap.empty:
        bar["empty_reason"] = "No F-EDI decile has both urban and rural IRIS with an observed SQI."
    narrative = (
        f"Mean SQI is lowest in {stats['worst_cell']['label']} "
        f"({stats['worst_cell']['value']:.1f}) and highest in {stats['best_cell']['label']} "
        f"({stats['best_cell']['value']:.1f})."
        if stats["best_cell"]
        else stats["unavailable"]["best_cell"]
    )
    out[sid] = _payload(stats, bar, narrative)
    return out


def _france_display_r(stats: dict) -> float:
    r = stats["r"]
    if stats.get("p_value") is not None:
        strength, direction, _ = classify_correlation(r, stats["p_value"], country="france")
        stats.update(strength=strength, direction=direction)
    return display_coefficient(r, "france")


def _correlation_sections(areas: pd.DataFrame, region: str, ur: str, extras: dict) -> dict:
    results = demographics.build_section_results(
        areas, region=region, urban_rural=ur, health=extras.get("health"), crime=extras.get("crime")
    )
    results.pop("a2_stop_density")
    results.pop(PM25_SECTION)
    scoped = _filter_areas(areas, region, ur)
    results["b5_frequency_deprivation"] = demographics._correlation(
        scoped,
        "iris_code",
        "fedi_score",
        "sqi",
        "F-EDI 2021 score",
        "Weekday SQI",
        TITLES["b5_frequency_deprivation"],
    )
    out = {}
    for sid, item in results.items():
        stats, display = item["stats"], item["chart_data"]
        if "housing" in item:
            housing = item["housing"]["stats"]
            if housing["r"] is None:
                _add_null_reasons(
                    housing, "HLM household share and trips per capita need at least three "
                    "matched, varying observations.",
                )
            else:
                _france_display_r(housing)
            stats["social_housing"] = housing
            if display:
                display["social_housing"] = item["housing"]["chart_data"]
        if stats.get("r") is None:
            reason = (
                f"{stats['x_label']} and {stats['y_label']} need at least three matched, "
                "varying observations."
            )
            out[sid] = _unavailable(reason, **{"direction": None, "strength": None, **stats})
        else:
            display_r = _france_display_r(stats)
            out[sid] = _payload(
                stats,
                display,
                (
                    f"{stats['x_label']} versus {stats['y_label']} has Pearson "
                    f"r = {display_r:.3f} across {stats['n']:,} matched observations."
                ),
            )
    return out


def _equity_sections(areas: pd.DataFrame, shared_chart: Callable[[str, dict], dict]) -> dict:
    out = {}
    for sid in _EQUITY_SECTIONS:
        stats = build_equity_stats(sid, areas)
        if not stats or stats.get("insufficient_data"):
            metrics = (
                {"ratio": None}
                if sid == "f2_disparity_ratio"
                else {
                    "gini": None,
                    **build_deprivation_stats(areas, "imd_decile"),
                    "lorenz": None,
                }
            )
            out[sid] = _unavailable(
                "Too few observed IRIS or F-EDI deciles for this exhibit.", **metrics
            )
            continue
        stats.update(index="F-EDI 2021", n_IRIS=len(areas))
        plot = shared_chart(sid, stats)
        if sid == "f2_disparity_ratio":
            # England's f2 (equity.py) uses plain IRIS means per decile; by_decile matches the
            # ratio beside it. The population-weighted series (as f1 Palma) is added, so tiny
            # IRIS cannot drive the reading.
            obs = areas.loc[
                areas["trips_per_capita"].notna() & areas["population"].gt(0),
                ["imd_decile", "trips_per_capita", "population"],
            ]
            plain = obs.groupby("imd_decile")["trips_per_capita"].mean()
            weighted = (
                (obs["trips_per_capita"] * obs["population"]).groupby(obs["imd_decile"]).sum()
                / obs.groupby("imd_decile")["population"].sum()
            )
            stats["by_decile"] = [
                {"decile": int(d), "trips_per_capita": float(value)} for d, value in plain.items()
            ]
            stats["by_decile_weighted"] = [
                {"decile": int(d), "trips_per_capita": float(value)}
                for d, value in weighted.items()
            ]
            most_w = float(weighted.iloc[0]) if len(weighted) else None
            least_w = float(weighted.iloc[-1]) if len(weighted) else None
            stats["ratio_weighted"] = least_w / most_w if most_w else None
            if stats["ratio_weighted"] is None:
                stats.setdefault("unavailable", {})["ratio_weighted"] = (
                    "The most-deprived decile has no weighted service, so the ratio is undefined."
                )
            stats["by_decile_weighting"] = (
                "by_decile and ratio: plain mean of IRIS trips per capita (England); "
                "by_decile_weighted and ratio_weighted: population-weighted mean"
            )
            finding = (
                "Weekday departures per person across F-EDI deciles in "
                f"{len(areas):,} observed IRIS."
            )
            if stats["ratio"] is None:
                stats["reason"] = (
                    "The most deprived observed decile has zero weekday departures per person."
                )
        else:
            finding = (
                f"Population-weighted Gini of weekday departures per person is {stats['gini']:.4f}."
            )
            stats["unavailable"] = {
                key: reason
                for key, reason in (
                    (
                        "palma",
                        "A positive service share for the most deprived 40% of ranked population "
                        "is required.",
                    ),
                    (
                        "concentration_index",
                        "Distinct F-EDI ranks and positive mean service are required.",
                    ),
                )
                if stats[key] is None
            }
            # England draws the Lorenz curve in chart_data; stats carry the same points.
            stats["lorenz"] = plot.get("curve_points") or None
            if stats["lorenz"] is None:
                stats["unavailable"]["lorenz"] = (
                    "The Lorenz curve needs observed service and population in at least two "
                    "F-EDI deciles."
                )
        out[sid] = _payload(stats, plot, finding)
    return out


def _access_summary(section: dict, areas: pd.DataFrame, reach: pd.DataFrame, source: dict) -> None:
    sfca = areas["sfca_score_norm"].dropna()
    ids = areas["iris_code"]
    scope = reach.loc[reach["iris_code"].isin(ids)] if not reach.empty else reach
    stats = section["stats"]
    stats["sfca_score_norm"] = _number(sfca.mean())
    stats["n_sfca_iris"] = len(sfca)
    stats["access_source"] = source
    stats["reach"] = {}
    population = areas.drop_duplicates("iris_code").set_index("iris_code")["population"]

    def _band(rows: pd.DataFrame, col: str) -> dict:
        if col not in rows:
            return {"mean": None, "mean_unweighted": None, "n_observed": 0}
        values = rows[col].astype("Float64")
        weights = rows["iris_code"].map(population).astype("Float64")
        ok = values.notna() & weights.gt(0).fillna(False)
        total = float(weights[ok].sum())
        weighted = float((values[ok] * weights[ok]).sum()) / total if total else None
        return {
            "mean": _number(weighted),
            "mean_unweighted": _number(values.mean()),
            "n_observed": int(values.count()),
        }

    for kind in ("jobs", "gp", "school", "hospital", "supermarket"):
        rows = scope.loc[scope["dest_type"].eq(kind)] if not scope.empty else scope
        stats["reach"][kind] = {col: _band(rows, col) for col in ("t_15", "t_30", "t_45")}
    stats["reach_weighting"] = (
        "mean is population-weighted across IRIS; mean_unweighted is the plain IRIS mean"
    )
    stats["reach_reason"] = (
        None
        if not scope.empty and scope["t_45"].notna().any()
        else (
            source.get("reach_reason")
            or "FR-3 routing has no observed travel counts for this filter."
        )
    )
    stats["reach_n_iris"] = (
        int(scope.loc[scope["t_45"].notna(), "iris_code"].nunique()) if len(scope) else 0
    )
    stats["sfca_reason"] = (
        None if len(sfca) else "FR-3 stop-catchment 2SFCA is unavailable for this filter."
    )
    if stats["sfca_reason"]:
        _add_null_reasons(stats, stats["sfca_reason"])
    for destination, bands in stats["reach"].items():
        for minutes, band in bands.items():
            reason = stats["reach_reason"] or (
                f"No observed {destination} counts within {minutes[2:]} minutes for this filter."
            )
            _add_null_reasons(band, reason)
    stats["reach_mode"] = "all"
    stats["sfca_mode"] = "all"


def _route_sections(
    network: NetworkTables | None,
    routes: pd.DataFrame,
    areas: pd.DataFrame,
    region: str,
    ur: str,
    shared_chart: Callable[[str, dict], dict],
) -> dict:
    if network is None or network.route_geometries.empty:
        return {
            sid: _unavailable_route(sid, "FR-2 NAP route-level data is unavailable.")
            for sid in _ROUTE_FIELDS
        }
    name = _reg_name(region)
    # Match distributions, correlations and topology to the selected route classification.
    # c4 retains the complete classification breakdown for comparison.
    known_mix = network.route_urban_rural.loc[
        network.route_urban_rural["urban_rural_classification"].isin(["urban", "rural", "mixed"])
    ]
    filtered = replace(
        network,
        route_geometries=routes.drop(columns="cross_la", errors="ignore"),
        route_urban_rural=known_mix,
    )
    stats = network_stats(filtered, region=region, region_name=name, urban_rural=ur)
    scoped = routes if region == "all" else routes.loc[routes["primary_region"].eq(name)]
    counts = routes.groupby("primary_region").size()
    land = areas.groupby("region")["area_km2"].sum(min_count=1)
    rows = [
        {
            "code": slug,
            "label": _reg_name(slug),
            "value": float(counts.get(_reg_name(slug), 0) / km2),
            "n_routes": int(counts.get(_reg_name(slug), 0)),
            "area_km2": float(km2),
        }
        for slug, km2 in land.dropna().items()
        if km2 > 0
    ]
    rows.sort(key=lambda row: row["value"], reverse=True)
    density = _ranking(
        "a1_route_density", rows, region, "NAP routes per land area", "routes per km²"
    )
    density["stats"]["regions"] = rows
    matched_area = sum(row["area_km2"] for row in rows)
    density["stats"]["national_routes_per_km2"] = (
        sum(row["n_routes"] for row in rows) / matched_area if matched_area else None
    )
    if not rows:
        density = _unavailable_route(
            "a1_route_density", "No région with observed land area for this filter.", regions=rows
        )
    concentration = build_market_concentration_stats("c3_operator_hhi", scoped, name)
    if concentration:
        concentration["by_region"] = [
            {"name": r, **regional}
            for r, group in routes.groupby("primary_region")
            if r in REGION_NAME_BY_SLUG.values()
            if (regional := build_market_concentration_stats("c3_operator_hhi", group, r))
        ]
    stats["c3_operator_hhi"] = stats["bsa2_operator_concentration"] = concentration
    topology = topology_stats(routes, region, name)
    # Contract names: cross-AOM routes publish as n_cross_la / pct_cross_la in every country.
    c4 = stats["c4_urban_rural_routes"]
    for old, new in (("n_cross_aom", "n_cross_la"), ("pct_cross_aom", "pct_cross_la")):
        if old in c4:
            c4[new] = c4.pop(old)
        if old in topology:
            c4[new] = topology[new] = topology.pop(old)
    stats["c7_network_topology"] = topology
    results = {"a1_route_density": density}
    route_reason = "Insufficient observed routes or route attributes for this filter."
    for sid, st in stats.items():
        if sid == "a1_route_density":
            continue
        if sid in ("c1_route_length", "c2_stops_per_route") and st:
            field = "length_km" if sid == "c1_route_length" else "stop_count"
            st["n_routes"] = len(scoped)
            st["n_observed"] = int(scoped[field].count())
            if st["n_observed"]:
                st.update(std=_number(st["std"]), cv=_number(st["cv"]))
        if sid == "c5_length_vs_frequency":
            if not scoped.empty and "n" not in st:
                st["n"] = len(scoped[["length_km", "stop_count"]].dropna())
            st["r"] = _number(st.get("r"))
            if "p_value" in st:
                st["p_value"] = _number(st["p_value"])
        if (
            not st
            or st.get("insufficient_data")
            or (sid == "c5_length_vs_frequency" and st.get("r") is None)
        ):
            results[sid] = _unavailable_route(sid, route_reason, **st)
            continue
        if sid == "c7_network_topology":
            regional = st.get("cross_aom_by_region", {})
            exhibit = (
                _ranking_chart(
                    [{"label": label, "value": count} for label, count in regional.items()],
                    title=TITLES[sid],
                    x_label="Routes crossing AOM boundaries",
                )
                if regional
                else build_kpi_tiles(
                    [
                        {
                            "label": "Routes crossing AOM boundaries",
                            "value": st["n_cross_la"],
                            "unit": "routes",
                        },
                        {
                            "label": "Share crossing AOM boundaries",
                            "value": round(st["pct_cross_la"], 1),
                            "unit": "%",
                        },
                        {
                            "label": "Mean route length",
                            "value": round(st["mean_length"], 1) if "mean_length" in st else None,
                            "unit": "km",
                        },
                    ],
                    TITLES[sid],
                )
            )
            finding = (
                f"{st['n_cross_la']:,} routes cross AOM boundaries "
                f"({st['pct_cross_la']:.1f}% of routes with known geography)."
            )
        else:
            if sid in _HHI_SECTIONS and region == "all" and len(st["by_region"]) < 2:
                reason = "Comparison needs observed operators in at least two régions."
                results[sid] = _payload(
                    {**st, "reason": reason}, {"empty_reason": reason},
                    f"Route-share HHI is {st['hhi']:.1f} out of 10,000. {reason}",
                )
                continue
            if sid == "c3_operator_hhi" and region == "all":
                exhibit = _ranking_chart(
                    [{"label": row["name"], "value": row["hhi"]} for row in st["by_region"]],
                    title=TITLES[sid], x_label="HHI",
                )
            else:
                exhibit = shared_chart(sid, st)
                if sid == "bsa2_operator_concentration":
                    hhi_by_label = (
                        {row["name"]: row["hhi"] for row in st["by_region"]}
                        if region == "all" else {st["region_name"]: st["hhi"]}
                    )
                    for marker in exhibit.get("markers", []):
                        marker["value"] = hhi_by_label[marker["label"]]
            finding = f"{TITLES[sid]} for the selected NAP network and geography."
            if sid == "c5_length_vs_frequency":
                display_r = _france_display_r(st)
                finding = f"Route length and stop count have Pearson r = {display_r:.3f}."
            if sid in _HHI_SECTIONS:
                finding = f"Route-share HHI is {st['hhi']:.1f} out of 10,000."
        for field in _ROUTE_FIELDS[sid]:
            if field != "cross_aom_by_region" or region == "all":
                st.setdefault(field, None)
        _add_null_reasons(st, route_reason)
        results[sid] = _payload(st, exhibit, finding)
    return results


def _a7_scheme_stats(
    stats: dict, screen: dict, areas: pd.DataFrame, *, mode: str,
) -> None:
    stats["scheme_screen"] = screen
    if mode == "all" and "target_trips_per_capita" not in screen:
        _screen_metrics(
            stats, screen, "price_year", "opex_low_eur", "opex_high_eur",
            "covered_opex_low_eur", "covered_opex_high_eur",
        )
        return
    # The screen prices added weekday departures. Use its target for the resident
    # cohort and regional bars as well, rather than the legacy stop-proximity gap.
    target = screen.get("target_trips_per_capita")
    service = "bus" if mode == "bus" else "public transport"
    stats.update(
        target=target, chart_rows=[], gap_trips=None, total_annual_cost_m=None,
        people_gap=None, n_below=None, n_iris_scored=None, n_iris_null_tpc=None,
        pct_below=None, mean_gap=None, price_year=screen.get("price_year"),
        people_gap_label=f"Residents in IRIS below the national median weekday {service} service",
    )
    _screen_metric(stats, "gap_trips", screen, "weekday_departure_gap")
    _screen_metric(stats, "target", screen, "target_trips_per_capita")
    _screen_metrics(
        stats, screen, "price_year", "opex_low_eur", "opex_high_eur",
        "covered_opex_low_eur", "covered_opex_high_eur",
    )
    _screen_metrics(stats, screen, *(field for field in (
        "n_scored", "n_unscored", policy.A7_OBSERVED_GAP,
    ) if field in screen))
    stats["n_iris_scored"] = stats.get("n_scored")
    stats["n_iris_null_tpc"] = stats.get("n_unscored")
    observed_gap = stats.get(policy.A7_OBSERVED_GAP)
    if target is not None and (stats["gap_trips"] is not None or observed_gap is not None):
        population, tpc, scored = policy.a7_service_inputs(areas)
        n_scored = int(scored.sum())
        if n_scored:
            below = scored & tpc.lt(target)
            stats.update(
                people_gap=float(population[below].sum()),
                n_below=int(below.sum()),
                n_iris_scored=n_scored,
                n_iris_null_tpc=len(areas) - n_scored,
                pct_below=float(below.sum() * 100 / n_scored),
                mean_gap=_number((target - tpc[below]).mean()),
            )
            known_region = scored & areas["region"].isin(REGION_NAME_BY_SLUG)
            local_gap = (target - tpc[known_region]).clip(lower=0) * population[known_region]
            deficits = local_gap.groupby(areas.loc[known_region, "region"], observed=True).sum()
            stats["chart_rows"] = [
                {"label": _reg_name(slug), "value": float(gap)}
                for slug, gap in deficits.sort_values(ascending=False).items()
            ]
    unavailable = stats["unavailable"]
    if observed_gap is not None:
        partial = stats.setdefault("partial", {})
        gap_reason = unavailable.get("gap_trips", "")
        reason = partial.setdefault(
            policy.A7_OBSERVED_GAP, f"Scored cohort only. {gap_reason}".strip(),
        )
        for field in ("people_gap", "n_below", "pct_below", "mean_gap"):
            if stats[field] is not None:
                partial[field] = reason
        stats["people_gap_label"] += " (scored cohort)"
        stats["note"] = (
            f"The scored cohort has a gap of {observed_gap:,.12g} departures per reference weekday."
        )
    cohort_fields = (
        "people_gap", "n_below", "n_iris_scored", "n_iris_null_tpc", "pct_below", "mean_gap",
    )
    for field in cohort_fields:
        if stats[field] is not None:
            unavailable.pop(field, None)
        else:
            unavailable[field] = (
                unavailable.get("gap_trips") or "No observed IRIS below the weekday service target."
            )
    annual_reason = unavailable.get("opex_low_eur") or screen["reason"]
    unavailable["total_annual_cost_m"] = (
        "The operating cost screen is per reference weekday."
        if screen.get("opex_low_eur") is not None
        else annual_reason or "No scoped annual cost is available."
    )
    stats["reason"] = screen["reason"]
    stats["insufficient_data"] = stats["gap_trips"] is None and observed_gap is None


def _keep_cited(target: dict, *screens: dict) -> None:
    """Keep the screens' cited inputs beside the reasons copied from them."""
    cited = dict.fromkeys(text for screen in screens for text in screen.get("inputs_cited", ()))
    if cited:
        target["inputs_cited"] = list(cited)


def _policy_sections(
    areas: pd.DataFrame,
    national: pd.DataFrame,
    readiness: pd.DataFrame,
    region: str,
    ur: str,
    extras: dict,
    shared_chart: Callable[[str, dict], dict],
) -> dict:
    mode = extras["mode"]
    name = _reg_name(region)
    aoms = extras.get("aoms") if not areas.empty else None
    params = extras.get("carbon_parameters") or PolicyParameters()
    schemes = {
        sid: study
        for (r, u, m, sid), study in (extras.get("bus_appraisals") or {}).items()
        if (r, u, m) == (region, ur, mode)
    }
    screens = {
        sid: _scheme_screen(extras, (region, ur, mode), sid)
        for sid in ("a7", "j1", "j2", "j3", "ps1", "ps2", "ps3", "ps4", "ps5")
    }
    stats = policy.build_policy_section_stats(
        areas,
        national,
        aoms,
        params,
        region=region,
        region_name=name,
        urban_rural=ur,
        schemes=schemes,
        a7_require_complete_scope=mode == "all" and "target_trips_per_capita" not in screens["a7"],
    )
    if aoms is not None:
        current = readiness if region == "all" else readiness.loc[readiness["region"].eq(name)]
        stats["bsa1_franchising_readiness"] = policy.build_bsa1_stats(
            readiness, params, region, name
        )
        stats["bsa1_franchising_readiness"].update(
            chart_rows=policy.readiness_chart_rows(current),
            area_type_scope="all",
        )
        stats["bsa3_tier_distribution"] = policy.build_bsa3_stats(current, params, ur)
    _a7_scheme_stats(stats["a7_investment_gap"], screens["a7"], areas, mode=mode)
    for section, short_id, field in (
        ("j1_economic_value", "j1", "annual_benefit"), ("j2_bcr", "j2", "bcr"),
    ):
        st = stats[section]
        screen = st["scheme_screen"] = screens[short_id]
        reviewed = "ps1" in schemes
        _screen_metric(st, field, screen, reviewed=reviewed)
        if short_id == "j1":
            _screen_metric(st, "time_benefit", screen, reviewed=reviewed)
            _screen_metrics(
                st, screen, "covered_annual_time_benefit_eur", "generalised_time_change_min",
            )
        else:
            for pv in ("pv_benefits", "pv_costs", "pv_net_public_expenditure"):
                _screen_metric(st, pv, screen, pv, reviewed=reviewed)
            _screen_metrics(st, screen, "bcr_low", "bcr_high")
            _screen_metric(
                st, "investment_m", screen, "pv_costs", divisor=1_000_000, reviewed=reviewed,
            )
            st["omit_euro"] = st["bcr"] is None
        st["reason"] = st["unavailable"].get(field)
        _keep_cited(st, screen)
        if not reviewed and st[field] is not None:
            for year in ("price_year", "opening_year"):
                st[year] = screen[year]
                if st[year] is not None:
                    st["unavailable"].pop(year, None)
                else:
                    st["unavailable"][year] = (
                        f"The scheme screen has no documented {year.replace('_', ' ')}."
                    )

    scenarios = {}
    for section, short_id in SCENARIOS.items():
        scenario = stats[section]["scenario"]
        screen = stats[section]["scheme_screen"] = screens[short_id]
        reviewed = short_id in schemes
        _screen_metric(
            scenario, "estimated_annual_cost_m", screen,
            "operating_cost_change_eur" if short_id == "ps4" else "value",
            divisor=1_000_000, reviewed=reviewed,
        )
        if not reviewed and scenario["estimated_annual_cost_m"] is None:
            scenario["appraisal"]["unavailable"]["operating_cost"] = scenario["unavailable"][
                "estimated_annual_cost_m"
            ]
        if short_id != "ps4":
            cost_fields = ("opex_low_eur", "opex_high_eur")
            if reviewed:
                costs = [
                    case["operating_cost"] for case in scenario["appraisal"]["sensitivity"].values()
                    if case["operating_cost"] is not None
                ]
                if costs:
                    scenario.update(opex_low_eur=min(costs), opex_high_eur=max(costs))
                else:
                    for field in cost_fields:
                        scenario["unavailable"][field] = scenario["unavailable"]["operating_cost"]
            for field in cost_fields:
                _screen_metric(scenario, field, screen, field, reviewed=reviewed)
        if short_id == "ps1":
            _screen_metric(scenario, "bcr", screens["j2"], reviewed=reviewed)
        if short_id == "ps3":
            _screen_metrics(scenario, screen, "benchmark", "benchmark_low", "benchmark_high")
        if short_id == "ps4":
            scenario["operating_cost_change_eur"] = scenario["appraisal"]["operating_cost"]
            if reviewed and scenario["operating_cost_change_eur"] is None:
                scenario["unavailable"]["operating_cost_change_eur"] = scenario["unavailable"][
                    "operating_cost"
                ]
            _screen_metric(
                scenario, "operating_cost_change_eur", screen, "operating_cost_change_eur",
                reviewed=reviewed,
            )
        _screen_metric(
            scenario, "annual_additional_trips", screen,
            "additional_trips" if short_id == "ps1" else "annual_additional_trips",
            reviewed=reviewed, use_screen_reason=False,
        )
        time_screen = screens["j1"] if short_id == "ps1" else screen
        time_key = "value" if short_id == "ps1" else "annual_time_benefit_eur"
        for field in ("time_benefit_eur", "annual_time_benefit"):
            _screen_metric(
                scenario, field, time_screen, time_key, reviewed=reviewed,
                use_screen_reason=short_id == "ps1" and "price_year" in time_screen,
            )
        carbon_screen = screens["j3"] if short_id == "ps1" else screen
        _screen_metric(
            scenario, "co2_saving_t_yr", carbon_screen,
            "value" if short_id == "ps1" else "net_tonnes_saved", reviewed=reviewed,
            use_screen_reason=short_id == "ps1" and "price_year" in carbon_screen,
        )
        _screen_metric(
            scenario, "co2_value", carbon_screen, "annual_carbon_benefit_eur",
            reviewed=reviewed, use_screen_reason=False,
        )
        _keep_cited(scenario, screen, *([screens["j2"]] if short_id == "ps1" else []))
        unavailable = scenario["unavailable"]
        money_fields = (
            "estimated_annual_cost_m", "opex_low_eur", "opex_high_eur", "time_benefit_eur",
            "co2_value", "benchmark_low", "benchmark_high",
        )
        if any(scenario.get(field) is not None for field in money_fields):
            scenario["price_year"] = scenario["price_year"] or screen.get("price_year")
        else:
            scenario["price_year"] = None
        if scenario["price_year"] is None:
            unavailable["price_year"] = (
                unavailable.get("benchmark_low") if short_id == "ps3" and scenario.get("benchmark")
                else screen["unavailable"].get("procurement_low_eur") if short_id == "ps4"
                else None
            ) or "No monetary value with a documented price year is available for this scenario."
        else:
            unavailable.pop("price_year", None)
        stats[section]["price_year"] = scenario["price_year"]
        # Keep the original population scopes. The shared appraisal supplies only
        # the exact-scope scheme effects; it cannot replace the FR-5 populations.
        if (
            short_id == "ps2"
            and not areas.get("evening_isolated", pd.Series(dtype=bool)).notna().any()
        ):
            scenario["population_affected"] = None
            unavailable["population_affected"] = _EVENING_UNAVAILABLE
        scenario["people"] = scenario["population_affected"]
        if scenario["people"] is None:
            unavailable["people"] = unavailable["population_affected"]
        st = stats[section]
        st["insufficient_data"] = scenario["population_affected"] is None
        st["euro"] = scenario["time_benefit_eur"]
        for alias, field in (("price_year", "price_year"), ("euro", "time_benefit_eur")):
            if st[alias] is None:
                st["unavailable"][alias] = unavailable[field]
            else:
                st["unavailable"].pop(alias, None)
        scenarios[short_id] = scenario
    comparison = stats["ps5_scenario_comparison"]
    comparison.update(policy.build_ps5_stats(scenarios, params), scheme_screen=screens["ps5"])
    _screen_metrics(
        comparison, screens["ps5"], "lowest_annual_cost_low_eur", "lowest_annual_cost_high_eur",
    )
    for sid in ("bsa1_franchising_readiness", "bsa3_tier_distribution"):
        stats[sid]["scheme_screen"] = screens["ps4"]
    out = {}
    for sid, st in stats.items():
        if sid == "j3_carbon":
            continue
        if sid in ("j1_economic_value", "j2_bcr"):
            field = "annual_benefit" if sid == "j1_economic_value" else "bcr"
            st["insufficient_data"] = st[field] is None
            exhibit = shared_chart(sid, st) if st["insufficient_data"] else policy_chart(sid, st)
            finding = (
                st.get("reason")
                or "France frequency restoration appraisal for the selected filter."
            )
        else:
            exhibit = policy_chart(sid, st)
            if sid == "bsa1_franchising_readiness" and region != "all":
                exhibit = _single_region_tiles(sid, st) or exhibit
            scenario = st.get("scenario")
            if scenario:
                pop = scenario["population_affected"]
                finding = (
                    f"{pop:,} residents in scope. {scenario['scope']}."
                    if pop is not None
                    else scenario["unavailable"].get(
                        "population_affected", "Target population is unavailable."
                    )
                )
                st["reason"] = finding if pop is None else None
                basis = national if scenario["id"] == "ps4" else areas
                denominator = _number(basis["population"].sum(min_count=1))
                if exhibit and pop is not None and denominator is not None and denominator >= pop:
                    exhibit["proportion"] = chart.build_grouped_bar(
                        categories=[
                            "France" if scenario["id"] == "ps4" or region == "all" else name
                        ],
                        series=[
                            {"name": "Population affected", "values": [pop]},
                            {"name": "Remaining population", "values": [denominator - pop]},
                        ],
                        title=f"{TITLES[sid]} — population in scope",
                    )
            elif sid == "ps5_scenario_comparison":
                finding = (
                    "The comparison uses the same targets and appraisal results as the four "
                    "individual scenarios."
                )
            else:
                finding = st.get("reason") or TITLES[sid]
        if areas.empty:
            exhibit = {"empty_reason": st.get("reason") or "No IRIS input for this filter."}
        elif not exhibit and st.get("reason"):
            exhibit = {"empty_reason": st["reason"]}
        out[sid] = _payload(st, exhibit, finding)
    return out


def _chart_sources(equity: pd.DataFrame, routes: pd.DataFrame, route_mix: pd.DataFrame) -> _Sources:
    empty = pd.DataFrame()
    regional_hhi = (
        [
            {"region": name, "region_hhi": stats["hhi"]}
            for name, group in routes.groupby("primary_region")
            if name in REGION_NAME_BY_SLUG.values()
            if (stats := build_market_concentration_stats("c3_operator_hhi", group, name))
        ]
        if not routes.empty
        else []
    )
    return _Sources(
        policy_df=empty,
        equity_df=equity,
        equity_summary={},
        route_geometries_df=routes,
        route_urban_rural_df=route_mix,
        route_trip_frequency_df=empty,
        route_clusters_df=empty,
        lsoa_clusters_df=empty,
        shap_df=empty,
        anomalies_df=empty,
        lta_df=pd.DataFrame(regional_hhi),
        policy_scenarios_df=empty,
        service_levels_df=empty,
        service_quality_df=empty,
        appraisal_df=empty,
        national_median_trips_per_capita=np.nan,
        ranking_df=empty,
        correlation_df=empty,
        rf_r2=None,
    )


def _missing_scope_sections(areas: pd.DataFrame, reason: str) -> dict:
    # Preserve service and model fields in exports for unavailable scopes.
    area_sections = _area_sections(areas, areas, areas, "all")
    stats = {sid: item["stats"] for sid, item in area_sections.items()}
    correlations = (*demographics.CORRELATIONS, "b5_frequency_deprivation")
    stats.update({sid: {"r": None, "n": 0} for sid in correlations})
    stats[PM25_SECTION]["n_communes"] = 0
    stats["d9e_barriers_access"]["social_housing"] = {
        "r": None, "n": 0, "unavailable": {"r": reason},
    }
    stats.update({sid: {"rf_r2_test": None, "r2": None} for sid in _COVERAGE_SECTIONS})
    stats.update(a4_coverage_equity={"gini": None},
                 f1_gini=dict.fromkeys(("gini", "palma", "concentration_index")))
    stats["d7_deprivation_urban_rural"]["coverage_by_cell"]["unavailable"] = {"values": reason}
    sections = {sid: _unavailable(reason, **stats.get(sid, {})) for sid in SECTION_REGISTRY}
    sections.update({sid: _unavailable_route(sid, reason) for sid in _ROUTE_FIELDS})
    return sections


def precompute_france(
    areas: pd.DataFrame,
    extras: dict[str, Any] | None = None,
    *,
    measure: Callable[[str], AbstractContextManager] = nullcontext,
) -> list[dict[str, Any]]:
    extras = {"mode": "bus", **(extras or {})}
    mode = extras["mode"]
    areas = areas.reindex(
        columns=areas.columns.union(
            [
                "com",
                "iris_code",
                "region",
                "urban_rural",
                "within_400m",
                "population",
                "fedi_decile",
                "fedi_score",
                "trips_per_capita",
                "sqi",
                "weekday_trips",
                "stops_per_1k",
                "area_km2",
                "sfca_score_norm",
            ],
            sort=False,
        )
    )
    regions = ("all", *REGION_NAME_BY_SLUG)
    equity = (
        areas[["iris_code", "fedi_decile", "trips_per_capita", "population"]]
        .rename(
            columns={"iris_code": "lsoa_cd", "fedi_decile": "imd_decile"},
        )
        .dropna(subset=["trips_per_capita", "population"])
    )
    equity = equity.loc[equity["population"].gt(0) & equity["trips_per_capita"].ge(0)].copy()
    equity["imd_decile"] = (
        equity["imd_decile"].where(equity["imd_decile"].between(1, 10)).astype("Int64")
    )
    reach = extras.get("reach", pd.DataFrame())
    network = extras.get("network")
    routes = network.route_geometries if network is not None else pd.DataFrame(columns=["route_id"])
    mix = network.route_urban_rural if network is not None else pd.DataFrame()
    if not mix.empty:
        mix = mix.loc[mix["urban_rural_classification"].isin(["urban", "rural", "mixed"])]
    # Route IDs and operator keys come from FR-2. Keep actual operator names for display.
    ml_payloads = extras.get("ml_results")
    if ml_payloads is None:
        with measure("national_ml"):
            model_input = areas if mode == "all" else areas.assign(sfca_score_norm=np.nan)
            prepared = ml.prepare_iris_features(model_input, reach if mode == "all" else None)
            ml_payloads = {
                **ml._route_sections(routes),
                "d6_transport_poverty": ml._iris_clusters(prepared),
                "g2_anomalies": ml._anomalies(prepared, random_state=42),
            }
    national_ml = {
        sid: _payload(
            {**item["stats"], "model_scope": "metropolitan France", "area_type_scope": "all"},
            item["chart_data"],
            item["stats"].get("reason")
            or f"{TITLES[sid]} uses the metropolitan France cohort for this NAP network mode.",
        )
        for sid, item in ml_payloads.items()
        if sid not in _COVERAGE_SECTIONS
    }
    aoms = extras.get("aoms")
    with measure("policy_sections"):
        readiness = policy.build_aom_readiness(aoms, areas) if aoms is not None else pd.DataFrame()
    rows: list[dict[str, Any]] = []
    for ur in ("all", "urban", "rural"):
        typed = _filter_areas(areas, "all", ur)
        routes_typed = _filter_routes_by_urban_rural(routes, mix, ur)
        sources = _chart_sources(equity, routes_typed, mix)
        for region in regions:
            name = _reg_name(region)
            scoped = _filter_areas(typed, region, "all")
            region_df = _filter_areas(areas, region, "all")
            place = _filter_label(region, ur, mode)
            shared_chart = partial(
                build_chart_data,
                region=region,
                region_name=name,
                urban_rural=ur,
                filtered=scoped,
                region_df=region_df,
                sources=sources,
                lsoa_cds=scoped["iris_code"],
            )

            if scoped.empty:
                with measure("empty_scope"):
                    sections = _missing_scope_sections(
                        scoped, f"No IRIS input is available for {place}."
                    )
            else:
                with measure("area_sections"):
                    sections = _area_sections(scoped, typed, region_df, region)
                with measure("access_summary"):
                    _access_summary(
                        sections["a3_walking_distance"],
                        scoped,
                        reach,
                        extras.get("access_source", {}),
                    )
                with measure("equity_sections"):
                    sections.update(
                        _equity_sections(
                            equity.loc[equity["lsoa_cd"].isin(scoped["iris_code"])], shared_chart
                        )
                    )
                with measure("correlation_sections"):
                    sections.update(_correlation_sections(areas, region, ur, extras))
                with measure("route_sections"):
                    sections.update(
                        _route_sections(network, routes_typed, typed, region, ur, shared_chart)
                    )
                sections.update(national_ml)
                # Keep the fitter's joblib work inside the warehouse mode worker.
                with measure("coverage_fit"), parallel_config(backend="threading"):
                    fit = ml.build_filtered_coverage_sections(scoped)
                for sid, item in fit.items():
                    stats = {**item["stats"], "model_scope": name, "area_type_scope": ur}
                    reason = stats.get("reason")
                    sections[sid] = _payload(
                        stats,
                        item["chart_data"] or {"empty_reason": reason},
                        reason or f"{TITLES[sid]} uses out-of-fold predictions for {place}.",
                    )
                with measure("environment"):
                    environment = _environment_exhibit(scoped, extras.get("pm25_source"), place)
                sections[PM25_SECTION] = _payload(*environment)
            with measure("policy_sections"):
                sections.update(
                    _policy_sections(scoped, areas, readiness, region, ur, extras, shared_chart)
                )
            with measure("carbon"):
                sections["j3_carbon"] = _payload(
                    *_carbon_exhibit(scoped, region, ur, mode, place, extras)
                )
            concentration = sections["bsa2_operator_concentration"]
            concentration["stats"] = {
                **concentration["stats"],
                "scheme_screen": sections["ps4_franchise"]["stats"]["scheme_screen"],
            }
            if set(sections) != set(SECTION_REGISTRY):
                mismatch = sorted(set(sections) ^ set(SECTION_REGISTRY))
                raise ValueError(f"France section coverage mismatch: {mismatch}")
            for sid, item in sections.items():
                stats = {
                    **item["stats"],
                    "title": TITLES[sid],
                    "catalogue": CATALOGUE[sid],
                    "mode": mode,
                }
                rows.append(
                    SectionResult(
                        region, ur, sid, stats, item["chart_data"], item["narrative"]
                    ).to_dict()
                )
    logger.info(
        "France {} sections: {} rows across {} geographic scopes", mode, len(rows), len(regions)
    )
    return rows
