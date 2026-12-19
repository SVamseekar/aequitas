"""Prepare opening-year England screening schemes for the existing warehouse loader."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Literal
from xml.etree import ElementTree
from zipfile import ZipFile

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
    _rebase,
    parameters,
)
from aequitas.analytics.reach import ITL1_NAMES
from aequitas.core.config import PipelineConfig

_BODS_URL = "https://www.gov.uk/guidance/find-and-use-bus-open-data"
_BUS_STATS_URL = "https://www.gov.uk/government/statistical-data-sets/bus-statistics-data-tables"
FREQUENCY_SOURCE_TITLE = "BODS timetable headways and Aequitas LSOA service quality"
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
_HEADWAYS = ("median_headway_min", "evening_median_headway_min", "evening_isolated")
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


# DfT BUS01e / BUS02d_km reporting geography, with ONS April 2025 LAD
# and county codes. Pair each composite LTA with its constituent districts
# or counties. Greater Lincolnshire crosses two statistical regions.
_COUNTY_DISTRICTS = {
    3: (range(8, 13),), 7: (range(32, 40),), 8: (range(40, 48),),
    11: (range(61, 66),), 12: (range(66, 78),), 13: (range(78, 84),),
    14: (range(84, 95),), 15: (range(95, 104), range(240, 244)),
    16: (range(104, 117),), 17: (range(117, 129),), 18: (range(129, 136),),
    19: (range(136, 143),), 20: (range(143, 150),), 24: (range(170, 177),),
    25: (range(177, 182),), 28: (range(192, 200),),
    29: (range(200, 207), range(244, 246)), 30: (range(207, 218),),
    31: (range(218, 223),), 32: (range(223, 230),), 34: (range(234, 240),),
}
_COMBINED_MEMBERS = {
    1: {"E08": range(1, 11)},
    2: {"E08": range(16, 20)},
    3: {"E08": range(32, 37)},
    4: {"E08": range(11, 16), "E06": [6]},
    6: {"E06": range(1, 6)},
    7: {"E08": range(25, 32)},
    8: {"E100": [3], "E06": [31]},
    9: {"E06": [22, 23, 25]},
    12: {"E06": [14, 65]},
    13: {"E100": [7, 24], "E06": [15, 18]},
    14: {"E08": [21, 22, 23, 24, 37], "E06": [47, 57]},
    15: {"E100": [8], "E06": [27]},
    16: {"E06": [10, 11]},
    17: {"E100": [19], "E06": [12, 13]},
    18: {"E100": [17], "E06": [8, 9]},
    19: {"E06": [7, 49, 50]},
    20: {"E06": [63, 64]},
    21: {"E100": [11, 32], "E06": [43]},
}
_ODS_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
_ODS_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"


def bus_authority_codes(lad_codes: pd.Series, reporting_codes: pd.Index) -> pd.Series:
    """Resolve a LAD to one of the workbook's non-overlapping reporting areas."""
    districts = {
        f"E07{number:06}": f"E100{county:05}"
        for county, ranges in _COUNTY_DISTRICTS.items() for group in ranges for number in group
    }
    members = {
        prefix + str(number).zfill(9 - len(prefix)): f"E470{combined:05}"
        for combined, groups in _COMBINED_MEMBERS.items() for prefix, numbers in groups.items()
        for number in numbers
    }
    codes = lad_codes.replace(districts)
    parents = codes.replace(members).mask(codes.str.startswith("E09", na=False), "E12000007")
    return codes.where(codes.isin(reporting_codes), parents.where(parents.isin(reporting_codes)))


