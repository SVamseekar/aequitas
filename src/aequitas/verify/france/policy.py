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
  quantities (passengers, service, distances, energy/emission factors, cited
  costs) in JSON. Unreviewed j3 tonnes and scenario fallback effects are never
  taken from published production sections.
* The ADEME Base Carbone snapshot under ``data/raw/france/ademe``, checked
  against the SHA-256 in its ``latest.json`` receipt.
* The Cerema Base nationale des AOM (``RT_2026_AOM`` and
  ``RT_2026_composition_communale`` sheets of ``base-rt-2026.ods``).
* The UTPF *Chiffres clés 2023* per-network CSV and its network -> AOM
  crosswalk under ``data/raw/france/schemes/utpf`` (``load_utpf``), for the
  per-AOM calibration rate ``utpf_calibration`` = UTPF boardings / UTPF km
  produced. The verifier's own PAN feed map (``feed_links``) sets scope only.
  Cerema TCU 2016 is a sensitivity column only.
* A-AREA's ``area_service`` table (population, F-EDI decile, weekday and
  evening calls, 400 m cover) and A-CORR's ``corr_census`` elderly cells.
  Plugins run in module-name order, so both exist before this module runs.

The appraisal independently applies the guidance cited in ``france.yaml``.
It uses DGITM purpose-specific values of time, TRL593 vehicle-km elasticities,
constant-real Cerema operating-cost bounds, DGITM IV.6 §2 vehicle-km GHG
accounting, DGITM noise and fiscal accounts, France Stratégie discounting and
INSEE CPI rebasing.

A null money value always carries a reason in the sibling ``unavailable``
object (gap H6), on the reference side as well as the published side.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import date
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any, SupportsFloat, SupportsIndex, cast
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import duckdb
import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import yaml

from aequitas.verify.compare import register_proof_set
from aequitas.verify.france import feed_links, null_reasons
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
# ADEME Base Carbone element IDs: passenger-km display factors and car veh-km factor.
ADEME_BUS_ID = "43739"
ADEME_CAR_ID = "43807"
ADEME_CAR_VKM_ID = "43791"
ADEME_UNIT = "kgCO2e/passager.km"
ADEME_VKM_UNIT = "kgCO2e/km"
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

# Cerema RT_2026_AOM, BANATIC legal-form codes and CGCT L5731-3 / L5741-1.
IDFM_MARKERS = ("ile de france mobilites", "idfm")
TIER_RULES = (
    (1, (*IDFM_MARKERS, "metro", "metropole", "cu", "communaute urbaine")),
    (2, ("ca", "communaute d agglomeration")),
    (3, (
        "cc", "communaute de communes", "commune", "region", "syndicat", "departement",
        "syndicat sru", "syndicat mixte", "syndicat mixte ouvert", "syndicat mixte ferme",
        "petr", "pole d equilibre territorial et rural", "polem", "pole metropolitain",
    )),
)

# Tolerances. They are absolute and never loosened to make a run pass.
# Money is in EUR, unrounded on both sides: a cent covers float summation
# order over a 15-50 year horizon. Fields in EUR million use the same cent.
MONEY = 0.01
MONEY_M = MONEY / 1e6
RATIO = 1e-9
TRIPS = 1e-6
TONNES = 1e-9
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
    "fr_general_vat_base_change_ht",
    "fr_pt_vat_base_change_ht",
    "fr_electricity_fixed_base_change_ht",
    "fr_electricity_fixed_reduced_base_change_ht",
    "fr_electricity_usage_base_change_ht",
    "fr_household_transport_spend_change_ttc",
    "fr_other_tax_receipts_change",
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
    "noise_benefit",
    "public_tax_loss",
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
    "net_tonnes_saved": (
        "Needs a reviewed net emissions change or displaced car and added bus "
        "vehicle-km with vehicle energy/emission factors (DGITM IV.6 §2)."
    ),
    "carbon_benefit": "Needs net emissions and the Quinet value for that year.",
    "external_benefit": "Needs the Cerema table inputs and other net external benefits.",
    "external_table_benefit": "Needs the settlement class, car-km and bus-km for the tables.",
    "noise_benefit": "Needs the DGITM road, density and traffic exposure for each vehicle class.",
    "public_tax_loss": "Needs a complete scoped inventory of tax receipts and their bases.",
    "pv_benefits": "A required annual benefit is missing for a year of the horizon.",
    "pv_costs": "Needs capital, residual value and complete public funding accounts.",
    "npv": "Needs complete discounted benefit and cost streams.",
    "bcr": "Needs complete benefits, costs and positive net public expenditure.",
    "pv_net_public_expenditure": "Needs a complete discounted public funding account.",
}
NO_SCHEME = "No exact-scope France appraisal input for this scenario."
NO_J3_ACTIVITY = (
    "No reviewed France appraisal supplies independent j3 vehicle activity "
    "or modal-shift emissions."
)
# Published wordings are matched to the missing input for each field. A generic
# screen error or a reason for a different dependency is insufficient.
APPRAISAL_REQUIRED = "Needs a reviewed scheme appraisal for this filter."
# Generic dependency wording per field: true whenever no reviewed appraisal
# exists, so the empty inventory proves it. Production-specific prerequisites
# (outturn, accounts, fleet emissions, cohort coverage) live in
# null_reasons.pending_claims and stay UNVERIFIED.
APPRAISAL_DEPENDENCY_REASONS = {
    "additional_trips": (
        "Needs scoped passenger demand and observed intervention demand or a supported "
        "service change.",
    ),
    "time_benefit": (
        "Needs passenger demand, travel-time changes and a purpose-appropriate value of time "
        "in common prices.",
    ),
    "vot": ("Needs a compatible price base, purpose mix and real growth series.",),
    "hours_saved_per_trip": (
        "Needs a change in generalised journey time or supported waiting-time model.",
    ),
    "operating_cost": (
        "Needs incremental service quantity and a matching operating rate or documented "
        "contract cost.",
    ),
    "net_tonnes_saved": (
        "Needs a cited net emissions change or displaced car and incremental service activity.",
    ),
    "carbon_benefit": (
        "Needs net emissions, year-specific carbon valuation and applicable tax adjustments.",
    ),
    "noise_benefit": ("Needs a documented inventory of road noise exposure.",),
    "public_tax_loss": ("Needs scheme-specific fuel quantities, VAT and tax receipts.",),
    "pv_benefits": ("A required annual benefit or forecast year is missing.",),
    "pv_costs": (
        "Needs capital, residual value and complete operating and funding accounts for the "
        "horizon.",
    ),
    "bcr": (
        "Benefit-cost ratio unavailable. Requires complete scheme benefits, costs and a "
        "positive denominator.",
    ),
}
CAR_DIVERSION_REQUIRED = (
    "Needs scope-matched published car-diversion evidence for the added service and cohort."
)
# Emissions wording that names bus activity holds only where the added service
# is bus; an all-mode balance needs reviewed emissions across the added mix.
BUS_EMISSIONS_REASONS = (
    REASONS["net_tonnes_saved"],
    "Needs a cited net emissions change or displaced car and incremental bus activity.",
    "Needs scoped added bus vehicle-km, a cited bus fleet emissions factor, "
    "and avoided car vehicle-km.",
)
J3_TRIPS_REASONS = (
    NO_J3_ACTIVITY, CAR_DIVERSION_REQUIRED, "Needs evidence of displaced car passenger trips.",
)
# Verifier REASONS whose wording is generic for every case and mode. VOT names
# IGEDD, operating cost names the Cerema central-estimate fallback and net
# tonnes names bus activity, so those are not inventory facts.
GENERIC_REASON_FIELDS = frozenset({
    "additional_trips", "time_benefit", "hours_saved_per_trip", "fare_revenue",
    "carbon_benefit", "external_benefit", "noise_benefit", "public_tax_loss",
    "pv_benefits", "pv_costs", "npv", "bcr", "pv_net_public_expenditure",
})
QUINET_2019_PRODUCTION = (
    "Needs a valuation year covered by Quinet 2019 and a cited CPI conversion."
)
QUINET_2025_BEFORE = "The opening year precedes the Quinet 2025 trajectory."
SCREEN_PRICE_FALLBACK = "No cited central carbon price for the screen's valuation year."
NO_CARBON_VALUE = "No cited value of carbon."
MISSING_BASIS = "Needs a usable price basis for the carbon valuation."


def j3_emissions_reasons(mode: str | None) -> tuple[str, ...]:
    bus = BUS_EMISSIONS_REASONS if mode == "bus" else ()
    return (
        NO_J3_ACTIVITY, CAR_DIVERSION_REQUIRED,
        *APPRAISAL_DEPENDENCY_REASONS["net_tonnes_saved"], *bus,
    )


def generic_proof(field: str, mode: str | None) -> tuple[str, ...]:
    """Reasons the empty exact-scope inventory proves for one case field."""
    reasons = [NO_SCHEME, APPRAISAL_REQUIRED]
    if field in GENERIC_REASON_FIELDS:
        reasons.append(REASONS[field])
    reasons.extend(APPRAISAL_DEPENDENCY_REASONS.get(field, ()))
    if field == "net_tonnes_saved" and mode == "bus":
        reasons.extend(BUS_EMISSIONS_REASONS)
    return tuple(reasons)
NO_IRIS = "No IRIS input for this filter."
NO_RANKS = "No observed F-EDI ranks in this filter."
NO_EVENING = "No evening departure observation in this filter."
NO_ELDERLY = "No national 65+ share to set the ps3 upper-quartile threshold."
NO_AOM = "Cerema AOM table unavailable: cannot identify and exclude Île-de-France Mobilités."
NO_TPC = "No trips per capita for IRIS with positive population."
NO_A7_INCOMPLETE = "Some IRIS in scope have unknown weekday service or population."
NO_A7_INDEPENDENT_KM = (
    "A7 covered vehicle-km and mode split cannot be independently recomputed from "
    "Method A's retained GTFS tables without production's section/a7 screen."
)
VOT_HORIZON_YEAR = 2070
VOT_RESIDUAL_END_YEAR = 2140

# DGITM IV.6 §2 & ADEME Base Carbone v23.6 ID 43791:
# operating posts 0.0532 (upstream) + 0.161 (combustion).
CAR_OPERATING_FACTOR_KG_PER_KM = 0.2142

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
    kind: CompareKind = "number",
    scopes: tuple[Scope, ...] = FRANCE_SCOPES,
    *,
    optional: bool = False,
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
        optional=optional,
    )


# Money ranges are declared as low/high pairs, so both endpoints are checked.
SCENARIO_FIELDS = (
    ("population_affected", PEOPLE),
    ("annual_additional_trips", TRIPS),
    ("estimated_annual_cost_m", MONEY_M),
    ("annual_time_benefit", MONEY),
    ("co2_saving_t_yr", TONNES),
    ("co2_value", MONEY),
    ("bcr", RATIO),
)
APPRAISAL_FIELDS = (
    ("additional_trips", TRIPS),
    ("net_tonnes_saved", TONNES),
    ("pv_benefits", MONEY),
    ("pv_costs", MONEY),
    ("noise_benefit", MONEY),
    ("public_tax_loss", MONEY),
)
RANGE_FIELDS = (("operating_cost", MONEY), ("pv_costs", MONEY), ("bcr", RATIO))
J2_FIELDS = (
    ("bcr", RATIO),
    ("pv_costs", MONEY),
    ("pv_benefits", MONEY),
    ("npv", MONEY),
    ("pv_net_public_expenditure", MONEY),
    ("investment_m", MONEY_M),
    ("noise_benefit", MONEY),
    ("public_tax_loss", MONEY),
)
NAMED_CHECKS = {
    "igedd_vot": "vot",
    "quinet_2019_carbon": "carbon_benefit",
    "dgitm_discount_non_systemic": "pv_benefits",
    "dgitm_discount_elementary_systemic": "pv_benefits",
    "dgitm_discount_parameterised": "pv_benefits",
    "cour_des_comptes_elasticity_low": "additional_trips",
    "cour_des_comptes_elasticity_high": "additional_trips",
    "cerema_growth_cost_low": "operating_cost",
    "cerema_growth_cost_high": "operating_cost",
    "tcu_opex_2022": "operating_cost",
    "tcu_charges_2019": "operating_cost_including_depreciation",
}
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
A7_SCALAR_FIELDS = frozenset({"unit", "currency", "insufficient_data"})
SECTION_METRICS = (
    *(
        _metric(A7, field, tolerance, "scalar" if field in A7_SCALAR_FIELDS else "number")
        for field, tolerance in A7_FIELDS
    ),
    _metric(A7, "partial_observed_weekday_departure_gap", SUMMATION_DRIFT, optional=True),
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
        _metric(
            J2, f"parameter_sensitivity.{name}.{field}",
            TRIPS if field == "additional_trips" else MONEY,
        )
        for name, field in NAMED_CHECKS.items()
    ),
    *(
        _metric(J2, f"sensitivity.{case}.{field}", tolerance)
        for case in RANGE
        for field, tolerance in J2_RANGE
    ),
    _metric(J3, "co2_saving_tonnes", TONNES),
    _metric(J3, "co2_value_k", MONEY / 1e3),
    _metric(J3, "modal_shift_trips", TRIPS),
    _metric(J3, "carbon_price", MONEY),
    *(
        _metric(J3, f"bus_factor_sensitivity.{field}", TONNES, optional=True)
        for field in ("gross_bus_tonnes_low", "gross_bus_tonnes_high")
    ),
    _metric(J3, "carbon_sensitivity.quinet_2019.carbon_price", MONEY),
    _metric(J3, "carbon_sensitivity.quinet_2019.co2_value_k", MONEY / 1e3),
    *(
        metric
        for section in (G5, *SCENARIO_SECTIONS.values())
        for metric in (
            *(_metric(section, f"scenario.{f}", tol) for f, tol in SCENARIO_FIELDS),
            *(_metric(section, f"appraisal.{f}", tol) for f, tol in APPRAISAL_FIELDS),
            *(
                _metric(section, f"appraisal.parameter_sensitivity.{name}.{field}",
                        TRIPS if field == "additional_trips" else MONEY)
                for name, field in NAMED_CHECKS.items()
            ),
            *(
                _metric(section, f"appraisal.sensitivity.{case}.{f}", tol)
                for case in RANGE
                for f, tol in RANGE_FIELDS
            ),
        )
    ),
    _metric(SCENARIO_SECTIONS["ps4"], "scenario.aom_ids", kind="list"),
    *(
        _metric(PS5, f"rows[{index}].{field}", tolerance, "scalar" if field == "id" else "number")
        for index in range(len(SCENARIO_SECTIONS))
        for field, tolerance in (("id", 0), *SCENARIO_FIELDS)
    ),
    _metric(BSA1, "n_aom_scored"),
    _metric(BSA1, "national_avg", RANKED),
    *(_metric(BSA1, f"{side}.value", RANKED, scopes=ALL_REGIONS) for side in ("best", "worst")),
    *(
        _metric(BSA1, f"{side}.name", kind="scalar", scopes=ALL_REGIONS)
        for side in ("best", "worst")
    ),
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


