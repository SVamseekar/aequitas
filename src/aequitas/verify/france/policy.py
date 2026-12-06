"""A-POLICY verification of the France governance, appraisal and scenario sections.

Sections: a7_investment_gap (money), g5_scenario_model, j1_economic_value,
j2_bcr, j3_carbon, bsa1_franchising_readiness, bsa3_tier_distribution and
ps1..ps5.

Inputs, all read here with this module's own code:

* ``france.yaml`` parameter values, read as YAML data. The appraisal code is
  not imported or called.
* Exact-scope appraisal inputs: ``appraisal_input`` rows of
  ``data/processed/france/schemes.parquet`` and the optional reviewed list
  ``data/processed/france/bus_appraisals.yaml``. Each record holds scheme
  quantities (passengers, service, distances, cited costs) in JSON. The same
  Parquet supplies A7 screen vehicle-km and published scenario fallback inputs.
* The ADEME Base Carbone snapshot under ``data/raw/france/ademe``, checked
  against the SHA-256 in its ``latest.json`` receipt.
* The Cerema Base nationale des AOM (``RT_2026_AOM`` and
  ``RT_2026_composition_communale`` sheets of ``base-rt-2026.ods``).
* A-AREA's ``area_service`` table (population, F-EDI decile, weekday and
  evening calls, 400 m cover) and A-CORR's ``corr_census`` elderly cells.
  Plugins run in module-name order, so both exist before this module runs.

The appraisal is a closed-form re-derivation of the French guidance cited in
``france.yaml``: rule-of-half time benefit with the IGEDD value of time grown
with GDP per head, TRL593 vehicle-km elasticities, Cerema operating-cost
bounds as a low/high range (no central estimate), present values at the France
Stratégie discount rate, the MCPF on net public expenditure, a BCR over net
public expenditure, and INSEE CPI rebasing to the common price year.

A null money value always carries a reason in the sibling ``unavailable``
object (gap H6), on the reference side as well as the published side.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any, SupportsFloat, SupportsIndex, cast
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import duckdb
import numpy as np
import pandas as pd
import yaml

from aequitas.verify.france.area import REGIONS, SUMMATION_DRIFT, _half, _input
from aequitas.verify.registry import FRANCE_SCOPES, CompareKind, Scope, SectionMetric

if TYPE_CHECKING:
    from aequitas.verify.compare import JSONValue
    from aequitas.verify.second import SecondEvidence

REQUIRES = ("area", "correlations")

A7 = "a7_investment_gap"
G5 = "g5_scenario_model"
J1 = "j1_economic_value"
J2 = "j2_bcr"
J3 = "j3_carbon"
BSA1 = "bsa1_franchising_readiness"
BSA3 = "bsa3_tier_distribution"
PS5 = "ps5_scenario_comparison"
SCENARIO_SECTIONS = {
    "ps1": "ps1_freq_restoration",
    "ps2": "ps2_evening_extension",
    "ps3": "ps3_drt_rural",
    "ps4": "ps4_franchise",
}
CASES = ("low", "central", "high")
RANGE = ("low", "high")
PARAMETERS = Path("src/aequitas/analytics/appraisal_parameters/france.yaml")
SCHEMES = Path("data/processed/france/schemes.parquet")
REVIEWED = Path("data/processed/france/bus_appraisals.yaml")
AOM_FILE = Path("data/raw/france/cerema_aom_2026/base-rt-2026.ods")
ADEME_FOLDER = Path("data/raw/france/ademe")
# ADEME Base Carbone element IDs, both in kgCO2e per passenger-km.
ADEME_BUS_ID = "43739"
ADEME_CAR_ID = "43807"
ADEME_UNIT = "kgCO2e/passager.km"
# France Stratégie publishes the value of carbon for 2025 (france.yaml
# carbon.table_page, "base value 2025") and its Hotelling growth from then.
CARBON_VALUE_YEAR = 2025
AOM_SHEET = "RT_2026_AOM"
MEMBER_SHEET = "RT_2026_composition_communale"
AOM_COLUMNS = (
    "N° SIREN AOM",
    "Nom de l’AOM",
    "Code INSEE Region",
    "Forme juridique De l’AOM",
    "VM_Taux_max",
)
MEMBER_COLUMNS = ("N° INSEE", "N° SIRENAOM")
TABLE_NS = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
OFFICE_NS = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
MAX_COLUMNS = 1024
TOP_AOMS = 5

# Governance tier rule table (Cerema legal form). Rules are tried in order.
IDFM_MARKERS = ("ile de france mobilites", "idfm")
TIER_RULES = (
    (1, ("idfm", "metropole", "communaute urbaine", "ile de france mobilites")),
    (2, ("agglomeration",)),
    (3, ("communaute de communes", "commune", "region", "syndicat", "departement")),
)

# Tolerances. They are absolute and never loosened to make a run pass.
# Money is in EUR, unrounded on both sides: a cent covers float summation
# order over a 15-50 year horizon. Fields in EUR million use the same cent.
MONEY = 0.01
MONEY_M = MONEY / 1e6
RATIO = 1e-9
TRIPS = 1e-6
TONNES = 1e-9
FACTOR = 1e-9
# Production publishes population_affected rounded to a whole person.
PEOPLE = _half(0) + SUMMATION_DRIFT
# Readiness rankings are published to 2 decimal places.
RANKED = _half(2)
READINESS = 1e-9

# Annual input fields in money, rebased to the common price year.
ANNUAL_MONEY = (
    "local_operating_cost",
    "local_fare_per_trip",
    "public_operating_subsidy",
    "public_tax_loss",
    "net_other_external_benefits",
    "carbon_price",
    "carbon_tax_per_tonne",
    "later_capital_cost",
    "adjusted_congestion_noise_per_car_km",
)
SCHEME_MONEY = ("capital_cost", "residual_value", "wider_benefit")
FLOW_FIELDS = (
    "additional_trips",
    "time_benefit",
    "vot",
    "hours_saved_per_trip",
    "operating_cost",
    "fare_revenue",
    "net_tonnes_saved",
    "carbon_benefit",
    "external_benefit",
    "external_table_benefit",
)
LIFETIME_FIELDS = ("pv_benefits", "pv_costs", "npv", "bcr", "pv_net_public_expenditure")
REASONS = {
    "additional_trips": "Needs scoped passenger demand and a supported service change.",
    "time_benefit": "Needs passenger demand, a time saving and the cited value of time.",
    "vot": "Needs the IGEDD value of time in a year on or after its price base.",
    "hours_saved_per_trip": "Needs a generalised time change or a supported waiting model.",
    "operating_cost": (
        "Needs incremental vehicle-km or a cited contract cost. The Cerema "
        "standard-bus bounds have no central estimate."
    ),
    "fare_revenue": "Needs local fare receipts per journey.",
    "net_tonnes_saved": "Needs a net emissions change or displaced car and added bus activity.",
    "carbon_benefit": "Needs net emissions and the Quinet value for that year.",
    "external_benefit": "Needs the Cerema table inputs and other net external benefits.",
    "external_table_benefit": "Needs the settlement class, car-km and bus-km for the tables.",
    "pv_benefits": "A required annual benefit is missing for a year of the horizon.",
    "pv_costs": "Needs capital, residual value and complete public funding accounts.",
    "npv": "Needs complete discounted benefit and cost streams.",
    "bcr": "Needs complete benefits, costs and positive net public expenditure.",
    "pv_net_public_expenditure": "Needs a complete discounted public funding account.",
}
NO_SCHEME = "No exact-scope France appraisal input for this scenario."
NO_IRIS = "No IRIS input for this filter."
NO_RANKS = "No observed F-EDI ranks in this filter."
NO_EVENING = "No evening departure observation in this filter."
NO_ELDERLY = "No national 65+ share to set the ps3 upper-quartile threshold."
NO_AOM = "Cerema AOM table unavailable: cannot identify and exclude Île-de-France Mobilités."
NO_TPC = "No trips per capita for IRIS with positive population."
NO_A7_SCREEN = "No A7 weekday service screen for this filter."
NO_A7_DISTANCE = "Needs observed vehicle-km for the additional reference-weekday departures."

AREA_COLUMNS = (
    "mode", "iris_code", "commune", "region", "urban_rural", "population", "decile", "evening",
    "trips_per_capita", "covered",
)  # fmt: skip
LOAD_ERRORS = (
    duckdb.Error,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    BadZipFile,
    ElementTree.ParseError,
    yaml.YAMLError,
)

ALL_REGIONS = tuple(s for s in FRANCE_SCOPES if s.region == "all")
ONE_REGION = tuple(s for s in FRANCE_SCOPES if s.region != "all")
LABELS = {slug: label for _, slug, label in REGIONS}
LABEL_BY_CODE = {code: label for code, _, label in REGIONS}


def _metric(
    section: str,
    field: str,
    tolerance: float = 0,
    kind: CompareKind = "scalar",
    scopes: tuple[Scope, ...] = FRANCE_SCOPES,
) -> SectionMetric:
    return SectionMetric(
        section,
        f"$.{field}",
        f"""SELECT payload FROM policy_section_stats WHERE section_id = '{section}'
            AND mode = getvariable('verify_mode') AND region = getvariable('verify_region')
            AND urban_rural = getvariable('verify_urban_rural')""",
        tolerance,
        kind,
        scopes,
    )


# Money ranges are declared as low/high pairs, so both endpoints are checked.
SCENARIO_FIELDS = (
    ("population_affected", PEOPLE),
    ("annual_additional_trips", TRIPS),
    ("estimated_annual_cost_m", MONEY_M),
    ("annual_time_benefit", MONEY),
    ("co2_saving_t_yr", TONNES),
    ("co2_value_eur", MONEY),
    ("bcr", RATIO),
)
APPRAISAL_FIELDS = (
    ("additional_trips", TRIPS),
    ("net_tonnes_saved", TONNES),
    ("pv_benefits", MONEY),
    ("pv_costs", MONEY),
)
RANGE_FIELDS = (("operating_cost", MONEY), ("pv_costs", MONEY), ("bcr", RATIO))
J2_FIELDS = (
    ("bcr", RATIO),
    ("pv_costs", MONEY),
    ("pv_benefits", MONEY),
    ("npv", MONEY),
    ("pv_net_public_expenditure", MONEY),
    ("investment_m", MONEY_M),
)
J2_RANGE = (
    ("bcr", RATIO),
    ("pv_costs", MONEY),
    ("pv_benefits", MONEY),
    ("npv", MONEY),
    ("operating_cost", MONEY),
)
A7_COSTS = tuple(
    f"{prefix}opex_{case}_eur" for prefix in ("", "covered_") for case in RANGE
)
# A-AREA already registers target, gap_trips, mean_gap, n_below and people_gap.
A7_FIELDS = (
    ("total_annual_cost_m", MONEY_M),
    *((field, MONEY) for field in A7_COSTS),
    ("n_iris", 0),
    ("n_lsoas", 0),
    ("n_iris_scored", 0),
    ("n_iris_null_tpc", 0),
    ("pct_below", RATIO),
    ("price_year", 0),
    ("unit", 0),
    ("currency", 0),
    ("insufficient_data", 0),
)
SECTION_METRICS = (
    *(_metric(A7, field, tolerance) for field, tolerance in A7_FIELDS),
    _metric(A7, "chart_rows", SUMMATION_DRIFT, "list"),
    *(
        _metric(J1, field, tolerance)
        for field, tolerance in (
            ("annual_benefit", MONEY),
            ("additional_trips", TRIPS),
            ("vot", MONEY),
            ("hours_saved_per_trip", RATIO),
            ("pv_benefits", MONEY),
        )
    ),
    *(_metric(J1, f"sensitivity.{case}.time_benefit", MONEY) for case in RANGE),
    *(_metric(J2, field, tolerance) for field, tolerance in J2_FIELDS),
    *(
        _metric(J2, f"sensitivity.{case}.{field}", tolerance)
        for case in RANGE
        for field, tolerance in J2_RANGE
    ),
    _metric(J3, "co2_saving_tonnes", TONNES),
    _metric(J3, "co2_value_k", MONEY / 1e3),
    _metric(J3, "modal_shift_trips", TRIPS),
    _metric(J3, "carbon_price", MONEY),
    _metric(J3, "factors_g_per_pkm.bus", FACTOR),
    _metric(J3, "factors_g_per_pkm.car", FACTOR),
    *(
        metric
        for section in (G5, *SCENARIO_SECTIONS.values())
        for metric in (
            *(_metric(section, f"scenario.{f}", tol) for f, tol in SCENARIO_FIELDS),
            *(_metric(section, f"appraisal.{f}", tol) for f, tol in APPRAISAL_FIELDS),
            *(
                _metric(section, f"appraisal.sensitivity.{case}.{f}", tol)
                for case in RANGE
                for f, tol in RANGE_FIELDS
            ),
        )
    ),
    _metric(SCENARIO_SECTIONS["ps4"], "scenario.aom_ids", kind="list"),
    *(
        _metric(PS5, f"rows[{index}].{field}", tolerance)
        for index in range(len(SCENARIO_SECTIONS))
        for field, tolerance in (("id", 0), *SCENARIO_FIELDS)
    ),
    _metric(BSA1, "n_aom_scored"),
    _metric(BSA1, "national_avg", RANKED),
    *(_metric(BSA1, f"{side}.value", RANKED, scopes=ALL_REGIONS) for side in ("best", "worst")),
    *(_metric(BSA1, f"{side}.name", scopes=ALL_REGIONS) for side in ("best", "worst")),
    _metric(BSA1, "value", RANKED, scopes=ONE_REGION),
    *(
        _metric(BSA3, field)
        for field in ("n_total", "n_tier1", "n_tier2", "n_tier3", "n_unclassified")
    ),
    _metric(BSA3, "top_score", READINESS),
)


# --------------------------------------------------------------------------- helpers


def _fold(text: object) -> str:
    if text is None or (isinstance(text, float) and not isfinite(text)):
        return ""
    plain = unicodedata.normalize("NFKD", str(text))
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", plain.lower()).strip()


def _number(value: object) -> float | int | None:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, np.integer)):
        return int(value)
    number = float(cast("SupportsFloat | SupportsIndex | str | bytes | bytearray", value))
    return number if isfinite(number) else None


def _clean(value: object) -> JSONValue:
    """Convert to JSON values. A non-finite number becomes null."""
    if isinstance(value, Mapping):
        return {str(key): _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, (str, bool)) or value is None:
        return value
    return _number(value)


def _explain(record: dict[str, Any], fields: Iterable[str], reasons: Mapping[str, str]) -> None:
    """Record a reason for every null field (gap H6)."""
    unavailable = record.setdefault("unavailable", {})
    for name in fields:
        if record.get(name) is None:
            unavailable.setdefault(name, reasons.get(name) or "Unavailable.")


def _band[T](table: Mapping[str, T], index: int) -> T:
    return table[str(max(int(start) for start in table if int(start) <= index))]


def _rebase(
    value: float | None, base: int | str | None, target: int | str | None,
    indices: Mapping[str, float],
) -> float | None:
    """Convert between INSEE CPI price years. A zero stays zero in any year."""
    if value is None or value == 0 or str(base) == str(target):
        return value
    if str(base) not in indices or str(target) not in indices:
        return None
    return value * indices[str(target)] / indices[str(base)]


# --------------------------------------------------------------------------- parameters


def _parameters(path: Path) -> dict[str, Any]:
    """Parameter values and price bases from france.yaml, read as data."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"{path.name}: expected a parameter mapping")
    values = {key: entry["value"] for key, entry in document.items()}
    bases = {key: entry.get("price_base") for key, entry in document.items()}
    required = (
        "vot", "wait_weight", "gdp_growth", "vot_exponent", "period", "opex_bounds",
        "opex_mode_bounds",
        "opex_growth", "air", "noise", "capital_ob", "discount", "rural_discount", "mcpf",
        "elasticity", "indices", "price_year", "carbon", "carbon_growth", "car_factor",
        "bus_factor", "public_funds_scarcity",
    )  # fmt: skip
    if missing := [key for key in required if key not in values]:
        raise ValueError(f"{path.name}: missing parameters {', '.join(missing)}")
    values["indices"] = {str(year): float(level) for year, level in values["indices"].items()}
    values["bases"] = bases
    return values