def _dft_ods(path: Path, sheet: str, field: str) -> pd.DataFrame:
    """Read only workbook data rows and the official England total."""
    from itertools import repeat

    with ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("content.xml"))
    table = next(table for table in root.iter(f"{_ODS_TABLE}table") if table.get(f"{_ODS_TABLE}name") == sheet)
    records = []
    header = None
    for row in table.iter(f"{_ODS_TABLE}table-row"):
        cells = []
        for cell in row:
            count = int(cell.get(f"{_ODS_TABLE}number-columns-repeated", "1"))
            text = "".join(cell.itertext()).strip()
            value = cell.get(f"{_ODS_OFFICE}value", text)
            # Skip the workbook's trailing empty formatting columns.
            cells.extend(repeat(value, min(count, 32 - len(cells))))
            if len(cells) == 32:
                break
        if not cells:
            continue
        if cells[0] == "Area code":
            header = cells
            continue
        if header is None or not re.fullmatch(r"E\d{8}", cells[0]):
            continue
        if cells[0] != "E92000001" and not re.fullmatch(r"Yes(?:\s+\[note \d+\])?", cells[2]):
            continue
        if "Service type [note 3]" in header and cells[header.index("Service type [note 3]")] != "Total":
            continue
        for column, label in enumerate(header):
            if re.fullmatch(r"20\d{2}", label):
                records.append((cells[0], cells[1], int(label), cells[column].replace(",", "")))
    result = pd.DataFrame(records, columns=["authority_cd", "authority", "year_ending_march", field])
    if result.empty:
        raise ValueError(f"No England statistics found in {path.name} {sheet}")
    result[field] = pd.to_numeric(result[field], errors="coerce") * 1_000_000
    return result


def read_dft_bus_stats(directory: Path) -> pd.DataFrame:
    """Join official BUS01/BUS02 reporting areas in the latest common March year."""
    boardings = _dft_ods(directory / "bus01.ods", "BUS01e", "passenger_journeys")
    mileage = _dft_ods(directory / "bus02_km.ods", "BUS02d_km", "vehicle_km")
    rates = boardings_per_vehicle_km(boardings, mileage)
    year = rates.name
    result = boardings.loc[boardings["year_ending_march"].eq(year)].set_index("authority_cd")
    result = result.join(mileage.loc[mileage["year_ending_march"].eq(year)].set_index("authority_cd")["vehicle_km"],
                         how="outer", validate="one_to_one")
    return result.assign(boardings_per_vehicle_km=rates)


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


def validate_scheduled_km(mileage: pd.DataFrame, official: pd.DataFrame) -> pd.DataFrame:
    """Compare measured BODS supply and implied boardings with DfT totals.

    The England denominator is the published England row, not a sum of
    rounded or suppressed authority figures.
    """
    authorities = official.drop(index="E92000001")
    supply = _numeric(mileage, "annual_vehicle_km")
    by_authority = supply.groupby(mileage["bus_authority_cd"]).sum(min_count=1)
    report = authorities.join(by_authority.rename("bods_vehicle_km"))
    report["bods_boardings"] = report["bods_vehicle_km"] * report["boardings_per_vehicle_km"]
    report.loc["E92000001"] = official.loc["E92000001"]
    report.loc["E92000001", "bods_vehicle_km"] = supply.sum(min_count=1)
    report.loc["E92000001", "bods_boardings"] = report["bods_boardings"].sum(min_count=1)
    for field in ("snapshot_calendar_vehicle_km", "stop_to_stop_vehicle_km"):
        if field in mileage:
            km = _numeric(mileage, field)
            report[field] = km.groupby(mileage["bus_authority_cd"]).sum(min_count=1)
            report.loc["E92000001", field] = km.sum(min_count=1)
    report["vehicle_km_ratio"] = report["bods_vehicle_km"] / report["vehicle_km"].where(report["vehicle_km"] > 0)
    report["boardings_ratio"] = report["bods_boardings"] / report["passenger_journeys"].where(
        report["passenger_journeys"] > 0
    )
    report["vehicle_km_flag"] = report["vehicle_km_ratio"].sub(1).abs().gt(.25).astype("boolean").where(
        report["vehicle_km_ratio"].notna()
    )
    return report


def _read_mileage(path: Path) -> pd.DataFrame:
    import json

    import pyarrow.parquet as pq

    table = pq.read_table(path)
    mileage = table.to_pandas()
    note = (table.schema.metadata or {}).get(b"aequitas_bods_method")
    if note is not None:
        mileage.attrs["bods_method"] = json.loads(note)
    return mileage


def _join_mileage(areas: pd.DataFrame, mileage: pd.DataFrame) -> pd.DataFrame:
    fields = [
        "bus_authority_cd", "annual_vehicle_km", "evening_annual_vehicle_km",
        "observed_trip_km", "evening_observed_trip_km", "trip_equivalents",
        "untraced_trip_equivalents", *_HEADWAYS,
    ]
    supplied = [field for field in fields if field in mileage]
    return areas.drop(columns=supplied, errors="ignore").merge(
        mileage[["lsoa_cd", *supplied]], on="lsoa_cd", how="left", validate="one_to_one",
    )