def _year_key(value: object) -> int | None:
    """Normalise an integer or whole-number float/string price year to ``int``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        number = float(value)
        return int(number) if isfinite(number) and number.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return int(number) if isfinite(number) and number.is_integer() else None
    return None


def _index_level(indices: Mapping[Any, float], key: int | None) -> float | None:
    if key is None:
        return None
    if key in indices:
        return indices[key]
    return indices.get(str(key))


def _unavailable_money(mapping: Mapping[str, Any] | None) -> dict[str, str]:
    if not mapping:
        return {}
    raw = mapping.get("fr_unavailable_money")
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v.strip()}


def _vot_horizon_reason(year: int) -> str:
    return f"DGITM V.1 §2 VoT horizon ends at {VOT_RESIDUAL_END_YEAR} (uncovered year {year})."


def _rebase(
    value: float | None, base: object, target: object, indices: Mapping[Any, float],
) -> float | None:
    """Convert between INSEE CPI price years. A zero stays zero in any year."""
    if value is None or value == 0:
        return value
    base_key = _year_key(base)
    target_key = _year_key(target)
    if base_key is not None and base_key == target_key:
        return value
    base_level = _index_level(indices, base_key)
    target_level = _index_level(indices, target_key)
    if base_level is None or target_level is None:
        return None
    return value * target_level / base_level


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
        "opex_mode_bounds", "opex_growth", "opex_tcsp_growth", "air", "noise",
        "capital_ob", "discount", "rural_discount", "mcpf",
        "elasticity", "indices", "price_year", "carbon", "carbon_growth", "car_factor",
        "bus_factor", "public_funds_scarcity", "carbon_year", "carbon_plateau",
        "carbon_quinet_2019_sensitivity", "vot_interurban", "vot_igedd_sensitivity",
        "noise_dense_traffic", "noise_gdp_growth", "fuel_tax_trajectory",
        "fuel_duty_2018", "fuel_duty_2023_2024", "vat_rates", "electricity_vat",
        "discount_dgitm_sensitivity", "elasticity_fr_sensitivity",
        "opex_growth_high_sensitivity", "opex_network_classification",
        "opex_tcu_2019", "opex_tcu_2022", "bhns_census", "deadhead_share_range",
        "bus_vehicle_km_factor", "bus_vehicle_km_factor_sensitivity",
        "j2_fare_revenue_per_trip", "j2_bus_life_years", "period_by_asset",
    )  # fmt: skip
    if missing := [key for key in required if key not in values]:
        raise ValueError(f"{path.name}: missing parameters {', '.join(missing)}")
    indices: dict[int, float] = {}
    for year, level in values["indices"].items():
        key = _year_key(year)
        if key is None:
            raise ValueError(f"{path.name}: invalid CPI year {year!r}")
        indices[key] = float(level)
    values["indices"] = indices
    values["bases"] = bases
    return values


# --------------------------------------------------------------------------- appraisal


def _common_prices(scheme: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    """Express local money inputs in the common price year, keeping physical quantities."""
    target = _year_key(p["price_year"])
    raw_year = scheme.get("price_year")
    year = _year_key(raw_year)
    if year is not None and year == target:
        return {**scheme, "price_year": target} if raw_year != target else scheme
    indices = p["indices"]
    year_level = _index_level(indices, year)
    target_level = _index_level(indices, target)
    factor = None if (year_level is None or target_level is None) else target_level / year_level
    cpi_reason = (
        f"No INSEE CPI conversion from {raw_year} to {p['price_year']} for France appraisal."
    )

    def convert_mapping(
        inputs: dict[str, Any] | None, fields: tuple[str, ...],
    ) -> dict[str, Any] | None:
        if inputs is None:
            return None
        out = dict(inputs)
        unavail = _unavailable_money(inputs)
        for key in fields:
            value = inputs.get(key)
            if value is None:
                continue
            if factor is None:
                out[key] = None
                unavail.setdefault(key, cpi_reason)
            else:
                out[key] = value * factor
        if unavail:
            out["fr_unavailable_money"] = unavail
        return out

    converted = convert_mapping(scheme, SCHEME_MONEY)
    assert converted is not None
    return {
        **converted,
        "price_year": target if target is not None else p["price_year"],
        "annual": convert_mapping(scheme.get("annual"), ANNUAL_MONEY),
        "forecasts": {
            y: convert_mapping(inputs, ANNUAL_MONEY) for y, inputs in scheme["forecasts"].items()
        },
    }


BUS_FACTOR_KEYS = (
    "fr_bus_emission_factor", "bus_kgco2e_per_vehicle_km", "fr_bus_kgco2e_per_vehicle_km",
    "bus_energy_per_vehicle_km", "bus_energy_kgco2e_per_unit", "fr_bus_energy_per_vehicle_km",
    "fr_bus_energy_kgco2e_per_unit", "fr_bus_energy_factors",
)  # fmt: skip
# Marks an annual mapping whose bus factor is the national thermal default.
DEFAULT_BUS_FACTOR = "fr_default_bus_factor"


def _money_inputs(scheme: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    """Fill the FR-03c inputs (DECISIONS 2026-12-11) that a record does not cite itself.

    ``scheme`` is already in the common price year. A cited local value always wins.

    * Every provincial bus scheme (any scenario), not Île-de-France or interurban:
      Cour des comptes 2025 provincial fare revenue per trip, rebased with INSEE CPI.
    * Every bus scheme with capital (any scenario): straight-line residual on the
      remaining asset life, France Stratégie 2023 complément F. It is taken on the
      capital before optimism bias and enters ``pv_costs``, never the public funding
      account (DGITM VI.1). An unknown asset life leaves it null.
    * Every thermal bus scheme: ADEME-derived kgCO2e per vehicle-km. The factor
      does not cover electric buses.
    """
    out = dict(scheme)
    asset = str(scheme.get("fr_asset_type") or "")
    bus = scheme.get("mode", "bus") == "bus"
    capital = scheme.get("capital_cost")
    life = p["period_by_asset"].get(asset) or p["j2_bus_life_years"].get(asset)
    if (
        bus and capital is not None and life and scheme.get("residual_value") is None
        and "residual_value" not in _unavailable_money(scheme)
    ):
        out["residual_value"] = capital * max(0.0, 1 - _horizon(scheme, p) / life)

    provincial = not (
        scheme.get("ile_de_france")
        or scheme.get("region") == "ile-de-france"
        or scheme.get("fr_interurban_mode")
    )
    fare = (
        _rebase(
            p["j2_fare_revenue_per_trip"], p["bases"]["j2_fare_revenue_per_trip"],
            scheme["price_year"], p["indices"],
        )
        if bus and provincial else None
    )
    thermal = scheme.get("mode", "bus") == "bus" and not asset.startswith("electric")

    def fill(inputs: dict[str, Any] | None) -> dict[str, Any] | None:
        if inputs is None:
            return None
        filled = dict(inputs)
        if (
            fare is not None and filled.get("local_fare_per_trip") is None
            and "local_fare_per_trip" not in _unavailable_money(filled)
        ):
            filled["local_fare_per_trip"] = fare
        if thermal and all(filled.get(key) is None for key in BUS_FACTOR_KEYS):
            filled["bus_kgco2e_per_vehicle_km"] = p["bus_vehicle_km_factor"]
            filled[DEFAULT_BUS_FACTOR] = True
        return filled

    out["annual"] = fill(scheme.get("annual"))
    out["forecasts"] = {year: fill(inputs) for year, inputs in scheme["forecasts"].items()}
    return out


def _elasticity_demand(
    s: dict[str, Any], a: dict[str, Any], year: int, p: dict[str, Any],
    *, case: str = "central", override: float | None = None, use_override: bool = False,
) -> float | None:
    """Demand change from reviewed passengers, peer uptake, or TRL593 / Cour des comptes."""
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
    if use_override:
        elasticity = override
    else:
        # TRL593 short-run values to operating year 9, long-run from year 10.
        elasticity = _band(p["elasticity"], year - s["opening_year"] + 1)[case]
    return None if elasticity is None else before * change * elasticity


def _hours(s: dict[str, Any], a: dict[str, Any], p: dict[str, Any]) -> float | None:
    if a.get("time_saved_hours") is not None:
        return a["time_saved_hours"]
    if a.get("gjt_before_minutes") and a.get("gjt_after_minutes"):
        return (a["gjt_before_minutes"] - a["gjt_after_minutes"]) / 60
    if change := a.get("fr_time_changes"):
        ride = change.get("in_vehicle")
        if rides := change.get("crowded_rides"):
            weighted = []
            for conditions in rides:
                density = conditions["standing_passengers_per_m2"]
                rule = p["crowding_weight"][conditions["posture"]]
                weight = rule["intercept"] + rule["slope"] * density if density else 1
                weighted.append(conditions["hours"] * weight)
            ride = weighted[0] - weighted[1]
        hours = ride + sum(change[key] * p[f"{key}_weight"] for key in ("wait", "walk", "transfer"))
        if reliability := change.get("reliability"):
            mode = "car" if s.get("fr_interurban_mode") == "car" else "public_transport"
            ratio = p["reliability_ratios"][reliability["measure"]][mode]
            hours += reliability["hours_saved"] * ratio
        return hours
    before, after = a.get("frequency_before"), a.get("frequency_after")
    if s["scenario"] == "ps3" or not a.get("random_arrivals") or not before or not after:
        return None
    # Half the headway change, at the Cerema initial-wait weight.
    return p["wait_weight"] * 0.5 * (1 / before - 1 / after)


def _interurban_vot_2015(
    mode: str, shares: Mapping[str, float], distance: float | None, p: dict[str, Any],
) -> float | None:
    """DGITM V.2 p. 1 §1a interurban car/coach VoT in €2015/h using the 20/80/400 km bands."""
    table = p["vot_interurban"].get(mode)
    if table is None or distance is None or distance < 0 or not shares.keys() <= table.keys():
        return None
    total = 0.0
    for purpose, share in shares.items():
        band = table[purpose]
        if distance <= 20:
            rate = band["up_to_20"]
        elif distance < 80:
            slope, intercept = band["from_20_to_80"]
            rate = slope * distance + intercept
        elif distance == 80:
            rate = band["at_80"]
        elif distance < 400:
            slope, intercept = band["from_80_to_400"]
            rate = slope * distance + intercept
        else:
            rate = band["from_400"]
        total += share * rate
    return total


def _dgitm_vot(s: dict[str, Any], a: dict[str, Any], year: int, p: dict[str, Any]) -> float | None:
    """DGITM V.2 pp. 1–2 §1a & V.1 §2 VoT: grows to 2070, flat 2071–2140, null > 2140."""
    if year > VOT_RESIDUAL_END_YEAR:
        return None
    mode = s.get("fr_interurban_mode")
    area = "idf" if s.get("ile_de_france") else "national"
    shares = s.get("purpose_shares") or {s.get("purpose") or "unspecified": 1}
    if mode:
        base = int(p["bases"]["vot_interurban"])
        if year < base:
            return None
        distance = a.get("fr_interurban_distance_km")
        if distance is None and mode == "coach":
            distance = a.get("bus_trip_km")
        base_rate = _interurban_vot_2015(mode, shares, distance, p)
    else:
        base = int(p["bases"]["vot"])
        if year < base:
            return None
        table = p["vot"][area]
        if not shares.keys() <= table.keys():
            return None
        base_rate = sum(share * table[purpose] for purpose, share in shares.items())
    if base_rate is None:
        return None
    growth_year = min(year, VOT_HORIZON_YEAR)
    grown = base_rate * (1 + p["gdp_growth"]) ** ((growth_year - base) * p["vot_exponent"])
    return _rebase(grown, base, s["price_year"], p["indices"])


def _igedd_vot(s: dict[str, Any], a: dict[str, Any], year: int, p: dict[str, Any]) -> float | None:
    """IGEDD pp. 40–43 sensitivity: Tableau 5 short-distance (€2022) or DGITM interurban bands."""
    if s.get("fr_interurban_mode"):
        # IGEDD §3.1.2 pp. 40–43 keeps DGITM's interurban car/coach mode, purpose & distance bands.
        return _dgitm_vot(s, a, year, p)
    base = int(p["bases"]["vot_igedd_sensitivity"])
    if year < base or year > VOT_RESIDUAL_END_YEAR:
        return None
    area = "idf" if s.get("ile_de_france") else "national"
    growth_year = min(year, VOT_HORIZON_YEAR)
    grown = p["vot_igedd_sensitivity"][area] * (1 + p["gdp_growth"]) ** (
        (growth_year - base) * p["vot_exponent"]
    )
    return _rebase(grown, base, s["price_year"], p["indices"])


def _operating_cost_central_range(
    s: dict[str, Any], a: dict[str, Any], year: int, p: dict[str, Any], case: str,
) -> float | None:
    """Local contract cost or Cerema [2, 6] €2015/veh-km bounds (low BCR takes upper bound)."""
    if a.get("local_operating_cost") is not None:
        return a["local_operating_cost"]
    if "local_operating_cost" in _unavailable_money(a):
        return None
    if case == "central" or s["scenario"] in {"ps3", "ps4"} or s.get("mode", "bus") != "bus":
        return None
    km = _added_bus_vehicle_km(s, a)
    if km is None:
        return None
    rate = p["opex_bounds"][1 if case == "low" else 0]
    base = int(p["bases"]["opex_bounds"])
    trend = "opex_tcsp_growth" if s.get("fr_tcsp_network") == "with_tcsp" else "opex_growth"
    value = rate * km * (1 + p[trend]) ** (year - base)
    return _rebase(value, base, s["price_year"], p["indices"])


def _bus_vehicle_emission_factor(a: Mapping[str, Any]) -> float | None:
    """DGITM IV.6 §2 bus emission factor in kgCO2e per vehicle-km."""
    cited = a.get("fr_bus_emission_factor")
    if isinstance(cited, Mapping):
        rate = cited.get("kg_co2e_per_vehicle_km")
        has_citation = all(
            isinstance(cited.get(field), str) and bool(cited[field].strip())
            for field in ("source_title", "url", "table_page")
        )
        if rate is not None and has_citation:
            value = float(rate)
            if isfinite(value) and value >= 0:
                return value
        return None
    for key in ("bus_kgco2e_per_vehicle_km", "fr_bus_kgco2e_per_vehicle_km"):
        if a.get(key) is not None:
            return float(a[key])
    for energy_key, ef_key in (
        ("bus_energy_per_vehicle_km", "bus_energy_kgco2e_per_unit"),
        ("fr_bus_energy_per_vehicle_km", "fr_bus_energy_kgco2e_per_unit"),
    ):
        if a.get(energy_key) is not None and a.get(ef_key) is not None:
            return float(a[energy_key]) * float(a[ef_key])
    items = a.get("fr_bus_energy_factors")
    if isinstance(items, Iterable) and not isinstance(items, (str, bytes, Mapping)):
        total = 0.0
        seen = False
        for entry in items:
            if not isinstance(entry, Mapping):
                return None
            energy, ef = entry.get("energy_per_vehicle_km"), entry.get("kgco2e_per_unit")
            if energy is None or ef is None:
                return None
            total += float(energy) * float(ef)
            seen = True
        if seen:
            return total
    return None


def _added_bus_vehicle_km(s: Mapping[str, Any], a: Mapping[str, Any]) -> float | None:
    if s.get("mode", "bus") != "bus":
        return None
    if a.get("additional_vehicle_km") is not None:
        return float(a["additional_vehicle_km"])
    if a.get("service_km_after") is not None and a.get("service_km_before") is not None:
        return float(a["service_km_after"]) - float(a["service_km_before"])
    if (
        a.get("frequency_scales_service_km")
        and a.get("service_km_before") is not None
        and a.get("frequency_before")
        and a.get("frequency_after") is not None
    ):
        return float(a["service_km_before"]) * (
            float(a["frequency_after"]) / float(a["frequency_before"]) - 1.0
        )
    return None


def _car_bus_vehicle_tonnes(
    s: Mapping[str, Any], a: Mapping[str, Any],
) -> tuple[float | None, str | None]:
    """DGITM IV.6 §2 net CO2 balance on displaced car veh-km and added bus veh-km."""
    if a.get("net_tonnes_saved") is not None:
        return float(a["net_tonnes_saved"]), None
    if s.get("mode", "bus") != "bus":
        return None, "Needs reviewed net emissions covering the added service mix."
    car_km = a.get("removed_car_km")
    bus_km = _added_bus_vehicle_km(s, a)
    if car_km is None or bus_km is None:
        return None, (
            "Needs displaced car vehicle-km and added bus vehicle-km "
            "with vehicle energy/emission factors (DGITM IV.6 §2)."
        )
    car_km_val = float(car_km)
    bus_km_val = float(bus_km)
    car_tonnes = (
        0.0 if car_km_val == 0 else car_km_val * CAR_OPERATING_FACTOR_KG_PER_KM / 1000.0
    )
    if bus_km_val == 0:
        return car_tonnes, None
    bus_ef = _bus_vehicle_emission_factor(a)
    if bus_ef is None:
        return None, (
            "Needs a cited emissions factor or bus vehicle energy consumption and fuel "
            "emission factor per vehicle-km (DGITM IV.6 §2); active ADEME bus factors are "
            "per passenger-km only."
        )
    return car_tonnes - bus_km_val * bus_ef / 1000.0, None


def _tonnes(s: dict[str, Any], a: dict[str, Any]) -> float | None:
    return _car_bus_vehicle_tonnes(s, a)[0]


def _quinet_2025_price(year: int, target: int | str | None, p: dict[str, Any]) -> float | None:
    """Quinet 2025 + CS ESE avis 2025-2 p. 1: 3.2%/yr from 2025, flat €771.30/t from 2060."""
    ref_year = int(p["carbon_year"])
    if year < ref_year:
        return None
    plateau = p["carbon_plateau"]
    plateau_year = int(plateau["from_year"])
    if year >= plateau_year:
        amount = float(plateau["price"])
        base = p["bases"]["carbon_plateau"]
    else:
        amount = float(p["carbon"]) * (1 + p["carbon_growth"]) ** (year - ref_year)
        base = p["bases"]["carbon"]
    return _rebase(amount, base, target, p["indices"])


def _quinet_2019_price(year: int, target: int | str | None, p: dict[str, Any]) -> float | None:
    """DGITM V.2 p. 4 §3.2 Quinet 2019: linear 2018-2030-2040, +4.5%/yr to 2060, flat >= 2060."""
    table = p["carbon_quinet_2019_sensitivity"]
    anchors = {int(y): float(v) for y, v in table["anchors"].items()}
    if year < 2018:
        return None
    if year >= 2060:
        amount = anchors[2060]
    elif year in anchors:
        amount = anchors[year]
    elif year < 2030:
        amount = anchors[2018] + (anchors[2030] - anchors[2018]) * (year - 2018) / (2030 - 2018)
    elif year < 2040:
        amount = anchors[2030] + (anchors[2040] - anchors[2030]) * (year - 2030) / (2040 - 2030)
    elif year < 2050:
        amount = anchors[2040] * (1 + table["annual_growth_after_2040"]) ** (year - 2040)
    else:
        amount = anchors[2050] * (1 + table["annual_growth_after_2040"]) ** (year - 2050)
    return _rebase(amount, p["bases"]["carbon_quinet_2019_sensitivity"], target, p["indices"])


def _carbon_central(
    s: dict[str, Any], a: dict[str, Any], tonnes: float | None, year: int, p: dict[str, Any],
) -> float | None:
    if "carbon_price" in _unavailable_money(a):
        return None
    if not tonnes:
        return tonnes
    local = a.get("carbon_price")
    rate = local if local is not None else _quinet_2025_price(year, s["price_year"], p)
    return None if rate is None else tonnes * rate


NOISE_DENSE_CATEGORY = {
    ("motorway", True): "motorway",
    ("motorway", False): "motorway",
    ("motorway", None): "motorway",
    ("national_departmental", True): "urban",
    ("national_departmental", False): "nonurban",
    ("communal", True): "urban",
    ("communal", False): "nonurban",
}


def _dense_noise_multipliers(
    segment: Mapping[str, Any], dense_cfg: Mapping[str, Any],
) -> tuple[float, float] | None:
    """DGITM V.2 p. 5 §3.3 marginal dense-traffic multipliers (>80% route capacity)."""
    cap_share = segment.get("capacity_share")
    if cap_share is None:
        return None
    if cap_share <= float(dense_cfg["capacity_share_threshold"]):
        return 1.0, 1.0
    if segment.get("basis") != "marginal":
        return None
    category = NOISE_DENSE_CATEGORY.get((segment.get("road"), segment.get("urban_road")))
    if category is None:
        return None
    factors = dense_cfg[category]
    return float(factors["vl"]), float(factors["pl"])


def _noise_segment_eur_2015_per_1000(segment: Mapping[str, Any], p: dict[str, Any]) -> float | None:
    """DGITM V.2 pp. 5–6 §3.3 road noise cost in €2015/1000 veh-km before GDP scaling."""
    basis = segment.get("basis")
    vl_km, pl_km = segment.get("vl_km_saved"), segment.get("pl_km_saved")
    road_table = p["noise"].get(segment.get("road"), {}).get(segment.get("density"))
    if road_table is None or vl_km is None or pl_km is None or basis not in ("mean", "marginal"):
        return None
    if vl_km == 0 and pl_km == 0:
        return 0.0
    multipliers = _dense_noise_multipliers(segment, p["noise_dense_traffic"])
    if multipliers is None:
        return None
    vl_mult, pl_mult = multipliers
    return vl_km * road_table[f"{basis}_vl"] * vl_mult + pl_km * road_table[f"{basis}_pl"] * pl_mult


def _noise(s: dict[str, Any], a: dict[str, Any], year: int, p: dict[str, Any]) -> float | None:
    """DGITM V.2 pp. 5–6 §3.3 road noise benefit across all segments, 2015–2070."""
    exposure = a.get("fr_noise_segments")
    if exposure is None or s.get("externalities_assessed_locally"):
        return None
    costs = [_noise_segment_eur_2015_per_1000(segment, p) for segment in exposure]
    if any(cost is None for cost in costs):
        return None
    total_per_1000 = sum(cast("list[float]", costs))
    if total_per_1000 == 0:
        return 0.0
    if not 2015 <= year <= 2070:
        return None
    base = int(p["bases"]["noise"])
    annual_eur_2015 = (total_per_1000 / 1000.0) * (1 + p["noise_gdp_growth"]) ** (year - base)
    return _rebase(annual_eur_2015, base, s["price_year"], p["indices"])


def _external_table(
    s: dict[str, Any], a: dict[str, Any], year: int, p: dict[str, Any], noise: float | None,
) -> float | None:
    """Cerema air plus DGITM noise in the appraisal price base."""
    group = s.get("geography_class")
    car_km, bus_km = a.get("removed_car_km"), a.get("additional_vehicle_km")
    if group not in p["air"] or None in (noise, car_km, bus_km):
        return None
    car, bus = p["air"][group]
    value = (car * car_km - bus * bus_km) / 100
    base = p["bases"]["air"]
    factor = a.get("external_real_value_factor")
    if value and year != int(base) and factor is None:
        return None
    air = _rebase(value * (factor or 1), base, s["price_year"], p["indices"])
    return None if air is None else air + noise


VAT_RECOVERED_FUELS = frozenset({"hgv_after_refund", "professional_diesel", "professional_gnv"})


def _reviewed_duty_override(item: Mapping[str, Any]) -> float | None:
    value = item.get("evaluation_duty_per_unit")
    return None if value is None else float(value)


def _statutory_duty_and_base(
    item: Mapping[str, Any], year: int, eval_year: int | None, p: dict[str, Any],
) -> tuple[float | None, int | None, str | None]:
    """V.8 pp. 1, 15–16 & SDES Fig. A6-2: TICPE excise duty and its price year."""
    fuel = item["fuel"]
    override = _reviewed_duty_override(item)
    if override is not None:
        if eval_year is None:
            return None, None, f"Needs a fiscal evaluation year for {fuel} in {year}."
        base_year = (
            _year_key(item["price_year"])
            if item.get("price_year") is not None
            else _year_key(eval_year)
        )
        if override != 0 and _index_level(p["indices"], base_year) is None:
            return None, None, f"Needs a fiscal evaluation year for {fuel} in {year}."
        return override, base_year, None
    eff_year = int(eval_year) if eval_year is not None else year
    missing = f"Needs a documented annual {fuel} fuel-tax rate for {eff_year}."
    if eff_year == 2018:
        duty = p["fuel_duty_2018"].get(fuel)
        if duty is None:
            return None, None, missing
        return float(duty), int(p["bases"]["fuel_duty_2018"]), None
    if eff_year in (2023, 2024):
        zone = item.get("zone")
        zone_rates = p["fuel_duty_2023_2024"].get(zone) if zone is not None else None
        if zone_rates is None or fuel not in zone_rates:
            return None, None, missing
        return float(zone_rates[fuel]) / 100.0, eff_year, None
    return None, None, missing


def _statutory_fuel_unit_tax(
    item: Mapping[str, Any], year: int, eval_year: int | None, target: int | str | None,
    p: dict[str, Any],
) -> tuple[float | None, str | None]:
    """V.8 pp. 1, 7, 15–16: statutory TICPE duty only (VAT belongs in the supplied VAT base)."""
    duty, price_base, err = _statutory_duty_and_base(item, year, eval_year, p)
    if err is not None or duty is None or price_base is None:
        return None, err
    rate_eur_per_l = _rebase(duty, price_base, target, p["indices"])
    if rate_eur_per_l is None:
        return None, "Needs a CPI conversion for fuel taxes."
    return rate_eur_per_l, None


def _trajectory_fuel_unit_tax(
    basis: str, item: Mapping[str, Any], year: int, eval_year: int | None,
    target: int | str | None, p: dict[str, Any],
) -> tuple[float | None, str | None]:
    """DGITM II Tableaux 3/14 & V.8 p. 1, 15–16: anchors, constant spans, or held eval rates."""
    fuel = item["fuel"]
    scenario_table = p["fuel_tax_trajectory"].get(basis)
    is_map = isinstance(scenario_table, Mapping)
    duties = scenario_table.get("duty", {}).get(fuel) if is_map else None
    vats = scenario_table.get("vat", {}).get(fuel) if is_map else None
    unit_scale = 1000.0 if fuel == "electricity" else 1.0
    if isinstance(duties, Mapping) and isinstance(vats, Mapping):
        anchors = sorted({int(y) for y in duties} & {int(y) for y in vats})
        if anchors and anchors[0] <= year <= anchors[-1]:
            anchor_key: str | None = None
            if year in anchors:
                anchor_key = str(year)
            else:
                prev_key = str(max(a for a in anchors if a < year))
                next_key = str(min(a for a in anchors if a > year))
                if duties[prev_key] == duties[next_key] and vats[prev_key] == vats[next_key]:
                    anchor_key = prev_key
            if anchor_key is not None:
                raw = float(duties[anchor_key]) / unit_scale + float(vats[anchor_key])
                rebased = _rebase(raw, p["bases"]["fuel_tax_trajectory"], target, p["indices"])
                if rebased is None:
                    return None, "Needs a CPI conversion for fuel taxes."
                return rebased, None

    # V.8 p. 1 & pp. 15–16: where no multi-year rule applies, hold evaluation-date duty + VAT.
    if eval_year is None:
        return None, f"Needs a fiscal evaluation year for {fuel} in {year}."
    duty, price_base, err = _statutory_duty_and_base(item, year, eval_year, p)
    if err is not None or duty is None or price_base is None:
        return None, err
    if fuel in VAT_RECOVERED_FUELS:
        vat = 0.0
    else:
        pre_duty = item.get("pre_duty_price_per_unit")
        if pre_duty is None:
            return None, f"Needs the {year} pre-duty {fuel} price in {price_base} euros for VAT."
        vat_rate = float(
            p["electricity_vat"]["standard"] if fuel == "electricity" else p["vat_rates"]["general"]
        )
        vat = vat_rate * (float(pre_duty) + duty)
    rebased = _rebase(duty + vat, price_base, target, p["indices"])
    if rebased is None:
        return None, "Needs a CPI conversion for fuel taxes."
    return rebased, None


def _electricity_subscription_vat(
    year: int, subscription: float, eligible: float | None, p: dict[str, Any],
) -> tuple[float | None, str | None]:
    """Loi 2025-127 art. 20 & DGITM V.8 p. 16: 5.5% up to 2025-07-31, 20% from 2025-08-01."""
    electricity = p["electricity_vat"]
    change_year = date.fromisoformat(electricity["change_date"]).year
    reduced_rate = float(electricity["fixed_reduced_before"])
    standard_rate = float(electricity["standard"])
    if year < change_year:
        reduced_base = subscription if eligible is None else float(eligible)
        standard_base = subscription - reduced_base
    elif year == change_year:
        # In the 2025 transition year, a zero net base can mask offsetting 5.5% and 20% shifts.
        if eligible is None:
            return None, (
                "Needs the pre-2025-08-01 reduced-rate subscription base for the VAT transition."
            )
        reduced_base = float(eligible)
        standard_base = subscription - reduced_base
    else:
        reduced_base = 0.0
        standard_base = subscription
    return reduced_base * reduced_rate + standard_base * standard_rate, None


def _tax_loss(
    s: dict[str, Any], a: dict[str, Any], year: int, p: dict[str, Any],
) -> tuple[float | None, str | None]:
    """V.8 pp. 2, 15–16 & Loi 2025-127 art. 20: fuel taxes + indirect basket VAT - direct VAT."""
    a_unavail = _unavailable_money(a)
    if "public_tax_loss" in a_unavail:
        return None, a_unavail["public_tax_loss"]
    reviewed = a.get("public_tax_loss")
    if reviewed is not None:
        return reviewed, None
    quantity = a.get("fr_fuel_quantities_saved")
    if quantity is None:
        return None, "Needs a complete inventory of fuel quantities."
    basis = a.get("fr_fuel_tax_basis")
    eval_year = s.get("fr_fuel_tax_evaluation_year")
    target = s["price_year"]
    fuel_receipts = 0.0
    for item in quantity:
        volume = item["quantity_saved"]
        if not volume:
            continue
        fuel = item["fuel"]
        if basis == "statutory":
            rate, err = _statutory_fuel_unit_tax(item, year, eval_year, target, p)
        elif basis in ("ams", "ame"):
            rate, err = _trajectory_fuel_unit_tax(basis, item, year, eval_year, target, p)
        else:
            rate, err = None, f"Needs a documented annual {fuel} fuel-tax rate for {year}."
        if err is not None or rate is None:
            return None, err
        fuel_receipts += rate * volume

    change_year = date.fromisoformat(p["electricity_vat"]["change_date"]).year
    required_keys = [
        "fr_general_vat_base_change_ht",
        "fr_pt_vat_base_change_ht",
        "fr_electricity_fixed_base_change_ht",
        "fr_electricity_usage_base_change_ht",
        "fr_household_transport_spend_change_ttc",
        "fr_other_tax_receipts_change",
    ]
    if year <= change_year:
        required_keys.append("fr_electricity_fixed_reduced_base_change_ht")
    for key in required_keys:
        if key in a_unavail:
            return None, a_unavail[key]
    spending = a.get("fr_household_transport_spend_change_ttc")
    other = a.get("fr_other_tax_receipts_change")
    general, transit, subscription, usage = (a.get(f"fr_{key}_base_change_ht") for key in (
        "general_vat", "pt_vat", "electricity_fixed", "electricity_usage",
    ))
    if None in (general, transit, subscription, usage, spending, other):
        return None, REASONS["public_tax_loss"]

    sub_vat, sub_err = _electricity_subscription_vat(
        year, float(subscription), a.get("fr_electricity_fixed_reduced_base_change_ht"), p,
    )
    if sub_err is not None or sub_vat is None:
        return None, sub_err

    vat = p["vat_rates"]
    electricity = p["electricity_vat"]
    direct_vat = (
        general * vat["general"]
        + transit * vat["public_transport"]
        + usage * electricity["standard"]
        + sub_vat
    )
    basket_vat = spending * vat["household_basket"] / (1 + vat["household_basket"])
    return fuel_receipts + basket_vat - direct_vat - other, None


def _prepare_annual_quantities(s: dict[str, Any], a: dict[str, Any]) -> dict[str, Any]:
    a = dict(a)
    if s.get("mode", "bus") != "bus":
        # Only reviewed all-mode forecasts can support mixed-mode quantities.
        for key in (
            "service_km_before", "service_km_after", "additional_vehicle_km",
            "added_bus_passenger_km", "bus_trip_km", "frequency_scales_service_km",
        ):
            a.pop(key, None)
    if (
        a.get("baseline_passengers") is None
        and a.get("target_population") is not None
        and a.get("baseline_journeys_per_person") is not None
    ):
        a["baseline_passengers"] = a["target_population"] * a["baseline_journeys_per_person"]
    return a


def _derive_distance_quantities(a: dict[str, Any], trips: float | None) -> None:
    # Passenger-km and vehicle-km stay distinct, induced trips included.
    if trips is not None:
        if a.get("added_bus_passenger_km") is None and a.get("bus_trip_km") is not None:
            a["added_bus_passenger_km"] = trips * a["bus_trip_km"]
        share, distance = a.get("displaced_car_share"), a.get("displaced_car_trip_km")
        if a.get("removed_car_passenger_km") is None and share is not None and distance is not None:
            a["removed_car_passenger_km"] = trips * share * distance
    car_pkm = a.get("removed_car_passenger_km")
    if a.get("removed_car_km") is None and car_pkm is not None:
        occupancy = a.get("displaced_car_occupancy")
        if car_pkm == 0:
            a["removed_car_km"] = 0.0
        elif occupancy is not None:
            a["removed_car_km"] = car_pkm / occupancy


def _flows(
    s: dict[str, Any], raw_a: dict[str, Any], year: int, p: dict[str, Any], case: str,
) -> dict[str, float | None]:
    a = _prepare_annual_quantities(s, raw_a)
    trips = _elasticity_demand(s, a, year, p, case=case)
    _derive_distance_quantities(a, trips)
    hours = _hours(s, a, p)
    vot = _dgitm_vot(s, a, year, p)
    time = None
    if trips is not None and hours is not None and vot is not None:
        # Rule of half: existing riders gain the full saving, new riders half.
        time = (a["baseline_passengers"] + trips / 2) * hours * vot
    fare = a.get("local_fare_per_trip")
    tonnes = _tonnes(s, a)
    noise = _noise(s, a, year, p)
    table = _external_table(s, a, year, p, noise)
    a_unavail = _unavailable_money(a)
    external = a.get("net_other_external_benefits")
    if "net_other_external_benefits" in a_unavail:
        external = None
    elif not s.get("externalities_assessed_locally"):
        external = None if table is None or external is None else table + external
    return {
        "additional_trips": trips,
        "time_benefit": time,
        "vot": vot,
        "hours_saved_per_trip": hours,
        "operating_cost": _operating_cost_central_range(s, a, year, p, case),
        "fare_revenue": None if trips is None or fare is None else trips * fare,
        "net_tonnes_saved": tonnes,
        "carbon_benefit": _carbon_central(s, a, tonnes, year, p),
        "external_benefit": external,
        "external_table_benefit": table,
        "noise_benefit": noise,
    }


def _annual_inputs(s: dict[str, Any], year: int) -> dict[str, Any]:
    forecasts = s["forecasts"]
    return (forecasts[year] if year in forecasts else s.get("annual")) or {}


def _horizon(s: dict[str, Any], p: dict[str, Any]) -> int:
    return int(s.get("years") or p["period_by_asset"].get(s.get("fr_asset_type"), p["period"]))


def _benefit_gap_reason(
    flows: Mapping[str, float | None], a: Mapping[str, Any], year: int,
) -> str | None:
    a_unavail = _unavailable_money(a)
    if flows["time_benefit"] is None and flows["vot"] is None and year > VOT_RESIDUAL_END_YEAR:
        return _vot_horizon_reason(year)
    if flows["carbon_benefit"] is None and "carbon_price" in a_unavail:
        return a_unavail["carbon_price"]
    if flows["external_benefit"] is None and "net_other_external_benefits" in a_unavail:
        return a_unavail["net_other_external_benefits"]
    return None


def _cost_gap_reason(
    flows: Mapping[str, float | None], a: Mapping[str, Any], later_cap_missing: str | None,
) -> str | None:
    a_unavail = _unavailable_money(a)
    if flows["operating_cost"] is None and "local_operating_cost" in a_unavail:
        return a_unavail["local_operating_cost"]
    if flows["fare_revenue"] is None and "local_fare_per_trip" in a_unavail:
        return a_unavail["local_fare_per_trip"]
    return later_cap_missing


def appraise_case(s: dict[str, Any], p: dict[str, Any], case: str) -> dict[str, Any]:
    """Opening-year flows and lifetime present values for one sensitivity case."""
    years = _horizon(s, p)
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
    tax_gaps: dict[int, str] = {}
    benefit_gaps: dict[int, str] = {}
    cost_gaps: dict[int, str] = {}
    opening_unavail: dict[str, str] = {}
    for t in range(1, years + 1):
        year = s["opening_year"] + t - 1
        a = _annual_inputs(s, year)
        a_unavail = _unavailable_money(a)
        flows = _flows(s, a, year, p, case)
        tax, reason = _tax_loss(s, a, year, p)
        if reason:
            tax_gaps[year] = reason
        if t == 1:
            first = {**flows, "public_tax_loss": tax}
            opening_unavail = a_unavail
        factor /= 1 + _band(discount, t)
        components = [flows[k] for k in ("time_benefit", "carbon_benefit", "external_benefit")]
        if None not in components:
            benefits.append(sum(components) * factor)
        elif b_reason := _benefit_gap_reason(flows, a, year):
            benefit_gaps[year] = b_reason
        operating, fares = flows["operating_cost"], flows["fare_revenue"]
        later_cap_present = "later_capital_cost" in a
        later_cap = a.get("later_capital_cost")
        later_cap_reason = a_unavail.get("later_capital_cost") or (
            "Needs documented later capital cost for every appraisal year."
            if later_cap_present and later_cap is None
            else None
        )
        later_cap_val = (
            None if later_cap_reason else (0.0 if later_cap is None else float(later_cap))
        )
        if (
            operating is None
            or fares is None
            or s.get("public_contract") is not True
            or tax is None
            or later_cap_val is None
        ):
            if s.get("public_contract") is True and (
                c_reason := _cost_gap_reason(flows, a, later_cap_reason)
            ):
                cost_gaps[year] = c_reason
            continue
        gross = operating + later_cap_val * capital_factor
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
    if result["vot"] is None and s["opening_year"] > VOT_RESIDUAL_END_YEAR:
        horizon_reason = _vot_horizon_reason(s["opening_year"])
        result["unavailable"]["vot"] = horizon_reason
        if result["time_benefit"] is None:
            result["unavailable"]["time_benefit"] = horizon_reason
    for flow_field, input_key in (
        ("operating_cost", "local_operating_cost"),
        ("fare_revenue", "local_fare_per_trip"),
        ("carbon_benefit", "carbon_price"),
        ("external_benefit", "net_other_external_benefits"),
    ):
        if result[flow_field] is None and input_key in opening_unavail:
            result["unavailable"][flow_field] = opening_unavail[input_key]
    if s["opening_year"] in tax_gaps:
        result["unavailable"]["public_tax_loss"] = tax_gaps[s["opening_year"]]
    s_unavail = _unavailable_money(s)
    if benefit_gaps:
        b_reason = next(iter(benefit_gaps.values()))
        for field in ("pv_benefits", "npv", "bcr"):
            if result[field] is None:
                result["unavailable"][field] = b_reason
    if "capital_cost" in s_unavail:
        for field in ("pv_costs", "pv_net_public_expenditure", "npv", "bcr"):
            if result[field] is None:
                result["unavailable"][field] = s_unavail["capital_cost"]
    if "residual_value" in s_unavail:
        for field in ("pv_costs", "npv", "bcr"):
            if result[field] is None:
                result["unavailable"][field] = s_unavail["residual_value"]
    if cost_gaps and s.get("public_contract") is True:
        c_reason = next(iter(cost_gaps.values()))
        for field in ("pv_costs", "pv_net_public_expenditure", "npv", "bcr"):
            if result[field] is None:
                result["unavailable"][field] = c_reason
    if tax_gaps and s.get("public_contract") is True:
        reason = f"Incomplete public tax receipts. {next(iter(tax_gaps.values()))}"
        for field in ("pv_costs", "pv_net_public_expenditure", "npv", "bcr"):
            if result[field] is None:
                result["unavailable"][field] = reason
    return result


def _unavailable_case(reason: str) -> dict[str, Any]:
    fields = (*FLOW_FIELDS, *LIFETIME_FIELDS)
    result: dict[str, Any] = dict.fromkeys(fields)
    _explain(result, fields, dict.fromkeys(fields, reason))
    return result


def _named_result(field: str, value: float | None, reason: str) -> dict[str, Any]:
    entry: dict[str, Any] = {field: value, "unavailable": {}}
    if value is None:
        entry["unavailable"][field] = reason
    return entry


def _dgitm_discount_sensitivities(s: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    """DGITM V.4 pp. 5–7 flat discount sensitivities (4%, 4.5%, 2.5% + 2% * beta)."""
    years = _horizon(s, p)
    rules = p["discount_dgitm_sensitivity"]
    beta = rules["beta"]["regional" if s["scenario"] == "ps3" else "urban"]
    rates = {
        "dgitm_discount_non_systemic": rules["non_systemic"],
        "dgitm_discount_elementary_systemic": rules["elementary_systemic"],
        "dgitm_discount_parameterised": (
            rules["parameterised_intercept"] + beta * rules["parameterised_beta_coefficient"]
        ),
    }
    annual_totals: list[float | None] = []
    benefit_gaps: list[str] = []
    for t in range(1, years + 1):
        year = s["opening_year"] + t - 1
        a = _annual_inputs(s, year)
        flows = _flows(s, a, year, p, "central")
        parts = (flows["time_benefit"], flows["carbon_benefit"], flows["external_benefit"])
        if None in parts:
            annual_totals.append(None)
            if gap := _benefit_gap_reason(flows, a, year):
                benefit_gaps.append(gap)
        else:
            annual_totals.append(sum(cast("tuple[float, ...]", parts)))
    if None in annual_totals:
        reason = benefit_gaps[0] if benefit_gaps else REASONS["pv_benefits"]
        return {
            name: _named_result("pv_benefits", None, reason) for name in rates
        }
    out: dict[str, Any] = {}
    for name, rate in rates.items():
        pv = sum(
            val / ((1 + rate) ** t)
            for t, val in enumerate(cast("list[float]", annual_totals), start=1)
        )
        out[name] = _named_result("pv_benefits", pv, REASONS["pv_benefits"])
    return out


def _cour_des_comptes_elasticity_sensitivities(
    s: dict[str, Any], p: dict[str, Any],
) -> dict[str, Any]:
    """Cour des comptes 2025 p. 138 Tableau 15 supply elasticity bounds for urban bus networks."""
    default_reason = "Needs a reviewed scheme and an applicable source category."
    if s.get("mode", "bus") != "bus" or not s.get("fr_tcu_network_size"):
        return {
            f"cour_des_comptes_elasticity_{bound}": _named_result(
                "additional_trips", None, default_reason,
            )
            for bound in RANGE
        }
    network = s["fr_tcu_network_size"]
    row = p["elasticity_fr_sensitivity"].get(network, {})
    year = s["opening_year"]
    a = _prepare_annual_quantities(s, _annual_inputs(s, year))
    out: dict[str, Any] = {}
    for bound in RANGE:
        elasticity = row.get(bound)
        trips = _elasticity_demand(s, a, year, p, override=elasticity, use_override=True)
        reason = row.get("reason") or REASONS["additional_trips"]
        out[f"cour_des_comptes_elasticity_{bound}"] = _named_result(
            "additional_trips", trips, reason,
        )
    return out


def _cerema_opex_growth_sensitivities(s: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    """Cerema 2021 pp. 128–129 historical OpEx real-growth bounds (with vs without TCSP)."""
    default_reason = "Needs a reviewed scheme and an applicable source category."
    trend = p["opex_growth_high_sensitivity"].get(s.get("fr_tcsp_network"))
    if s.get("mode", "bus") != "bus" or s["scenario"] not in {"ps1", "ps2"} or trend is None:
        return {
            f"cerema_growth_cost_{bound}": _named_result("operating_cost", None, default_reason)
            for bound in RANGE
        }
    year = s["opening_year"]
    a = _prepare_annual_quantities(s, _annual_inputs(s, year))
    local_reason = _unavailable_money(a).get("local_operating_cost")
    out: dict[str, Any] = {}
    for bound, idx in (("low", 0), ("high", 1)):
        if a.get("local_operating_cost") is not None:
            cost = a["local_operating_cost"]
        elif local_reason:
            cost = None
        else:
            km = _added_bus_vehicle_km(s, a)
            if km is None:
                cost = None
            else:
                base = int(p["bases"]["opex_bounds"])
                raw = p["opex_bounds"][idx] * km * (1 + trend) ** (year - base)
                cost = _rebase(raw, base, s["price_year"], p["indices"])
        out[f"cerema_growth_cost_{bound}"] = _named_result(
            "operating_cost", cost, local_reason or REASONS["operating_cost"],
        )
    return out


def _tcu_opex_sensitivities(s: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    """Cour des comptes 2025 pp. 125–126 bus-only AOM OpEx benchmarks (tiers A, B, C)."""
    default_reason = "Needs a reviewed scheme and an applicable source category."
    tier = s.get("fr_tcu_tier")
    if (
        s.get("mode", "bus") != "bus"
        or s["scenario"] not in {"ps1", "ps2"}
        or tier not in {"a", "b", "c"}
    ):
        return {
            "tcu_opex_2022": _named_result("operating_cost", None, default_reason),
            "tcu_charges_2019": _named_result(
                "operating_cost_including_depreciation", None, default_reason,
            ),
        }
    year = s["opening_year"]
    a = _prepare_annual_quantities(s, _annual_inputs(s, year))
    km = _added_bus_vehicle_km(s, a)
    trend = p["opex_tcsp_growth"] if s.get("fr_tcsp_network") == "with_tcsp" else p["opex_growth"]
    local_opex = a.get("local_operating_cost")
    local_reason = _unavailable_money(a).get("local_operating_cost")
    if local_opex is not None:
        opex_2022: float | None = local_opex
        charges_2019: float | None = None
    elif local_reason or km is None:
        opex_2022 = charges_2019 = None
    else:
        base_2022 = int(p["bases"]["opex_tcu_2022"])
        opex_2022 = _rebase(
            p["opex_tcu_2022"][tier] * km * (1 + trend) ** (year - base_2022),
            base_2022, s["price_year"], p["indices"],
        )
        base_2019 = int(p["bases"]["opex_tcu_2019"])
        charges_2019 = _rebase(
            p["opex_tcu_2019"][tier] * km * (1 + trend) ** (year - base_2019),
            base_2019, s["price_year"], p["indices"],
        )
    return {
        "tcu_opex_2022": _named_result(
            "operating_cost", opex_2022, local_reason or REASONS["operating_cost"],
        ),
        "tcu_charges_2019": _named_result(
            "operating_cost_including_depreciation", charges_2019, default_reason,
        ),
    }


def _named_cases(s: dict[str, Any] | None, p: dict[str, Any]) -> dict[str, Any]:
    """Evaluate each named official sensitivity directly from its source rules."""
    results = {
        name: _named_result(field, None, NO_SCHEME)
        for name, field in NAMED_CHECKS.items()
    }
    if s is None:
        return results
    year = s["opening_year"]
    opening_raw = _annual_inputs(s, year)
    opening_a = _prepare_annual_quantities(s, opening_raw)

    igedd_reason = _vot_horizon_reason(year) if year > VOT_RESIDUAL_END_YEAR else REASONS["vot"]
    results["igedd_vot"] = _named_result(
        "vot", _igedd_vot(s, opening_a, year, p), igedd_reason,
    )

    # Quinet 2019 sensitivity is strictly independent of any local carbon_price.
    trips = _elasticity_demand(s, opening_a, year, p, case="central")
    _derive_distance_quantities(opening_a, trips)
    tonnes = _tonnes(s, opening_a)
    q19_rate = _quinet_2019_price(year, s["price_year"], p)
    q19_benefit = (
        tonnes if not tonnes else (None if q19_rate is None else tonnes * q19_rate)
    )
    results["quinet_2019_carbon"] = _named_result(
        "carbon_benefit", q19_benefit, REASONS["carbon_benefit"],
    )

    results.update(_dgitm_discount_sensitivities(s, p))
    results.update(_cour_des_comptes_elasticity_sensitivities(s, p))
    results.update(_cerema_opex_growth_sensitivities(s, p))
    results.update(_tcu_opex_sensitivities(s, p))
    return results


def _pending_claims(
    field: str, p: dict[str, Any], scenario: str | None, mode: str | None,
) -> tuple[str, ...]:
    """Production-specific claims admitted as UNVERIFIED for one calculation."""
    if scenario is None or mode is None:
        return ()
    return null_reasons.pending_claims(
        field, scenario, mode, aom_proof=p.get("aom_scope_proof", ()), p=p,
    )


def appraise(
    scheme: dict[str, Any] | None,
    p: dict[str, Any],
    *,
    inventory_checked: bool = False,
    scenario: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """Central result with a ``sensitivity`` object holding all three cases.

    With no scheme and a checked inventory, each null carries the verifier's
    own generic reasons as proof. Production-specific claims are admitted as
    pending for the central and endpoint cases of this scenario and mode only;
    named parameter sensitivities get the generic proof alone.
    """
    if scheme is None:
        cases = {case: _unavailable_case(NO_SCHEME) for case in CASES}
        named = _named_cases(None, p)
    else:
        common = _money_inputs(_common_prices(scheme, p), p)
        cases = {case: appraise_case(common, p, case) for case in CASES}
        named = _named_cases(common, p)
    results = [(result, True) for result in cases.values()]
    results += [(result, False) for result in named.values()]
    for result, is_case in results:
        missing = {
            field: reason for field, reason in result["unavailable"].items()
            if result.get(field) is None
        }
        if scheme is None and inventory_checked:
            # Named sensitivities each use their own source rules: only the
            # inventory fact itself is proven there.
            result["verified_null"] = {
                field: (
                    generic_proof(field, mode) if is_case else (NO_SCHEME, APPRAISAL_REQUIRED)
                )
                for field in missing
            }
            pending = {
                field: claims for field in missing
                if is_case and (claims := _pending_claims(field, p, scenario, mode))
            }
            if pending:
                result["pending_null"] = pending
        elif missing:
            result["unverified"] = missing
    return {
        **cases["central"], "sensitivity": cases, "parameter_sensitivity": named,
    }


# --------------------------------------------------------------------------- j3


def _j3_emissions_balance(
    scheme: Mapping[str, Any],
    annual: Mapping[str, Any] | None,
    additional_trips: float | None,
) -> tuple[float | None, float | None, str | None]:
    """Net CO2 balance on displaced car veh-km and added bus veh-km (DGITM IV.6 §2)."""
    modal_shift_trips: float | None = None
    a = _prepare_annual_quantities(dict(scheme), annual or {})
    _derive_distance_quantities(a, additional_trips)
    raw_car_pkm = a.get("removed_car_passenger_km")
    car_trip_km = a.get("displaced_car_trip_km")
    if raw_car_pkm is not None and raw_car_pkm >= 0 and car_trip_km is not None and car_trip_km > 0:
        modal_shift_trips = float(raw_car_pkm) / float(car_trip_km)
    elif (
        a.get("displaced_car_share") is not None
        and additional_trips is not None
        and additional_trips >= 0
    ):
        modal_shift_trips = float(additional_trips) * float(a["displaced_car_share"])
    if annual is None:
        return (
            modal_shift_trips,
            None,
            "Needs displaced car vehicle-km and added bus vehicle-km "
            "with vehicle energy/emission factors (DGITM IV.6 §2).",
        )
    tonnes, reason = _car_bus_vehicle_tonnes(scheme, a)
    return modal_shift_trips, tonnes, reason


BUS_FACTOR_NO_KM = "Needs added bus vehicle-km (DGITM IV.6 §2)."
GROSS_BUS_SCREENED = (
    "Gross bus tonnes use screened added bus vehicle-km, outside the reviewed scheme inventory."
)


def _bus_factor_sensitivity(
    scheme: Mapping[str, Any] | None,
    annual: Mapping[str, Any] | None,
    additional_trips: float | None,
    p: Mapping[str, Any],
) -> dict[str, Any]:
    """Gross bus tonnes: added bus vehicle-km x min and max Guide CO2 factor / 1000."""
    km: float | None = None
    if scheme is not None and annual is not None:
        a = _prepare_annual_quantities(dict(scheme), dict(annual))
        _derive_distance_quantities(a, additional_trips)
        km = _added_bus_vehicle_km(scheme, a)
    factors = list(p["bus_vehicle_km_factor_sensitivity"].values())
    bounds = {"gross_bus_tonnes_low": min(factors), "gross_bus_tonnes_high": max(factors)}
    out: dict[str, Any] = {
        name: None if km is None else km * factor / 1000.0 for name, factor in bounds.items()
    }
    reason = NO_J3_ACTIVITY if scheme is None else BUS_FACTOR_NO_KM
    out["unavailable"] = {name: reason for name in bounds} if km is None else {}
    out["unverified"] = (
        {name: GROSS_BUS_SCREENED for name in bounds} if scheme is None else {}
    )
    return out


def _carbon_stats(
    scheme: dict[str, Any] | None,
    appraisal: dict[str, Any],
    p: dict[str, Any],
    _factors: dict[str, float] | None = None,
    *,
    screen: Mapping[str, Any] | None = None,
    inventory_checked: bool = False,
    mode: str | None = None,
) -> dict[str, Any]:
    """Opening-year displaced car trips, net tonnes (DGITM IV.6 §2) and Quinet value."""
    if scheme is not None:
        scheme = _money_inputs(_common_prices(scheme, p), p)
        year: int | None = _year_key(scheme["opening_year"])
        target: int | None = _year_key(p["price_year"])
    elif screen is not None:
        # Only the valuation basis comes from the screen. Its activity and
        # TCSP 393 hypothetical transfer are outside the reviewed inventory.
        raw_year = screen.get("carbon_valuation_year")
        if raw_year is None:
            raw_year = screen.get("opening_year")
        year = _year_key(raw_year)
        # The exhibit needs the screen's own documented price basis; an absent
        # or malformed one is not replaced by the national price year.
        target = _year_key(screen.get("price_year"))
    else:
        year = None
        target = _year_key(p["price_year"])
    historic = _quinet_2019_price(year, target, p) if None not in (year, target) else None
    price = _quinet_2025_price(year, target, p) if None not in (year, target) else None
    alternative: dict[str, Any] = {
        "carbon_price": historic,
        "co2_value_k": None,
        "unavailable": {},
        "unverified": {},
    }
    if historic is None:
        alternative["unavailable"]["carbon_price"] = (
            "Needs a Quinet 2019 value and CPI for the valuation year."
        )
        if year is not None and target is not None:
            # The verifier's own Quinet 2019 table and CPI give no value.
            proof = [alternative["unavailable"]["carbon_price"], QUINET_2019_PRODUCTION]
            if year < min(int(y) for y in p["carbon_quinet_2019_sensitivity"]["anchors"]):
                proof.append("The opening year precedes the Quinet 2019 trajectory.")
            alternative.setdefault("verified_null", {})["carbon_price"] = tuple(proof)
        elif year is not None:
            # A known year with no usable price basis: nothing is proven.
            alternative["unavailable"]["carbon_price"] = MISSING_BASIS
            alternative["unverified"]["carbon_price"] = MISSING_BASIS
    stats: dict[str, Any] = {
        "co2_saving_tonnes": None,
        "co2_value_k": None,
        "modal_shift_trips": None,
        "carbon_price": price,
        "unavailable": {},
        "unverified": {},
        "carbon_sensitivity": {"quinet_2019": alternative},
    }
    if mode == "bus":  # A bus-only factor: other service sets publish no block.
        stats["bus_factor_sensitivity"] = _bus_factor_sensitivity(None, None, None, p)
    why = stats["unavailable"]
    if scheme is None:
        for payload, fields in (
            (stats, ("co2_saving_tonnes", "co2_value_k", "modal_shift_trips")),
            (alternative, ("co2_value_k",)),
        ):
            for field in fields:
                payload["unavailable"][field] = NO_J3_ACTIVITY
                if inventory_checked:
                    trips = field == "modal_shift_trips"
                    reasons = J3_TRIPS_REASONS if trips else j3_emissions_reasons(mode)
                    payload.setdefault("verified_null", {})[field] = reasons
                    claims = _pending_claims("j3_emissions", p, "ps1", mode)
                    if claims and not trips:
                        payload.setdefault("pending_null", {})[field] = claims
                else:
                    payload["unverified"][field] = NO_J3_ACTIVITY
        if year is None or target is None:
            # No valuation year or no usable price basis: the tariffs are not
            # proven. The monetary values stay proven by the missing tonnes;
            # a published price-based reason for them is reported UNVERIFIED.
            missing = (
                "Needs a valuation year from a reviewed appraisal or j3 screen."
                if year is None else MISSING_BASIS
            )
            price_wording = {
                id(stats): (
                    "No cited value of carbon in the exhibit's price year.",
                    SCREEN_PRICE_FALLBACK, QUINET_2025_BEFORE, NO_CARBON_VALUE,
                ),
                id(alternative): (
                    QUINET_2019_PRODUCTION,
                    "The opening year precedes the Quinet 2019 trajectory.",
                ),
            }
            for payload in (stats, alternative):
                payload.get("verified_null", {}).pop("carbon_price", None)
                payload["unavailable"]["carbon_price"] = missing
                payload["unverified"]["carbon_price"] = missing
                if "co2_value_k" in payload.get("verified_null", {}):
                    pending = payload.setdefault("pending_null", {})
                    pending["co2_value_k"] = (
                        *pending.get("co2_value_k", ()), *price_wording[id(payload)],
                    )
                elif payload.get("co2_value_k") is None:
                    payload["unverified"]["co2_value_k"] = missing
        elif price is None:
            price_reason = "No cited value of carbon in the exhibit's price year."
            why["carbon_price"] = price_reason
            # The verifier's own Quinet tables have no value: the reason is checked.
            proof = [price_reason, SCREEN_PRICE_FALLBACK]
            if year < int(p["carbon_year"]):
                proof.append(QUINET_2025_BEFORE)
            stats.setdefault("verified_null", {})["carbon_price"] = tuple(proof)
        _propagate_price_proof(stats, alternative)
        return stats
    # Trips and distances are physical quantities; no price conversion applies.
    forecasts = scheme["forecasts"]
    annual = forecasts[year] if year in forecasts else scheme.get("annual")
    a_unavail = _unavailable_money(annual)
    if "carbon_price" in a_unavail:
        price = None
        why["carbon_price"] = a_unavail["carbon_price"]
    elif annual is not None and annual.get("carbon_price") is not None:
        price = float(annual["carbon_price"])
    stats["carbon_price"] = price
    if price is None:
        why.setdefault("carbon_price", "No cited value of carbon in the exhibit's price year.")
    trips, tonnes, reason = _j3_emissions_balance(
        scheme, annual, appraisal.get("additional_trips"),
    )
    stats["modal_shift_trips"] = trips
    if trips is None:
        why["modal_shift_trips"] = "Needs evidence of displaced car passenger trips."
    stats["co2_saving_tonnes"] = tonnes
    if mode == "bus":
        stats["bus_factor_sensitivity"] = _bus_factor_sensitivity(
            scheme, annual, appraisal.get("additional_trips"), p,
        )
    if tonnes is None and reason is not None:
        why["co2_saving_tonnes"] = reason
    if tonnes is not None and price is not None:
        stats["co2_value_k"] = tonnes * price / 1000
    else:
        why["co2_value_k"] = why.get("co2_saving_tonnes") or why.get("carbon_price")
    if historic is None or tonnes is None:
        alternative["unavailable"]["co2_value_k"] = (
            alternative["unavailable"].get("carbon_price") or why["co2_saving_tonnes"]
        )
    else:
        alternative["co2_value_k"] = tonnes * historic / 1000
    if price is None and year is not None and target is not None and (
        "carbon_price" not in a_unavail
        and _quinet_2025_price(year, target, p) is None
    ):
        # The verifier's own tariff table gives no value for this year.
        proof = ["No cited value of carbon in the exhibit's price year."]
        if year < int(p["carbon_year"]):
            proof.append(QUINET_2025_BEFORE)
        stats.setdefault("verified_null", {})["carbon_price"] = tuple(proof)
    if tonnes is not None:  # Only then does a missing price alone explain the value.
        for payload in (stats, alternative):
            proofs = payload.get("verified_null", {})
            if "carbon_price" in proofs and payload.get("co2_value_k") is None:
                # The exhibit's own wording for a value missing only its price.
                extra = (NO_CARBON_VALUE,) if payload is stats else ()
                proofs["co2_value_k"] = (*proofs["carbon_price"], *extra)
    for payload in (stats, alternative):
        proven = payload.get("verified_null", {})
        payload["unverified"].update(
            (field, reason) for field, reason in payload["unavailable"].items()
            if payload.get(field) is None and field not in proven
        )
    return stats


def _propagate_price_proof(stats: dict[str, Any], alternative: dict[str, Any]) -> None:
    """A proven missing price also explains its null monetary value."""
    for payload in (stats, alternative):
        proofs = payload.get("verified_null", {})
        if "carbon_price" in proofs and "co2_value_k" in proofs:
            proofs["co2_value_k"] = (*proofs["co2_value_k"], *proofs["carbon_price"])


def ademe_factors(path: Path) -> dict[str, float]:
    """Bus and car factors in gCO2e from a Base Carbone snapshot."""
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
    vkm_matches = [
        row for row in rows
        if str(row.get("Identifiant_de_l'élément")) == ADEME_CAR_VKM_ID
        and str(row.get("Statut_de_l'élément", "")).startswith("Valide")
    ]  # fmt: skip
    if len(vkm_matches) == 1:
        row = vkm_matches[0]
        if row.get("Unité_français") != ADEME_VKM_UNIT:
            raise ValueError(
                f"{path.name}: ADEME {ADEME_CAR_VKM_ID} unit is not {ADEME_VKM_UNIT}"
            )
        value = float(row["Total_poste_non_décomposé"])
        if not isfinite(value) or value < 0:
            raise ValueError(f"{path.name}: invalid ADEME {ADEME_CAR_VKM_ID} factor {value!r}")
        out["car_vkm"] = value * 1000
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
        if folded_form in markers:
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
    table["governance_tier_reason"] = [
        None if pd.notna(tier) else (
            f"No governance tier is defined for the Cerema legal form {form!r}."
            if _fold(form) else "Cerema does not publish a legal form for this AOM."
        )
        for form, tier in zip(table["forme_juridique"], table["governance_tier"], strict=True)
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
        "co2_value": result["carbon_benefit"],
        "bcr": result["bcr"],
        "unavailable": {},
    }
    if reason:
        scenario["unavailable"]["population_affected"] = reason
    source = result["unavailable"]
    for alias, field in (
        ("annual_additional_trips", "additional_trips"),
        ("estimated_annual_cost_m", "operating_cost"),
        ("annual_time_benefit", "time_benefit"),
        ("time_benefit_eur", "time_benefit"),
        ("co2_saving_t_yr", "net_tonnes_saved"),
        ("co2_value", "carbon_benefit"),
        ("bcr", "bcr"),
    ):
        if scenario[alias] is None:
            scenario["unavailable"][alias] = source.get(field) or REASONS.get(field, NO_SCHEME)
            for annotation in ("unverified", "verified_null", "pending_null"):
                if field in result.get(annotation, {}):
                    scenario.setdefault(annotation, {})[alias] = result[annotation][field]
    return scenario


# --------------------------------------------------------------------------- inputs


type SchemeKey = tuple[str, str, str, str]


def _study_records(
    records: Iterable[dict[str, Any]], *, keys: Iterable[SchemeKey] | None = None,
) -> dict[SchemeKey, dict]:
    studies = {}
    embedded_keys = iter(keys) if keys is not None else None
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("France appraisal input must be an object")
        if record.get("country") != "france":
            raise ValueError(f"non-France appraisal input: {record.get('country')!r}")
        key = (
            record["region"], record["urban_rural"], record.get("mode", "bus"), record["scenario"],
        )  # fmt: skip
        if embedded_keys is not None and key != next(embedded_keys):
            raise ValueError(f"France appraisal scope differs from its Parquet row: {key}")
        if key in studies:
            raise ValueError(f"duplicate France appraisal input {key}")
        studies[key] = {
            **record,
            "mode": key[2],
            "opening_year": int(record["opening_year"]),
            "forecasts": {int(y): v for y, v in (record.get("forecasts") or {}).items()},
        }
    return studies


def _schemes(root: Path, evidence: SecondEvidence) -> dict[SchemeKey, dict]:
    """Read each source separately so reviewed records can replace exact embedded keys."""
    source = _input(root, root / SCHEMES, evidence)
    rows = pq.read_table(
        source,
        columns=["region", "urban_rural", "mode", "section_id", "stats_json"],
        filters=[("record_type", "=", "appraisal_input")],
        use_threads=False,
    ).to_pylist()
    embedded = _study_records(
        (json.loads(row["stats_json"]) for row in rows),
        keys=((row["region"], row["urban_rural"], row["mode"], row["section_id"]) for row in rows),
    )
    reviewed = {}
    path = root / REVIEWED
    yaml_present = path.exists()
    if yaml_present:
        listed = yaml.safe_load(_input(root, path, evidence).read_text(encoding="utf-8"))
        if not isinstance(listed, list):
            raise ValueError("France reviewed appraisal inventory must be a list")
        reviewed = _study_records(listed)
    studies = embedded | reviewed
    evidence.notes.append(
        f"A-POLICY: {len(studies)} exact-scope appraisal inputs "
        f"({len(embedded)} Parquet, {len(reviewed)} reviewed YAML"
        f"{' absent' if not yaml_present else ''})"
    )
    return studies


def _screens(root: Path, evidence: SecondEvidence) -> dict[SchemeKey, dict]:
    path = root / SCHEMES
    if not path.is_file():
        return {}
    with duckdb.connect(config={"threads": 2}) as reader:
        source = str(_input(root, path, evidence))
        schema = reader.execute("DESCRIBE SELECT * FROM read_parquet(?)", [source]).fetchall()
        price_column = "price_year" if any(row[0] == "price_year" for row in schema) else "NULL"
        rows = reader.execute(
            f"""
            SELECT region, urban_rural, mode, section_id, opening_year, value, stats_json,
                   {price_column}
            FROM read_parquet(?) WHERE record_type = 'section' AND section_id = 'j3'
            """,
            [source],
        ).fetchall()
    screens = {}
    for region, area_type, mode, section, year, value, stats, price_year in rows:
        key = (region, area_type, mode, section)
        if key in screens:
            raise ValueError(f"duplicate France scheme screen {key}")
        payload = json.loads(stats)
        raw_opening = year if year is not None else payload.get("opening_year")
        if isinstance(raw_opening, (float, np.floating)) and not isfinite(raw_opening):
            raw_opening = payload.get("opening_year")
        norm_opening = _year_key(raw_opening)
        raw_price = price_year if price_year is not None else payload.get("price_year")
        if isinstance(raw_price, (float, np.floating)) and not isfinite(raw_price):
            raw_price = payload.get("price_year")
        norm_price = _year_key(raw_price)
        screens[key] = {
            **payload,
            "opening_year": raw_opening if norm_opening is None else norm_opening,
            "value": value,
            "price_year": raw_price if norm_price is None else norm_price,
        }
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
        return True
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
    out = {
        **result,
        field: value,
        "unavailable": dict(result["unavailable"]),
    }
    if value is None:
        out["unavailable"][field] = result["unavailable"].get(source) or REASONS[source]
        for annotation in ("unverified", "verified_null", "pending_null"):
            if source in result.get(annotation, {}):
                out[annotation] = {**result[annotation], field: result[annotation][source]}
    return out


def _a7(
    scoped: pd.DataFrame,
    target: float | None,
    p: dict[str, Any],
) -> dict[str, Any]:
    """Independently score and price the weekday service gap."""
    from aequitas.verify.france.a7 import price_gap

    stats: dict[str, Any] = {
        **dict.fromkeys(field for field, _ in A7_FIELDS),
        **dict.fromkeys(("target", "gap_trips", "mean_gap", "n_below", "people_gap")),
        "additional_vehicle_km": None,
        "covered_additional_vehicle_km": None,
        "costs_by_mode": {},
        "n_iris": len(scoped),
        "n_lsoas": len(scoped),
        "price_year": p["price_year"],
        "unit": "weekday departures per person",
        "currency": "EUR",
        "chart_rows": [],
        "insufficient_data": True,
        "unverified": {},
    }
    stats["target"] = target
    scored_mask = scoped["population"].gt(0) & scoped["trips_per_capita"].notna()
    zero_pop_mask = scoped["population"].eq(0)
    unknown_mask = ~scored_mask & ~zero_pop_mask
    observed = scoped[scored_mask]
    incomplete = bool(unknown_mask.any())
    reasons = dict.fromkeys(stats, "No observed IRIS below a positive weekday service target.")
    if target is not None and target > 0 and not observed.empty:
        shortfall = (target - observed["trips_per_capita"]).clip(lower=0)
        below = shortfall.gt(0)
        deficits = shortfall * observed["population"]
        scored_gap = float(deficits.sum())
        by_region = deficits.groupby(observed["region"]).sum().sort_values(
            ascending=False, kind="stable",
        )
        n_scored = len(observed)
        n_excluded = len(scoped) - n_scored
        stats.update(
            gap_trips=None if incomplete else scored_gap,
            n_below=int(below.sum()),
            n_iris_scored=n_scored,
            n_iris_null_tpc=n_excluded,
            n_scored=n_scored,
            n_unscored=n_excluded,
            people_gap=float(observed.loc[below, "population"].sum()),
            pct_below=float(below.mean() * 100),
            mean_gap=float(shortfall[below].mean()) if below.any() else None,
            chart_rows=[
                {"label": LABELS[region], "value": float(gap)}
                for region, gap in by_region.items() if region in LABELS
            ],
            insufficient_data=False,
        )
        if incomplete:
            stats["partial_observed_weekday_departure_gap"] = scored_gap
        if scored_gap == 0.0:
            stats["covered_additional_vehicle_km"] = 0.0
            stats["covered_opex_low_eur"] = 0.0
            stats["covered_opex_high_eur"] = 0.0
            if not incomplete:
                stats["additional_vehicle_km"] = 0.0
                stats["opex_low_eur"] = 0.0
                stats["opex_high_eur"] = 0.0
            else:
                reasons["additional_vehicle_km"] = NO_A7_INCOMPLETE
                reasons["opex_low_eur"] = NO_A7_INCOMPLETE
                reasons["opex_high_eur"] = NO_A7_INCOMPLETE
        else:
            costs = price_gap(
                observed["mode"].iat[0],
                deficits.set_axis(observed["iris_code"]),
                incomplete,
                p,
            )
            if costs is not None:
                values, cost_reasons = costs
                stats.update(values)
                reasons.update(cost_reasons)
            else:
                reasons["additional_vehicle_km"] = (
                    NO_A7_INCOMPLETE if incomplete else NO_A7_INDEPENDENT_KM
                )
                reasons["covered_additional_vehicle_km"] = NO_A7_INDEPENDENT_KM
                for field in A7_COSTS:
                    if incomplete and not field.startswith("covered_"):
                        reasons[field] = NO_A7_INCOMPLETE
                    else:
                        reasons[field] = NO_A7_INDEPENDENT_KM
                        stats["unverified"][field] = NO_A7_INDEPENDENT_KM
        reasons["total_annual_cost_m"] = (
            NO_A7_INCOMPLETE if incomplete
            else "The operating cost screen is per reference weekday."
        )
    elif incomplete:
        no_gap_reason = NO_TPC if observed.empty else "No positive weekday service target."
        stats["partial_observed_weekday_departure_gap"] = None
        reasons["partial_observed_weekday_departure_gap"] = no_gap_reason
        reasons["covered_additional_vehicle_km"] = no_gap_reason
        reasons["covered_opex_low_eur"] = no_gap_reason
        reasons["covered_opex_high_eur"] = no_gap_reason
        reasons["gap_trips"] = NO_A7_INCOMPLETE
        reasons["opex_low_eur"] = NO_A7_INCOMPLETE
        reasons["opex_high_eur"] = NO_A7_INCOMPLETE
        reasons["total_annual_cost_m"] = NO_A7_INCOMPLETE
    if incomplete:
        reasons["gap_trips"] = NO_A7_INCOMPLETE
        reasons["additional_vehicle_km"] = NO_A7_INCOMPLETE
    _explain(stats, tuple(stats), reasons)
    return stats


def _payloads(
    areas: pd.DataFrame,
    aoms: pd.DataFrame | None,
    studies: Mapping[SchemeKey, dict] | None,
    screens: Mapping[SchemeKey, dict],
    p: dict[str, Any],
    factors: dict[str, float] | None,
    evidence: SecondEvidence | None = None,
) -> pd.DataFrame:
    rows = []
    cache: dict[SchemeKey, dict] = {}
    indexed_studies = studies or {}

    def appraisal(key: SchemeKey) -> dict:
        if key not in cache:
            cache[key] = appraise(
                indexed_studies.get(key), p, inventory_checked=studies is not None,
                scenario=key[3], mode=key[2],
            )
        return cache[key]

    for mode in dict.fromkeys(scope.mode for scope in FRANCE_SCOPES):
        national = areas[areas["mode"].eq(mode)]
        target = weighted_median(
            national["trips_per_capita"].to_numpy(float), national["population"].to_numpy(float),
        )
        if evidence is not None:
            scored_mask = national["population"].gt(0) & national["trips_per_capita"].notna()
            zero_pop = int(national["population"].eq(0).sum())
            unknown = int((~scored_mask & ~national["population"].eq(0)).sum())
            evidence.notes.append(
                f"A-POLICY A7 {mode}: {int(scored_mask.sum())} scored, "
                f"{zero_pop} zero-population, {unknown} unknown-population/service"
            )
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
                scenario = _scenario(scenario_id, *populations[scenario_id], result)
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
            stats[J3] = _carbon_stats(
                indexed_studies.get((*place, "ps1")),
                central,
                p,
                factors,
                screen=screens.get((*place, "j3")),
                inventory_checked=studies is not None,
                mode=mode,
            )
            stats[A7] = _a7(scoped, target, p)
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
    ranges = {
        "opex_bounds": p["opex_bounds"], "tad_cost_benchmark": p.get("tad_cost_benchmark"),
        "tcsp393_modal_transfer_sensitivity": p.get("tcsp393_modal_transfer_sensitivity"),
    }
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
    if (
        factors is not None
        and "car_vkm" in factors
        and abs(factors["car_vkm"] / 1000 - p["car_factor"]) > 1e-12
    ):
        evidence.notes.append(
            f"A-POLICY: france.yaml car_factor {p['car_factor']} differs from ADEME "
            f"{ADEME_CAR_VKM_ID} {factors['car_vkm'] / 1000}"
        )


def _outside_band(
    root: Path, utpf: pd.DataFrame, share_range: Collection[float],
) -> tuple[set[str], int, int]:
    """Bus-only AOMs whose ratio check is not passed by the verifier's own GTFS km.

    Ratio = scheduled bus km over feed_links.SERVICE_YEAR (a7.annual_scheduled_bus_km)
    / UTPF 2023 km produced. An AOM is listed when the ratio lies outside one minus the
    deadhead band, or when its own km or UTPF km is null (the claim then stays pending).
    Returns the AOMs, the count tested and the count outside the band.
    """
    from aequitas.verify.france.a7 import annual_scheduled_bus_km

    low, high = sorted(float(v) for v in share_range)
    feeds, _ = feed_links.scheduled_feeds(root)
    rows = utpf.dropna(subset=["aom_siren"])
    out: set[str] = set()
    tested = outside = 0
    for siren, group in rows.groupby("aom_siren", sort=True):
        if not bool(group["bus_only"].all()):
            continue
        produced = float(group["km_produced_k"].sum(min_count=len(group))) * 1000
        km, _reason = annual_scheduled_bus_km(feeds.get(str(siren), []), feed_links.SERVICE_YEAR)
        if km is None or not produced > 0:
            out.add(str(siren))
            continue
        tested += 1
        if not 1 - high <= km / produced <= 1 - low:
            outside += 1
            out.add(str(siren))
    return out, tested, outside


def _null_inputs(root: Path, p: dict[str, Any], evidence: SecondEvidence) -> None:
    """Register the AOM outturn claims, from the verifier's own UTPF 2023 parse."""
    p["aom_scope_proof"] = ()
    literals: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    try:
        _input(root, root / UTPF_NETWORKS, evidence)
        _input(root, root / UTPF_CROSSWALK, evidence)
        datasets_path = _input(root, root / feed_links.DATASETS, evidence)
        datasets = json.loads(datasets_path.read_text(encoding="utf-8"))
        _input(root, root / feed_links.MANIFEST, evidence)
        utpf = load_utpf(root)
        linked, _ = feed_links.aom_scope(datasets, feed_links.harvested(root))
        band = p["deadhead_share_range"]
        outside, tested, out_of_band = _outside_band(root, utpf, band)
        census_path = _input(root, root / BHNS_CENSUS, evidence)
        census = null_reasons.bhns_by_aom(
            pd.read_csv(census_path, dtype=str), feed_links.sole_owner_resources(datasets)
        )
        literals, patterns = null_reasons.aom_scope_claims(
            utpf, linked, deadhead_range=band, outside_band=outside, census=census,
        )
        evidence.notes.append(
            f"A-POLICY deadhead scope check: {tested} bus-only AOMs with own GTFS km, "
            f"{out_of_band} outside the band; {len(outside) - out_of_band} untested (pending)"
        )
    except (*LOAD_ERRORS, json.JSONDecodeError) as exc:
        evidence.notes.append(f"A-POLICY UTPF AOM outturn claims unavailable: {_detail(exc)}")
    if literals:
        p["aom_scope_proof"] = (
            register_proof_set(null_reasons.AOM_SCOPE_SET, literals), *patterns,
        )
    evidence.notes.append(
        f"A-POLICY null proofs: {len(literals)} AOM scope sentences and {len(patterns)} "
        "patterns from UTPF 2023 (pending scoped AOM contribution evidence)"
    )