# --------------------------------------------------------------------------- appraisal


def _common_prices(scheme: dict[str, Any], p: dict[str, Any]) -> dict[str, Any] | None:
    """Express every money input in the common price year, else None."""
    target = p["price_year"]
    year = scheme.get("price_year")
    if str(year) == str(target):
        return scheme
    indices = p["indices"]
    if str(year) not in indices or str(target) not in indices:
        return None
    factor = indices[str(target)] / indices[str(year)]

    def scale(value: float | None) -> float | None:
        return None if value is None else value * factor

    def annual(inputs: dict[str, Any] | None) -> dict[str, Any] | None:
        if inputs is None:
            return None
        return {**inputs, **{key: scale(inputs[key]) for key in ANNUAL_MONEY if key in inputs}}

    return {
        **scheme,
        "price_year": target,
        **{key: scale(scheme.get(key)) for key in SCHEME_MONEY},
        "annual": annual(scheme.get("annual")),
        "forecasts": {year: annual(inputs) for year, inputs in scheme["forecasts"].items()},
    }


def _demand(s: dict, a: dict, year: int, p: dict, case: str) -> float | None:
    before = a.get("baseline_passengers")
    if before is None:
        return None
    if a.get("intervention_passengers") is not None:
        return a["intervention_passengers"] - before
    peers = (a.get("target_population"), a.get("peer_journeys_per_person"),
             a.get("peer_uptake_share"))  # fmt: skip
    if (
        s["scenario"] in {"ps2", "ps3"}
        and a.get("frequency_before") == 0
        and before == 0
        and None not in peers
    ):
        return peers[0] * peers[1] * peers[2]
    if a.get("service_km_before") and a.get("service_km_after") is not None:
        change = a["service_km_after"] / a["service_km_before"] - 1
    elif (
        a.get("frequency_scales_service_km")
        and a.get("frequency_before")
        and a.get("frequency_after") is not None
    ):
        change = a["frequency_after"] / a["frequency_before"] - 1
    else:
        return None
    # TRL593 short-run values to operating year 9, long-run from year 10.
    elasticity = _band(p["elasticity"], year - s["opening_year"] + 1)[case]
    return before * change * elasticity