def _allocate_boardings(frame: pd.DataFrame, rates: pd.Series, authority_km: pd.Series) -> None:
    """Calibrate demand to BUS02 using the full LTA's measured BODS spatial distribution."""
    authority = frame.get("bus_authority_cd", frame.get("lad_cd"))
    if authority is None:
        return
    all_day = _numeric(frame, "annual_vehicle_km")
    bods_total = all_day.groupby(authority).transform("sum", min_count=1)
    factor = authority.map(authority_km).where(lambda km: km > 0) / bods_total.where(bods_total > 0)
    for prefix in ("", "evening_"):
        field = f"{prefix}annual_passenger_journeys"
        observed = _numeric(frame, field)
        km = _numeric(frame, f"{prefix}annual_vehicle_km")
        estimated = km * factor * authority.map(rates)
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


def _screening_coverage(
    scope: pd.DataFrame, km_field: str, *, demand_only: bool = False,
) -> tuple[pd.DataFrame, str]:
    # The BODS artifact measures traced supply. Keep missing lengths null in
    # the source and report a result only for the explicitly traceable cohort.
    if "trip_equivalents" not in scope:
        return scope, ""
    journeys_field = km_field.replace("vehicle_km", "passenger_journeys")
    eligible = _numeric(scope, journeys_field).notna()
    if not demand_only:
        eligible |= _numeric(scope, km_field).notna()
    observed = scope.loc[eligible]
    missing = len(scope) - len(observed)
    basis = "Usable baseline demand" if demand_only else "Traceable supply or baseline demand"
    note = f" {basis} in {len(observed):,}/{len(scope):,} LSOAs."
    if missing:
        field = "annual bus journeys" if demand_only else km_field.replace("_", " ")
        note += f" {missing:,} LSOAs lack usable {field}."
    untraced = _numeric(scope, "untraced_trip_equivalents").sum()
    total = _numeric(scope, "trip_equivalents").sum()
    if total > 0:
        note += f" {untraced / total:.1%} of allocated all-day trip equivalents in this cohort lack a trace."
    return observed, note


def _is_london(cohort: pd.DataFrame) -> pd.Series:
    london = cohort["region"].eq("London").where(cohort["region"].notna()).astype("boolean")
    if "bus_authority_cd" in cohort:
        authority = cohort["bus_authority_cd"]
        london = authority.eq("E12000007").where(authority.notna(), london).astype("boolean")
    return london


def _london_operating_cost(
    km: pd.Series, london: pd.Series, uplift: float,
) -> tuple[float | None, str]:
    if km.isna().any() or london.isna().any() or not london.any():
        return None, ""
    profile = parameters("england")
    tfl = profile["london_bus_opex"]
    outside = profile["opex"]
    provider_cost = uplift * (
        km[london].sum() * tfl.value + km[~london].sum() * outside.value["outside_london"]
    )
    market_cost = float(provider_cost * profile["tax_factor"].value)
    return (
        _rebase(market_cost, outside.price_base, PRICE_YEAR["england"], {"indices": profile["indices"].value}),
        f" London kilometres use the [{tfl.source_title}]({tfl.url}) average cost benchmark."
        " Other kilometres use the BUS04 outside-London rate. Both use the TAG market-price conversion.",
    )


def frequency_wait_unavailable(departures_per_hour: float | None) -> str | None:
    """TAG's illustrative cap cannot value frequency changes on sparse services."""
    cap = parameters("england")["headway_wait_cap"].value
    if departures_per_hour is not None and 0 < departures_per_hour < 30 / cap:
        return (
            f"Baseline headway exceeds the {2 * cap:g}-minute limit of the capped wait screen. "
            "Waiting benefit needs calibrated timetable and passenger arrival evidence."
        )
    return None