def prepare(db: duckdb.DuckDBPyConnection, root: Path, evidence: SecondEvidence) -> None:
    """Recompute every policy section payload for every France scope."""
    areas = _areas(db)
    p = _parameters(_input(root, root / PARAMETERS, evidence))
    _null_inputs(root, p, evidence)
    utpf_rates(db, root, evidence)
    elderly = _elderly(db)
    if elderly is None:
        areas["elderly_share"] = np.nan
        reason = "A-POLICY ps3 needs A-CORR RP 2023 65+ cells (corr_census), which are missing"
        evidence.notes.append(reason)
        _block(evidence, reason, _population_metric(3))
    else:
        areas = areas.merge(elderly, on="iris_code", how="left", validate="many_to_one")
    try:
        studies = _schemes(root, evidence)
    except LOAD_ERRORS as exc:
        reason = f"A-POLICY appraisal inputs unavailable: {_detail(exc)}"
        evidence.notes.append(reason)
        _block(evidence, reason, _is_appraisal)
        studies = None
    try:
        screens = _screens(root, evidence)
    except LOAD_ERRORS as exc:
        reason = f"A-POLICY scheme screens unavailable: {_detail(exc)}"
        evidence.notes.append(reason)
        _block(evidence, reason, lambda m: m.section_id == J3 and "carbon_price" in m.json_path)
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
        "policy_section_source",
        _payloads(areas, aoms, studies, screens, p, factors, evidence),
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