def _hours(s: dict, a: dict, p: dict) -> float | None:
    if a.get("time_saved_hours") is not None:
        return a["time_saved_hours"]
    if a.get("gjt_before_minutes") and a.get("gjt_after_minutes"):
        return (a["gjt_before_minutes"] - a["gjt_after_minutes"]) / 60
    before, after = a.get("frequency_before"), a.get("frequency_after")
    if s["scenario"] == "ps3" or not a.get("random_arrivals") or not before or not after:
        return None
    # Half the headway change, at the Cerema initial-wait weight.
    return p["wait_weight"] * 0.5 * (1 / before - 1 / after)


def _vot(s: dict, year: int, p: dict) -> float | None:
    base = p["bases"]["vot"]
    if year < int(base):
        return None
    value = p["vot"]["idf" if s.get("ile_de_france") else "national"]
    value *= (1 + p["gdp_growth"]) ** ((year - int(base)) * p["vot_exponent"])
    return _rebase(value, base, s["price_year"], p["indices"])


def _operating_cost(s: dict, a: dict, year: int, p: dict, case: str) -> float | None:
    if a.get("local_operating_cost") is not None:
        return a["local_operating_cost"]
    if s["scenario"] in {"ps3", "ps4"} or case == "central":
        # ps3 and ps4 have no standard-bus rate; the bounds have no centre.
        return None
    km = a.get("additional_vehicle_km")
    if (
        km is None
        and a.get("service_km_after") is not None
        and a.get("service_km_before") is not None
    ):
        km = a["service_km_after"] - a["service_km_before"]
    if km is None:
        return None
    # The low-BCR case takes the upper cost bound.
    rate = p["opex_bounds"][1 if case == "low" else 0]
    base = p["bases"]["opex_bounds"]
    value = rate * km * (1 + p["opex_growth"]) ** (year - int(base))
    return _rebase(value, base, s["price_year"], p["indices"])


def _tonnes(s: dict, a: dict, p: dict) -> float | None:
    if a.get("net_tonnes_saved") is not None:
        return a["net_tonnes_saved"]
    car_km, bus_pkm = a.get("removed_car_km"), a.get("added_bus_passenger_km")
    if car_km is None or bus_pkm is None:
        return None
    bus = p.get("drt_factor") if s["scenario"] == "ps3" else p["bus_factor"]
    if bus is None:
        return None
    return (car_km * p["car_factor"] - bus_pkm * bus) / 1000


def _carbon_price(year: int, target: int | str | None, p: dict) -> float | None:
    if year < CARBON_VALUE_YEAR:
        return None
    price = p["carbon"] * (1 + p["carbon_growth"]) ** (year - CARBON_VALUE_YEAR)
    return _rebase(price, p["bases"]["carbon"], target, p["indices"])


def _carbon(s: dict, a: dict, tonnes: float | None, year: int, p: dict) -> float | None:
    if tonnes is None or tonnes == 0:
        return tonnes
    price = a.get("carbon_price")
    if price is None:
        price = _carbon_price(year, s["price_year"], p)
    return None if price is None else tonnes * price


def _external_table(s: dict, a: dict, year: int, p: dict) -> float | None:
    """Cerema air (EUR/100 vkm) and noise (EUR/1000 vkm) tables, 2015 prices."""
    group = s.get("geography_class")
    if s.get("externalities_assessed_locally") or group not in p["air"]:
        return None
    car_km, bus_km = a.get("removed_car_km"), a.get("additional_vehicle_km")
    if car_km is None or bus_km is None:
        return None
    car, bus = p["air"][group]
    value = (car * car_km - bus * bus_km) / 100 + car_km * p["noise"][group] / 1000
    base = p["bases"]["air"]
    factor = a.get("external_real_value_factor")
    if value and year != int(base) and factor is None:
        return None
    return _rebase(value * (factor or 1), base, s["price_year"], p["indices"])