def _frequency_inputs(
    scope: pd.DataFrame, reference: pd.DataFrame, scenario: Scenario, rate_year: int | None,
) -> tuple[
    AnnualInputs, str, Literal["outside_london"] | None,
    dict[Literal["commute", "business", "other"], float] | None,
]:
    prefix = "evening_" if scenario == "ps2" else ""
    metric = f"{prefix}median_headway_min"
    baseline = _numeric(scope, metric).where(lambda values: values > 0).dropna()
    national = _numeric(reference, metric).where(lambda values: values > 0).dropna()
    if baseline.empty or national.empty:
        period = "evening" if scenario == "ps2" else "weekday"
        return AnnualInputs(), f"No observed {period} headway for this scope and national benchmark.", None, None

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
    wait_reason = frequency_wait_unavailable(60 / before)
    uplift = before / after - 1

    km_field = f"{prefix}annual_vehicle_km"
    cohort, coverage = _screening_coverage(cohort, km_field)
    journeys = _numeric(cohort, f"{prefix}annual_passenger_journeys")
    vehicle_km = _numeric(cohort, km_field)
    passengers, km = _total(journeys), _total(vehicle_km)
    london = _is_london(cohort)
    cost_area = "outside_london" if london.notna().all() and not london.any() else None
    diversion = profile["car_diversion_share"].value
    lengths = _numeric(cohort, f"{prefix}observed_trip_km").where(lambda values: values > 0)
    method = f"{metric}, modelled cohort median {before:g} min and national median {benchmark:g} min.{coverage}"
    if wait_reason:
        method += f" {wait_reason}"
    if scenario == "ps2":
        method += " Frequency within observed evening service. Later-running or new service needs a service plan and demand forecast."
    local_cost, cost_method = _london_operating_cost(vehicle_km, london, uplift)
    if km is not None and uplift == 0:
        local_cost = 0.0
    method += cost_method
    if passengers is None:
        method += " Scoped passenger baseline needs traced scheduled kilometres and a matched DfT authority rate."
    elif cohort.get(f"_{prefix}allocated_boardings", pd.Series(dtype=bool)).any():
        method += (
            f" Demand uses BUS02 authority km × scoped BODS km / authority all-day BODS km, "
            f"then the [DfT BUS01/BUS02_km]({_BUS_STATS_URL}) boarding rate (March {rate_year})."
        )
    method += (
        " Operating cost and bus emissions use BODS scheduled vehicle-km. "
        "Scheduled mileage can differ from BUS02 outturn by authority."
    )
    purposes = None
    if passengers is not None and passengers > 0 and london.notna().all() and london.any():
        london_profile = profile["london_bus_purpose"]
        outside_profile = profile["outside_london_purpose"]
        share = float(journeys[london].sum()) / passengers
        purposes = {
            purpose: share * london_profile.value[purpose] + (1 - share) * weight
            for purpose, weight in outside_profile.value.items()
        }
        method += (
            f" London purpose shares use [{london_profile.source_title}]({london_profile.url}), "
            f"{london_profile.table_page}. Purpose mixes are weighted by scoped boardings."
        )
    added_vehicle_km = None if km is None else km * uplift
    occupancy = profile["car_occupancy"]
    fleet = profile["bus_fleet_factor"]
    trip_km = None
    positive = journeys > 0
    if passengers and lengths[positive].notna().all():
        trip_km = float(journeys[positive].mul(lengths[positive]).sum()) / passengers
    car_km = None
    if passengers is not None and (uplift == 0 or passengers == 0):
        car_km = 0.0
    elif trip_km is not None:
        elasticity = profile["elasticity"].value["1"]["central"]
        car_km = passengers * uplift * elasticity * diversion * trip_km / occupancy.value
    tonnes = None
    if car_km is not None and added_vehicle_km is not None:
        tonnes = (
            car_km * profile["diesel_car_factor"].value - added_vehicle_km * fleet.value
        ) / 1000
    method += (
        f" Bus emissions use added vehicle-km × the [{fleet.source_title}]({fleet.url}) fleet factor. "
        "Avoided car km uses displaced passenger trips × observed passenger trip distance "
        f"÷ [{occupancy.source_title}]({occupancy.url}) car occupancy. "
        "Physical carbon uses central opening-year demand."
    )
    if uplift > 0 and passengers and trip_km is None:
        method += " Net carbon awaits observed passenger trip distances for the measured demand."

    return AnnualInputs(
        baseline_passengers=passengers,
        local_operating_cost=local_cost,
        frequency_before=60 / before,
        frequency_after=60 / after,
        service_km_before=km,
        service_km_after=None if km is None else km * (1 + uplift),
        frequency_scales_service_km=True,  # Same route, operating days and span.
        additional_vehicle_km=added_vehicle_km,
        # Both half-headways are within the cap when the baseline clears it.
        random_arrivals=wait_reason is None,
        # The generic appraisal's passenger-km carbon fallback is unsuitable
        # without measured incremental bus vehicle-km for this screen.
        bus_trip_km=trip_km if added_vehicle_km is not None else None,
        displaced_car_trip_km=trip_km,
        displaced_car_share=diversion,
        displaced_car_occupancy=occupancy.value,
        removed_car_km=car_km,
        net_tonnes_saved=tonnes,
    ), method, cost_area, purposes


