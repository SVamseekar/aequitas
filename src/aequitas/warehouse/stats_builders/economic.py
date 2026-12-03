"""Scoped bus appraisal section payloads and the existing j3 carbon exhibit."""

from functools import lru_cache

import pandas as pd

from aequitas.analytics.appraisal import SCENARIOS, Country, Scheme, appraise
from aequitas.core.constants import TAG
from aequitas.intelligence.engine import InsightEngine

def _build_carbon(appraisal_df: pd.DataFrame, region_name: str) -> dict:
    carbon_price = TAG().carbon_value_central_2025
    co2_saving_kg = appraisal_df["modal_shift_co2_net_saving_kg"].sum(min_count=1)
    co2_saving_tonnes = None if pd.isna(co2_saving_kg) else float(co2_saving_kg) / 1000
    trips = appraisal_df["modal_shift_car_trips_replaced"].sum(min_count=1)

    return {
        "co2_saving_tonnes": None if co2_saving_tonnes is None else round(co2_saving_tonnes, 1),
        "co2_value_k": None if co2_saving_tonnes is None else co2_saving_tonnes * carbon_price / 1000,
        "scope": region_name,
        "carbon_price": carbon_price,
        "modal_shift_trips": None if pd.isna(trips) else float(trips),
    }


def build_economic_stats(
    section_id: str, appraisal_df: pd.DataFrame | None, region_name: str, *,
    country: Country = "england", scheme: Scheme | None = None,
) -> dict:
    """j1 and j2 headline the ps1 intervention; the four alternatives overlap."""
    if section_id == "j3_carbon":
        if country != "england" or appraisal_df is None or appraisal_df.empty:
            return {}
        return _build_carbon(appraisal_df, region_name)
    if section_id not in {*SCENARIOS, "j1_economic_value", "j2_bcr", "g5_scenario_model"}:
        return {}
    scenario = SCENARIOS.get(section_id, "ps1")
    result = appraise(country, scenario, scheme)
    if scheme is None:
        result["appraisal_years"] = None
    result.update(area_name=region_name, region_name=region_name)
    if section_id == "j1_economic_value":
        result.update(annual_benefit=result["time_benefit"], n_trips=result["additional_trips"],
                      reason=result["unavailable"].get("time_benefit"),
                      insufficient_data=result["time_benefit"] is None)
    elif section_id == "j2_bcr":
        cost = result["pv_costs"]
        result.update(investment_m=None if cost is None else cost / 1e6,
                      reason=result["unavailable"].get("bcr"), insufficient_data=result["bcr"] is None)
    return result


def scenario_fields(result: dict) -> dict:
    cost = result["operating_cost"]
    return {
        "annual_additional_trips": result["additional_trips"],
        "estimated_annual_cost_m": None if cost is None else cost / 1e6,
        "co2_saving_t_yr": result["net_tonnes_saved"], "annual_time_benefit": result["time_benefit"],
        "bcr": result["bcr"], "currency": result["currency"], "indicative": result["indicative"],
    }


@lru_cache(maxsize=1)
def _renderer() -> InsightEngine:
    return InsightEngine()


def apply_country_appraisals(
    country: Country, region: str, urban_rural: str, mode: str, place: str,
    extras: dict, stats: dict, narratives: dict, charts: dict, titles: dict,
) -> None:
    """Attach exact-scope appraisal exhibits and retain population in scenario exhibits."""
    studies = extras.get("bus_appraisals", {})
    for sid in (*SCENARIOS, "j1_economic_value", "j2_bcr"):
        scenario_id = SCENARIOS.get(sid, "ps1")
        scheme = studies.get((region, urban_rural, mode, scenario_id))
        result = build_economic_stats(sid, None, place, country=country, scheme=scheme)
        if sid in SCENARIOS:
            sc = stats[sid]["scenario"]
            sc.update(scenario_fields(result), name=titles[sid], scope=sc.get("who") or place)
            stats[sid].update(appraisal=result, euro=result["time_benefit"])
        else:
            st = stats[sid]
            st.update(result)
            if sid == "j1_economic_value":
                label, value, unit = "Annual time benefit", result["time_benefit"], f'{result["currency"]}/year'
            else:
                label, value, unit = "Benefit-cost ratio", result["bcr"], "BCR"
            st.update(omit_euro=value is None, unit=unit)
            chart = {"type": "kpi_tiles", "title": label}
            if value is None:
                chart["empty_reason"] = f'Appraisal unavailable: {result["reason"]}'
            else:
                chart["tiles"] = [{"label": label, "value": value, "unit": unit}]
            charts[sid] = chart
        narratives[sid] = _renderer().generate(sid, stats=stats[sid])["narrative"]

    comparison = stats.get("ps5_scenario_comparison")
    if comparison:
        by_id = {short: stats[sid]["scenario"] for sid, short in SCENARIOS.items()}
        for row in comparison.get("rows", []):
            sc = by_id[row["id"]]
            row.update(cost_m=sc["estimated_annual_cost_m"], co2_t=sc["co2_saving_t_yr"],
                       bcr=sc["bcr"], indicative=sc["indicative"])
        comparison["appraisal_method"] = "bus_scheme_v1"