# --------------------------------------------------------------------------- UTPF calibration

UTPF_SOURCE = "UTPF 2023"
UTPF_DIR = Path("data/raw/france/schemes/utpf")
UTPF_NETWORKS = UTPF_DIR / "utpf_2023_networks.csv"
UTPF_CROSSWALK = UTPF_DIR / "network_aom.csv"
# Cerema BHNS census lines with their GTFS feed (raw, reviewed per line).
BHNS_CENSUS = Path("data/raw/france/schemes/bhns_routes.csv")
UTPF_MODES = {"bus_only": True, "tcsp": False}
CALIBRATION_COLUMNS = (
    "aom_siren", "networks", "trips", "km_produced", "rate", "rate_reason", "rate_source",
    "tcu_2016_rate", "tcu_2016_rate_reason",
)  # fmt: skip


def load_utpf(root: Path) -> pd.DataFrame:
    """UTPF 2023 per-network rows joined to their AOM SIREN, read from the raw folder.

    Columns: network, aom_siren (string or NA), bus_only, not_in_panel (UTPF "N.S."),
    trips_k, km_produced_k (thousands; NaN where the PDF prints no usable value), page.
    """
    nets = pd.read_csv(root / UTPF_NETWORKS, dtype=str, keep_default_na=False)
    xw = pd.read_csv(root / UTPF_CROSSWALK, dtype=str, keep_default_na=False)
    net_cols = ("network", "trips_k", "km_produced_k", "modes", "not_in_panel", "page")
    for frame, name, cols in (
        (nets, UTPF_NETWORKS.name, net_cols),
        (xw, UTPF_CROSSWALK.name, ("network", "aom_siren")),
    ):
        if missing := set(cols) - set(frame.columns):
            raise ValueError(f"{name} lacks columns: {', '.join(sorted(missing))}")
    if unknown := set(nets["modes"]) - UTPF_MODES.keys():
        raise ValueError(f"{UTPF_NETWORKS.name} has unknown modes: {', '.join(sorted(unknown))}")
    if bad := set(nets["not_in_panel"]) - {"true", "false"}:
        raise ValueError(f"{UTPF_NETWORKS.name} has bad not_in_panel: {', '.join(sorted(bad))}")
    for frame, name in ((nets, UTPF_NETWORKS.name), (xw, UTPF_CROSSWALK.name)):
        if frame["network"].duplicated().any():
            raise ValueError(f"duplicate network rows in {name}")
    out = nets[["network", "page"]].copy()
    out["bus_only"] = nets["modes"].map(UTPF_MODES).astype(bool)
    out["not_in_panel"] = nets["not_in_panel"].eq("true")
    for col in ("trips_k", "km_produced_k"):
        out[col] = pd.to_numeric(nets[col].str.replace(",", ".", regex=False), errors="coerce")
    siren = out["network"].map(xw.set_index("network")["aom_siren"].str.strip())
    out["aom_siren"] = siren.where(siren.fillna("").ne(""), None)
    cols = ["network", "aom_siren", "bus_only", "not_in_panel", "trips_k", "km_produced_k", "page"]
    return out[cols]


