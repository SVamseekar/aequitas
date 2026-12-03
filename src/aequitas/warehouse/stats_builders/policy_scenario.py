"""Target populations and sourced appraisals for the English bus scenarios."""

import pandas as pd

from aequitas.analytics.appraisal import Scheme
from aequitas.warehouse.stats_builders.economic import build_economic_stats, scenario_fields

_ROW_BY_SECTION: dict[str, int] = {
    "ps1_freq_restoration": 0,
    "ps2_evening_extension": 1,
    "ps3_drt_rural": 2,
    "ps4_franchise": 3,
    "g5_scenario_model": 0,  # flagship scenario headlines the overview slot
}

# National Q3 (75th percentile) of elderly_pct over all 33,755 LSOAs, frozen
# at build time so per-region/urban_rural re-filters use the same threshold
# as the national scope (see figures-registry ST-037). Recomputing this
# quantile on a filtered subset would change the scope definition.
ELDERLY_PCT_Q75_THRESHOLD = 24.7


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


def _ps3_scope(elderly_df: pd.DataFrame) -> pd.DataFrame:
    """Rural LSOAs with elderly_pct above the frozen national Q3 threshold."""
    if "elderly_pct" not in elderly_df.columns:
        return elderly_df.iloc[0:0]
    is_rural = elderly_df["urban_rural"].str.contains("Rural", na=False)
    is_elderly = elderly_df["elderly_pct"] > ELDERLY_PCT_Q75_THRESHOLD
    return elderly_df[is_rural & is_elderly]


def _recompute_population_affected(
    row_index: int, elderly_df: pd.DataFrame, national_population: int,
) -> int | None:
    """Recompute population_affected for ps1-ps3 from the filtered LSOA frame.

    Args:
        row_index: 0/1/2 for ps1/ps2/ps3 (ps4 is LAD-level, returns None).
        elderly_df: Region/urban_rural-filtered lsoa_policy_synthesis rows,
            with elderly_pct merged on for ps3.
        national_population: National population_affected constant for this
            scenario (used as a fallback if the scope frame is empty/missing
            required columns).

    Returns:
        Recomputed population sum, or None for ps4 (LAD-level, unchanged).
    """
    if elderly_df.empty:
        return national_population

    if row_index == 0 and "imd_decile" in elderly_df.columns:
        return _scope_population(_ps1_scope(elderly_df))
    if row_index == 1 and "evening_isolated" in elderly_df.columns:
        return _scope_population(_ps2_scope(elderly_df))
    if row_index == 2 and {"urban_rural", "elderly_pct"}.issubset(elderly_df.columns):
        return _scope_population(_ps3_scope(elderly_df))
    if row_index == 3:
        return None

    return national_population


def _evening_scope_unavailable(row_index: int, elderly_df: pd.DataFrame) -> bool:
    return (
        row_index == 1
        and not elderly_df.empty
        and "evening_isolated" in elderly_df
        and not elderly_df["evening_isolated"].notna().any()
    )


def build_policy_scenario_stats(
    section_id: str, scenarios_df: pd.DataFrame, elderly_df: pd.DataFrame | None = None,
    *, schemes: dict[str, Scheme] | None = None, region_name: str = "England",
) -> dict:
    """Preserve target populations. Monetary figures come from the scoped appraisal."""
    schemes = schemes or {}
    if elderly_df is None:
        elderly_df = pd.DataFrame()
    if section_id == "ps5_scenario_comparison":
        rows = []
        for sid in tuple(_ROW_BY_SECTION)[:4]:
            single = build_policy_scenario_stats(sid, scenarios_df, elderly_df, schemes=schemes, region_name=region_name)
            if single:
                sc = single["scenario"]
                rows.append({"name": sc["name"], "population": sc["population_affected"],
                             "cost_m": sc["estimated_annual_cost_m"], "co2_t": sc["co2_saving_t_yr"], "bcr": sc["bcr"]})
        comparable = [r for r in rows if r["cost_m"] is not None and r["population"]]
        best = min(comparable, key=lambda r: r["cost_m"] / r["population"]) if comparable else None
        return {"scenarios": rows, "appraisal_method": "bus_scheme_v1", "lowest_cost_per_person_scenario": best and best["name"]} if rows else {}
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
        if not _evening_scope_unavailable(index, elderly_df) and pd.notna(row["population_affected"]):
            national = int(row["population_affected"])
            pop = _recompute_population_affected(index, elderly_df, national)
            sc["population_affected"] = national if pop is None else pop
    result = build_economic_stats(section_id, None, region_name, scheme=scheme)
    sc.update(scenario_fields(result))
    return {"scenario": sc, "appraisal": result}
