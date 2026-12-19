"""France governance, economics and policy-scenario stats (FR-5).

Sections: a7_investment_gap, g5_scenario_model, j1_economic_value, j2_bcr, j3_carbon,
bsa1_franchising_readiness, bsa3_tier_distribution, ps1..ps5.

Pure functions over DataFrames; the FR-6 integration wires them into sections.py /
warehouse.py. Stats dicts mirror the England builders so the same templates and
charts render (``warehouse/stats_builders/{economic,policy_scenario,misc,ranking}.py``).

Input contract (``areas``: one row per IRIS, already filtered to the active
région / INSEE density cut; ``national_areas``: unfiltered metropolitan France):
    iris_code, population, fedi_decile (1 = most deprived, NaN = no F-EDI),
    trips_per_capita (NAP weekday departures per capita), within_400m (bool),
    evening_isolated (bool), density (INSEE grille 1-7), urban_rural,
    elderly_share (% aged 65+), aom_id, region.
``aom_df``: aom_id, forme_juridique, optional aom_name, vm_taux, region, is_idfm.

Hard rules enforced here:
* null is never 0: a missing input gives ``None`` plus a reason in ``unavailable``.
* j1 and j2 use the same scoped frequency-restoration appraisal as ps1.
* Official values (Quinet value of carbon, DGITM value of time, ADEME factors,
  Cerema unit costs) must carry source URL + year, else ``PolicyParameters``
  raises. There are no defaults for value of time or ADEME factors: they are
  ``None`` (unavailable) until the caller loads them from the official source.
* In-country only; no England constant (DESNZ, TAG, GBP) is used.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from aequitas.analytics.appraisal import (
    AnnualInputs,
    Scheme,
    appraise,
    france_added_bus_vehicle_km,
    france_bus_emissions_tonnes,
    france_carbon_tonnes,
    parameters,
)
from aequitas.analytics.france_prices import carbon_unit_price, common_price_scheme, rebase_euros
from aequitas.france.policy_sources import (
    ADEME_BASE_CARBONE_PAGE,
    CEREMA_AOM_LICENCE,
    CEREMA_AOM_URL,
    CEREMA_AOM_YEAR,
    QUINET_VAC_URL,
)
from aequitas.intelligence import chart_data_builder
from aequitas.warehouse.stats_builders.economic import build_economic_stats, scenario_fields
from aequitas.warehouse.stats_builders.ranking import build_ranking_stats

# --------------------------------------------------------------------------- constants

# Value of carbon recorded in docs/parity/FR_packages.md (France Stratégie / Quinet 2025,
# EUR 256 per tCO2e in 2023 euros). Re-verify at QUINET_VAC_URL before publication.
QUINET_VAC_EUR_PER_TCO2E = parameters("france")["carbon"].value
QUINET_VAC_PRICE_YEAR = parameters("france")["carbon"].price_base
QUINET_VAC_YEAR = parameters("france")["carbon_year"].value
DGITM_EMISSIONS_URL = "https://www.ecologie.gouv.fr/sites/default/files/documents/IV.6.pdf#page=2"

MIN_AREAS_DEFAULT = 30
SCENARIO_IDS = ("ps1", "ps2", "ps3", "ps4")

SECTION_TITLES: dict[str, str] = {
    "a7_investment_gap": "Gap to national median weekday service",
    "g5_scenario_model": "Scenario modelling",
    "j1_economic_value": "Economic value per région",
    "j2_bcr": "BCR for coverage gaps",
    "j3_carbon": "Carbon reduction from modal shift",
    "bsa1_franchising_readiness": "AOM governance readiness",
    "bsa3_tier_distribution": "AOM governance tier distribution",
    "ps1_freq_restoration": "Frequency restoration",
    "ps2_evening_extension": "Evening extension",
    "ps3_drt_rural": "Rural demand-responsive transport",
    "ps4_franchise": "Combined AOM package",
    "ps5_scenario_comparison": "Scenario comparison",
}

TIER_LABELS: dict[int, str] = {
    1: "Tier 1 — Métropoles / IDFM / communautés urbaines",
    2: "Tier 2 — Communautés d'agglomération",
    3: "Tier 3 — Communautés de communes / Régions / syndicats",
}

_SCENARIO_META: dict[str, dict[str, str]] = {
    "ps1": {
        "section": "ps1_freq_restoration",
        "name": "Frequency restoration (F-EDI decile 1)",
        "scope": "IRIS in F-EDI decile 1 (most deprived)",
        "confidence": "medium",
    },
    "ps2": {
        "section": "ps2_evening_extension",
        "name": "Evening extension (after 19:00)",
        "scope": "IRIS with no departure from 19:00",
        "confidence": "medium",
    },
    "ps3": {
        "section": "ps3_drt_rural",
        "name": "Rural demand-responsive transport (TAD)",
        "scope": "Rural IRIS (INSEE density 5-7) above the national 65+ upper-quartile share",
        "confidence": "low",
    },
    "ps4": {
        "section": "ps4_franchise",
        "name": "Combined AOM package, national (top-5 underserved AOMs, excl. IDFM)",
        "scope": (
            "National, not limited to the selected region or area type: IRIS in the five AOMs "
            "with the largest service deficit, Île-de-France Mobilités excluded"
        ),
        "population_geography": "national",
        "confidence": "low",
    },
}

_SOURCES: dict[str, dict[str, Any]] = {
    "quinet_vac": {
        "name": "France Stratégie — La valeur de l'action pour le climat (Quinet)",
        "url": QUINET_VAC_URL,
        "year": QUINET_VAC_YEAR,
        "price_year": QUINET_VAC_PRICE_YEAR,
        "unit": "EUR per tCO2e",
    },
    "cerema_aom": {
        "name": "Cerema — Base nationale des AOM",
        "url": CEREMA_AOM_URL,
        "year": CEREMA_AOM_YEAR,
        "licence": CEREMA_AOM_LICENCE,
    },
    "fedi": {
        "name": "Inserm — F-EDI (European Deprivation Index), France métropolitaine",
        "url": "https://www.data.gouv.fr/datasets/indice-de-defavorisation-sociale-edi-european-deprivation-index-pour-la-france-metropolitaine-version-2021",
        "year": 2021,
    },
    "insee_population": {
        "name": "INSEE — Recensement, population principale par IRIS",
        "url": "https://catalogue-donnees.insee.fr/fr/catalogue/donnees/DS_RP_POPULATION_PRINC_IRIS",
        "year": 2023,
    },
    "nap": {
        "name": "transport.data.gouv.fr — Point d'accès national (GTFS)",
        "url": "https://transport.data.gouv.fr/api/datasets",
        "year": 2026,
    },
}


# --------------------------------------------------------------------------- parameters


@dataclass(frozen=True)
class PolicyParameters:
    """Official values (with citation) and explicit modelling assumptions.

    Official values need ``*_source_url`` and ``*_year`` or construction raises.
    ``None`` means unavailable: the dependent output becomes ``None`` plus a reason.
    """

    # Value of carbon (Quinet). Defaults recorded in docs/parity/FR_packages.md.
    vac_eur_per_tco2e: float | None = QUINET_VAC_EUR_PER_TCO2E
    vac_price_year: int | None = QUINET_VAC_PRICE_YEAR
    vac_year: int | None = QUINET_VAC_YEAR
    vac_source_url: str | None = QUINET_VAC_URL
    # DGITM / France Stratégie value of time. No default.
    vot_eur_per_hour: float | None = None
    vot_price_year: int | None = None
    vot_year: int | None = None
    vot_source_url: str | None = None
    # ADEME Base Carbone factors, gCO2e per passenger-km. No default.
    bus_gco2e_per_pkm: float | None = None
    car_gco2e_per_pkm: float | None = None
    ademe_year: int | None = None
    ademe_source_url: str | None = ADEME_BASE_CARBONE_PAGE
    # Official operating cost per additional trip (EUR). No default.
    cost_per_trip_eur: float | None = None
    cost_price_year: int | None = None
    cost_year: int | None = None
    cost_source_url: str | None = None
    # Modelling assumptions (not official statistics; caller states them).
    uplift_pct: float | None = None
    uplift_pct_by_scenario: Mapping[str, float] = field(default_factory=dict)
    frequency_elasticity: float | None = None
    modal_shift_fraction: float | None = None
    avg_trip_km: float | None = None
    avg_trip_duration_h: float | None = None
    baseline_annual_trips_per_capita: float | None = None

    def __post_init__(self) -> None:
        def need(value: Any, label: str, *cites: Any) -> None:
            if value is not None and any(c is None or c == "" for c in cites):
                raise ValueError(f"{label} needs source URL and year (official values are cited)")

        need(self.vac_eur_per_tco2e, "value of carbon", self.vac_source_url, self.vac_year, self.vac_price_year)
        need(
            self.vot_eur_per_hour, "value of time",
            self.vot_source_url, self.vot_year, self.vot_price_year,
        )
        need(
            self.bus_gco2e_per_pkm if self.bus_gco2e_per_pkm is not None else self.car_gco2e_per_pkm,
            "ADEME factor", self.ademe_source_url, self.ademe_year,
        )
        need(
            self.cost_per_trip_eur, "cost per trip",
            self.cost_source_url, self.cost_year, self.cost_price_year,
        )

    def uplift_for(self, scenario_id: str | None) -> float | None:
        if scenario_id is not None and scenario_id in self.uplift_pct_by_scenario:
            return float(self.uplift_pct_by_scenario[scenario_id])
        return self.uplift_pct

    def assumptions(self) -> dict[str, Any]:
        assumptions: dict[str, Any] = {
            "uplift_pct": self.uplift_pct,
            "uplift_pct_by_scenario": dict(self.uplift_pct_by_scenario),
            "frequency_elasticity": self.frequency_elasticity,
            "modal_shift_fraction": self.modal_shift_fraction,
            "avg_trip_km": self.avg_trip_km,
            "avg_trip_duration_h": self.avg_trip_duration_h,
            "baseline_annual_trips_per_capita": self.baseline_annual_trips_per_capita,
        }
        missing = {
            key: "No scoped scenario input supplied."
            for key, value in assumptions.items() if value is None
        }
        if missing:
            assumptions["unavailable"] = missing
        return assumptions


def _official_sources(params: PolicyParameters, *used: str) -> list[dict[str, Any]]:
    """Provenance list (URL + year) for the official sources a stats dict relied on."""
    out: list[dict[str, Any]] = []
    for key in used:
        if key == "quinet_vac":
            if params.vac_eur_per_tco2e is not None:
                out.append(
                    {**_SOURCES[key], "url": params.vac_source_url, "year": params.vac_year,
                     "price_year": params.vac_price_year}
                )
        elif key == "ademe":
            if params.bus_gco2e_per_pkm is not None and params.car_gco2e_per_pkm is not None:
                out.append(
                    {"name": "ADEME — Base Carbone®", "url": params.ademe_source_url,
                     "year": params.ademe_year, "unit": "gCO2e per passenger-km"}
                )
        elif key == "dgitm_vot":
            if params.vot_eur_per_hour is not None:
                out.append(
                    {"name": "DGITM / France Stratégie — value of time", "url": params.vot_source_url,
                     "year": params.vot_year, "price_year": params.vot_price_year, "unit": "EUR per hour"}
                )
        elif key == "cost_per_trip":
            if params.cost_per_trip_eur is not None:
                out.append(
                    {"name": "Operating cost per trip (official)", "url": params.cost_source_url,
                     "year": params.cost_year, "price_year": params.cost_price_year, "unit": "EUR per trip"}
                )
        else:
            out.append(dict(_SOURCES[key]))
    return out


# --------------------------------------------------------------------------- helpers


def _num(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce")


def _fold(text: Any) -> str:
    if text is None or (isinstance(text, float) and math.isnan(text)):
        return ""
    s = unicodedata.normalize("NFKD", str(text))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _population(df: pd.DataFrame) -> float | None:
    """Sum of population; ``None`` when the column is absent, 0.0 for an empty scope."""
    if "population" not in df.columns:
        return None
    return float(_num(df["population"]).sum())


def _int_or_none(value: float | None) -> int | None:
    return None if value is None else int(round(value))


def _need(areas: pd.DataFrame, *cols: str) -> str | None:
    missing = [c for c in cols if c not in areas.columns]
    return f"missing column(s): {', '.join(missing)}" if missing else None


# --------------------------------------------------------------------------- modal shift / money


def _scheme_price_year() -> int:
    return int(parameters("france")["price_year"].value)


def scheme_for_appraisal(scheme: Scheme) -> Scheme:
    """Use reviewed all-mode forecasts without triggering default bus factors."""
    if scheme.mode == "bus":
        return scheme

    def annual(inputs: AnnualInputs) -> AnnualInputs:
        return inputs.model_copy(update={
            "frequency_scales_service_km": False,
            "service_km_before": None,
            "service_km_after": None,
            "additional_vehicle_km": None,
            "added_bus_passenger_km": None,
            "bus_trip_km": None,
        })

    return scheme.model_copy(update={
        "annual": None if scheme.annual is None else annual(scheme.annual),
        "forecasts": {year: annual(inputs) for year, inputs in scheme.forecasts.items()},
    })


def modal_shift_effects(
    population: float | None, params: PolicyParameters, scenario_id: str | None = None
) -> tuple[dict[str, float | None], dict[str, str]]:
    """Demand, CO2 and money effects for ``population`` residents.

    Formulas (each output is ``None`` + reason when any input is missing):
        new_trips        = population * baseline_trips_pc * elasticity * uplift
        modal_shift      = new_trips * modal_shift_fraction
        co2_t            = (modal_shift * car_g - new_trips * bus_g) * avg_trip_km / 1e6
        co2_value    = co2_t * Quinet value of carbon
        time_benefit_eur = new_trips * avg_trip_duration_h * value_of_time
        annual_cost_eur  = new_trips * official cost per trip
    """
    out: dict[str, float | None] = {
        k: None
        for k in (
            "annual_additional_trips", "modal_shift_trips", "vkm_avoided", "co2_saved_tonnes",
            "co2_value", "time_benefit_eur", "annual_cost_eur",
        )
    }
    why: dict[str, str] = {}

    def lacking(**inputs: Any) -> str | None:
        miss = [k for k, v in inputs.items() if v is None]
        return f"missing input(s): {', '.join(miss)}" if miss else None

    uplift = params.uplift_for(scenario_id)
    r = lacking(
        population=population,
        baseline_annual_trips_per_capita=params.baseline_annual_trips_per_capita,
        frequency_elasticity=params.frequency_elasticity,
        uplift_pct=uplift,
    )
    if r:
        why["annual_additional_trips"] = r
    else:
        out["annual_additional_trips"] = (
            float(population) * params.baseline_annual_trips_per_capita
            * params.frequency_elasticity * uplift
        )
    new_trips = out["annual_additional_trips"]

    r = (
        "depends on annual_additional_trips" if new_trips is None
        else lacking(modal_shift_fraction=params.modal_shift_fraction)
    )
    if r:
        why["modal_shift_trips"] = r
    else:
        out["modal_shift_trips"] = new_trips * params.modal_shift_fraction
    shift = out["modal_shift_trips"]

    r = (
        "depends on modal_shift_trips" if shift is None
        else lacking(avg_trip_km=params.avg_trip_km)
    )
    if r:
        why["vkm_avoided"] = r
    else:
        out["vkm_avoided"] = shift * params.avg_trip_km
    vkm = out["vkm_avoided"]

    r = (
        "depends on vkm_avoided" if vkm is None
        else lacking(bus_gco2e_per_pkm=params.bus_gco2e_per_pkm, car_gco2e_per_pkm=params.car_gco2e_per_pkm)
    )
    if r:
        why["co2_saved_tonnes"] = r
    else:
        bus_pkm = new_trips * params.avg_trip_km
        out["co2_saved_tonnes"] = (
            vkm * params.car_gco2e_per_pkm - bus_pkm * params.bus_gco2e_per_pkm
        ) / 1e6
    co2 = out["co2_saved_tonnes"]

    r = (
        "depends on co2_saved_tonnes" if co2 is None
        else lacking(vac_eur_per_tco2e=params.vac_eur_per_tco2e)
    )
    if r:
        why["co2_value"] = r
    else:
        out["co2_value"] = co2 * params.vac_eur_per_tco2e

    why["time_benefit_eur"] = "A trip duration does not measure a travel-time saving."

    r = (
        "depends on annual_additional_trips" if new_trips is None
        else lacking(cost_per_trip_eur=params.cost_per_trip_eur)
    )
    if r:
        why["annual_cost_eur"] = r
    else:
        out["annual_cost_eur"] = new_trips * params.cost_per_trip_eur
    return out, why


# --------------------------------------------------------------------------- scenario scopes


def elderly_q3_threshold(national_areas: pd.DataFrame) -> float | None:
    """75th percentile of ``elderly_share`` over national IRIS (NaN excluded); freeze it once."""
    if "elderly_share" not in national_areas.columns:
        return None
    vals = _num(national_areas["elderly_share"]).dropna()
    return float(np.percentile(vals, 75)) if len(vals) else None


def ps1_scope(areas: pd.DataFrame) -> tuple[pd.DataFrame | None, str | None]:
    """Select IRIS with ``fedi_decile == 1`` and report if the ranks are unobserved."""
    miss = _need(areas, "fedi_decile")
    if miss:
        return None, miss
    ranks = _num(areas["fedi_decile"])
    scope = areas[ranks == 1]
    if not areas.empty and not ranks.notna().any():
        return scope, "No observed F-EDI ranks in this filter."
    return scope, None


def ps2_scope(areas: pd.DataFrame) -> tuple[pd.DataFrame | None, str | None]:
    """IRIS with ``evening_isolated`` True (no departure from 19:00). Null flag is out of scope."""
    miss = _need(areas, "evening_isolated")
    if miss:
        return None, miss
    return areas[areas["evening_isolated"].eq(True)], None


def ps3_scope(
    areas: pd.DataFrame, elderly_threshold: float | None
) -> tuple[pd.DataFrame | None, str | None]:
    """Rural IRIS (INSEE density 5-7, else ``urban_rural == 'rural'``) with 65+ share above threshold."""
    if elderly_threshold is None:
        return None, "elderly threshold unavailable (no elderly_share on national IRIS)"
    miss = _need(areas, "elderly_share")
    if miss:
        return None, miss
    if "density" in areas.columns:
        dens = _num(areas["density"])
        rural = (dens >= 5) & (dens <= 7)
    elif "urban_rural" in areas.columns:
        rural = areas["urban_rural"].astype(str).eq("rural")
    else:
        return None, "missing column(s): density or urban_rural"
    return areas[rural & (_num(areas["elderly_share"]) > elderly_threshold)], None


def _is_idfm(row: Mapping[str, Any]) -> bool:
    flag = row.get("is_idfm")
    if flag is not None and not (isinstance(flag, float) and math.isnan(flag)) and bool(flag):
        return True
    name = _fold(row.get("aom_name"))
    return "ile de france mobilites" in name or "idfm" in name


def aom_service_deficit(areas: pd.DataFrame, national_median_tpc: float) -> pd.DataFrame:
    """Per-AOM service deficit: sum(population * max(0, national_median - trips_per_capita)).

    Rows lacking population or trips_per_capita are skipped, never zero-filled.
    Columns: aom_id, population, deficit_trips, n_iris.
    """
    cols = ["aom_id", "population", "deficit_trips", "n_iris"]
    if _need(areas, "aom_id", "population", "trips_per_capita"):
        return pd.DataFrame(columns=cols)
    work = areas[["aom_id", "population", "trips_per_capita"]].copy()
    work["population"] = _num(work["population"])
    work["trips_per_capita"] = _num(work["trips_per_capita"])
    work = work.dropna(subset=["aom_id", "population", "trips_per_capita"])
    work["deficit_trips"] = work["population"] * (national_median_tpc - work["trips_per_capita"]).clip(lower=0)
    grouped = work.groupby("aom_id").agg(
        population=("population", "sum"), deficit_trips=("deficit_trips", "sum"), n_iris=("population", "size")
    )
    return grouped.reset_index()[cols]


def population_weighted_median_tpc(areas: pd.DataFrame) -> float | None:
    """Population-weighted median trips per capita over IRIS with population > 0.

    IRIS populations vary widely, so an unweighted area median describes a
    typical IRIS, not a typical resident. At an exact half-population split
    the two neighbouring values are averaged, which reproduces the ordinary
    median when all weights are equal. Returns None without usable rows.
    """
    if _need(areas, "population", "trips_per_capita"):
        return None
    work = pd.DataFrame(
        {"weight": _num(areas["population"]), "tpc": _num(areas["trips_per_capita"])}
    ).dropna()
    work = work[np.isfinite(work["weight"]) & np.isfinite(work["tpc"]) & work["weight"].gt(0)]
    if work.empty:
        return None
    work = work.sort_values("tpc", kind="mergesort")
    values = work["tpc"].to_numpy(float)
    cumulative = work["weight"].cumsum().to_numpy(float)
    half = cumulative[-1] / 2
    index = int(np.searchsorted(cumulative, half, side="left"))
    if cumulative[index] == half and index + 1 < len(values):
        return float((values[index] + values[index + 1]) / 2)
    return float(values[index])


def top_underserved_aoms(
    national_areas: pd.DataFrame,
    aom_df: pd.DataFrame | None,
    *,
    n: int = 5,
    national_median_tpc: float | None = None,
) -> tuple[pd.DataFrame | None, str | None]:
    """Top-``n`` AOMs by service deficit, Île-de-France Mobilités excluded.

    AOMs with zero deficit are not "underserved" and are dropped (so fewer than
    ``n`` rows can come back). Ties break on ``aom_id``.
    """
    if aom_df is None or "aom_id" not in aom_df.columns:
        return None, "AOM table unavailable: cannot identify and exclude Île-de-France Mobilités"
    if _need(national_areas, "aom_id", "population", "trips_per_capita"):
        return None, _need(national_areas, "aom_id", "population", "trips_per_capita")
    if national_median_tpc is None:
        national_median_tpc = population_weighted_median_tpc(national_areas)
        if national_median_tpc is None:
            return None, "no trips_per_capita values for IRIS with population > 0"
    deficits = aom_service_deficit(national_areas, national_median_tpc)
    idfm_ids = {str(r["aom_id"]) for r in aom_df.to_dict("records") if _is_idfm(r)}
    deficits = deficits[~deficits["aom_id"].astype(str).isin(idfm_ids)]
    deficits = deficits[deficits["deficit_trips"] > 0]
    deficits = deficits.sort_values(["deficit_trips", "aom_id"], ascending=[False, True]).head(n)
    return deficits.reset_index(drop=True), None


# --------------------------------------------------------------------------- scenarios


def build_scenario(
    scenario_id: str,
    scope: pd.DataFrame | None,
    reason: str | None,
    params: PolicyParameters,
) -> dict[str, Any]:
    """One scenario dict in the England ``_row_to_scenario`` shape (+ ``unavailable`` reasons).

    ``population_affected`` is ``None`` when the scope could not be built (reason in
    ``unavailable``); an empty but valid scope gives 0.
    """
    meta = _SCENARIO_META[scenario_id]
    pop = _population(scope) if scope is not None else None
    effects, why = modal_shift_effects(pop, params, scenario_id)
    unavailable: dict[str, str] = {}
    if pop is None:
        unavailable["population_affected"] = reason or "scope unavailable"
    if scope is None:
        unavailable["n_iris"] = unavailable["population_affected"]
    unavailable.update(why)
    if "co2_saved_tonnes" in why:
        unavailable["co2_saving_t_yr"] = why["co2_saved_tonnes"]
    cost_eur = effects["annual_cost_eur"]
    if cost_eur is None:
        unavailable["estimated_annual_cost_m"] = why["annual_cost_eur"]
        unavailable["price_year"] = (
            "No annual operating cost with a documented price year is available."
        )
    geography = meta.get("population_geography")
    return {
        **({"population_geography": geography} if geography else {}),
        "id": scenario_id,
        "name": meta["name"],
        "scope": meta["scope"],
        "population_affected": _int_or_none(pop),
        "n_iris": None if scope is None else int(len(scope)),
        "annual_additional_trips": _int_or_none(effects["annual_additional_trips"]),
        "estimated_annual_cost_m": None if cost_eur is None else cost_eur / 1e6,
        "price_year": params.cost_price_year if cost_eur is not None else None,
        "co2_saving_t_yr": effects["co2_saved_tonnes"],
        "co2_value": effects["co2_value"],
        "time_benefit_eur": effects["time_benefit_eur"],
        "confidence": meta["confidence"],
        "currency": "EUR",
        "unavailable": unavailable,
    }


def _scenario_stats(scenario: dict[str, Any], params: PolicyParameters) -> dict[str, Any]:
    appraisal = scenario.get("appraisal")
    unavailable = {}
    if appraisal is None:
        unavailable["appraisal"] = "No reviewed appraisal for this scenario and filter."
    if scenario["price_year"] is None:
        unavailable["price_year"] = scenario["unavailable"]["price_year"]
    return {
        "scenario": scenario,
        "appraisal": appraisal,
        "insufficient_data": scenario["population_affected"] is None,
        "currency": "EUR",
        "price_year": scenario["price_year"],
        "unavailable": unavailable,
        "assumptions": params.assumptions(),
        "provenance": _official_sources(
            params, "fedi", "insee_population", "nap", "quinet_vac", "ademe", "dgitm_vot", "cost_per_trip"
        ),
    }


def build_ps_scenarios(
    areas: pd.DataFrame,
    national_areas: pd.DataFrame,
    aom_df: pd.DataFrame | None,
    params: PolicyParameters,
    *,
    elderly_threshold: float | None = None,
    n_aoms: int = 5,
) -> dict[str, dict[str, Any]]:
    """The four scenarios ps1..ps4 keyed by id. ps4 is AOM-grain (always national, like England's LAD set)."""
    if areas.empty:
        return {
            sid: build_scenario(sid, None, "No IRIS input for this filter.", params)
            for sid in SCENARIO_IDS
        }
    if elderly_threshold is None:
        elderly_threshold = elderly_q3_threshold(national_areas)
    out: dict[str, dict[str, Any]] = {}
    scope, reason = ps1_scope(areas)
    out["ps1"] = build_scenario("ps1", None if reason else scope, reason, params)
    scope, reason = ps2_scope(areas)
    out["ps2"] = build_scenario("ps2", scope, reason, params)
    scope, reason = ps3_scope(areas, elderly_threshold)
    out["ps3"] = build_scenario("ps3", scope, reason, params)
    top, reason = top_underserved_aoms(national_areas, aom_df, n=n_aoms)
    if top is None:
        scope4 = None
    else:
        scope4 = national_areas[national_areas["aom_id"].isin(top["aom_id"])]
    out["ps4"] = build_scenario("ps4", scope4, reason, params)
    if top is not None:
        out["ps4"]["aom_ids"] = [str(a) for a in top["aom_id"]]
    return out


def build_ps_stats(scenario: dict[str, Any], params: PolicyParameters) -> dict[str, Any]:
    """ps1..ps4 / g5 stats (``{"scenario": ...}`` — policy_scenario.j2 shape)."""
    return _scenario_stats(scenario, params)


def build_ps5_stats(scenarios: Mapping[str, dict[str, Any]], params: PolicyParameters) -> dict[str, Any]:
    """ps5 comparison built from the SAME dicts as ps1..ps4 (no recomputation, so no drift).

    ``rows`` are the scenario dicts themselves (``rows[0]`` is ps1);
    ``scenarios`` is the scenario_comparison.j2 shape.
    """
    ordered = [scenarios[sid] for sid in SCENARIO_IDS if sid in scenarios]
    priced_years = {
        sc.get("price_year") for sc in ordered if sc["estimated_annual_cost_m"] is not None
    }
    comparable = len(priced_years) == 1 and None not in priced_years
    best_name: str | None = None
    best_ratio = math.inf
    items: list[dict[str, Any]] = []
    row_fields = {
        "population": "population_affected",
        "cost_m": "estimated_annual_cost_m",
        "co2_t": "co2_saving_t_yr",
    }
    for sc in ordered:
        pop = sc["population_affected"]
        cost = sc["estimated_annual_cost_m"]
        reasons = sc.get("unavailable", {})
        row = {
            "id": sc["id"], "name": sc["name"],
            "price_year": sc.get("price_year") if cost is not None else None,
            **{alias: sc[key] for alias, key in row_fields.items()},
        }
        missing = {
            alias: reasons.get(key) or f"No scenario {alias} value is available."
            for alias, key in row_fields.items() if row[alias] is None
        }
        if row["price_year"] is None:
            missing["price_year"] = reasons.get("price_year") or (
                "No single annual operating cost with a documented price year is available."
            )
        if missing:
            row["unavailable"] = missing
        items.append(row)
        if comparable and cost is not None and cost > 0 and pop:
            ratio = cost * 1e6 / pop
            if ratio < best_ratio:
                best_ratio, best_name = ratio, sc["name"]
    unavailable = {}
    if not priced_years:
        unavailable["price_year"] = "No scenario has a single annual operating cost."
    elif None in priced_years:
        unavailable["price_year"] = (
            "At least one annual operating cost has no documented price year."
        )
    elif not comparable:
        unavailable["price_year"] = "Annual operating costs use different price years."
    if best_name is None:
        unavailable["lowest_cost_per_person_scenario"] = unavailable.get("price_year") or (
            "No comparable scenario has both a positive population and a positive "
            "annual operating cost."
        )
    return {
        "scenarios": items,
        "rows": ordered,
        "lowest_cost_per_person_scenario": best_name,
        "price_year": next(iter(priced_years)) if comparable else None,
        "unavailable": unavailable,
        "insufficient_data": not ordered or all(s["population_affected"] is None for s in ordered),
        "currency": "EUR",
        "assumptions": params.assumptions(),
        "provenance": _official_sources(params, "fedi", "insee_population", "nap", "cerema_aom"),
    }


# --------------------------------------------------------------------------- a7


A7_OBSERVED_GAP = "partial_observed_weekday_departure_gap"
A7_UNKNOWN_SCOPE = "Some IRIS in scope have unknown weekday service or population."


def a7_service_inputs(areas: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Population, weekday departures per person, and the scored IRIS mask."""
    population = _num(areas["population"])
    service = _num(areas["trips_per_capita"])
    scored = population.gt(0) & np.isfinite(population) & service.ge(0) & np.isfinite(service)
    return population, service, scored.fillna(False)


def build_a7_stats(
    areas: pd.DataFrame,
    national_areas: pd.DataFrame,
    params: PolicyParameters,
    *,
    min_areas: int = MIN_AREAS_DEFAULT,
    require_complete_scope: bool = False,
) -> dict[str, Any]:
    """a7 gap-to-target (gap_to_target.j2 shape; ``n_lsoas`` is kept as an alias of ``n_iris``).

    target       = median trips_per_capita over national IRIS
    gap          = max(0, target - trips_per_capita), IRIS with null tpc skipped
    gap_trips    = sum(population * gap)   (weekday departures per person x people)
    mean_gap     = mean gap over the IRIS below target
    cost         = gap_trips * official cost per trip, else None + reason
    people_gap   = people below the national share within 400 m (preserved from v0)
    """
    n = int(len(areas))
    people_gap, people_reason = _people_gap(areas, national_areas)
    reasons = {"people_gap": people_reason} if people_reason else {}
    base: dict[str, Any] = {
        "n_iris": n, "n_lsoas": n, "unit": "weekday departures per person",
        "currency": "EUR", "people_gap": people_gap,
        "provenance": _official_sources(params, "insee_population", "nap", "cost_per_trip"),
    }

    def unavailable(reason: str) -> dict[str, Any]:
        fields = ("gap_trips", "total_annual_cost_m")
        if require_complete_scope:
            fields += (A7_OBSERVED_GAP,)
        return {
            **base, **dict.fromkeys(fields), "insufficient_data": True, "reason": reason,
            "unavailable": {**reasons, **dict.fromkeys(fields, reason)},
        }

    miss = _need(areas, "trips_per_capita", "population") or _need(
        national_areas, "trips_per_capita"
    )
    if miss:
        return unavailable(miss)
    work = pd.DataFrame({"tpc": _num(areas["trips_per_capita"]), "pop": _num(areas["population"])})
    unknown = False
    if require_complete_scope:
        population, _, scored = a7_service_inputs(areas)
        unknown = bool((~population.eq(0).fillna(False) & ~scored).any())
        base.update(n_scored=int(scored.sum()), n_unscored=int((~scored).sum()))
        work = work.loc[scored]
    else:
        work = work.dropna()
    if n < min_areas:
        return unavailable(f"fewer than {min_areas} IRIS in this filter")
    nat_tpc = _num(national_areas["trips_per_capita"]).dropna()
    if require_complete_scope:
        nat_tpc = nat_tpc[nat_tpc.ge(0) & np.isfinite(nat_tpc)]
    if nat_tpc.empty:
        return unavailable("no national trips_per_capita")
    target = float(nat_tpc.median())

    if work.empty:
        reason = "No IRIS with observed weekday service and population in this filter."
        return unavailable(f"{A7_UNKNOWN_SCOPE} {reason}" if unknown else reason)
    gap = (target - work["tpc"]).clip(lower=0)
    below = gap > 0
    n_below = int(below.sum())
    gap_trips = float((work["pop"] * gap).sum())
    cost_eur = (
        gap_trips * params.cost_per_trip_eur
        if params.cost_per_trip_eur is not None and not unknown else None
    )
    if cost_eur is None:
        reasons["total_annual_cost_m"] = "no official operating cost per trip supplied"
        reasons["price_year"] = reasons["total_annual_cost_m"]
    if not n_below:
        reasons["mean_gap"] = "No observed IRIS below the weekday service target."
    chart_rows = (
        a7_chart_rows(areas.loc[scored], national_areas, target=target)
        if require_complete_scope else a7_chart_rows(areas, national_areas)
    )
    stats = {
        **base,
        "insufficient_data": False,
        "target": target,
        "n_below": n_below,
        "n_iris_scored": int(len(work)),
        "n_iris_null_tpc": n - int(len(work)),
        "pct_below": n_below / len(work) * 100.0,
        "mean_gap": float(gap[below].mean()) if n_below else None,
        "gap_trips": gap_trips,
        "total_annual_cost_m": None if cost_eur is None else cost_eur / 1e6,
        "price_year": params.cost_price_year if cost_eur is not None else None,
        "chart_rows": chart_rows,
        "unavailable": reasons,
    }
    if unknown:
        reason = f"Scored cohort only. {A7_UNKNOWN_SCOPE}"
        partial = {A7_OBSERVED_GAP: reason, "n_below": reason, "pct_below": reason}
        if n_below:
            partial["mean_gap"] = reason
        stats.update(
            gap_trips=None, total_annual_cost_m=None, price_year=None, reason=A7_UNKNOWN_SCOPE,
            partial=partial,
            note=(
                f"The scored cohort has a gap of {gap_trips:,.12g} "
                "departures per reference weekday."
            ),
        )
        stats[A7_OBSERVED_GAP] = gap_trips
        reasons.update(dict.fromkeys(
            ("gap_trips", "total_annual_cost_m", "price_year"), A7_UNKNOWN_SCOPE,
        ))
    return stats


def _people_gap(areas: pd.DataFrame, national: pd.DataFrame) -> tuple[float | None, str | None]:
    miss = _need(areas, "within_400m", "population") or _need(national, "within_400m", "population")
    if miss:
        return None, miss

    def share(df: pd.DataFrame) -> tuple[float, float] | None:
        ok = df["within_400m"].notna() & _num(df["population"]).notna()
        pop = _num(df.loc[ok, "population"])
        if pop.sum() <= 0:
            return None
        covered = float(pop[df.loc[ok, "within_400m"].astype(bool)].sum())
        return covered / float(pop.sum()), float(pop.sum())

    nat, loc = share(national), share(areas)
    if nat is None or loc is None:
        return None, "no population with a known within_400m flag"
    return max(0.0, nat[0] - loc[0]) * loc[1], None


def a7_chart_rows(
    areas: pd.DataFrame, national_areas: pd.DataFrame, *, target: float | None = None,
) -> list[dict[str, Any]]:
    """Per-région service deficit (departures x people) for the a7 horizontal bar."""
    if _need(areas, "region", "trips_per_capita", "population") or _need(national_areas, "trips_per_capita"):
        return []
    if target is None:
        nat_tpc = _num(national_areas["trips_per_capita"]).dropna()
        if nat_tpc.empty:
            return []
        target = float(nat_tpc.median())
    rows = []
    for region, grp in areas.groupby("region"):
        d = pd.DataFrame({"t": _num(grp["trips_per_capita"]), "p": _num(grp["population"])}).dropna()
        if not d.empty:
            deficit = (d["p"] * (target - d["t"]).clip(lower=0)).sum()
            rows.append({"label": str(region), "value": float(deficit)})
    return sorted(rows, key=lambda r: -r["value"])


# --------------------------------------------------------------------------- j1 / j2 / j3


def _appraise_section(section_id: str, region_name: str, scheme: Scheme | None) -> dict[str, Any]:
    stats = build_economic_stats(
        section_id, None, region_name, country="france",
        scheme=scheme_for_appraisal(scheme) if scheme is not None else None,
    )
    stats["unavailable"] = stats["unavailable"].copy()
    for key in (
        "price_year", "opening_year", "appraisal_years", "appraisal_source", "scheme_evidence",
    ):
        if stats[key] is None:
            stats["unavailable"][key] = "No reviewed appraisal for this scenario and filter."
    for result in (stats, *stats["sensitivity"].values()):
        if result["pv_net_public_expenditure"] is None:
            result["unavailable"].setdefault(
                "pv_net_public_expenditure",
                "Needs a complete discounted public funding account with tax receipts.",
            )
    return stats


def build_j1_stats(
    areas: pd.DataFrame, params: PolicyParameters, region_name: str = "France", *, scheme: Scheme | None = None,
) -> dict[str, Any]:
    stats = _appraise_section("j1_economic_value", region_name, scheme)
    stats["people_beyond_400m"], proximity_reason = _people_beyond_400m(areas)
    stats.update(by_region=[], insufficient_data=areas.empty)
    if proximity_reason:
        stats["unavailable"]["people_beyond_400m"] = proximity_reason
    if stats["annual_benefit"] is None:
        stats["unavailable"]["annual_benefit"] = stats["reason"]
    if stats["n_trips"] is None:
        stats["unavailable"]["n_trips"] = stats["unavailable"]["additional_trips"]
    return stats


def _people_beyond_400m(areas: pd.DataFrame) -> tuple[float | None, str | None]:
    miss = _need(areas, "within_400m", "population")
    if miss:
        return None, miss
    ok = areas["within_400m"].notna() & _num(areas["population"]).notna()
    if not ok.any():
        return None, "No IRIS with observed stop proximity and population in this filter."
    out = ~areas.loc[ok, "within_400m"].astype(bool)
    return float(_num(areas.loc[ok, "population"])[out].sum()), None


def build_j2_stats(
    areas: pd.DataFrame, region_name: str = "France", *, scheme: Scheme | None = None,
) -> dict[str, Any]:
    stats = _appraise_section("j2_bcr", region_name, scheme)
    stats["people_gap"], stats["people_gap_unavailable_reason"] = _people_beyond_400m(areas)
    if stats["people_gap"] is None:
        stats["unavailable"]["people_gap"] = stats["people_gap_unavailable_reason"]
    if stats["investment_m"] is None:
        stats["unavailable"]["investment_m"] = stats["unavailable"]["pv_costs"]
    stats.update(omit_euro=stats["bcr"] is None, insufficient_data=areas.empty)
    return stats


def quinet_2019_sensitivity(
    tonnes: float | None, valuation_year: int | None, price_year: int | None,
    *, tonnes_reason: str | None = None,
) -> dict[str, Any]:
    profile = parameters("france")
    price = (
        carbon_unit_price(valuation_year, profile, historic=True, target_year=price_year)
        if valuation_year is not None and price_year is not None else None
    )
    value = None if tonnes is None or price is None else tonnes * price / 1000
    unavailable = {}
    if price is None:
        unavailable["carbon_price"] = (
            "Needs a valuation year covered by Quinet 2019 and a cited CPI conversion."
        )
    if value is None:
        unavailable["co2_value_k"] = (
            unavailable.get("carbon_price") or tonnes_reason or "Needs scoped net CO₂e."
        )
    return {
        "carbon_price": price, "co2_value_k": value, "price_year": price_year,
        "carbon_valuation_year": valuation_year,
        "source": profile["carbon_quinet_2019_sensitivity"].model_dump(exclude={"value"}),
        "unavailable": unavailable,
    }


def build_j3_stats(
    areas: pd.DataFrame, params: PolicyParameters, scope: str = "France", *, scheme: Scheme | None = None,
) -> dict[str, Any]:
    """j3 carbon (carbon_reduction.j2 shape). CO2 in tonnes, value in k EUR (``co2_value_k``).

    Value reviewed net savings or the balance of avoided car and added bus vehicle-km.
    """
    profile = parameters("france")
    car_factor = profile["car_operating_factor"]
    valuation_year = params.vac_year if scheme is None else scheme.opening_year
    reference = params.vac_year
    price_year = _scheme_price_year()
    price = params.vac_eur_per_tco2e
    carbon_price = None
    price_reason = None
    if None not in (price, reference, valuation_year) and valuation_year >= reference:
        if (price, reference, params.vac_price_year) == (
            profile["carbon"].value, profile["carbon_year"].value, profile["carbon"].price_base,
        ):
            carbon_price = carbon_unit_price(valuation_year, profile)
        else:
            carbon_price = rebase_euros(
                price * (1 + profile["carbon_growth"].value) ** (valuation_year - reference),
                params.vac_price_year, profile,
            )
    bus_factor = bus_km = None
    if scheme is None:
        effects, why = modal_shift_effects(_population(areas), params)
        co2 = None
        trips = effects["modal_shift_trips"]
        why["co2_saved_tonnes"] = (
            "Needs scoped added bus vehicle-km, a cited bus fleet emissions factor, "
            "and avoided car vehicle-km."
        )
        provenance = _official_sources(params, "insee_population", "nap", "quinet_vac")
    else:
        scheme = common_price_scheme(scheme, profile)
        annual = scheme.forecasts.get(valuation_year, scheme.annual)
        trips, co2, why = _appraised_modal_shift(scheme, annual, car_factor.value)
        if annual is not None and scheme.mode == "bus":
            bus_factor = annual.fr_bus_emission_factor
            bus_km = france_added_bus_vehicle_km(annual)
        if annual is not None:
            price_reason = annual.fr_unavailable_money.get("carbon_price")
            if price_reason or annual.carbon_price is not None:
                carbon_price = annual.carbon_price
        provenance = [scheme.model_dump(include={"source_title", "url", "table_page"}),
                      *_official_sources(params, "quinet_vac"),
                      profile["indices"].model_dump(exclude={"value"})]
    value = None if co2 is None or carbon_price is None else co2 * carbon_price
    unavailable = {}
    if co2 is None:
        unavailable["co2_saving_tonnes"] = why.get("co2_saved_tonnes", "unavailable")
    if value is None:
        unavailable["co2_value_k"] = (
            price_reason or unavailable.get("co2_saving_tonnes", "No cited value of carbon.")
        )
    if carbon_price is None:
        unavailable["carbon_price"] = (
            price_reason or "No cited value of carbon in the exhibit's price year."
        )
        for key in ("price_year", "carbon_valuation_year"):
            unavailable[key] = unavailable["carbon_price"]
    if trips is None:
        unavailable["modal_shift_trips"] = why.get("modal_shift_trips", "No scoped displaced car trips.")
    factors: dict[str, Any] = {
        "bus": bus_factor.kg_co2e_per_vehicle_km if bus_factor is not None else None,
        "car": car_factor.value,
    }
    if bus_factor is None:
        factors["unavailable"] = {"bus": "No cited emissions factor for the added bus fleet."}
    else:
        provenance.append(bus_factor.model_dump(exclude={"kg_co2e_per_vehicle_km"}))
    bus_tonnes = france_bus_emissions_tonnes(bus_km, bus_factor)
    if bus_km is None:
        unavailable["incremental_bus_vehicle_km"] = "Needs scoped additional bus vehicle-km."
    if bus_tonnes is None:
        unavailable["incremental_bus_co2_tonnes"] = unavailable.get(
            "incremental_bus_vehicle_km", "Needs a cited emissions factor for the added bus fleet."
        )
    provenance.extend((
        car_factor.model_dump(exclude={"value"}),
        {"name": "DGITM, Référentiel d’évaluation des projets de transport",
         "url": DGITM_EMISSIONS_URL,
         "year": 2014, "note": "Fiche IV.6 §2, energy consumption and fuel or electricity factors"},
    ))
    plateau = profile["carbon_plateau"]
    provenance.append({
        "name": plateau.source_title, "url": plateau.url, "year": profile["carbon_year"].value,
        "price_year": plateau.price_base, "note": plateau.table_page,
    })
    return {
        "co2_saving_tonnes": co2,
        "co2_value_k": None if value is None else value / 1000.0,
        "scope": scope,
        "carbon_price": carbon_price,
        "carbon_price_unit": "EUR per tCO2e",
        "price_year": price_year if carbon_price is not None else None,
        "carbon_valuation_year": valuation_year if carbon_price is not None else None,
        "modal_shift_trips": trips,
        "incremental_bus_vehicle_km": bus_km,
        "incremental_bus_co2_tonnes": bus_tonnes,
        "factors_kg_per_vehicle_km": factors,
        "by_region": [],
        "insufficient_data": co2 is None,
        "assumptions": params.assumptions(),
        "unavailable": unavailable,
        "provenance": provenance,
        "carbon_sensitivity": {
            "quinet_2019": quinet_2019_sensitivity(
                co2, valuation_year, price_year,
                tonnes_reason=unavailable.get("co2_saving_tonnes"),
            ),
        },
    }


def _appraised_modal_shift(
    scheme: Scheme, annual: AnnualInputs | None, car_factor: float,
) -> tuple[float | None, float | None, dict[str, str]]:
    if annual is None:
        reason = "Needs opening-year travel data."
        return None, None, {"co2_saved_tonnes": reason}

    car_pkm, car_distance = annual.removed_car_passenger_km, annual.displaced_car_trip_km
    trips = None
    if car_pkm is not None and car_pkm >= 0 and car_distance is not None:
        trips = car_pkm / car_distance
    additional = None
    if trips is None and annual.displaced_car_share is not None:
        appraisal = appraise("france", scheme.scenario, scheme_for_appraisal(scheme))
        additional = appraisal["additional_trips"]
        if additional is not None and additional >= 0:
            trips = additional * annual.displaced_car_share
    co2, reason = france_carbon_tonnes(scheme, annual, additional, car_factor)
    return trips, co2, {"co2_saved_tonnes": reason} if reason else {}


# --------------------------------------------------------------------------- bsa1 / bsa3


# Cerema RT_2026_AOM, BANATIC legal-form codes and CGCT L5731-3 / L5741-1.
GOVERNANCE_TIERS_BY_FORM = {
    "metro": 1,
    "metropole": 1,
    "cu": 1,
    "communaute urbaine": 1,
    "idfm": 1,
    "ile de france mobilites": 1,
    "ca": 2,
    "communaute d agglomeration": 2,
    "cc": 3,
    "communaute de communes": 3,
    "commune": 3,
    "region": 3,
    "departement": 3,
    "syndicat": 3,
    "syndicat mixte": 3,
    "syndicat mixte ouvert": 3,
    "syndicat mixte ferme": 3,
    "syndicat sru": 3,
    "petr": 3,
    "pole d equilibre territorial et rural": 3,
    "polem": 3,
    "pole metropolitain": 3,
}


def governance_tier(forme_juridique: Any, name: Any = None, is_idfm: bool = False) -> int | None:
    """AOM governance tier from the legal form (Cerema). ``None`` when unrecognised.

    1 = Métropole / communauté urbaine / Île-de-France Mobilités
    2 = Communauté d'agglomération
    3 = Communauté de communes / commune / Région / département / syndicat
    """
    if is_idfm or _is_idfm({"aom_name": name}):
        return 1
    return GOVERNANCE_TIERS_BY_FORM.get(_fold(forme_juridique))


def build_aom_readiness(aom_df: pd.DataFrame, areas: pd.DataFrame) -> pd.DataFrame:
    """Per-AOM governance readiness (0-100) — an Aequitas index, not an official statistic.

    Equal-weight mean of the AVAILABLE components (at least 2 needed, else NaN):
        tier_points   = (4 - governance_tier) / 3 * 100
        vm_percentile = percentile rank of the Versement Mobilité rate among AOMs
                        with a published rate (needs >= 2 rates)
        coverage_pct  = population-weighted % within 400 m of a stop (IRIS joined on aom_id)
    """
    recs = aom_df.to_dict("records")
    out = pd.DataFrame(
        {
            "aom_id": [r["aom_id"] for r in recs],
            "aom_name": [r.get("aom_name") for r in recs],
            "region": [r.get("region") for r in recs],
            "vm_taux": [r.get("vm_taux") for r in recs],
        }
    )
    tiers = [governance_tier(r.get("forme_juridique"), r.get("aom_name"), _is_idfm(r)) for r in recs]
    out["governance_tier"] = pd.array(tiers, dtype="Int64")
    out["governance_tier_reason"] = [
        None if tier is not None else (
            f"No governance tier is defined for the Cerema legal form {form!r}."
            if _fold(form) else "Cerema does not publish a legal form for this AOM."
        )
        for tier, form in zip(tiers, (r.get("forme_juridique") for r in recs), strict=True)
    ]
    out["tier_label"] = [TIER_LABELS.get(t) if t is not None else None for t in tiers]
    out["tier_points"] = [None if t is None else (4 - t) / 3 * 100.0 for t in tiers]
    out["tier_points"] = _num(out["tier_points"])

    vm = _num(out["vm_taux"])
    out["vm_taux"] = vm
    out["vm_percentile"] = vm.rank(pct=True) * 100.0 if vm.notna().sum() >= 2 else np.nan

    cov = pd.Series(np.nan, index=out.index)
    if not _need(areas, "aom_id", "population", "within_400m"):
        a = areas[["aom_id", "population", "within_400m"]].copy()
        a["population"] = _num(a["population"])
        a = a[a["population"].notna() & a["within_400m"].notna()]
        a["covered"] = a["population"].where(a["within_400m"].astype(bool), 0.0)
        g = a.groupby("aom_id").agg(pop=("population", "sum"), cov=("covered", "sum"))
        pct = (g["cov"] / g["pop"] * 100.0).where(g["pop"] > 0)
        cov = out["aom_id"].map(pct)
    out["coverage_pct"] = _num(cov)

    comps = out[["tier_points", "vm_percentile", "coverage_pct"]]
    out["n_components"] = comps.notna().sum(axis=1)
    out["franchising_readiness"] = comps.mean(axis=1).where(out["n_components"] >= 2)
    return out


def build_bsa1_stats(
    readiness: pd.DataFrame, params: PolicyParameters, region: str = "all", region_name: str | None = None
) -> dict[str, Any]:
    """bsa1 ranking.j2 stats: best/worst région by mean AOM readiness (reuses England ``build_ranking_stats``).

    ``readiness.region`` must use the same label as ``region_name``. AOMs with a null
    score or no région are left out of the ranking, not scored 0.
    """
    frame = readiness.dropna(subset=["franchising_readiness", "region"])[["region", "franchising_readiness"]]
    ranking = build_ranking_stats(
        "bsa1_franchising_readiness", frame, frame, region, region_name, full_precision=True,
    )
    prov = _official_sources(params, "cerema_aom", "nap")
    if not ranking:
        return {
            "insufficient_data": True,
            "reason": "fewer than two régions with a scored AOM" if region == "all" else "région has no scored AOM",
            "n_aom_scored": int(len(frame)),
            "provenance": prov,
        }
    return {
        **ranking,
        "insufficient_data": False,
        "n_aom_scored": int(len(frame)),
        "n_aom_total": int(len(readiness)),
        "method": "equal-weight mean of governance tier, Versement Mobilité percentile, 400 m coverage",
        "provenance": prov,
    }


def build_bsa3_stats(
    readiness: pd.DataFrame, params: PolicyParameters, urban_rural: str = "all"
) -> dict[str, Any]:
    """bsa3 tier_distribution.j2 stats; tiers are AOM governance tiers (not score bands)."""
    if readiness.empty:
        reason = "no AOM"
        return {
            "insufficient_data": True, "reason": reason, "top_score": None,
            "unavailable": {"top_score": reason},
            "provenance": _official_sources(params, "cerema_aom"),
        }
    tiers = readiness["governance_tier"]
    counts = {t: int((tiers == t).sum()) for t in (1, 2, 3)}
    top_name = top_score = None
    scored = readiness.dropna(subset=["franchising_readiness"])
    if not scored.empty:
        best = scored.sort_values(["franchising_readiness", "aom_id"], ascending=[False, True]).iloc[0]
        top_name = str(best["aom_name"]) if pd.notna(best["aom_name"]) else str(best["aom_id"])
        top_score = float(best["franchising_readiness"])
    stats = {
        "n_total": int(len(readiness)),
        "n_tier1": counts[1],
        "n_tier2": counts[2],
        "n_tier3": counts[3],
        "n_unclassified": int(tiers.isna().sum()),
        "tier_basis": "governance legal form (Cerema forme_juridique)",
        "tier_labels": {str(k): v for k, v in TIER_LABELS.items()},
        "top_lad": top_name,
        "top_score": top_score,
        "is_lad_level_unfiltered": urban_rural != "all",
        "insufficient_data": False,
        "provenance": _official_sources(params, "cerema_aom"),
    }
    if top_score is None:
        stats["unavailable"] = dict.fromkeys(
            ("top_score", "top_lad"), "No AOM readiness score is available.",
        )
    return stats


# --------------------------------------------------------------------------- orchestration


def build_policy_section_stats(
    areas: pd.DataFrame,
    national_areas: pd.DataFrame,
    aom_df: pd.DataFrame | None,
    params: PolicyParameters,
    *,
    region: str = "all",
    region_name: str = "France",
    urban_rural: str = "all",
    min_areas: int = MIN_AREAS_DEFAULT,
    a7_require_complete_scope: bool = False,
    schemes: Mapping[str, Scheme] | None = None,
) -> dict[str, dict[str, Any]]:
    """Stats for all 12 FR-5 sections, keyed by section_id.

    ``g5_scenario_model`` is the ps1 stats (headline scenario) and ``ps5`` is built from
    the same scenario dicts, so ``ps5["rows"][0] is ps1["scenario"]``.
    """
    scenarios = build_ps_scenarios(areas, national_areas, aom_df, params)
    schemes = schemes or {}
    for sid, sc in scenarios.items():
        result = _appraise_section(_SCENARIO_META[sid]["section"], region_name, schemes.get(sid))
        population_reason = sc["unavailable"].get("population_affected")
        unavailable = result["unavailable"].copy()
        if population_reason:
            unavailable["population_affected"] = population_reason
        if sc["n_iris"] is None:
            unavailable["n_iris"] = sc["unavailable"]["n_iris"]
        if sid not in schemes:
            unavailable["price_year"] = "No reviewed appraisal for this scenario and filter."
        for alias, source_field in (
            ("estimated_annual_cost_m", "operating_cost"), ("annual_time_benefit", "time_benefit"),
            ("time_benefit_eur", "time_benefit"), ("co2_value", "carbon_benefit"),
            ("annual_additional_trips", "additional_trips"),
            ("co2_saving_t_yr", "net_tonnes_saved"),
        ):
            if result[source_field] is None:
                unavailable[alias] = unavailable[source_field]
        sc.update(
            scenario_fields(result),
            appraisal=result,
            time_benefit_eur=result["time_benefit"],
            price_year=result["price_year"] if sid in schemes else None,
            co2_value=result["carbon_benefit"],
            unavailable=unavailable,
        )
    ps1 = build_ps_stats(scenarios["ps1"], params)
    stats: dict[str, dict[str, Any]] = {
        "a7_investment_gap": build_a7_stats(
            areas, national_areas, params, min_areas=min_areas,
            require_complete_scope=a7_require_complete_scope,
        ),
        "g5_scenario_model": ps1,
        "j1_economic_value": build_j1_stats(areas, params, region_name, scheme=schemes.get("ps1")),
        "j2_bcr": build_j2_stats(areas, region_name, scheme=schemes.get("ps1")),
        "j3_carbon": build_j3_stats(areas, params, region_name, scheme=schemes.get("ps1")),
        "ps1_freq_restoration": ps1,
        "ps2_evening_extension": build_ps_stats(scenarios["ps2"], params),
        "ps3_drt_rural": build_ps_stats(scenarios["ps3"], params),
        "ps4_franchise": build_ps_stats(scenarios["ps4"], params),
        "ps5_scenario_comparison": build_ps5_stats(scenarios, params),
    }
    if aom_df is not None and "aom_id" in aom_df.columns and "forme_juridique" in aom_df.columns:
        readiness = build_aom_readiness(aom_df, national_areas)
        stats["bsa1_franchising_readiness"] = {
            **build_bsa1_stats(readiness, params, region, region_name),
            "chart_rows": readiness_chart_rows(readiness),
        }
        stats["bsa3_tier_distribution"] = build_bsa3_stats(readiness, params, urban_rural)
    else:
        reason = "Cerema AOM table (aom_id, forme_juridique) unavailable"
        missing_aom = {"insufficient_data": True, "reason": reason, "provenance": []}
        stats["bsa1_franchising_readiness"] = missing_aom
        stats["bsa3_tier_distribution"] = {
            **missing_aom, "top_score": None, "unavailable": {"top_score": reason},
        }
    stats["ps5_scenario_comparison"]["appraisal_method"] = "bus_scheme_v1"
    return stats


# --------------------------------------------------------------------------- charts


def _bar(
    rows: list[dict[str, Any]], section_id: str, x_label: str, y_label: str = "Région",
    *, full_precision: bool = False,
) -> dict[str, Any]:
    if not rows:
        return {}
    data = pd.DataFrame({"label": [r["label"] for r in rows], "value": [r["value"] for r in rows]})
    exhibit = chart_data_builder.build_horizontal_bar(
        data=data, title=SECTION_TITLES[section_id], x_label=x_label, y_label=y_label
    )
    if full_precision:
        values = {row["label"]: row["value"] for row in rows}
        for item in exhibit["data"]:
            item["value"] = values[item["label"]]
    return exhibit


def policy_chart(section_id: str, stats: dict[str, Any]) -> dict[str, Any]:
    """chart_data for a FR-5 section; ``{}`` when there is nothing real to draw (j2 always)."""
    if not stats:
        return {}
    if section_id in {"j1_economic_value", "j2_bcr"}:
        field, label, unit = (("annual_benefit", "Annual passenger time benefit", "EUR/year")
                              if section_id == "j1_economic_value" else ("bcr", "Benefit-cost ratio", "BCR"))
        value = stats.get(field)
        if value is None:
            return {}
        return chart_data_builder.build_kpi_tiles(
            tiles=[{"label": label, "value": value, "unit": unit}], title=label,
        )
    title = SECTION_TITLES[section_id]
    if section_id in ("ps1_freq_restoration", "ps2_evening_extension", "ps3_drt_rural", "ps4_franchise",
                      "g5_scenario_model"):
        sc = stats.get("scenario")
        if not sc or sc["population_affected"] is None:
            return {}
        tiles = [
            {"label": "Population affected", "value": int(sc["population_affected"]), "unit": "people"},
            {"label": "Annual cost", "unit": "€m/yr",
             "value": None if sc["estimated_annual_cost_m"] is None else round(sc["estimated_annual_cost_m"], 2)},
            {"label": "CO₂ saved", "unit": "t/yr",
             "value": None if sc["co2_saving_t_yr"] is None else round(sc["co2_saving_t_yr"], 1)},
        ]
        return chart_data_builder.build_kpi_tiles(tiles=tiles, title=title)
    if section_id == "ps5_scenario_comparison":
        if not stats.get("scenarios"):
            return {}
        rows = []
        for s in sorted(stats["scenarios"], key=lambda s: -(s["population"] or 0)):
            pop, cost, co2 = s["population"], s["cost_m"], s["co2_t"]
            rows.append({
                "Scenario": s["name"],
                "Population affected": pop,
                "Cost €m/yr": None if cost is None else round(cost, 2),
                "Price year": s["price_year"],
                "CO2 t/yr": None if co2 is None else round(co2, 1),
                "Cost/beneficiary (€)": round(cost * 1e6 / pop, 2) if cost is not None and pop else None,
            })
        return chart_data_builder.build_table(
            columns=[
                "Scenario", "Population affected", "Cost €m/yr", "Price year", "CO2 t/yr",
                "Cost/beneficiary (€)",
            ],
            rows=rows, title=title,
        )
    if section_id == "a7_investment_gap":
        label = (
            "Weekday departure gap (scored cohort)" if stats.get(A7_OBSERVED_GAP) is not None
            else "Weekday departure gap"
        )
        return _bar(stats.get("chart_rows") or [], section_id, label)
    if section_id == "j3_carbon":
        rows = [{"label": r["name"], "value": r["value"]} for r in stats.get("by_region") or []]
        return _bar(rows, section_id, "Net CO₂ saved (t/yr)")
    if section_id == "bsa1_franchising_readiness":
        return _bar(
            stats.get("chart_rows") or [], section_id, "Readiness score (0-100)",
            full_precision=True,
        )
    if section_id == "bsa3_tier_distribution":
        if stats.get("insufficient_data"):
            return {}
        cats = [TIER_LABELS[1], TIER_LABELS[2], TIER_LABELS[3]]
        return chart_data_builder.build_grouped_bar(
            categories=cats,
            series=[{"name": "AOMs", "values": [stats["n_tier1"], stats["n_tier2"], stats["n_tier3"]]}],
            title=title,
        )
    return {}


def readiness_chart_rows(readiness: pd.DataFrame) -> list[dict[str, Any]]:
    """Mean readiness per région for the bsa1 bar (attach to bsa1 stats as ``chart_rows``)."""
    frame = readiness.dropna(subset=["franchising_readiness", "region"])
    if frame.empty:
        return []
    by = frame.groupby("region")["franchising_readiness"].mean().sort_values(ascending=False)
    return [{"label": str(k), "value": float(v)} for k, v in by.items()]