def _central_rate(group: pd.DataFrame, linked: bool, unlinked_reason: str) -> dict[str, Any]:
    """UTPF 2023 boardings / UTPF 2023 vehicle-km produced for one AOM, or null with a reason.

    UTPF km produced include deadhead and special services (p.48 Lexique). No GTFS
    km, service window or deadhead share enters the rate (DECISIONS 2026-12-10).
    """
    out: dict[str, Any] = dict.fromkeys(CALIBRATION_COLUMNS[2:])
    if not group["bus_only"].all():
        return out | {"rate_reason": null_reasons.UTPF_MULTIMODAL}
    if group[["trips_k", "km_produced_k"]].isna().any().any():
        return out | {"rate_reason": null_reasons.UTPF_VALUE_MISSING}
    trips = float(group["trips_k"].sum()) * 1000
    produced = float(group["km_produced_k"].sum()) * 1000
    if produced <= 0:
        return out | {"rate_reason": null_reasons.UTPF_VALUE_MISSING}
    out.update(trips=trips, km_produced=produced)
    if group["not_in_panel"].any():
        return out | {"rate_reason": null_reasons.UTPF_NOT_IN_PANEL}
    if not linked:
        return out | {"rate_reason": unlinked_reason}
    return out | {"rate": trips / produced, "rate_source": UTPF_SOURCE}