def _flows(s: dict, a: dict, year: int, p: dict, case: str) -> dict[str, float | None]:
    a = dict(a)
    if (
        a.get("baseline_passengers") is None
        and a.get("target_population") is not None
        and a.get("baseline_journeys_per_person") is not None
    ):
        a["baseline_passengers"] = a["target_population"] * a["baseline_journeys_per_person"]
    trips = _demand(s, a, year, p, case)
    if trips is not None:
        # Passenger-km and vehicle-km stay distinct, induced trips included.
        if a.get("added_bus_passenger_km") is None and a.get("bus_trip_km") is not None:
            a["added_bus_passenger_km"] = trips * a["bus_trip_km"]
        car_pkm = a.get("removed_car_passenger_km")
        share, distance = a.get("displaced_car_share"), a.get("displaced_car_trip_km")
        if car_pkm is None and share is not None and distance is not None:
            car_pkm = a["removed_car_passenger_km"] = trips * share * distance
        occupancy = a.get("displaced_car_occupancy")
        if a.get("removed_car_km") is None and car_pkm is not None and occupancy is not None:
            a["removed_car_km"] = car_pkm / occupancy
    hours = _hours(s, a, p)
    vot = _vot(s, year, p)
    time = None
    if trips is not None and hours is not None and vot is not None:
        # Rule of half: existing riders gain the full saving, new riders half.
        time = (a["baseline_passengers"] + trips / 2) * hours * vot
    fare = a.get("local_fare_per_trip")
    tonnes = _tonnes(s, a, p)
    table = _external_table(s, a, year, p)
    external = a.get("net_other_external_benefits")
    if not s.get("externalities_assessed_locally"):
        external = None if table is None or external is None else table + external
    return {
        "additional_trips": trips,
        "time_benefit": time,
        "vot": vot,
        "hours_saved_per_trip": hours,
        "operating_cost": _operating_cost(s, a, year, p, case),
        "fare_revenue": None if trips is None or fare is None else trips * fare,
        "net_tonnes_saved": tonnes,
        "carbon_benefit": _carbon(s, a, tonnes, year, p),
        "external_benefit": external,
        "external_table_benefit": table,
    }


def _annual_inputs(s: dict, year: int) -> dict[str, Any]:
    forecasts = s["forecasts"]
    return (forecasts[year] if year in forecasts else s.get("annual")) or {}


def appraise_case(s: dict[str, Any], p: dict[str, Any], case: str) -> dict[str, Any]:
    """Opening-year flows and lifetime present values for one sensitivity case."""
    years = s.get("years") or p["period"]
    discount = p["rural_discount"] if s["scenario"] == "ps3" else p["discount"]
    capital_factor = 1 if s.get("capital_risk_adjusted") else 1 + p["capital_ob"]
    mcpf = p["mcpf"] + (p["public_funds_scarcity"] if s.get("binding_public_budget") else 0)
    benefits: list[float] = []
    costs: list[float] = []
    funding: list[float] = []
    if s.get("capital_cost") is not None:
        capital = s["capital_cost"] * capital_factor
        costs.append(capital * mcpf)
        funding.append(capital)
    factor = 1.0
    first: dict[str, float | None] = {}
    for t in range(1, years + 1):
        year = s["opening_year"] + t - 1
        a = _annual_inputs(s, year)
        flows = _flows(s, a, year, p, case)
        if t == 1:
            first = flows
        factor /= 1 + _band(discount, t)
        components = [flows[k] for k in ("time_benefit", "carbon_benefit", "external_benefit")]
        if None not in components:
            benefits.append(sum(components) * factor)
        operating, fares = flows["operating_cost"], flows["fare_revenue"]
        if operating is None or fares is None or s.get("public_contract") is not True:
            continue
        tax = a.get("public_tax_loss")
        if tax is None:
            continue
        gross = operating + a.get("later_capital_cost", 0) * capital_factor
        net = gross - fares + tax
        funding.append(net * factor)
        # Gross resource cost plus the shadow cost of net public funds.
        costs.append((gross + (mcpf - 1) * net) * factor)
    pv_benefits = sum(benefits) if len(benefits) == years else None
    pv_costs = None
    if len(costs) == years + 1 and s.get("residual_value") is not None:
        # France Stratégie (2023) complément F: residual value at the terminal date.
        pv_costs = sum(costs) - s["residual_value"] * factor
    npv = None if pv_benefits is None or pv_costs is None else pv_benefits - pv_costs
    public = sum(funding) if len(funding) == years + 1 else None
    bcr = None
    if npv is not None and public is not None and public > 0:
        bcr = 1 + npv / public
    result: dict[str, Any] = {
        **first,
        "pv_benefits": pv_benefits,
        "pv_costs": pv_costs,
        "npv": npv,
        "bcr": bcr,
        "pv_net_public_expenditure": public,
    }
    _explain(result, (*FLOW_FIELDS, *LIFETIME_FIELDS), REASONS)
    return result


def _unavailable_case(reason: str) -> dict[str, Any]:
    fields = (*FLOW_FIELDS, *LIFETIME_FIELDS)
    result: dict[str, Any] = dict.fromkeys(fields)
    _explain(result, fields, dict.fromkeys(fields, reason))
    return result


def appraise(scheme: dict[str, Any] | None, p: dict[str, Any]) -> dict[str, Any]:
    """Central result with a ``sensitivity`` object holding all three cases."""
    if scheme is None:
        cases = {case: _unavailable_case(NO_SCHEME) for case in CASES}
    else:
        common = _common_prices(scheme, p)
        if common is None:
            reason = (
                f"No INSEE CPI conversion from {scheme.get('price_year')} "
                f"to {p['price_year']} for France appraisal."
            )
            cases = {case: _unavailable_case(reason) for case in CASES}
        else:
            cases = {case: appraise_case(common, p, case) for case in CASES}
    return {**cases["central"], "sensitivity": cases}


# --------------------------------------------------------------------------- j3


def _carbon_stats(
    scheme: dict[str, Any] | None, appraisal: dict[str, Any], p: dict, factors: dict | None
) -> dict[str, Any]:
    """Opening-year displaced car trips, net tonnes and their Quinet value."""
    stats: dict[str, Any] = {
        "co2_saving_tonnes": None,
        "co2_value_k": None,
        "modal_shift_trips": None,
        "carbon_price": p["carbon"],
        "factors_g_per_pkm": dict(factors or {"bus": None, "car": None}),
        "unavailable": {},
    }
    why = stats["unavailable"]
    if scheme is None:
        reason = "No France frequency-restoration appraisal supplies displaced car trips."
        why.update(dict.fromkeys(("co2_saving_tonnes", "co2_value_k", "modal_shift_trips"), reason))
        return stats
    year = scheme["opening_year"]
    price = _carbon_price(year, p["price_year"], p)
    stats["carbon_price"] = price
    if price is None:
        why["carbon_price"] = "No cited value of carbon in the exhibit's price year."
    # Trips and distances are physical quantities; no price conversion applies.
    forecasts = scheme["forecasts"]
    annual = forecasts[year] if year in forecasts else scheme.get("annual")
    trips = None
    if annual is not None:
        car_pkm = annual.get("removed_car_passenger_km")
        distance = annual.get("displaced_car_trip_km")
        if car_pkm is not None and car_pkm >= 0 and distance is not None:
            trips = car_pkm / distance
        elif annual.get("displaced_car_share") is not None:
            additional = appraisal["additional_trips"]
            if additional is not None and additional >= 0:
                trips = additional * annual["displaced_car_share"]
    stats["modal_shift_trips"] = trips
    tonnes = None
    if trips is None:
        reason = "Requires appraised displaced car passenger trips or evidence to derive them."
        why["modal_shift_trips"] = reason
    elif factors is None or factors.get("bus") is None or factors.get("car") is None:
        reason = "Requires validated ADEME bus and car passenger-kilometre factors."
    elif trips == 0:
        tonnes, reason = 0.0, None
    elif annual.get("displaced_car_trip_km") is None or annual.get("bus_trip_km") is None:
        reason = "Requires appraised car and bus trip distances in kilometres."
    else:
        grams = factors["car"] * annual["displaced_car_trip_km"]
        grams -= factors["bus"] * annual["bus_trip_km"]
        tonnes, reason = trips * grams / 1e6, None
    stats["co2_saving_tonnes"] = tonnes
    if tonnes is None:
        why["co2_saving_tonnes"] = reason
    if tonnes is not None and price is not None:
        stats["co2_value_k"] = tonnes * price / 1000
    else:
        why["co2_value_k"] = why.get("co2_saving_tonnes") or why.get("carbon_price")
    return stats