def build_england_schemes(
    areas: pd.DataFrame,
    service_quality: pd.DataFrame,
    readiness: pd.DataFrame | None = None,
    *,
    opening_year: int,
    boarding_rates: pd.Series | None = None,
    authority_vehicle_km: pd.Series | None = None,
    timetable_note: str = "",
) -> dict[SchemeKey, Scheme]:
    """Build filter-keyed opening-year scheme inputs.

    Supplementary observations may be supplied on the LSOA frame in the
    documented annual passenger, vehicle-km and trip-distance columns.
    The timetable measures departures and headways.
    """
    quality = service_quality.rename(columns={"LSOA21CD": "lsoa_cd"})
    fields = [name for name in _HEADWAYS if name in quality]
    frame = areas.reset_index(drop=True)
    if fields:
        frame = frame.drop(columns=fields, errors="ignore").merge(
            quality[["lsoa_cd", *fields]], on="lsoa_cd", how="left", validate="one_to_one",
        )
    if readiness is None:
        readiness = pd.DataFrame()
    if boarding_rates is not None and authority_vehicle_km is not None:
        _allocate_boardings(frame, boarding_rates, authority_vehicle_km)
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
                results, scoped, reference, readiness, region, area_type, opening_year, rate_year, timetable_note,
            )
    return results