def utpf_calibration(
    utpf: pd.DataFrame,
    linked: Collection[str],
    tcu_2016: Mapping[str, tuple[float, float]] | None = None,
    unmapped_reasons: Mapping[str, str] | None = None,
) -> pd.DataFrame:
    """Per-AOM calibration rate = UTPF 2023 boardings / UTPF 2023 vehicle-km produced.

    ``utpf`` is ``load_utpf`` output. ``linked`` holds the SIRENs that the verifier's
    own PAN feed map links (``feed_links.aom_scope``): scope only, no GTFS km.
    ``unmapped_reasons`` gives an unlinked SIREN a more specific reason than
    UTPF_GTFS_UNMAPPED. ``tcu_2016`` maps a SIREN to Cerema TCU 2016 (trips,
    vehicle-km): a sensitivity column only. One row per AOM; a network without a
    SIREN keeps its own null row.
    """
    tcu = tcu_2016 or {}
    unmapped = unmapped_reasons or {}
    rows: list[dict[str, Any]] = []
    for network in utpf.loc[utpf["aom_siren"].isna(), "network"]:
        rows.append(dict.fromkeys(CALIBRATION_COLUMNS) | {
            "networks": network,
            "rate_reason": null_reasons.UTPF_NO_SIREN,
            "tcu_2016_rate_reason": null_reasons.UTPF_TCU_MISSING,
        })
    for siren, group in utpf.dropna(subset=["aom_siren"]).groupby("aom_siren", sort=True):
        row = {"aom_siren": siren, "networks": " | ".join(sorted(group["network"]))}
        reason = unmapped.get(siren, null_reasons.UTPF_GTFS_UNMAPPED)
        row |= _central_rate(group, siren in linked, reason)
        trips, km = tcu.get(siren, (None, None))
        if trips is not None and km:
            row |= {"tcu_2016_rate": trips / km, "tcu_2016_rate_reason": None}
        else:
            row |= {"tcu_2016_rate": None, "tcu_2016_rate_reason": null_reasons.UTPF_TCU_MISSING}
        rows.append(row)
    table = pd.DataFrame(rows, columns=list(CALIBRATION_COLUMNS))
    for col in ("trips", "km_produced", "rate", "tcu_2016_rate"):
        table[col] = pd.to_numeric(table[col]).astype("Float64")
    return table