def ademe_factors(path: Path) -> dict[str, float]:
    """Bus and car factors in gCO2e per passenger-km from a Base Carbone snapshot."""
    rows = json.loads(path.read_text(encoding="utf-8"))["results"]
    out = {}
    for name, element in (("bus", ADEME_BUS_ID), ("car", ADEME_CAR_ID)):
        matches = [
            row for row in rows
            if str(row.get("Identifiant_de_l'élément")) == element
            and str(row.get("Statut_de_l'élément", "")).startswith("Valide")
        ]  # fmt: skip
        if len(matches) != 1:
            raise ValueError(f"{path.name}: expected one valid ADEME element {element}")
        row = matches[0]
        if row.get("Unité_français") != ADEME_UNIT:
            raise ValueError(f"{path.name}: ADEME {element} unit is not {ADEME_UNIT}")
        value = float(row["Total_poste_non_décomposé"])
        if not isfinite(value) or value < 0:
            raise ValueError(f"{path.name}: invalid ADEME {element} factor {value!r}")
        out[name] = value * 1000
    return out


def _ademe(root: Path, evidence: SecondEvidence) -> dict[str, float]:
    folder = root / ADEME_FOLDER
    receipt = json.loads(_input(root, folder / "latest.json", evidence).read_text("utf-8"))
    name = receipt["file"]
    if not isinstance(name, str) or Path(name).name != name:
        raise ValueError(f"invalid ADEME snapshot name {name!r}")
    path = _input(root, folder / name, evidence)
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != receipt["sha256"]:
            raise ValueError(f"{name}: SHA-256 differs from its latest.json receipt")
    return ademe_factors(path)


# --------------------------------------------------------------------------- AOM


def ods_rows(path: Path, sheet: str, columns: tuple[str, ...]) -> list[dict[str, str]]:
    """Rows of one ODS sheet as dicts, from the first row holding every column name."""
    rows: list[dict[str, str]] = []
    positions: dict[str, int] | None = None
    headings = {name: _fold(name).replace(" ", "") for name in columns}
    in_sheet = False
    found = False
    with ZipFile(path) as archive, archive.open("content.xml") as stream:
        for event, element in ElementTree.iterparse(stream, events=("start", "end")):
            if element.tag == TABLE_NS + "table":
                if event == "start":
                    in_sheet = element.get(TABLE_NS + "name") == sheet
                    found = found or in_sheet
                elif in_sheet:
                    break
            if event != "end" or element.tag != TABLE_NS + "table-row":
                continue
            if in_sheet:
                cells: list[str] = []
                for cell in element:
                    value = "".join(cell.itertext()).strip() or cell.get(OFFICE_NS + "value", "")
                    repeat = int(cell.get(TABLE_NS + "number-columns-repeated", "1"))
                    cells.extend([value] * min(repeat, max(0, MAX_COLUMNS - len(cells))))
                if positions is None:
                    # Adjacent ODS heading paragraphs may concatenate without a space.
                    keys = [_fold(cell).replace(" ", "") for cell in cells]
                    if set(headings.values()) <= set(keys):
                        positions = {name: keys.index(key) for name, key in headings.items()}
                elif any(cells):
                    rows.append(
                        {name: cells[i] if i < len(cells) else "" for name, i in positions.items()}
                    )
            element.clear()
    if not found:
        raise ValueError(f"{path.name}: missing sheet {sheet}")
    if positions is None:
        raise ValueError(f"{path.name}: {sheet} has no header with {', '.join(columns)}")
    return rows


def _membership(path: Path) -> dict[str, str]:
    """Commune to AOM. A commune listed twice keeps its first listed AOM."""
    out: dict[str, str] = {}
    for row in ods_rows(path, MEMBER_SHEET, MEMBER_COLUMNS):
        commune = row["N° INSEE"].strip().zfill(5)
        aom = row["N° SIRENAOM"].strip()
        if re.fullmatch(r"[0-9AB]{5}", commune) and aom:
            out.setdefault(commune, aom)
    if not out:
        raise ValueError(f"{path.name}: no {MEMBER_SHEET} memberships")
    return out


def governance_tier(form: object, name: object = None) -> int | None:
    """AOM governance tier from the Cerema legal form, by the rule table."""
    folded_name, folded_form = _fold(name), _fold(form)
    if any(marker in folded_name for marker in IDFM_MARKERS):
        return 1
    for tier, markers in TIER_RULES:
        if any(marker in folded_form for marker in markers):
            return tier
    return None


def _is_idfm(name: object) -> bool:
    return any(marker in _fold(name) for marker in IDFM_MARKERS)


def _aom_table(path: Path, iris_aom: pd.DataFrame) -> pd.DataFrame:
    """Metropolitan AOMs: ID, name, région label, tier and Versement Mobilité rate."""
    records = []
    for row in ods_rows(path, AOM_SHEET, AOM_COLUMNS):
        code = re.sub(r"\.0$", "", row["Code INSEE Region"].strip())
        code = code.zfill(2) if code else ""
        rate = pd.to_numeric(row["VM_Taux_max"].strip().replace(",", "."), errors="coerce")
        records.append(
            {
                "aom_id": row["N° SIREN AOM"].strip(),
                "aom_name": row["Nom de l’AOM"],
                "region": LABEL_BY_CODE.get(code),
                "forme_juridique": row["Forme juridique De l’AOM"],
                "vm_taux": rate,
            }
        )
    table = pd.DataFrame(
        records, columns=["aom_id", "aom_name", "region", "forme_juridique", "vm_taux"]
    )
    known = set(iris_aom["aom_id"].dropna())
    keep = table["region"].notna() | table["aom_id"].isin(known)
    table = table[keep & table["aom_id"].str.fullmatch(r"\d{9}")]
    table = table.drop_duplicates("aom_id").reset_index(drop=True)
    # An AOM without a région code takes the one région its IRIS lie in.
    regions = iris_aom.dropna(subset=["aom_id", "region"]).groupby("aom_id")["region"].unique()
    for index in table.index[table["region"].isna()]:
        found = regions.get(table.at[index, "aom_id"])
        if found is not None and len(found) == 1:
            table.at[index, "region"] = LABELS.get(found[0])
    table["governance_tier"] = [
        governance_tier(form, name)
        for form, name in zip(table["forme_juridique"], table["aom_name"], strict=True)
    ]
    return table


def readiness(aoms: pd.DataFrame, national: pd.DataFrame) -> pd.DataFrame:
    """Equal-weight mean of available components, at least two of three.

    Tier points (4 - tier) / 3 * 100; percentile rank of the Versement
    Mobilité rate among AOMs with a rate (two or more needed); population
    share within 400 m of a stop over the AOM's IRIS.
    """
    out = aoms.copy()
    tiers = pd.to_numeric(out["governance_tier"])
    out["tier_points"] = (4 - tiers) / 3 * 100
    rates = pd.to_numeric(out["vm_taux"])
    out["vm_percentile"] = rates.rank(pct=True) * 100 if rates.notna().sum() >= 2 else np.nan
    known = national.dropna(subset=["aom_id", "population", "covered"])
    covered = known["population"].where(known["covered"].astype(bool), 0.0)
    grouped = (
        known.assign(covered_pop=covered)
        .groupby("aom_id")[["population", "covered_pop"]]
        .sum()
    )
    share = (grouped["covered_pop"] / grouped["population"] * 100).where(grouped["population"] > 0)
    out["coverage_pct"] = pd.to_numeric(out["aom_id"].map(share))
    parts = out[["tier_points", "vm_percentile", "coverage_pct"]]
    out["score"] = parts.mean(axis=1).where(parts.notna().sum(axis=1) >= 2)
    return out