def _add_scope_schemes(
    results: dict[SchemeKey, Scheme], scoped: pd.DataFrame, reference: pd.DataFrame,
    readiness: pd.DataFrame, region: str, area_type: AreaType, opening_year: int,
    rate_year: int | None, timetable_note: str,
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
        annual, method, cost_area, purposes = _frequency_inputs(target, reference, scenario, rate_year)
        if "trip_equivalents" in scoped and "population" in scoped:
            population = _numeric(target, "population")
            if not population.isna().any():
                annual = annual.model_copy(update={"target_population": float(population.sum())})
        results[region, area_type, "bus", scenario] = Scheme(
            **common, scenario=scenario, england_cost_area=cost_area, purpose_shares=purposes,
            forecasts={opening_year: annual},
            source_title=FREQUENCY_SOURCE_TITLE,
            url=_BODS_URL,
            table_page=f"{method} TAG M3.2 capped opening-year wait model. {timetable_note}",
        )

    drt = rural_elderly_scope(scoped)
    if not drt.empty:
        observed_drt, coverage = _screening_coverage(drt, "annual_vehicle_km", demand_only=True)
        journeys = _total(_numeric(observed_drt, "annual_passenger_journeys"))
        uses_dft = journeys is not None and observed_drt.get("_allocated_boardings", pd.Series(dtype=bool)).any()
        evidence = "Supplemental scoped boarding observations"
        if journeys is None:
            evidence = "Scoped annual bus journeys unavailable"
        elif uses_dft:
            evidence = f"BUS01 boardings (March {rate_year}) allocated by measured BODS mileage shares within each authority"
        results[region, area_type, "bus", "ps3"] = Scheme(
            **common, scenario="ps3",
            forecasts={opening_year: AnnualInputs(baseline_passengers=journeys)},
            source_title="BODS and DfT bus statistics" if uses_dft else "Scoped local bus activity",
            url=_BUS_STATS_URL if uses_dft else _BODS_URL,
            table_page=f"Rural LSOAs above {ELDERLY_PCT_Q75_THRESHOLD}% older residents. {evidence}.{coverage} {timetable_note}",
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
    parser.add_argument("--dft-dir", type=Path, help="Directory containing the two DfT ODS workbooks")
    parser.add_argument("--validate", action="store_true", help="Print CSV validation against the ODS workbooks")
    options = parser.parse_args()
    if (options.bus01 is None) != (options.bus02_km is None):
        parser.error("--bus01 and --bus02-km must be supplied together")
    cfg = PipelineConfig()
    if options.audit_dir is not None:
        cfg.audit_dir = options.audit_dir
    if options.processed_dir is not None:
        cfg.processed_dir = options.processed_dir
    mileage_path = options.scheduled_km or (cfg.processed_dir / "bods_vehicle_km_lsoa.parquet")
    mileage = _read_mileage(mileage_path) if mileage_path.is_file() or options.scheduled_km else pd.DataFrame()
    dft_dir = options.dft_dir or (cfg.raw_dir / "dft_bus_stats")
    official = None
    if options.dft_dir or all((dft_dir / name).is_file() for name in ("bus01.ods", "bus02_km.ods")):
        official = read_dft_bus_stats(dft_dir)
    if options.validate:
        if official is None or mileage.empty:
            parser.error("Validation needs the BODS mileage parquet and the DfT ODS workbooks")
        print(validate_scheduled_km(mileage, official).to_csv(), end="")
        return

    areas = _read_source(cfg, "lsoa_policy_synthesis.parquet")
    if areas.empty:
        parser.error("lsoa_policy_synthesis.parquet is missing or empty")
    if "elderly_pct" not in areas:
        demographics = _read_source(cfg, "master_lsoa_table.parquet")
        if {"lsoa_cd", "elderly_pct"}.issubset(demographics):
            areas = areas.merge(demographics[["lsoa_cd", "elderly_pct"]], on="lsoa_cd",
                                how="left", validate="one_to_one")
    quality = _read_source(cfg, "lsoa_service_quality.parquet")
    if not mileage.empty:
        areas = _join_mileage(areas, mileage)
        quality = quality.drop(columns=[field for field in _HEADWAYS if field in mileage], errors="ignore")
    rates = vehicle_km = None
    if options.bus01 is not None:
        mileage_stats = pd.read_csv(options.bus02_km)
        rates = boardings_per_vehicle_km(pd.read_csv(options.bus01), mileage_stats)
        mileage_stats = mileage_stats.loc[
            pd.to_numeric(mileage_stats["year_ending_march"]).eq(rates.name) & mileage_stats["authority_cd"].notna()
        ].set_index("authority_cd")
        vehicle_km = _numeric(mileage_stats, "vehicle_km")
    elif official is not None:
        rates = official.drop(index="E92000001")["boardings_per_vehicle_km"].rename(
            int(official.loc["E92000001", "year_ending_march"])
        )
        vehicle_km = _numeric(official.drop(index="E92000001"), "vehicle_km")
    if rates is not None and "bus_authority_cd" not in areas:
        areas["bus_authority_cd"] = bus_authority_codes(areas["lad_cd"], rates.index)
    method = mileage.attrs.get("bods_method")
    timetable_note = ""
    if method is not None:
        week = method.get("representative_week_start")
        annualisation = (
            f"Sample week starting {week}. {method['annualisation']}" if week else
            "Mileage covers the dates present in the archived calendar. Calendar and geometry coverage vary."
        )
        timetable_note = (
            f"{annualisation} Estimate period {method['period_start']} to {method['period_end_exclusive']} "
            f"(exclusive). Reference weekday {method['reference_weekday']}. "
            "Mileage uses available shapes, TfL geometry or flagged straight-line stop sequences. "
            "Evening demand uses evening BODS km and the full-day LTA denominator and boarding rate."
        )
    readiness_path = cfg.audit_dir / "lta_franchising_readiness.parquet"
    schemes = build_england_schemes(
        areas, quality,
        pd.read_parquet(readiness_path) if readiness_path.is_file() else None,
        opening_year=options.opening_year, boarding_rates=rates, authority_vehicle_km=vehicle_km,
        timetable_note=timetable_note,
    )
    print(yaml.safe_dump([scheme.model_dump(exclude_none=True) for scheme in schemes.values()]))


if __name__ == "__main__":
    main()