def utpf_rates(
    db: duckdb.DuckDBPyConnection, root: Path, evidence: SecondEvidence
) -> pd.DataFrame | None:
    """Compute per-AOM UTPF rates, register ``verify_utpf_calibration``, note the count."""
    try:
        _input(root, root / UTPF_NETWORKS, evidence)
        _input(root, root / UTPF_CROSSWALK, evidence)
        datasets_path = _input(root, root / feed_links.DATASETS, evidence)
        datasets = json.loads(datasets_path.read_text(encoding="utf-8"))
        _input(root, root / feed_links.MANIFEST, evidence)
        on_disk = feed_links.harvested(root)
        utpf = load_utpf(root)
    except (*LOAD_ERRORS, json.JSONDecodeError) as exc:
        evidence.notes.append(f"A-POLICY UTPF calibration unavailable: {_detail(exc)}")
        return None
    linked, reasons = feed_links.aom_scope(datasets, on_disk)
    table = utpf_calibration(utpf, linked, unmapped_reasons=reasons)
    db.register("utpf_calibration_source", table)
    try:
        db.execute(
            "CREATE OR REPLACE TEMP TABLE verify_utpf_calibration AS "
            "SELECT * FROM utpf_calibration_source"
        )
    finally:
        db.unregister("utpf_calibration_source")
    aoms = int(table["aom_siren"].notna().sum())
    rated = int(table["rate"].notna().sum())
    evidence.notes.append(
        f"A-POLICY UTPF calibration: {rated} of {aoms} AOMs with a rate (UTPF 2023 "
        f"boardings / km produced); {len(linked)} AOMs linked by the PAN feed map"
    )
    return table