def _bsa1(scored: pd.DataFrame, region: str) -> dict[str, Any]:
    frame = scored.dropna(subset=["score", "region"])
    stats: dict[str, Any] = {"n_aom_scored": len(frame)}
    by_region = frame.groupby("region")["score"].mean().dropna()
    average = float(by_region.mean()) if len(by_region) else None
    if region == "all":
        if len(by_region) < 2:
            return stats
        best, worst = by_region.idxmax(), by_region.idxmin()
        stats.update(
            best={"name": best, "value": float(by_region[best])},
            worst={"name": worst, "value": float(by_region[worst])},
        )
    else:
        label = LABELS[region]
        if label not in by_region.index:
            return stats
        stats["value"] = float(by_region[label])
    stats.update(national_avg=average, n_aom_total=len(scored))
    return stats


def _bsa3(scored: pd.DataFrame, region: str) -> dict[str, Any]:
    current = scored if region == "all" else scored[scored["region"].eq(LABELS[region])]
    if current.empty:
        return {
            "insufficient_data": True,
            "top_score": None,
            "unavailable": {"top_score": "No AOM in this filter."},
        }
    tiers = current["governance_tier"]
    ranked = current.dropna(subset=["score"]).sort_values(
        ["score", "aom_id"], ascending=[False, True]
    )
    stats = {
        "n_total": len(current),
        **{f"n_tier{tier}": int(tiers.eq(tier).sum()) for tier in (1, 2, 3)},
        "n_unclassified": int(tiers.isna().sum()),
        "top_score": float(ranked["score"].iloc[0]) if len(ranked) else None,
        "insufficient_data": False,
    }
    _explain(stats, ("top_score",), {"top_score": "No AOM readiness score is available."})
    return stats


# --------------------------------------------------------------------------- scenarios


def weighted_median(values: np.ndarray, weights: np.ndarray) -> float | None:
    """Population-weighted median. An exact half split averages the two neighbours."""
    keep = np.isfinite(values) & np.isfinite(weights) & (weights > 0)
    values, weights = values[keep], weights[keep]
    if not len(values):
        return None
    order = np.argsort(values, kind="stable")
    values, cumulative = values[order], np.cumsum(weights[order])
    half = cumulative[-1] / 2
    index = int(np.searchsorted(cumulative, half, side="left"))
    if cumulative[index] == half and index + 1 < len(values):
        return float((values[index] + values[index + 1]) / 2)
    return float(values[index])


def top_aoms(national: pd.DataFrame, aoms: pd.DataFrame | None) -> tuple[list[str] | None, str]:
    """The five AOMs with the largest service deficit, IDFM excluded."""
    if aoms is None:
        return None, NO_AOM
    target = weighted_median(
        national["trips_per_capita"].to_numpy(float), national["population"].to_numpy(float)
    )
    if target is None:
        return None, NO_TPC
    work = national.dropna(subset=["aom_id", "population", "trips_per_capita"])
    deficit = work["population"] * (target - work["trips_per_capita"]).clip(lower=0)
    totals = deficit.groupby(work["aom_id"]).sum()
    excluded = set(aoms.loc[aoms["aom_name"].map(_is_idfm), "aom_id"])
    totals = totals[~totals.index.isin(excluded) & (totals > 0)]
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    return [str(aom) for aom, _ in ranked[:TOP_AOMS]], ""


def _sum(frame: pd.DataFrame) -> float:
    return float(frame["population"].sum())


def scenario_populations(
    scoped: pd.DataFrame,
    national: pd.DataFrame,
    threshold: float | None,
    top: tuple[list[str] | None, str],
) -> dict[str, tuple[float | None, str | None]]:
    """(population, reason) for ps1..ps4 in one scope."""
    if scoped.empty:
        return dict.fromkeys(SCENARIO_SECTIONS, (None, NO_IRIS))
    out: dict[str, tuple[float | None, str | None]] = {}
    ranks = scoped["decile"]
    if not ranks.notna().any():
        out["ps1"] = (None, NO_RANKS)
    else:
        out["ps1"] = (_sum(scoped[ranks.eq(1)]), None)
    evening = scoped["evening"]
    if not evening.notna().any():
        out["ps2"] = (None, NO_EVENING)
    else:
        out["ps2"] = (_sum(scoped[evening.eq(0)]), None)
    if threshold is None:
        out["ps3"] = (None, NO_ELDERLY)
    else:
        rural = scoped["urban_rural"].eq("rural") & scoped["elderly_share"].gt(threshold)
        out["ps3"] = (_sum(scoped[rural]), None)
    ids, reason = top
    if ids is None:
        out["ps4"] = (None, reason)
    else:
        out["ps4"] = (_sum(national[national["aom_id"].isin(ids)]), None)
    return out


def _scenario(
    scenario_id: str,
    population: float | None,
    reason: str | None,
    result: dict[str, Any],
    screen_effects: Mapping[str, Any],
) -> dict[str, Any]:
    cost = result["operating_cost"]
    scenario = {
        "id": scenario_id,
        "population_affected": population,
        "annual_additional_trips": result["additional_trips"],
        "estimated_annual_cost_m": None if cost is None else cost / 1e6,
        "annual_time_benefit": result["time_benefit"],
        "time_benefit_eur": result["time_benefit"],
        "co2_saving_t_yr": result["net_tonnes_saved"],
        "co2_value_eur": result["carbon_benefit"],
        "bcr": result["bcr"],
        "unavailable": {},
    }
    for alias, value in screen_effects.items():
        if scenario[alias] is None:
            scenario[alias] = value
    if reason:
        scenario["unavailable"]["population_affected"] = reason
    source = result["unavailable"]
    for alias, field in (
        ("annual_additional_trips", "additional_trips"),
        ("estimated_annual_cost_m", "operating_cost"),
        ("annual_time_benefit", "time_benefit"),
        ("time_benefit_eur", "time_benefit"),
        ("co2_saving_t_yr", "net_tonnes_saved"),
        ("co2_value_eur", "carbon_benefit"),
        ("bcr", "bcr"),
    ):
        if scenario[alias] is None:
            scenario["unavailable"][alias] = source.get(field) or REASONS.get(field, NO_SCHEME)
    return scenario


# --------------------------------------------------------------------------- inputs


type SchemeKey = tuple[str, str, str, str]


def _study_records(records: Iterable[dict[str, Any]]) -> dict[SchemeKey, dict]:
    studies = {}
    for record in records:
        if record.get("country") != "france":
            raise ValueError(f"non-France appraisal input: {record.get('country')!r}")
        key = (
            record["region"], record["urban_rural"], record.get("mode", "bus"), record["scenario"],
        )  # fmt: skip
        if key in studies:
            raise ValueError(f"duplicate France appraisal input {key}")
        studies[key] = {
            **record,
            "mode": key[2],
            "opening_year": int(record["opening_year"]),
            "forecasts": {int(y): v for y, v in (record.get("forecasts") or {}).items()},
        }
    return studies


def _schemes(
    root: Path, evidence: SecondEvidence,
) -> tuple[dict[SchemeKey, dict], set[SchemeKey]]:
    """Read each source separately so reviewed records can replace exact embedded keys."""
    embedded = {}
    path = root / SCHEMES
    if path.is_file():
        with duckdb.connect() as reader:
            rows = reader.execute(
                "SELECT stats_json FROM read_parquet(?) WHERE record_type = 'appraisal_input'",
                [str(_input(root, path, evidence))],
            ).fetchall()
        embedded = _study_records(json.loads(text) for (text,) in rows)
    reviewed = {}
    path = root / REVIEWED
    if path.is_file():
        listed = yaml.safe_load(_input(root, path, evidence).read_text(encoding="utf-8"))
        reviewed = _study_records(listed or [])
    superseded = {key for key, record in reviewed.items() if embedded.get(key) != record}
    studies = embedded | reviewed
    evidence.notes.append(f"A-POLICY: {len(studies)} exact-scope appraisal inputs")
    return studies, superseded


