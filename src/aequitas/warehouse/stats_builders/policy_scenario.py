"""Target populations and sourced appraisals for the English bus scenarios."""

import pandas as pd

from aequitas.analytics.appraisal import SCENARIOS, Parameter, Scheme, parameters
from aequitas.analytics.england_schemes import (
    FREQUENCY_SOURCE_TITLE,
    cost_benchmarks,
    franchise_population,
    rural_elderly_scope,
)
from aequitas.warehouse.stats_builders.economic import build_economic_stats, scenario_fields

_ROW_BY_SECTION: dict[str, int] = {
    "ps1_freq_restoration": 0,
    "ps2_evening_extension": 1,
    "ps3_drt_rural": 2,
    "ps4_franchise": 3,
    "g5_scenario_model": 0,  # flagship scenario headlines the overview slot
}

def _scope_population(scope_df: pd.DataFrame) -> int:
    """Sum `population` over a scope-filtered LSOA frame (0 if empty/missing)."""
    if scope_df.empty or "population" not in scope_df.columns:
        return 0
    return int(scope_df["population"].sum())


def _ps1_scope(elderly_df: pd.DataFrame) -> pd.DataFrame:
    """Bottom (most-deprived) IMD decile — imd_decile == 1."""
    return elderly_df[elderly_df["imd_decile"] == 1]


def _ps2_scope(elderly_df: pd.DataFrame) -> pd.DataFrame:
    """Evening-isolated LSOAs."""
    return elderly_df[elderly_df["evening_isolated"].astype("boolean")]


def _recompute_population_affected(
    row_index: int, elderly_df: pd.DataFrame, national_population: int,
) -> int:
    """Recompute population for ps1–ps3 from the filtered LSOA frame."""
    if elderly_df.empty:
        return national_population

    if row_index == 0 and "imd_decile" in elderly_df.columns:
        return _scope_population(_ps1_scope(elderly_df))
    if row_index == 1 and "evening_isolated" in elderly_df.columns:
        return _scope_population(_ps2_scope(elderly_df))
    if row_index == 2 and {"urban_rural", "elderly_pct"}.issubset(elderly_df.columns):
        return _scope_population(rural_elderly_scope(elderly_df))
    return national_population


def _evening_scope_unavailable(row_index: int, elderly_df: pd.DataFrame) -> bool:
    return (
        row_index == 1
        and not elderly_df.empty
        and "evening_isolated" in elderly_df
        and not elderly_df["evening_isolated"].notna().any()
    )


def _franchise_population(
    areas: pd.DataFrame, readiness: pd.DataFrame | None, scheme: Scheme | None,
) -> int | None:
    if readiness is not None:
        return franchise_population(areas, readiness)
    # Precompute supplies a filter-keyed scheme from the readiness/LSOA join.
    lad_key = next((key for key in ("lad_cd", "lad") if key in areas), None)
    if lad_key is None or areas[lad_key].isna().any() or scheme is None:
        return None
    annual = scheme.forecasts.get(scheme.opening_year, scheme.annual)
    if annual is None or annual.target_population is None:
        return None
    return int(annual.target_population)


def _estimate(benchmark: Parameter, amount: float, label: str, period: str, scaling: str) -> dict:
    return {
        "amount": amount, "label": label, "period": period, "scaling": scaling,
        "price_base": benchmark.price_base, "source": benchmark.model_dump(),
    }


def _cost_estimates(section_id: str, scheme: Scheme | None, population: int | None) -> list[dict]:
    profile = parameters("england")
    if section_id == "ps3_drt_rural" and scheme is not None:
        annual = scheme.forecasts.get(scheme.opening_year, scheme.annual)
        if annual is not None and annual.baseline_passengers is not None:
            return [
                _estimate(profile[key], profile[key].value * annual.baseline_passengers, label, "year",
                          f"full baseline volume of {annual.baseline_passengers:,.0f} bus journeys × published unit cost")
                for key, label in (
                    ("drt_yorbus_net_cost", "Full-volume DRT net cost benchmark (YorBus)"),
                    ("drt_cb6_gross_cost", "Full-volume DRT gross cost benchmark (CB6)"),
                )
            ]
    if section_id == "ps4_franchise" and population is not None:
        denominators = profile["franchise_benchmark_population"].value
        return [
            _estimate(profile[key], profile[key].value * population / denominators[area], label, period,
                      f"a per-resident rate based on {population:,} scoped residents and {denominators[area]:,} "
                      f"benchmark-area residents in [ONS Census 2021 TS001]({profile['franchise_benchmark_population'].url})")
            for key, area, label, period in (
                ("franchise_gmca_admin_cost", "gmca", "Franchising administration estimate (GMCA)", "year"),
                ("franchise_lcrca_transition_cost", "lcrca", "Franchising transition estimate (LCRCA)", "3 years"),
            )
        ]
    return []


