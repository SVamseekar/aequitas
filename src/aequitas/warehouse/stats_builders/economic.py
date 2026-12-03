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


def _displaced_car_trips(scheme: Scheme, additional_trips: float | None) -> float | None:
    """Opening-year passenger trips moved from car, only from the scheme's own evidence."""
    annual = scheme.forecasts.get(scheme.opening_year, scheme.annual)
    if annual is None:
        return None
    car_pkm = annual.removed_car_passenger_km
    if car_pkm is not None and car_pkm >= 0 and annual.displaced_car_trip_km is not None:
        return car_pkm / annual.displaced_car_trip_km
    if annual.displaced_car_share is not None and additional_trips is not None and additional_trips >= 0:
        return additional_trips * annual.displaced_car_share
    return None


def _unit_carbon_price(country: Country, scheme: Scheme) -> float | None:
    """Value of one tonne under the scheme. A zero net change has no value/tonnes ratio."""
    one_tonne = {"net_tonnes_saved": 1.0}
    probe = scheme.model_copy(update={
        "annual": None if scheme.annual is None else scheme.annual.model_copy(update=one_tonne),
        "forecasts": {year: inputs.model_copy(update=one_tonne) for year, inputs in scheme.forecasts.items()},
    })
    return appraise(country, "ps1", probe)["carbon_benefit"]


def _build_appraised_carbon(country: Country, region_name: str, scheme: Scheme | None) -> dict:
    """Opening-year frequency-restoration carbon outside England, in national parameters.

    Tonnes and money come only from a scheme appraisal. Without one both stay
    null; the cited factors are still listed in `parameter_sources`.
    """
    result = appraise(country, "ps1", scheme)
    tonnes, value = result["net_tonnes_saved"], result["carbon_benefit"]
    unavailable = {}
    if tonnes is None:
        unavailable["co2_saving_tonnes"] = result["unavailable"]["net_tonnes_saved"]
    if value is None:
        unavailable["co2_value_k"] = result["unavailable"]["carbon_benefit"]
    trips = None if scheme is None else _displaced_car_trips(scheme, result["additional_trips"])
    if trips is None:
        unavailable["modal_shift_trips"] = "Needs a scheme's displaced car passenger trips."
    if value is None or tonnes is None:
        price = None
    elif tonnes == 0:
        price = _unit_carbon_price(country, scheme)
    else:
        price = value / tonnes
    return {
        "co2_saving_tonnes": tonnes,
        "co2_value_k": None if value is None else value / 1000,
        "carbon_price": price,
        "modal_shift_trips": trips,
        "scope": region_name,
        "unavailable": unavailable,
        "reason": unavailable.get("co2_saving_tonnes"),
        "insufficient_data": tonnes is None,
        **{key: result[key] for key in (
            "country", "currency", "price_year", "opening_year", "scenario_id", "indicative",
            "qualifications", "appraisal_method", "appraisal_source", "scheme_evidence", "parameter_sources",
        )},
    }


def build_economic_stats(
    section_id: str, appraisal_df: pd.DataFrame | None, region_name: str, *,
    country: Country = "england", scheme: Scheme | None = None,
) -> dict:
    """j1 and j2 headline the ps1 intervention; the four alternatives overlap.

    England j3 reads the stored LSOA frame. Other countries ignore
    `appraisal_df` for j3 and appraise `scheme` instead.
    """
    if section_id == "j3_carbon":
        if country != "england":
            return _build_appraised_carbon(country, region_name, scheme)
        if appraisal_df is None or appraisal_df.empty:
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


_CHANGE_TITLE = "Net carbon change from modal shift"


def _carbon_exhibit(
    result: dict, region: str, urban_rural: str, mode: str, place: str,
    studies: dict, region_names: dict[str, str], title: str,
) -> tuple[dict, str]:
    """Chart and narrative for a non-England j3. The England template is sterling and DESNZ."""
    tonnes, value_k = result["co2_saving_tonnes"], result["co2_value_k"]
    regional = []
    if region == "all":
        for slug, name in region_names.items():
            scheme = studies.get((slug, urban_rural, mode, "ps1"))
            if scheme is None:
                continue
            saved = appraise(result["country"], "ps1", scheme)["net_tonnes_saved"]
            if saved is not None:
                regional.append({"label": name, "value": saved})
    if len(regional) >= 2:
        increase = any(row["value"] < 0 for row in regional)
        chart = {"type": "horizontal_bar", "title": _CHANGE_TITLE if increase else title,
                 "x_label": "Net CO₂e change (t/yr, negative = added)" if increase else "Net CO₂e saved (t/yr)",
                 "data": sorted(regional, key=lambda row: -row["value"])}
    elif tonnes is not None:
        increase = tonnes < 0
        if increase:
            title, tonnes_label, value_label = _CHANGE_TITLE, "Net CO₂e added", "Carbon cost of added emissions"
        else:
            tonnes_label, value_label = "Net CO₂e saved", "Carbon value"
        sign = -1 if increase else 1
        tiles = [(tonnes_label, sign * tonnes, "t/yr"),
                 (value_label, None if value_k is None else sign * value_k, f'thousand {result["currency"]}/yr'),
                 ("Car passenger trips replaced", result["modal_shift_trips"], "trips/yr")]
        chart = {"type": "kpi_tiles", "title": title,
                 "tiles": [{"label": label, "value": value, "unit": unit} for label, value, unit in tiles]}
    else:
        chart = {"type": "horizontal_bar" if region == "all" else "kpi_tiles", "title": title,
                 "data": [], "empty_reason": result["reason"]}

    if tonnes is None:
        finding = f'Carbon saving for {place} is unavailable. {result["reason"]}'
    else:
        money = (
            f'Money value unavailable. {result["unavailable"]["co2_value_k"]}' if value_k is None
            else f'Carbon value: €{value_k:,.1f} thousand ({result["price_year"]} prices).'
        )
        change = "saves" if tonnes >= 0 else "adds"
        finding = (
            f"Frequency restoration in {place} {change} a net {abs(tonnes):,.1f} t CO₂e "
            f"in its opening year. {money}"
        )
    narrative = (
        f"**Key finding.** {finding}\n\n**So what.** Carbon needs a scheme's own car and bus activity.\n\n"
        "**Caveat.** National references, used where the scheme supplies none: "
        "co2emissiefactoren.nl 2026 factors, CPB/PBL WLO 2025 price path."
    )
    return chart, narrative


def apply_country_appraisals(
    country: Country, region: str, urban_rural: str, mode: str, place: str,
    extras: dict, stats: dict, narratives: dict, charts: dict, titles: dict,
    *, region_names: dict[str, str] | None = None,
) -> None:
    """Attach exact-scope appraisal exhibits and retain population in scenario exhibits.

    j3 is attached for the Netherlands only: Ireland and France build their own.
    """
    studies = extras.get("bus_appraisals", {})
    if country == "netherlands" and "j3_carbon" in stats:
        result = build_economic_stats(
            "j3_carbon", None, place, country=country,
            scheme=studies.get((region, urban_rural, mode, "ps1")),
        )
        stats["j3_carbon"].update(result)
        charts["j3_carbon"], narratives["j3_carbon"] = _carbon_exhibit(
            result, region, urban_rural, mode, place, studies, region_names or {}, titles["j3_carbon"],
        )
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
