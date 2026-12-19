"""Prepare opening-year England screening schemes for the existing warehouse loader."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
import yaml

from aequitas.analytics.appraisal import (
    PRICE_YEAR,
    AnnualInputs,
    Parameter,
    Scenario,
    Scheme,
    SchemeKey,
    parameters,
)
from aequitas.analytics.reach import ITL1_NAMES
from aequitas.core.config import PipelineConfig

_BODS_URL = "https://www.gov.uk/guidance/find-and-use-bus-open-data"
_BUS_STATS_URL = "https://www.gov.uk/government/statistical-data-sets/bus-statistics-data-tables"
_READINESS_URL = "https://www.gov.uk/government/publications/setting-up-a-bus-franchising-scheme"
ELDERLY_PCT_Q75_THRESHOLD = 24.7  # Frozen national threshold (ST-037).
_BENCHMARKS = {
    "ps2": ("cost_per_journey",),
    "ps3": ("drt_yorbus_net_cost", "drt_cb6_gross_cost"),
    "ps4": (
        "franchise_gmca_admin_cost",
        "franchise_lcrca_zev_cost",
        "franchise_lcrca_transition_cost",
    ),
}
AreaType = Literal["all", "urban", "rural"]


def cost_benchmarks(scenario: Scenario) -> tuple[Parameter, ...]:
    """Published comparisons in their original price bases and cost accounts."""
    profile = parameters("england")
    return tuple(profile[key] for key in _BENCHMARKS.get(scenario, ()))


def _numeric(frame: pd.DataFrame, field: str) -> pd.Series:
    if field not in frame:
        return pd.Series(np.nan, index=frame.index, dtype=float)
    values = pd.to_numeric(frame[field], errors="coerce").astype(float)
    return values.where(np.isfinite(values) & (values >= 0))


def boardings_per_vehicle_km(boardings: pd.DataFrame, mileage: pd.DataFrame) -> pd.Series:
    """Use the latest common financial year and exactly matching DfT geographies."""
    keys = ["authority_cd", "year_ending_march"]
    observations = []
    for frame, field in ((boardings, "passenger_journeys"), (mileage, "vehicle_km")):
        clean = frame[[*keys, field]].dropna(subset=keys).copy()
        clean["year_ending_march"] = pd.to_numeric(clean["year_ending_march"], errors="raise").astype(int)
        if clean.duplicated(keys).any():
            raise ValueError(f"{field} must have one row per authority and year")
        clean[field] = _numeric(clean, field)
        observations.append(clean)
    years = set(observations[0]["year_ending_march"]) & set(observations[1]["year_ending_march"])
    if not years:
        raise ValueError("BUS01 and BUS02 must share a financial year")
    year = max(years)
    annual = observations[0].merge(observations[1], on=keys, validate="one_to_one")
    annual = annual.loc[annual["year_ending_march"].eq(year)].set_index("authority_cd")
    rates = annual["passenger_journeys"] / annual["vehicle_km"].where(annual["vehicle_km"] > 0)
    return rates.rename(year)


def _allocate_boardings(frame: pd.DataFrame, rates: pd.Series) -> None:
    """Allocate authority boardings to the measured timetable kilometres of each LSOA."""
    authority = frame.get("bus_authority_cd", frame.get("lad_cd"))
    if authority is None:
        return
    for prefix in ("", "evening_"):
        field = f"{prefix}annual_passenger_journeys"
        observed = _numeric(frame, field)
        km = _numeric(frame, f"{prefix}annual_vehicle_km")
        estimated = km.mul(authority.map(rates)).where(km.ne(0), 0.0)
        frame[field] = observed.fillna(estimated)
        frame[f"_{prefix}allocated_boardings"] = observed.isna() & estimated.notna()


def rural_elderly_scope(areas: pd.DataFrame) -> pd.DataFrame:
    """Rural LSOAs above the frozen national older-population threshold."""
    if "elderly_pct" not in areas:
        return areas.iloc[0:0]
    rural = areas["urban_rural"].str.contains("Rural", na=False)
    return areas.loc[rural & (_numeric(areas, "elderly_pct") > ELDERLY_PCT_Q75_THRESHOLD)]


def _total(values: pd.Series) -> float | None:
    return float(values.sum()) if not values.empty and values.notna().all() else None


def franchise_population(areas: pd.DataFrame, readiness: pd.DataFrame) -> int | None:
    """Sum scoped LSOA population in the five highest-ranked LADs nationally."""
    area_key = next((key for key in ("lad_cd", "lad") if key in areas), None)
    readiness_key = next((key for key in ("lad_cd", "lad") if key in readiness), None)
    if area_key is None or readiness_key is None or "population" not in areas:
        return None
    if areas[area_key].isna().any():
        return None
    ranked = pd.DataFrame({
        "lad": readiness[readiness_key],
        "score": _numeric(readiness, "franchising_readiness"),
    }).dropna().sort_values(["score", "lad"], ascending=[False, True])
    if ranked.empty:
        return None
    top = ranked.drop_duplicates("lad").head(5)["lad"]
    population = _numeric(areas.loc[areas[area_key].isin(top)], "population")
    return None if population.isna().any() else int(population.sum())


def _frequency_inputs(
    scope: pd.DataFrame, reference: pd.DataFrame, scenario: Scenario, rate_year: int | None,
) -> tuple[AnnualInputs, str, Literal["outside_london"] | None]:
    prefix = "evening_" if scenario == "ps2" else ""
    metric = f"{prefix}median_headway_min"
    baseline = _numeric(scope, metric).where(lambda values: values > 0).dropna()
    national = _numeric(reference, metric).where(lambda values: values > 0).dropna()
    if baseline.empty or national.empty:
        period = "evening" if scenario == "ps2" else "weekday"
        return AnnualInputs(), f"No observed {period} headway for this scope and national benchmark", None

    # Use a representative headway for the measured cohort below the national
    # frequency benchmark. Faster areas do not offset slower areas.
    benchmark = float(national.median())
    slow = baseline[baseline > benchmark]
    if not slow.empty:
        baseline = slow
    before = float(baseline.median())
    after = min(before, benchmark)
    cohort = scope.loc[baseline.index]
    profile = parameters("england")
    cap = profile["headway_wait_cap"].value
    wait_delta = min(before / 2, cap) - min(after / 2, cap)
    uplift = before / after - 1

    journeys = _numeric(cohort, f"{prefix}annual_passenger_journeys")
    vehicle_km = _numeric(cohort, f"{prefix}annual_vehicle_km")
    passengers, km = _total(journeys), _total(vehicle_km)
    regions = cohort["region"]
    cost_area = "outside_london" if regions.notna().all() and regions.ne("London").all() else None
    diversion = profile["car_diversion_share"].value
    lengths = _numeric(cohort, f"{prefix}observed_trip_km").where(lambda values: values > 0)
    method = f"{metric}: modelled cohort median {before:g} min, national median {benchmark:g} min"
    if passengers is None:
        method += ". Scoped passenger baseline unavailable"
    elif cohort.get(f"_{prefix}allocated_boardings", pd.Series(dtype=bool)).any():
        method += f". BODS annual service km × [DfT BUS01/BUS02_km]({_BUS_STATS_URL}) boarding rates (March {rate_year})"
    tonnes = None
    trip_km, car_km = None, None
    if passengers is not None:
        positive = journeys > 0
        active_lengths = lengths[positive]
        if active_lengths.isna().any():
            nts = profile["nts_local_bus_trip_km"]
            active_lengths = active_lengths.fillna(nts.value)
            method += f". Missing trip distances use [{nts.source_title}]({nts.url}), {nts.table_page}"
        baseline_pkm = float(journeys[positive].mul(active_lengths).sum())
        trip_km = baseline_pkm / passengers if passengers > 0 else None
        elasticity = profile["elasticity"].value["1"]["central"]
        bus_pkm = baseline_pkm * uplift * elasticity
        car_km = diversion * bus_pkm
        tonnes = (
            car_km * profile["diesel_car_factor"].value - bus_pkm * profile["bus_factor"].value
        ) / 1000

    return AnnualInputs(
        baseline_passengers=passengers,
        frequency_before=60 / before,
        frequency_after=60 / after,
        service_km_before=km,
        service_km_after=None if km is None else km * (1 + uplift),
        frequency_scales_service_km=True,  # Same route, operating days and span.
        time_saved_hours=wait_delta * profile["wait_weight"].value["central"] / 60,
        bus_trip_km=trip_km,
        displaced_car_trip_km=trip_km,
        displaced_car_share=diversion,
        removed_car_km=car_km,
        net_tonnes_saved=tonnes,
    ), method, cost_area


def build_england_schemes(
    areas: pd.DataFrame,
    service_quality: pd.DataFrame,
    readiness: pd.DataFrame | None = None,
    *,
    opening_year: int,
    boarding_rates: pd.Series | None = None,
) -> dict[SchemeKey, Scheme]:
    """Build filter-keyed opening-year scheme inputs.

    Supplementary observations may be supplied on the LSOA frame in the
    documented annual passenger, vehicle-km and trip-distance columns.
    The timetable measures departures and headways.
    """
    quality = service_quality.rename(columns={"LSOA21CD": "lsoa_cd"})
    fields = ["median_headway_min", "evening_median_headway_min", "evening_isolated"]
    fields = [name for name in fields if name in quality]
    frame = areas.reset_index(drop=True)
    if fields:
        frame = frame.drop(columns=fields, errors="ignore").merge(
            quality[["lsoa_cd", *fields]], on="lsoa_cd", how="left", validate="one_to_one",
        )
    if readiness is None:
        readiness = pd.DataFrame()
    if boarding_rates is not None:
        _allocate_boardings(frame, boarding_rates)
    rate_year = None if boarding_rates is None else boarding_rates.name

    results: dict[SchemeKey, Scheme] = {}
    for area_type in ("all", "urban", "rural"):
        reference = frame if area_type == "all" else frame.loc[
            frame["urban_rural"].str.lower().str.startswith(area_type, na=False)
        ]
        for region, name in {"all": "England", **ITL1_NAMES}.items():
            scoped = reference if region == "all" else reference.loc[reference["region"] == name]
            if scoped.empty:
                continue
            _add_scope_schemes(
                results, scoped, reference, readiness, region, area_type, opening_year, rate_year,
            )
    return results


def _add_scope_schemes(
    results: dict[SchemeKey, Scheme], scoped: pd.DataFrame, reference: pd.DataFrame,
    readiness: pd.DataFrame, region: str, area_type: AreaType, opening_year: int,
    rate_year: int | None,
) -> None:
    common = {
        "country": "england", "region": region, "urban_rural": area_type,
        "opening_year": opening_year, "price_year": PRICE_YEAR["england"],
    }
    deprived = scoped["imd_decile"].eq(1)
    evening = scoped.get("evening_isolated", pd.Series(False, index=scoped.index))
    selections: dict[Scenario, pd.Series] = {"ps1": deprived, "ps2": evening.astype("boolean")}
    for scenario, selected in selections.items():
        target = scoped.loc[selected]
        annual, method, cost_area = _frequency_inputs(target, reference, scenario, rate_year)
        results[region, area_type, "bus", scenario] = Scheme(
            **common, scenario=scenario, england_cost_area=cost_area,
            forecasts={opening_year: annual},
            source_title="BODS timetable headways and Aequitas LSOA service quality",
            url=_BODS_URL,
            table_page=f"lsoa_service_quality, {method}. TAG M3.2 capped opening-year wait model",
        )

    drt = rural_elderly_scope(scoped)
    if not drt.empty:
        journeys = _total(_numeric(drt, "annual_passenger_journeys"))
        uses_dft = journeys is not None and drt.get("_allocated_boardings", pd.Series(dtype=bool)).any()
        evidence = "Supplemental scoped boarding observations"
        if journeys is None:
            evidence = "Scoped annual bus journeys unavailable"
        elif uses_dft:
            evidence = f"BUS01/BUS02_km (March {rate_year}) and BODS annual scheduled km"
        results[region, area_type, "bus", "ps3"] = Scheme(
            **common, scenario="ps3",
            forecasts={opening_year: AnnualInputs(baseline_passengers=journeys)},
            source_title="BODS and DfT bus statistics" if uses_dft else "Scoped local bus activity",
            url=_BUS_STATS_URL if uses_dft else _BODS_URL,
            table_page=f"Rural LSOAs above {ELDERLY_PCT_Q75_THRESHOLD}% older residents. {evidence}",
        )

    population = franchise_population(scoped, readiness)
    if population is not None:
        results[region, area_type, "bus", "ps4"] = Scheme(
            **common, scenario="ps4",
            forecasts={opening_year: AnnualInputs(target_population=population)},
            source_title="Aequitas franchising readiness and LSOA population",
            url=_READINESS_URL,
            table_page="lta_franchising_readiness national top five joined to LSOA population",
        )


def _read_source(cfg: PipelineConfig, filename: str) -> pd.DataFrame:
    for directory in (cfg.processed_dir, cfg.audit_dir):
        path = directory / filename
        if path.is_file():
            return pd.read_parquet(path)
    return pd.DataFrame()


def main() -> None:
    """Emit YAML for load_schemes without writing to the warehouse or data directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opening-year", type=int, required=True)
    parser.add_argument("--audit-dir", type=Path)
    parser.add_argument("--processed-dir", type=Path)
    parser.add_argument("--bus01", type=Path, help="Normalized BUS01 passenger journeys CSV")
    parser.add_argument("--bus02-km", type=Path, help="Normalized BUS02_km vehicle kilometres CSV")
    parser.add_argument("--scheduled-km", type=Path, help="BODS annual scheduled kilometres by LSOA (parquet)")
    options = parser.parse_args()
    if (options.bus01 is None) != (options.bus02_km is None):
        parser.error("--bus01 and --bus02-km must be supplied together")
    cfg = PipelineConfig()
    if options.audit_dir is not None:
        cfg.audit_dir = options.audit_dir
    if options.processed_dir is not None:
        cfg.processed_dir = options.processed_dir
    areas = _read_source(cfg, "lsoa_policy_synthesis.parquet")
    if areas.empty:
        parser.error("lsoa_policy_synthesis.parquet is missing or empty")
    if "elderly_pct" not in areas:
        demographics = _read_source(cfg, "master_lsoa_table.parquet")
        if {"lsoa_cd", "elderly_pct"}.issubset(demographics):
            areas = areas.merge(demographics[["lsoa_cd", "elderly_pct"]], on="lsoa_cd",
                                how="left", validate="one_to_one")
    if options.scheduled_km is not None:
        mileage = pd.read_parquet(options.scheduled_km)
        fields = ["bus_authority_cd", "annual_vehicle_km", "evening_annual_vehicle_km",
                  "observed_trip_km", "evening_observed_trip_km"]
        supplied = [field for field in fields if field in mileage]
        areas = areas.drop(columns=supplied, errors="ignore").merge(
            mileage[["lsoa_cd", *supplied]], on="lsoa_cd", how="left", validate="one_to_one",
        )
    rates = None
    if options.bus01 is not None:
        rates = boardings_per_vehicle_km(pd.read_csv(options.bus01), pd.read_csv(options.bus02_km))
    readiness_path = cfg.audit_dir / "lta_franchising_readiness.parquet"
    schemes = build_england_schemes(
        areas, _read_source(cfg, "lsoa_service_quality.parquet"),
        pd.read_parquet(readiness_path) if readiness_path.is_file() else None,
        opening_year=options.opening_year, boarding_rates=rates,
    )
    print(yaml.safe_dump([scheme.model_dump(exclude_none=True) for scheme in schemes.values()]))


if __name__ == "__main__":
    main()