def _add_cost_evidence(section_id: str, result: dict, scheme: Scheme | None, population: int | None) -> None:
    scenario = SCENARIOS.get(section_id)
    if scenario is None:
        return
    benchmarks = cost_benchmarks(scenario)
    if not benchmarks:
        return
    result["cost_benchmarks"] = [item.model_dump() for item in benchmarks]
    estimates = _cost_estimates(section_id, scheme, population)
    if estimates:
        result["benchmark_cost_estimates"] = estimates
        if scenario == "ps3" and scheme is not None:
            annual = scheme.forecasts.get(scheme.opening_year, scheme.annual)
            result["baseline_passenger_journeys"] = annual.baseline_passengers
        for estimate in estimates:
            source = estimate["source"]
            result["qualifications"].append(
                f"{estimate['label']} £{estimate['amount']:,.0f} per {estimate['period']} "
                f"({estimate['price_base']} prices) using {estimate['scaling']} "
                f"from [{source['source_title']}]({source['url']})"
            )
    for item in benchmarks:
        value = item.value["outside_london"] if scenario == "ps2" else item.value
        label = "outside London, " if scenario == "ps2" else ""
        result["qualifications"].append(
            f"Published benchmark of {value:,.2f} {item.unit} ({label}{item.price_base}) "
            f"[{item.source_title}]({item.url}), {item.table_page}"
        )
    if result["operating_cost"] is None and scenario in {"ps3", "ps4"}:
        reason = {
            "ps3": "Scoped DRT cost needs a demand forecast for verified uncovered or low-frequency areas and local procurement costs.",
            "ps4": "Full operating cost needs the scoped contract and network change. Fleet cost needs the number of zero-emission buses.",
        }[scenario]
        if scenario == "ps3" and not estimates:
            reason += " The full-volume benchmark needs scoped annual baseline bus journeys."
        result["unavailable"]["operating_cost"] = reason
        result["qualifications"].append(reason.rstrip("."))


def build_policy_scenario_stats(
    section_id: str, scenarios_df: pd.DataFrame, elderly_df: pd.DataFrame | None = None,
    *, schemes: dict[str, Scheme] | None = None, region_name: str = "England",
    readiness_df: pd.DataFrame | None = None,
) -> dict:
    """Preserve target populations. Monetary figures come from the scoped appraisal."""
    schemes = schemes or {}
    if elderly_df is None:
        elderly_df = pd.DataFrame()
    if section_id == "ps5_scenario_comparison":
        rows = []
        for sid in tuple(_ROW_BY_SECTION)[:4]:
            single = build_policy_scenario_stats(
                sid, scenarios_df, elderly_df, schemes=schemes, region_name=region_name,
                readiness_df=readiness_df,
            )
            if single:
                sc = single["scenario"]
                rows.append({"name": sc["name"], "population": sc["population_affected"],
                             "cost_m": sc["estimated_annual_cost_m"], "co2_t": sc["co2_saving_t_yr"],
                             "bcr": sc["bcr"], "price_year": single["appraisal"]["price_year"],
                             "unavailable": single["appraisal"]["unavailable"],
                             "frequency_screening": single["appraisal"].get("frequency_screening", False),
                             "cost_benchmarks": single["appraisal"].get("cost_benchmarks", []),
                             "benchmark_cost_estimates": single["appraisal"].get("benchmark_cost_estimates", [])})
        comparable = [
            r for r in rows
            if r["cost_m"] is not None and r["population"] and not r["frequency_screening"]
        ]
        same_price_base = len({r["price_year"] for r in comparable}) == 1
        best = None
        if len(comparable) >= 2 and same_price_base:
            best = min(comparable, key=lambda r: r["cost_m"] / r["population"])
        if not rows:
            return {}
        return {
            "scenarios": rows, "appraisal_method": "bus_scheme_v1",
            "lowest_cost_per_person_scenario": best and best["name"],
            "lowest_cost_per_person_reason": None if best else (
                "Needs two costs covering the full intervention populations in the same price base."
            ),
        }
    index = _ROW_BY_SECTION.get(section_id)
    if index is None:
        return {}
    scheme = schemes.get(f"ps{index + 1}")
    if index >= len(scenarios_df) and scheme is None:
        return {}
    sc = {"name": section_id, "scope": region_name, "population_affected": None}
    if index < len(scenarios_df):
        row = scenarios_df.iloc[index]
        sc.update(name=str(row["name"]), scope=str(row["scope"]))
        if (
            index != 3
            and not _evening_scope_unavailable(index, elderly_df)
            and pd.notna(row["population_affected"])
        ):
            national = int(row["population_affected"])
            sc["population_affected"] = _recompute_population_affected(index, elderly_df, national)
    if index in {0, 1} and scheme is not None and scheme.source_title == FREQUENCY_SOURCE_TITLE:
        annual = scheme.forecasts.get(scheme.opening_year, scheme.annual)
        if annual is not None and annual.target_population is not None:
            sc["population_affected"] = int(annual.target_population)
        if index == 1 and annual is not None and annual.frequency_before is not None:
            sc["name"] = "Evening frequency improvement — observed evening service"
            sc["scope"] = "Evening-isolated LSOAs on the BODS reference weekday"
    if index == 3:
        sc["population_affected"] = _franchise_population(elderly_df, readiness_df, scheme)
    if index == 2 and scheme is not None:
        # BUS04 fixed-route rates do not represent DRT procurement.
        scheme = scheme.model_copy(update={"england_cost_area": None})
    result = build_economic_stats(section_id, None, region_name, scheme=scheme)
    _add_cost_evidence(section_id, result, scheme, sc["population_affected"])
    sc.update(scenario_fields(result))
    return {"scenario": sc, "appraisal": result}