def _screens(root: Path, evidence: SecondEvidence) -> dict[SchemeKey, dict]:
    path = root / SCHEMES
    if not path.is_file():
        return {}
    with duckdb.connect() as reader:
        rows = reader.execute(
            """
            SELECT region, urban_rural, mode, section_id, opening_year, value, stats_json
            FROM read_parquet(?) WHERE record_type = 'section'
                AND section_id IN ('a7', 'j3', 'ps1', 'ps2', 'ps3', 'ps4')
            """,
            [str(_input(root, path, evidence))],
        ).fetchall()
    screens = {}
    for region, area_type, mode, section, year, value, stats in rows:
        key = (region, area_type, mode, section)
        if key in screens:
            raise ValueError(f"duplicate France scheme screen {key}")
        screens[key] = {**json.loads(stats), "opening_year": year, "value": value}
    return screens


def _areas(db: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    try:
        frame = db.execute(f"SELECT {', '.join(AREA_COLUMNS)} FROM area_service").df()
    except duckdb.Error as exc:
        raise ValueError("A-POLICY needs the A-AREA area_service table, which is missing") from exc
    for column in ("population", "decile", "evening", "trips_per_capita"):
        # Nullable integers become float NaN, so masks never hold pd.NA.
        frame[column] = pd.to_numeric(frame[column], errors="coerce").astype("float64")
    frame["covered"] = frame["covered"].astype(object).where(frame["covered"].notna(), None)
    return frame


def _elderly(db: duckdb.DuckDBPyConnection) -> pd.DataFrame | None:
    """65+ share per IRIS from A-CORR's RP 2023 cells, or None when absent."""
    try:
        frame = db.execute("""
            SELECT iris_code,
                   max(value) FILTER (WHERE measure = 'elderly') AS elderly,
                   max(value) FILTER (WHERE measure = 'population') AS population
            FROM corr_census GROUP BY iris_code
        """).df()
    except duckdb.Error:
        return None
    frame["elderly_share"] = (frame["elderly"] / frame["population"] * 100).where(
        frame["population"] > 0
    )
    frame = frame.dropna(subset=["elderly_share"])
    return None if frame.empty else frame[["iris_code", "elderly_share"]]


def _block(evidence: SecondEvidence, reason: str, wanted: Callable[[SectionMetric], bool]) -> None:
    for metric in SECTION_METRICS:
        if wanted(metric):
            evidence.blocked.setdefault(metric.key, reason)


def _detail(exc: BaseException) -> str:
    text = str(exc)
    return text.splitlines()[0] if text else type(exc).__name__


def _needs_ademe(metric: SectionMetric) -> bool:
    """j3 tonnes and factors need ADEME; the cited value of carbon does not."""
    return metric.section_id == J3 and "carbon_price" not in metric.json_path


def _is_appraisal(metric: SectionMetric) -> bool:
    """Metrics that depend on the exact-scope appraisal inputs."""
    if metric.section_id in {J1, J2}:
        return True
    if metric.section_id == J3:
        return "factors_g_per_pkm" not in metric.json_path
    if metric.section_id in {G5, PS5, *SCENARIO_SECTIONS.values()}:
        return not metric.json_path.endswith((".population_affected", ".aom_ids", ".id"))
    return False


def _population_metric(index: int) -> Callable[[SectionMetric], bool]:
    scenario_id = f"ps{index}"
    section = SCENARIO_SECTIONS[scenario_id]
    sections = {section, G5} if scenario_id == "ps1" else {section}

    def wanted(metric: SectionMetric) -> bool:
        if metric.section_id in sections:
            return metric.json_path in ("$.scenario.population_affected", "$.scenario.aom_ids")
        return metric.section_id == PS5 and metric.json_path == (
            f"$.rows[{index - 1}].population_affected"
        )

    return wanted


# --------------------------------------------------------------------------- prepare


def _alias(result: dict[str, Any], field: str, source: str, value: float | None) -> dict[str, Any]:
    """Add a published alias of an appraisal field, with the source field's reason."""
    out = {**result, field: value, "unavailable": dict(result["unavailable"])}
    if value is None:
        out["unavailable"][field] = result["unavailable"].get(source) or REASONS[source]
    return out


def _a7(
    scoped: pd.DataFrame,
    screen: dict | None,
    bus_target: float | None,
    p: dict[str, Any],
) -> dict[str, Any]:
    """Price the scoped weekday service gap using the screen's vehicle-km evidence."""
    stats = {
        **dict.fromkeys(field for field, _ in A7_FIELDS),
        **dict.fromkeys(("target", "gap_trips", "mean_gap", "n_below", "people_gap")),
        "n_iris": len(scoped),
        "n_lsoas": len(scoped),
        "unit": "weekday departures per person",
        "currency": "EUR",
        "chart_rows": [],
        "insufficient_data": True,
    }
    if screen is None:
        _explain(stats, tuple(stats), dict.fromkeys(stats, NO_A7_SCREEN))
        return stats

    stats.update(target=bus_target, price_year=p["price_year"])
    observed = scoped.dropna(subset=["trips_per_capita", "population"])
    if bus_target is not None and bus_target > 0 and not observed.empty:
        shortfall = (bus_target - observed["trips_per_capita"]).clip(lower=0)
        below = shortfall.gt(0)
        deficits = shortfall * observed["population"]
        by_region = deficits.groupby(observed["region"]).sum().sort_values(
            ascending=False, kind="stable",
        )
        stats.update(
            gap_trips=float(deficits.sum()),
            n_below=int(below.sum()),
            n_iris_scored=len(observed),
            n_iris_null_tpc=len(scoped) - len(observed),
            people_gap=float(observed.loc[below, "population"].sum()),
            pct_below=float(below.mean() * 100),
            mean_gap=float(shortfall[below].mean()) if below.any() else None,
            chart_rows=[
                {"label": LABELS[region], "value": float(gap)}
                for region, gap in by_region.items() if region in LABELS
            ],
            insufficient_data=False,
        )
    base = p["bases"]["opex_mode_bounds"]
    growth = (1 + p["opex_growth"]) ** (int(screen["opening_year"]) - int(base))
    for prefix in ("", "covered_"):
        km = screen.get(f"{prefix}additional_vehicle_km")
        for endpoint, rate in zip(RANGE, p["opex_mode_bounds"]["bus"], strict=True):
            amount = None if km is None else km * rate * growth
            stats[f"{prefix}opex_{endpoint}_eur"] = _rebase(
                amount, base, p["price_year"], p["indices"],
            )
    reasons = dict.fromkeys(stats, "No observed IRIS below a positive weekday service target.")
    reasons.update(dict.fromkeys(A7_COSTS, NO_A7_DISTANCE))
    reasons["total_annual_cost_m"] = "The operating cost screen is per reference weekday."
    _explain(stats, tuple(stats), reasons)
    return stats


def _scenario_screen_effects(
    screens: Mapping[SchemeKey, dict], key: SchemeKey,
) -> dict[str, Any]:
    screen = screens.get(key, {})
    if key[3] == "ps1":
        return {
            "annual_additional_trips": screen.get("additional_trips"),
            "co2_saving_t_yr": screens.get((*key[:3], "j3"), {}).get("value"),
        }
    return {
        "annual_additional_trips": screen.get("annual_additional_trips"),
        "co2_saving_t_yr": screen.get("net_tonnes_saved"),
    }


def _payloads(
    areas: pd.DataFrame,
    aoms: pd.DataFrame | None,
    studies: Mapping[SchemeKey, dict],
    superseded: set[SchemeKey],
    screens: Mapping[SchemeKey, dict],
    p: dict[str, Any],
    factors: dict[str, float] | None,
) -> pd.DataFrame:
    rows = []
    cache: dict[SchemeKey, dict] = {}

    def appraisal(key: SchemeKey) -> dict:
        if key not in cache:
            cache[key] = appraise(studies.get(key), p)
        return cache[key]

    bus = areas[areas["mode"].eq("bus")]
    bus_target = weighted_median(
        bus["trips_per_capita"].to_numpy(float), bus["population"].to_numpy(float),
    )
    for mode in dict.fromkeys(scope.mode for scope in FRANCE_SCOPES):
        national = areas[areas["mode"].eq(mode)]
        shares = national["elderly_share"].dropna().to_numpy(float)
        threshold = float(np.percentile(shares, 75)) if len(shares) else None
        top = top_aoms(national, aoms)
        scored = None if aoms is None else readiness(aoms, national)
        for scope in (s for s in FRANCE_SCOPES if s.mode == mode):
            scoped = national
            if scope.region != "all":
                scoped = scoped[scoped["region"].eq(scope.region)]
            if scope.urban_rural != "all":
                scoped = scoped[scoped["urban_rural"].eq(scope.urban_rural)]
            place = (scope.region, scope.urban_rural, mode)
            populations = scenario_populations(scoped, national, threshold, top)
            stats: dict[str, dict[str, Any]] = {}
            scenarios = []
            for scenario_id, section in SCENARIO_SECTIONS.items():
                key = (*place, scenario_id)
                result = appraisal(key)
                effects = {} if key in superseded else _scenario_screen_effects(screens, key)
                scenario = _scenario(scenario_id, *populations[scenario_id], result, effects)
                if scenario_id == "ps4" and top[0] is not None:
                    scenario["aom_ids"] = list(top[0])
                scenarios.append(scenario)
                stats[section] = {"scenario": scenario, "appraisal": result}
            stats[G5] = stats[SCENARIO_SECTIONS["ps1"]]
            stats[PS5] = {"rows": scenarios}
            central = appraisal((*place, "ps1"))
            pv_costs = central["pv_costs"]
            stats[J1] = _alias(central, "annual_benefit", "time_benefit", central["time_benefit"])
            investment = None if pv_costs is None else pv_costs / 1e6
            stats[J2] = _alias(central, "investment_m", "pv_costs", investment)
            stats[J3] = _carbon_stats(studies.get((*place, "ps1")), central, p, factors)
            stats[A7] = _a7(scoped, screens.get((*place, "a7")), bus_target, p)
            if scored is not None:
                stats[BSA1] = _bsa1(scored, scope.region)
                stats[BSA3] = _bsa3(scored, scope.region)
            for section, payload in stats.items():
                text = json.dumps(_clean(payload), allow_nan=False, ensure_ascii=False)
                rows.append((mode, scope.region, scope.urban_rural, section, text))
    return pd.DataFrame(rows, columns=["mode", "region", "urban_rural", "section_id", "payload"])


def _invariants(
    p: dict[str, Any], factors: dict[str, float] | None, evidence: SecondEvidence
) -> None:
    """Range endpoints must be ordered; the cited factor must match the snapshot."""
    ranges = {"opex_bounds": p["opex_bounds"], "tad_cost_benchmark": p.get("tad_cost_benchmark")}
    ranges |= {f"opex_mode_bounds.{k}": v for k, v in (p.get("opex_mode_bounds") or {}).items()}
    ranges |= {f"car_diversion.{k}": v for k, v in (p.get("car_diversion") or {}).items()}
    # The air pairs are car and bus values, not ranges, so they are not checked here.
    for name, pair in ranges.items():
        if pair is not None and (len(pair) != 2 or pair[0] > pair[1]):
            raise ValueError(f"france.yaml {name} is not a low/high pair: {pair}")
    for band, values in p["elasticity"].items():
        if not values["low"] <= values["central"] <= values["high"]:
            raise ValueError(f"france.yaml elasticity.{band} is not ordered low/central/high")
    if factors is not None and abs(factors["bus"] / 1000 - p["bus_factor"]) > 1e-12:
        evidence.notes.append(
            f"A-POLICY: france.yaml bus_factor {p['bus_factor']} differs from ADEME "
            f"{ADEME_BUS_ID} {factors['bus'] / 1000}"
        )


def prepare(db: duckdb.DuckDBPyConnection, root: Path, evidence: SecondEvidence) -> None:
    """Recompute every policy section payload for every France scope."""
    areas = _areas(db)
    p = _parameters(_input(root, root / PARAMETERS, evidence))
    elderly = _elderly(db)
    if elderly is None:
        areas["elderly_share"] = np.nan
        reason = "A-POLICY ps3 needs A-CORR RP 2023 65+ cells (corr_census), which are missing"
        evidence.notes.append(reason)
        _block(evidence, reason, _population_metric(3))
    else:
        areas = areas.merge(elderly, on="iris_code", how="left", validate="many_to_one")
    try:
        studies, superseded = _schemes(root, evidence)
    except LOAD_ERRORS as exc:
        reason = f"A-POLICY appraisal inputs unavailable: {_detail(exc)}"
        evidence.notes.append(reason)
        _block(evidence, reason, _is_appraisal)
        studies, superseded = {}, set()
    try:
        screens = _screens(root, evidence)
    except LOAD_ERRORS as exc:
        reason = f"A-POLICY scheme screens unavailable: {_detail(exc)}"
        evidence.notes.append(reason)
        _block(evidence, reason, lambda m: m.section_id == A7 or m.json_path.endswith(
            (".annual_additional_trips", ".co2_saving_t_yr"),
        ))
        screens = {}
    factors = None
    try:
        factors = _ademe(root, evidence)
        evidence.notes.append(
            f"A-POLICY ADEME gCO2e/pkm: bus {factors['bus']}, car {factors['car']}"
        )
    except LOAD_ERRORS as exc:
        reason = f"A-POLICY ADEME snapshot unavailable: {_detail(exc)}"
        evidence.notes.append(reason)
        _block(evidence, reason, _needs_ademe)
    _invariants(p, factors, evidence)
    aoms = None
    try:
        path = _input(root, root / AOM_FILE, evidence)
        communes = _membership(path)
        iris = areas.drop_duplicates("iris_code")[["iris_code", "region", "commune"]].copy()
        iris["aom_id"] = iris["commune"].map(communes)
        aoms = _aom_table(path, iris)
        areas = areas.merge(iris[["iris_code", "aom_id"]], on="iris_code", how="left")
        evidence.notes.append(f"A-POLICY Cerema: {len(communes)} communes, {len(aoms)} AOMs")
    except LOAD_ERRORS as exc:
        reason = f"A-POLICY Cerema AOM source unavailable: {_detail(exc)}"
        evidence.notes.append(reason)
        areas["aom_id"] = None
        _block(evidence, reason, lambda m: m.section_id in {BSA1, BSA3})
        _block(evidence, reason, _population_metric(4))
    db.register(
        "policy_section_source", _payloads(areas, aoms, studies, superseded, screens, p, factors),
    )
    try:
        db.execute(
            "CREATE OR REPLACE TEMP TABLE policy_section_stats AS "
            "SELECT * FROM policy_section_source"
        )
    finally:
        db.unregister("policy_section_source")
    # A-AREA's registered A7 queries must use the same weekday screen basis.
    if db.execute("""
        SELECT 1 FROM duckdb_tables() WHERE table_name = 'area_section_stats' AND temporary
    """).fetchone():
        db.execute("""
            UPDATE area_section_stats AS area SET stats = policy.payload::JSON
            FROM policy_section_stats AS policy
            WHERE area.section_id = 'a7_investment_gap' AND area.section_id = policy.section_id
              AND area.mode = policy.mode AND area.region = policy.region
              AND area.urban_rural = policy.urban_rural
        """)
