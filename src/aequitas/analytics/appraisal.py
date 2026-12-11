"""Incremental public bus scheme appraisal in constant, in-country prices.

A Scheme is one authority's cited evidence for one scenario and filter. Annual
inputs are constant only if the study supplies a recurring forecast. Dated
forecasts replace that year's entire row. Passenger journeys are boardings,
never timetable departures. Year zero is immediately before the opening year.
"""
from __future__ import annotations

import math
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    field_validator,
    model_serializer,
    model_validator,
)

from aequitas.analytics.france_externalities import (
    FuelTaxExposure,
    NoiseExposure,
    noise_benefit,
    public_tax_loss,
)
from aequitas.analytics.france_prices import carbon_unit_price, common_price_scheme
from aequitas.france.carbon_evidence import TCSP393_SOURCE_ID

Country = Literal["england", "ireland", "netherlands", "france"]
Scenario = Literal["ps1", "ps2", "ps3", "ps4"]
Case = Literal["low", "central", "high"]
Purpose = Literal["business", "commute", "other", "holiday", "unspecified"]
Amount = Annotated[float, Field(ge=0)]
Positive = Annotated[float, Field(gt=0)]
Share = Annotated[float, Field(ge=0, le=1)]
CASES = ("low", "central", "high")
PRICE_YEAR = {"england": 2023, "ireland": 2016, "netherlands": 2022, "france": 2022}
SCENARIOS = {
    "ps1_freq_restoration": "ps1", "ps2_evening_extension": "ps2",
    "ps3_drt_rural": "ps3", "ps4_franchise": "ps4",
}


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)
    source_title: str = Field(min_length=1)
    url: str
    table_page: str = Field(min_length=1)

    @field_validator("url")
    @classmethod
    def source_url(cls, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username:
            raise ValueError("a public source URL is required")
        return url


class Parameter(Evidence):
    value: Any
    unit: str = Field(min_length=1)
    price_base: str | int
    # A cited source that could not be stored under data/raw sets local_file
    # to null and explains why in download_status. Both stay out of the dump
    # unless the YAML entry sets them.
    local_file: str | None = None
    download_status: str | None = None

    @model_serializer(mode="wrap")
    def _storage_only_when_set(self, handler: SerializerFunctionWrapHandler) -> dict:
        data = handler(self)
        for key in ("local_file", "download_status"):
            if key not in self.model_fields_set:
                data.pop(key, None)
        return data


class FranceBusEmissionFactor(Evidence):
    """Upstream and operating emissions for the scoped added bus fleet (DGITM IV.6 §2)."""

    kg_co2e_per_vehicle_km: Amount

    def tonnes_for(self, vehicle_km: float) -> float:
        return vehicle_km * self.kg_co2e_per_vehicle_km / 1000


@lru_cache(maxsize=4)
def parameters(country: Country) -> dict[str, Parameter]:
    if country not in PRICE_YEAR:
        raise ValueError(f"Unsupported country {country}")
    path = files(__package__).joinpath("appraisal_parameters", f"{country}.yaml")
    return TypeAdapter(dict[str, Parameter]).validate_python(yaml.safe_load(path.read_text()))


class FranceRideTime(BaseModel):
    """Measured ride time and passenger loading in one scenario (DGITM V.3)."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    hours: Amount
    posture: Literal["seated", "standing"]
    standing_passengers_per_m2: Amount

    def weighted_hours(self, weights: dict) -> float:
        if self.standing_passengers_per_m2 == 0:
            return self.hours
        rule = weights[self.posture]
        return self.hours * (rule["intercept"] + rule["slope"] * self.standing_passengers_per_m2)


class FranceReliabilityChange(BaseModel):
    """Reduction in one measured reliability statistic, in hours per journey."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    measure: Literal["p90_p50", "standard_deviation", "mean_delay"]
    hours_saved: float


class FranceTimeChanges(BaseModel):
    """Signed hours saved per trip. Supply each component, including observed zeros."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    wait: float
    walk: float
    transfer: float
    in_vehicle: float | None = None
    crowded_rides: tuple[FranceRideTime, FranceRideTime] | None = None  # reference, project
    reliability: FranceReliabilityChange | None = None

    @model_validator(mode="after")
    def one_ride_measure(self) -> FranceTimeChanges:
        if (self.in_vehicle is None) == (self.crowded_rides is None):
            raise ValueError(
                "Supply an in-vehicle change or both reference and project ride conditions"
            )
        return self

    def weighted_hours(self, p: dict, mode: str) -> float:
        ride = self.in_vehicle
        if self.crowded_rides:
            before, after = self.crowded_rides
            weights = p["crowding_weight"]
            ride = before.weighted_hours(weights) - after.weighted_hours(weights)
        assert ride is not None
        hours = (
            ride + self.wait * p["wait_weight"]
            + self.walk * p["walk_weight"] + self.transfer * p["transfer_weight"]
        )
        if self.reliability:
            ratio = p["reliability_ratios"][self.reliability.measure][mode]
            hours += self.reliability.hours_saved * ratio
        return hours


class AnnualInputs(BaseModel):
    """Physical changes per operating year. Local money uses Scheme.price_year.

    Local monetary forecasts are already in the national unit of account and
    the year's real values. Other external benefits exclude time, carbon and
    the explicitly modelled externalities (including indirect tax in England).
    """
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    baseline_passengers: Amount | None = None
    # A scoped population can be converted to passenger demand only with a
    # cited passenger survey or peer forecast, never with GTFS trips/capita.
    target_population: Amount | None = None
    baseline_journeys_per_person: Amount | None = None
    peer_journeys_per_person: Amount | None = None
    peer_uptake_share: Share | None = None
    intervention_passengers: Amount | None = None
    frequency_before: Amount | None = None  # departures/hour
    frequency_after: Amount | None = None
    service_km_before: Amount | None = None
    service_km_after: Amount | None = None
    frequency_scales_service_km: bool = False  # unchanged route, span and operating days
    gjt_before_minutes: Positive | None = None
    gjt_after_minutes: Positive | None = None
    time_saved_hours: float | None = None  # generalised time saved per journey
    fr_time_changes: FranceTimeChanges | None = None
    fr_interurban_distance_km: Positive | None = None  # distance for the monetised travellers
    random_arrivals: bool = False  # authority supports half-headway waiting
    additional_vehicle_km: Amount | None = None
    additional_vehicle_hours: Amount | None = None
    scheduled_speed_kmh: Positive | None = None
    bus_trip_km: Positive | None = None
    displaced_car_trip_km: Positive | None = None
    displaced_car_share: Share | None = None
    displaced_car_occupancy: Positive | None = None
    removed_car_km: float | None = None
    added_bus_passenger_km: float | None = None
    removed_car_passenger_km: float | None = None
    fr_bus_emission_factor: FranceBusEmissionFactor | None = Field(
        default=None, exclude_if=lambda factor: factor is None,
    )
    net_tonnes_saved: float | None = None
    public_operating_subsidy: float | None = None  # commercial TAG provider account
    public_tax_loss: float | None = None  # France, positive for VAT/TICPE foregone
    # Complete reviewed inventories. Empty lists document no traffic/fuel change.
    fr_noise_segments: list[NoiseExposure] | None = None
    fr_fuel_quantities_saved: list[FuelTaxExposure] | None = None
    fr_fuel_tax_basis: Literal["statutory", "ams", "ame"] | None = None
    # Taxable, nonrecoverable VAT bases, project minus reference, in scheme prices.
    # Include fuel after duty when using statutory accounting. Exclude fuel
    # handled separately under AMS/AME, including its evaluation-year fallback.
    fr_general_vat_base_change_ht: float | None = None
    fr_pt_vat_base_change_ht: float | None = None
    fr_electricity_fixed_base_change_ht: float | None = None
    # Signed portion eligible for the reduced rate. Required in 2025 even if the total is zero.
    fr_electricity_fixed_reduced_base_change_ht: float | None = None
    fr_electricity_usage_base_change_ht: float | None = None
    fr_household_transport_spend_change_ttc: float | None = None
    fr_other_tax_receipts_change: float | None = None
    external_real_value_factor: Positive | None = None  # dated network/fleet vs reference table
    adjusted_congestion_noise_per_car_km: float | None = None  # Ireland, TAG converted to EUR in local conditions
    net_pm25_kg_saved: float | None = None
    net_other_external_benefits: float | None = None
    local_operating_cost: Amount | None = None  # whole incremental cost, including transition/admin
    local_fare_per_trip: Amount | None = None
    carbon_price: Amount | None = None  # official value for this year, in scheme price base
    carbon_tax_per_tonne: Amount | None = None  # Ireland: already internalised
    real_wage_growth: float | None = Field(default=None, gt=-1)  # NL, annual from 2022
    carbon_market_price_factor: Positive | None = None  # NL basisprijs to marktprijs
    later_capital_cost: Amount | None = 0  # additional capital schedule, beyond initial capital
    fr_unavailable_money: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda reasons: not reasons,
    )


class Scheme(Evidence):
    """Only enter official, reviewed scheme evidence covering all supplied fields.

    Capital is pre-optimism-bias, in market prices (France: HT). For Dutch
    integral service rates it must exclude rolling stock already depreciated
    in that rate. Residual value covers the remaining asset at the horizon.
    """
    country: Country
    scenario: Scenario
    region: str = Field(min_length=1)
    urban_rural: Literal["all", "urban", "rural"]
    mode: Literal["bus", "all"] = "bus"
    opening_year: int = Field(ge=1900, le=2200)
    price_year: Annotated[int, Field(ge=1900, le=2200)] | Literal["2025/26"]
    years: int | None = Field(default=None, gt=0, le=100)
    capital_cost: Amount | None = None
    residual_value: Amount | None = None
    capital_risk_adjusted: bool = False  # Cited costs already include scheme contingency.
    annual: AnnualInputs | None = None
    forecasts: dict[int, AnnualInputs] = Field(default_factory=dict)
    purpose: Purpose | None = None
    purpose_shares: dict[Purpose, Share] | None = None
    england_cost_area: Literal["outside_london", "metro", "non_metro", "london"] | None = None
    # National unit costs cover publicly procured service. A commercial
    # contract needs its actual public subsidy and provider account instead.
    public_contract: bool | None = None
    geography_class: str | None = None  # table key for externalities
    nl_operator: Literal["GVB", "RET", "HTM"] | None = None
    nl_traffic_band: Literal["moderate", "heavy", "overloaded"] | None = None
    nl_road: Literal["other_urban", "main_urban", "motorway"] | None = None
    nl_noise_context: Literal["metropolitan", "urban", "rural"] | None = None
    nl_petrol_share: Share | None = None  # petrol/diesel car fleet, diesel buses
    density_band: str = "national"  # RWS Table 31
    ile_de_france: bool = False
    fr_interurban_mode: Literal["car", "coach"] | None = None  # otherwise local urban PT
    fr_asset_type: Literal["electric_new", "electric_retrofit"] | None = None
    # Year of the study's documented fiscal evaluation, independent of opening and price years.
    fr_fuel_tax_evaluation_year: int | None = Field(default=None, ge=1900, le=2200)
    fr_tcu_network_size: Literal["large", "intermediate", "small"] | None = None
    fr_tcu_tier: Literal["idf", "a_plus", "a", "b", "c"] | None = None
    fr_tcsp_network: Literal["with_tcsp", "without_tcsp"] | None = None
    binding_public_budget: bool = False  # France: ranking under a documented constraint
    wlo: Literal["hoog_snel", "hoog_vertraagd", "laag_snel", "laag_vertraagd"] | None = None
    # Set only when the scheme documents that the complete non-carbon impact
    # is in net_other_external_benefits (e.g. a locally modelled assignment).
    externalities_assessed_locally: bool = False
    wider_benefit: float | None = None  # recurring, separate sensitivity only
    wider_justification: str | None = None
    fr_unavailable_money: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda reasons: not reasons,
    )

    @model_validator(mode="after")
    def compatible(self) -> Scheme:
        if self.price_year == "2025/26" and self.country != "england":
            raise ValueError("The BUS04 financial-year price base applies to England")
        if self.country != "france" and any(
            inputs is not None and inputs.later_capital_cost is None
            for inputs in (self.annual, *self.forecasts.values())
        ):
            raise ValueError("The later capital cost must be numeric")
        if self.purpose_shares is not None and not math.isclose(sum(self.purpose_shares.values()), 1):
            raise ValueError("purpose shares must sum to one")
        if self.purpose_shares is not None and self.purpose:
            raise ValueError("select a purpose or a purpose mix")
        purposes = set(self.purpose_shares or ()) | {self.purpose}
        if "unspecified" in purposes and self.country != "france":
            raise ValueError("Use the national default for unspecified purposes")
        if "holiday" in purposes and (self.country != "france" or self.fr_interurban_mode is None):
            raise ValueError("Holiday is a distinct trip purpose in the French interurban table")
        profile = parameters(self.country)
        maximum = profile.get("infrastructure_period", profile["period"]).value
        if self.years and self.years > maximum:
            raise ValueError("documented asset life exceeds the national appraisal horizon")
        return self


SchemeKey = tuple[str, str, str, str]


def load_schemes(directory: Path, country: Country) -> dict[SchemeKey, Scheme]:
    """Read optional processed/<country>/bus_appraisals.yaml (list of Scheme records)."""
    path = directory / country / "bus_appraisals.yaml"
    if not path.exists():
        return {}
    records = TypeAdapter(list[Scheme]).validate_python(yaml.safe_load(path.read_text()))
    result = {}
    for record in records:
        key = (record.region, record.urban_rural, record.mode, record.scenario)
        if record.country != country or key in result:
            raise ValueError(f"Wrong country or duplicate appraisal at {path}: {key}")
        result[key] = record
    return result


def _band[T](table: dict[str, T], year: int) -> T:
    return table[str(max(int(start) for start in table if int(start) <= year))]


def _rebase(value: float | None, base: str | int, target: str | int, p: dict) -> float | None:
    if value is None or str(base) == str(target) or value == 0:
        return value
    indices = p.get("indices") or {str(i): p[f"index_{i}"] for i in (2016, 2024)}
    if str(base) not in indices or str(target) not in indices:
        return None
    return value * indices[str(target)] / indices[str(base)]


def _demand(
    s: Scheme, a: AnnualInputs, year: int, p: dict, case: str, notes: set[str]
) -> float | None:
    before = a.baseline_passengers
    if before is None:
        return None
    if a.intervention_passengers is not None:
        return a.intervention_passengers - before
    if (s.scenario in {"ps2", "ps3"} and a.frequency_before == 0 and before == 0
            and None not in (a.target_population, a.peer_journeys_per_person, a.peer_uptake_share)):
        notes.add("New-service demand derived from scoped peer journeys and documented uptake")
        return a.target_population * a.peer_journeys_per_person * a.peer_uptake_share
    if s.country == "england" and a.gjt_before_minutes and a.gjt_after_minutes:
        return before * ((a.gjt_after_minutes / a.gjt_before_minutes) ** p["gjt_elasticity"] - 1)
    if s.country in {"england", "france"}:
        if a.service_km_before and a.service_km_after is not None:
            change = a.service_km_after / a.service_km_before - 1
        elif a.frequency_scales_service_km and a.frequency_before and a.frequency_after is not None:
            change = a.frequency_after / a.frequency_before - 1
        else:
            return None
        if s.country == "france" and "fr_supply_elasticity" in p:
            notes.add("P58 Cour des comptes TCU network supply elasticity sensitivity")
            coefficient = p["fr_supply_elasticity"]
            return None if coefficient is None else before * change * coefficient
        source = "UK TRL593 short/long-run vehicle-km benchmark"
        if s.country == "france":
            source += " (non-French, no official French bus service elasticity)"
        notes.add(source)
        elasticity = _band(p["elasticity"], year - s.opening_year + 1)
        return before * change * elasticity[case]
    if not a.frequency_before or a.frequency_after is None:
        return None
    ratio = a.frequency_after / a.frequency_before
    if s.country == "ireland":
        notes.add("TII service-level elasticity default")
        key = "evening" if case == "central" and s.scenario == "ps2" else case
        return before * (ratio - 1) * p["elasticity"][key]
    elasticity = p["elasticity"].get(s.density_band)
    if elasticity is None:
        return None
    notes.add("RWS long-run BTM trip response")
    if abs(ratio - 1) <= .1 + 1e-12:
        return before * (ratio - 1) * elasticity
    return before * (ratio ** elasticity - 1)


def _time_saved(
    s: Scheme, a: AnnualInputs, p: dict, case: str, unavailable: dict[str, str]
) -> float | None:
    if a.time_saved_hours is not None:
        return a.time_saved_hours
    if a.gjt_before_minutes and a.gjt_after_minutes:
        return (a.gjt_before_minutes - a.gjt_after_minutes) / 60
    if s.country == "france" and a.fr_time_changes is not None:
        mode = "car" if s.fr_interurban_mode == "car" else "public_transport"
        return a.fr_time_changes.weighted_hours(p, mode)
    if s.scenario == "ps3" or not a.random_arrivals or not a.frequency_before or not a.frequency_after:
        return None
    weight = p.get("wait_weight")
    if weight is None:
        reason = ("Random-arrival time savings need a cited national wait weight "
                  "or a local generalised time change.")
        unavailable["hours_saved_per_trip"] = unavailable["time_benefit"] = reason
        return None
    if isinstance(weight, dict):
        weight = weight[case]
    return weight * .5 * (1 / a.frequency_before - 1 / a.frequency_after)


def _interurban_vot(distance: float, row: dict) -> float:
    if distance <= 20:
        return row["up_to_20"]
    if distance == 80:
        return row["at_80"]
    if distance >= 400:
        return row["from_400"]
    slope, intercept = row["from_20_to_80" if distance < 80 else "from_80_to_400"]
    return slope * distance + intercept


def _france_vot(
    s: Scheme, a: AnnualInputs, year: int, p: dict, unavailable: dict[str, str],
) -> float | None:
    horizon = p["vot_residual_horizon"]
    if year > horizon["through_year"]:
        reason = (
            f"The {year} value of time is beyond the DGITM V.1 residual horizon "
            f"ending in {horizon['through_year']}."
        )
        unavailable.update(vot=reason, time_benefit=reason)
        return None
    area = "idf" if s.ile_de_france else "national"
    shares = s.purpose_shares or {s.purpose or "unspecified": 1.0}
    if s.fr_interurban_mode:
        distance = a.fr_interurban_distance_km
        if distance is None and s.fr_interurban_mode == "coach":
            distance = a.bus_trip_km
        table = p["vot_interurban"][s.fr_interurban_mode]
        if distance is None or any(purpose not in table for purpose in shares):
            return None
        base = p["price_bases"]["vot_interurban"]
        value = sum(
            share * _interurban_vot(distance, table[purpose]) for purpose, share in shares.items()
        )
    elif p.get("fr_use_igedd_vot"):
        base = p["price_bases"]["vot_igedd_sensitivity"]
        value = p["vot_igedd_sensitivity"][area]
    else:
        base = p["price_bases"]["vot"]
        value = sum(share * p["vot"][area][purpose] for purpose, share in shares.items())
    if year < base:
        return None
    growth_year = min(year, horizon["freeze_at_year"])
    real_value = value * (1 + p["gdp_growth"]) ** ((growth_year - base) * p["vot_exponent"])
    return _rebase(real_value, base, s.price_year, p)


def _vot(s: Scheme, a: AnnualInputs, year: int, p: dict, case: str, notes: set[str]) -> float | None:
    base = PRICE_YEAR[s.country]
    if year < base:
        return None
    if s.country == "netherlands":
        if year != base and a.real_wage_growth is None:
            return None
        rate = p["wage_share"] * (a.real_wage_growth or 0)
        if s.purpose or s.purpose_shares:
            shares = s.purpose_shares or {s.purpose: 1.0}
            value = sum(p["vot_by_purpose"][purpose][case] * share for purpose, share in shares.items())
        else:
            value = p["vot"][case]
        value *= (1 + rate) ** (year - base)
    else:
        if s.purpose:
            value = p["vot"][s.purpose]
        elif s.purpose_shares:
            value = sum(p["vot"][k] * v for k, v in s.purpose_shares.items())
        elif s.country == "england" and s.england_cost_area in {"metro", "non_metro", "outside_london"}:
            value = sum(p["vot"][k] * share for k, share in p["outside_london_purpose"].items())
            notes.add("NTS local bus journey purposes outside London (2010 benchmark)")
        elif s.country == "ireland" and case != "central":
            # NHTS combines commuting and employers' business. Endpoints
            # bound the work category; there is no evidenced central split.
            work = p["work_share"]
            value = work * p["vot"]["commute" if case == "low" else "business"] + (1 - work) * p["vot"]["other"]
            notes.add("NHTS all-mode work/business share bounds")
        else:
            return None
        if s.country == "ireland":
            value *= math.prod(1 + _band(p["vot_growth"], y) for y in range(base + 1, year + 1))
        else:
            value *= (1 + p["vot_growth"]) ** (year - base)
    return _rebase(value, base, s.price_year, p)


def _cost(s: Scheme, a: AnnualInputs, trips: float | None, year: int, p: dict, case: str, notes: set[str]) -> float | None:
    if "local_operating_cost" in a.fr_unavailable_money:
        return None
    if a.local_operating_cost is not None:
        return a.local_operating_cost
    if s.scenario == "ps4":
        return None  # package-specific contracting and transition costs
    km = a.additional_vehicle_km
    if s.country == "france":
        km = france_added_bus_vehicle_km(a)
    elif km is None and a.service_km_after is not None and a.service_km_before is not None:
        km = a.service_km_after - a.service_km_before
    if s.country == "england":
        if km is None and a.additional_vehicle_hours is not None and a.scheduled_speed_kmh:
            km = a.additional_vehicle_hours * a.scheduled_speed_kmh
            notes.add("Hourly cost derived from scheduled speed and BUS04 cost/km")
        area = s.england_cost_area
        if s.scenario == "ps3":
            if area != "non_metro":
                return None
            notes.add("Fixed-route non-metropolitan cost lower bound for DRT")
        rate = p["opex"].get(area)
        if rate is not None and km is not None:
            value, base = km * rate * p["tax_factor"], "2025/26"
        elif s.scenario == "ps2" and trips is not None and trips > 0 and area in p["cost_per_journey"]:
            value, base = trips * p["cost_per_journey"][area] * p["tax_factor"], "2025/26"
            notes.add("BUS04 average operating cost per passenger journey for evening extension")
        else:
            return None
    elif s.country == "ireland" and km is not None and s.scenario != "ps3":
        value, base = km * p["opex"], 2024
    elif s.country == "ireland" and s.scenario != "ps3" and trips is not None and trips > 0:
        value, base = trips * p["cost_per_journey"], 2024
        notes.add("NTA PSO average operating cost per additional passenger journey")
    elif s.country == "netherlands" and s.nl_operator and km is not None and s.scenario != "ps3":
        notes.add("ACM urban operator integral cost benchmark, fleet depreciation included")
        value, base = km * p["operator_opex"][s.nl_operator], 2019
    elif s.country == "france" and km is not None and s.scenario != "ps3" and s.mode == "bus":
        if "fr_use_tcu_opex" in p:
            key = p["fr_use_tcu_opex"]
            rate = p[key][s.fr_tcu_tier]
            notes.add("Cour des comptes TCU operating cost for the documented network tier")
        elif case == "central":
            return None
        else:
            key = "opex_bounds"
            rate = p[key][1 if case == "low" else 0]
            notes.add("Endpoint of published standard-bus operating cost range")
        base = p["price_bases"][key]
        trend = "opex_tcsp_growth" if s.fr_tcsp_network == "with_tcsp" else "opex_growth"
        growth = p.get("fr_opex_growth", p[trend])
        value = km * rate * (1 + growth) ** (year - base)
    elif s.country == "netherlands" and s.scenario != "ps3":
        # Published standard-bus ranges have no central estimate.
        if case == "central":
            return None
        rate = p["opex_bounds"][1 if case == "low" else 0]
        notes.add("Endpoint of published standard-bus operating cost range")
        if a.additional_vehicle_hours is not None:
            value, base = rate * a.additional_vehicle_hours, 2021
        else:
            return None
    else:
        return None
    return _rebase(value, base, s.price_year, p)


def _fare(s: Scheme, a: AnnualInputs, p: dict, notes: set[str]) -> float | None:
    if a.local_fare_per_trip is not None:
        return a.local_fare_per_trip
    if s.country == "france":
        # A local fare that failed price conversion stays unknown. The benchmark
        # is a provincial urban network average only.
        if ("local_fare_per_trip" in a.fr_unavailable_money
                or s.ile_de_france or s.fr_interurban_mode):
            return None
        notes.add(
            "Cour des comptes 2022 provincial network average fare revenue per trip, "
            "not a scheme fare"
        )
        return _rebase(
            p["j2_fare_revenue_per_trip"], p["price_bases"]["j2_fare_revenue_per_trip"],
            s.price_year, p,
        )
    if s.country == "england":
        receipts = p["revenue_total"] * p["fare_share"] * p["tax_factor"]
        return _rebase(receipts, "2025/26", s.price_year, p)
    if s.country == "netherlands":
        notes.add("GVB urban BTM fare benchmark")
    return _rebase(p.get("fare"), 2024, s.price_year, p)


def _tonnes(s: Scheme, a: AnnualInputs, p: dict, case: str, notes: set[str]) -> float | None:
    if a.net_tonnes_saved is not None:
        return a.net_tonnes_saved
    if a.removed_car_km is None or a.added_bus_passenger_km is None:
        return None
    if s.country == "ireland":
        if case == "central":
            return None
        notes.add("DESNZ emission factors in Irish sensitivity only")
    bus = p.get("drt_factor") if s.scenario == "ps3" else p["bus_factor"]
    if bus is None:
        return None
    return (a.removed_car_km * p["car_factor"] - a.added_bus_passenger_km * bus) / 1000


def france_added_bus_vehicle_km(a: AnnualInputs) -> float | None:
    if a.additional_vehicle_km is not None:
        return a.additional_vehicle_km
    if a.service_km_before is not None:
        if a.service_km_after is not None:
            return a.service_km_after - a.service_km_before
        if a.frequency_scales_service_km and a.frequency_before and a.frequency_after is not None:
            return a.service_km_before * (a.frequency_after / a.frequency_before - 1)
    return None


def france_bus_emissions_tonnes(
    bus_km: float | None, factor: FranceBusEmissionFactor | None,
) -> float | None:
    if bus_km == 0:
        return 0.0
    if bus_km is None or factor is None:
        return None
    return factor.tonnes_for(bus_km)


def france_carbon_tonnes(
    s: Scheme, a: AnnualInputs, trips: float | None, car_factor: float,
) -> tuple[float | None, str | None]:
    """Balance the DGITM IV.6 operating accounts for a year in tonnes of CO₂e."""
    if a.net_tonnes_saved is not None:
        return a.net_tonnes_saved, None
    if s.mode != "bus":
        return None, "Needs reviewed net emissions covering the added service mix."
    bus_km = france_added_bus_vehicle_km(a)
    car_km = a.removed_car_km
    if car_km is None:
        car_pkm = a.removed_car_passenger_km
        if car_pkm is None and a.displaced_car_share is not None and trips is not None:
            displaced = trips * a.displaced_car_share
            if displaced == 0:
                car_pkm = 0
            elif a.displaced_car_trip_km is not None:
                car_pkm = displaced * a.displaced_car_trip_km
        if car_pkm == 0:
            car_km = 0.0
        elif car_pkm is not None and a.displaced_car_occupancy is not None:
            car_km = car_pkm / a.displaced_car_occupancy
    bus_tonnes = france_bus_emissions_tonnes(bus_km, a.fr_bus_emission_factor)
    missing = []
    if bus_km is None:
        missing.append("added bus vehicle-km")
    elif bus_tonnes is None:
        missing.append("a cited emissions factor per vehicle-km for the added bus fleet")
    if car_km is None:
        missing.append(
            "avoided car vehicle-km or displaced passenger-km with documented car occupancy"
        )
    if missing:
        return None, f"Needs {', '.join(missing)}."
    return car_km * car_factor / 1000 - bus_tonnes, None


def _wlo_price(year: int, scenario: str, first_impact: int, p: dict) -> float:
    # WLO table 2.1 publishes rounded levels. In particular, the year from
    # which the post-2060 extrapolation starts has its own published price.
    table = p["carbon"]
    anchor = max(int(y) for y in table if int(y) <= year)
    last_published = max(map(int, table))
    rates = p["carbon_growth"]
    price = table[str(anchor)][scenario]
    for y in range(anchor + 1, year + 1):
        period = max(1, y - first_impact) if y > last_published else 1
        price *= 1 + _band(rates, period)
    return price


def _carbon(
    s: Scheme, a: AnnualInputs, tonnes: float | None, year: int, p: dict, case: str,
    notes: set[str], first_impact: tuple[int, int], unavailable: dict[str, str],
) -> float | None:
    if (s.country == "france" and not p.get("fr_use_quinet_2019")
            and (reason := a.fr_unavailable_money.get("carbon_price"))):
        unavailable["carbon_benefit"] = reason
        return None
    if tonnes is None or tonnes == 0:
        return tonnes
    if s.country == "england" and not 2010 <= year <= 2100:
        notes.add(f"No TAG A3.4.1 carbon price for {year} (published range 2010–2100)")
        return None
    if s.country == "france" and p.get("fr_use_quinet_2019"):
        price = carbon_unit_price(year, p["fr_profile"], historic=True)
    elif a.carbon_price is not None:
        price = a.carbon_price
    elif s.country == "france":
        price = carbon_unit_price(year, p["fr_profile"])
    else:
        if s.country == "england":
            base, price = 2023, p["carbon"][str(year)][case]
        elif s.country == "ireland":
            base, price = 2016, p["carbon"].get(str(min(year, 2055)))
        elif s.country == "netherlands" and year >= 2025 and s.wlo and a.carbon_market_price_factor:
            base = 2021
            wlo = {"low": "hoog_vertraagd", "high": "laag_snel"}.get(case, s.wlo)
            earliest, latest = first_impact
            price = _wlo_price(year, wlo, earliest, p)
            if earliest != latest and price != _wlo_price(year, wlo, latest, p):
                unavailable["carbon_benefit"] = (
                    "WLO carbon growth needs the year of the first project cost or benefit."
                )
                return None
            price *= a.carbon_market_price_factor
        else:
            return None
        price = _rebase(price, base, s.price_year, p)
    if price is None:
        return None
    if s.country == "ireland":
        if a.carbon_tax_per_tonne is None:
            return None
        price -= a.carbon_tax_per_tonne
    return tonnes * price


def _external_table_value(
    s: Scheme, a: AnnualInputs, year: int, p: dict, fr_noise: float | None,
) -> float | None:
    # Local assessment covers the whole account when this flag is set.
    if s.externalities_assessed_locally:
        return None
    local_adjustment = 0.
    g = s.geography_class
    if s.country == "england" and g in p["external"] and a.removed_car_km is not None:
        value, base = a.removed_car_km * sum(p["external"][g]) / 100, 2023
    elif s.country == "ireland" and g in p["air_pm25"] and a.net_pm25_kg_saved is not None:
        value, base = p["air_pm25"][g] * a.net_pm25_kg_saved, 2016
        if a.adjusted_congestion_noise_per_car_km is not None:
            if a.removed_car_km is None:
                return None
            local_adjustment += a.removed_car_km * a.adjusted_congestion_noise_per_car_km
    elif s.country == "netherlands" and g in p["accident"]:
        if a.removed_car_passenger_km is None or a.added_bus_passenger_km is None:
            return None
        car, bus = p["accident"][g]
        # Each selected component is removed from the locally assessed remainder.
        # Other traffic bands require a scheme assignment for the bus impact.
        if s.nl_traffic_band and s.nl_road:
            table = p["congestion"][s.nl_traffic_band]
            column = ["other_urban", "main_urban", "motorway"].index(s.nl_road)
            car += table[column]
            if s.nl_traffic_band == "moderate":
                bus += p["bus_congestion"][column]
            elif a.added_bus_passenger_km:
                return None
        if s.nl_noise_context:
            car_noise, bus_noise = p["noise"][s.nl_noise_context]
            car += car_noise
            bus += bus_noise
        if s.nl_petrol_share is not None:
            petrol, diesel, diesel_bus = p["air"]
            car += petrol * s.nl_petrol_share + diesel * (1 - s.nl_petrol_share)
            bus += diesel_bus
        value, base = (car * a.removed_car_passenger_km - bus * a.added_bus_passenger_km) / 1000, 2018
    elif s.country == "france" and g in p["air"]:
        if a.removed_car_km is None or a.additional_vehicle_km is None or fr_noise is None:
            return None
        car, bus = p["air"][g]
        value = (car * a.removed_car_km - bus * a.additional_vehicle_km) / 100
        local_adjustment = fr_noise  # Already in scheme prices, with GDP growth applied.
        base = 2015
    else:
        return None
    if s.country in {"england", "france"}:
        reference_year = 2025 if s.country == "england" else 2015
        if value and year != reference_year and a.external_real_value_factor is None:
            return None
        value *= a.external_real_value_factor or 1
    total = _rebase(value, base, s.price_year, p)
    return None if total is None else total + local_adjustment


REASONS = {
    "hours_saved_per_trip": "Needs a change in generalised journey time or supported waiting-time model.",
    "vot": "Needs a compatible price base, purpose mix and real growth series.",
    "net_tonnes_saved": "Needs a cited net emissions change or displaced car and incremental service activity.",
    "npv": "Needs complete discounted benefit and cost streams.",
    "wider_impact_pv": "Requires a separately justified wider-impact study permitted by national guidance.",
    "vfm_band": "Requires an applicable national category and a calculated ratio.",
    "additional_trips": "Needs scoped passenger demand and observed intervention demand or a supported service change.",
    "time_benefit": "Needs passenger demand, travel-time changes and a purpose-appropriate value of time in common prices.",
    "operating_cost": "Needs incremental service quantity and a matching operating rate or documented contract cost.",
    "fare_revenue": "Needs incremental demand and fare receipts per passenger in common prices.",
    "carbon_benefit": "Needs net emissions, year-specific carbon valuation and applicable tax adjustments.",
    "external_table_benefit": "Needs applicable national table inputs. A complete local assessment supersedes these tables.",
    "external_benefit": "Needs road and settlement exposure plus a net assessment of other non-carbon externalities.",
    "pv_benefits": "A required annual benefit or forecast year is missing.",
    "pv_costs": "Needs capital, residual value and complete operating and funding accounts for the horizon.",
    "bcr": "Benefit-cost ratio unavailable. Requires complete scheme benefits, costs and a positive denominator.",
}


def _annual(s: Scheme, a: AnnualInputs, year: int, p: dict, case: str, notes: set[str],
            unavailable: dict[str, str], first_impact: tuple[int, int]) -> dict:
    if a.baseline_passengers is None and a.target_population is not None and a.baseline_journeys_per_person is not None:
        notes.add("Passenger baseline derived from population and cited journeys per person")
        a = a.model_copy(update={"baseline_passengers": a.target_population * a.baseline_journeys_per_person})
    trips = _demand(s, a, year, p, case, notes)
    if trips is not None:
        # Keep passenger-km and vehicle-km distinct, including for induced trips.
        physical = {}
        if a.added_bus_passenger_km is None and a.bus_trip_km is not None:
            physical["added_bus_passenger_km"] = trips * a.bus_trip_km
        car_pkm = a.removed_car_passenger_km
        if car_pkm is None and a.displaced_car_share is not None and a.displaced_car_trip_km is not None:
            car_pkm = trips * a.displaced_car_share * a.displaced_car_trip_km
            physical["removed_car_passenger_km"] = car_pkm
        if a.removed_car_km is None and car_pkm is not None and a.displaced_car_occupancy is not None:
            physical["removed_car_km"] = car_pkm / a.displaced_car_occupancy
        a = a.model_copy(update=physical)
    hours = _time_saved(s, a, p, case, unavailable)
    vot = (
        _france_vot(s, a, year, p, unavailable) if s.country == "france"
        else _vot(s, a, year, p, case, notes)
    )
    time = None
    if trips is not None and hours is not None and vot is not None:
        time = (a.baseline_passengers + trips / 2) * hours * vot
    fare = _fare(s, a, p, notes)
    french_accounts = {}
    if s.country == "france":
        tonnes, carbon_reason = france_carbon_tonnes(s, a, trips, p["car_operating_factor"])
        if carbon_reason:
            unavailable.update(net_tonnes_saved=carbon_reason, carbon_benefit=carbon_reason)

        def convert(value: float, base: int) -> float | None:
            return _rebase(value, base, s.price_year, p)

        if s.externalities_assessed_locally:
            noise, noise_reason = None, "The local assessment covers the complete noise account."
        else:
            noise, noise_reason = noise_benefit(a, year, p, convert)
        tax, tax_reason = public_tax_loss(
            a, year, p, convert, evaluation_year=s.fr_fuel_tax_evaluation_year,
        )
        french_accounts = {"noise_benefit": noise, "public_tax_loss": tax}
        if noise_reason:
            unavailable["noise_benefit"] = noise_reason
            if not s.externalities_assessed_locally:
                unavailable["external_benefit"] = noise_reason
                unavailable["external_table_benefit"] = noise_reason
        if tax_reason:
            unavailable["public_tax_loss"] = tax_reason
        for source, field in (
            ("local_operating_cost", "operating_cost"), ("local_fare_per_trip", "fare_revenue"),
            ("net_other_external_benefits", "external_benefit"),
        ):
            if reason := a.fr_unavailable_money.get(source):
                unavailable[field] = reason
    else:
        tonnes = _tonnes(s, a, p, case, notes)
    table_value = _external_table_value(s, a, year, p, french_accounts.get("noise_benefit"))
    external = a.net_other_external_benefits
    if not s.externalities_assessed_locally:
        external = None if table_value is None or external is None else table_value + external
    return {
        "additional_trips": trips, "time_benefit": time, "vot": vot, "hours_saved_per_trip": hours,
        "operating_cost": _cost(s, a, trips, year, p, case, notes),
        "fare_revenue": None if trips is None or fare is None else trips * fare,
        "net_tonnes_saved": tonnes,
        "carbon_benefit": _carbon(s, a, tonnes, year, p, case, notes, first_impact, unavailable),
        "external_benefit": external, "external_table_benefit": table_value,
        **french_accounts,
    }


def _vfm(country: str, bcr: float | None, p: dict) -> str | None:
    if country != "england" or bcr is None:
        return None
    return next((label for label, floor in p["vfm"].items() if bcr >= floor), "Very Poor")


def _case(s: Scheme, p: dict, case: str) -> dict:
    years = s.years or p["period"]
    discount = p["rural_discount"] if s.country == "france" and s.scenario == "ps3" else p["discount"]
    discount = p.get("fr_discount", discount)
    notes: set[str] = set()
    benefits, costs, funding = [], [], []
    wider_pv = 0.
    capital_factor = 1 if s.capital_risk_adjusted else 1 + p["capital_ob"]
    mcpf = p["mcpf"]
    if s.country == "france" and s.binding_public_budget:
        mcpf += p["public_funds_scarcity"]
        notes.add("Public-funds scarcity premium for ranking under a binding budget")
    if s.capital_cost is not None:
        capital = s.capital_cost * capital_factor
        costs.append(capital * mcpf)
        funding.append(capital)
    factor = 1.
    first = {}
    first_unavailable = {}
    missing_benefit_reasons: set[str] = set()
    missing_tax_years: list[tuple[int, str]] = []
    missing_cost_conversions = {
        reason for field, reason in s.fr_unavailable_money.items()
        if field in {"capital_cost", "residual_value"}
    }
    # Missing initial capital could represent a year-zero cost. Only advance
    # past a year as an eligible WLO start if all its impacts are known zero.
    possible_start = s.opening_year - 1 if s.capital_cost != 0 else None
    confirmed_start = s.opening_year - 1 if s.capital_cost else None
    discount_known = True
    for t in range(1, years + 1):
        year = s.opening_year + t - 1
        a = s.forecasts.get(year, s.annual) or AnnualInputs()
        unavailable: dict[str, str] = {}
        earliest, latest = possible_start or year, confirmed_start or year
        flows = _annual(s, a, year, p, case, notes, unavailable, (earliest, latest))
        if t == 1:
            first = flows
            first_unavailable = unavailable
        missing_benefit_reasons.update(
            reason for key, reason in unavailable.items()
            if key not in {
                "noise_benefit", "public_tax_loss", "additional_trips",
                "operating_cost", "fare_revenue",
            }
        )
        missing_cost_conversions.update(
            reason for field, reason in a.fr_unavailable_money.items()
            if field in {"local_operating_cost", "local_fare_per_trip", "later_capital_cost"}
        )
        if s.public_contract is True and "public_tax_loss" in unavailable:
            missing_tax_years.append((year, unavailable["public_tax_loss"]))
        components = [flows[k] for k in ("time_benefit", "carbon_benefit", "external_benefit")]
        op, rev = flows["operating_cost"], flows["fare_revenue"]
        rate = _band(discount, t)
        if s.country == "netherlands":
            impacts = [op, a.later_capital_cost, *components]
            if possible_start is None and any(v != 0 for v in impacts):
                possible_start = year
            if confirmed_start is None and any(impacts):
                confirmed_start = year
            rate = _band(discount, max(1, year - earliest))
            if rate != _band(discount, max(1, year - latest)):
                discount_known = False
                notes.add("Dutch discounting needs the year of the first project cost or benefit")
            if not discount_known:
                continue
        factor /= 1 + rate
        commercial = s.country == "england" and s.public_contract is False
        if s.country == "england" and s.public_contract is None:
            components.append(None)  # Provider account depends on contract type.
        if commercial:
            subsidy = a.public_operating_subsidy
            provider = None if None in (op, rev, subsidy) else rev + subsidy - op
            components.append(provider)
        if all(v is not None for v in components):
            benefits.append(sum(components) * factor)
        if commercial and a.public_operating_subsidy is not None:
            costs.append((a.public_operating_subsidy + a.later_capital_cost * capital_factor) * factor)
        elif (op is not None and a.later_capital_cost is not None
              and (rev is not None or s.country == "netherlands")):
            gross = op + a.later_capital_cost * capital_factor
            if s.country == "netherlands":
                # Social resource account. Fares are a transfer.
                costs.append(gross * factor)
            elif s.public_contract is True:
                net = gross - rev
                if s.country == "france":
                    if flows["public_tax_loss"] is None:
                        continue
                    net += flows["public_tax_loss"]
                funding.append(net * factor)
                cost = gross + (mcpf - 1) * net if s.country == "france" else mcpf * net
                costs.append(cost * factor)
        if s.wider_justification and s.wider_benefit is not None and s.country in {"england", "netherlands"}:
            wider_pv += s.wider_benefit * factor
    pvb = sum(benefits) if len(benefits) == years else None
    pvc = None
    residual = s.residual_value
    if (residual is None and s.country == "france" and s.capital_cost is not None
            and s.fr_asset_type is not None and "residual_value" not in s.fr_unavailable_money):
        # Socio-economic account only: DGITM VI.1 counts none in the funding account.
        residual = s.capital_cost * max(0, 1 - years / p["period_by_asset"][s.fr_asset_type])
        notes.add("France Stratégie straight-line residual value on the remaining asset life")
    if len(costs) == years + 1 and residual is not None:
        # France Stratégie (2023), complément F, eq. (2), p. 121:
        # the residual is valued at the terminal date of the projection.
        pvc = sum(costs) - residual * factor
    npv = None if pvb is None or pvc is None else pvb - pvc
    denominator = sum(funding) if s.country == "france" else pvc
    bcr = None
    if npv is not None and denominator is not None and denominator > 0:
        bcr = 1 + npv / denominator if s.country == "france" else pvb / denominator
    result = {**first, "pv_benefits": pvb, "pv_costs": pvc, "npv": npv, "bcr": bcr,
              "pv_net_public_expenditure": denominator if s.country == "france" and len(funding) == years + 1 else None,
              "vfm_band": _vfm(s.country, bcr, p), "indicative": bool(notes), "qualifications": sorted(notes),
              "wider_impact_pv": wider_pv if discount_known and s.wider_justification
              and s.wider_benefit is not None and s.country in {"england", "netherlands"} else None}
    result["unavailable"] = {k: why for k, why in REASONS.items() if result[k] is None}
    result["unavailable"].update(first_unavailable)
    if s.country == "france":
        if (result["operating_cost"] is None and "operating_cost" not in first_unavailable
                and case == "central" and s.scenario in {"ps1", "ps2"}):
            result["unavailable"]["operating_cost"] = (
                "Needs incremental service quantity and a scoped operating cost. "
                "France has no official national central bus rate."
            )
        if result["pv_net_public_expenditure"] is None:
            result["unavailable"]["pv_net_public_expenditure"] = (
                "Needs a complete discounted public funding account."
            )
    for metric in ("pv_benefits", "pv_costs", "pv_net_public_expenditure", "npv", "bcr"):
        reasons = set()
        if metric in {"pv_benefits", "npv", "bcr"}:
            reasons.update(missing_benefit_reasons)
        if metric != "pv_benefits":
            reasons.update(missing_cost_conversions)
        if reasons and result[metric] is None:
            result["unavailable"][metric] = " ".join(sorted(reasons))
    if (s.country == "france" and first["fare_revenue"] is None
            and "fare_revenue" not in first_unavailable):
        result["unavailable"]["fare_revenue"] = (
            "Needs local fare receipts per journey. The Cour des comptes fare benchmark "
            "covers provincial urban networks only."
            if s.ile_de_france or s.fr_interurban_mode else REASONS["fare_revenue"]
        )
    if missing_tax_years and pvc is None:
        year, reason = missing_tax_years[0]
        tax_reason = f"French public tax receipts are incomplete from {year}: {reason}"
        if len(missing_tax_years) > 1:
            tax_reason += f" Incomplete in {len(missing_tax_years)} of {years} appraisal years."
        for metric in ("pv_costs", "pv_net_public_expenditure", "npv", "bcr"):
            previous = result["unavailable"].get(metric, "")
            result["unavailable"][metric] = f"{previous} {tax_reason}".strip()
    if s.country != "england":
        result["unavailable"]["vfm_band"] = "National guidance has no categorical VfM bands."
    if result["wider_impact_pv"] is None and s.country in {"france", "ireland"}:
        result["unavailable"]["wider_impact_pv"] = "Wider impacts are excluded from this local-bus appraisal."
    return result


def _france_sensitivity_unavailable(reason: str) -> dict:
    fields = {
        "igedd_vot": "vot",
        "quinet_2019_carbon": "carbon_benefit",
        **dict.fromkeys((
            "dgitm_discount_non_systemic", "dgitm_discount_elementary_systemic",
            "dgitm_discount_parameterised",
        ), "pv_benefits"),
        **dict.fromkeys((
            "cour_des_comptes_elasticity_low", "cour_des_comptes_elasticity_high",
        ), "additional_trips"),
        **dict.fromkeys((
            "cerema_growth_cost_low", "cerema_growth_cost_high", "tcu_opex_2022",
        ), "operating_cost"),
        "tcu_charges_2019": "operating_cost_including_depreciation",
    }
    return {name: {field: None, "unavailable": {field: reason}} for name, field in fields.items()}


def _france_sensitivities(s: Scheme, p: dict) -> dict:
    """Change one sourced assumption at a time and keep the main cases comparable."""
    discount = p["discount_dgitm_sensitivity"]
    beta = discount["beta"]["regional" if s.scenario == "ps3" else "urban"]
    parameterised = (
        discount["parameterised_intercept"] + discount["parameterised_beta_coefficient"] * beta
    )
    variants = {
        "igedd_vot": ("central", {"fr_use_igedd_vot": True}),
        "quinet_2019_carbon": ("central", {"fr_use_quinet_2019": True}),
        **{
            f"dgitm_discount_{label}": ("central", {"fr_discount": {"1": rate}})
            for label, rate in (
                ("non_systemic", discount["non_systemic"]),
                ("elementary_systemic", discount["elementary_systemic"]),
                ("parameterised", parameterised),
            )
        },
    }
    if s.fr_tcu_network_size is not None and s.mode == "bus":
        elasticity = p["elasticity_fr_sensitivity"][s.fr_tcu_network_size]
        for bound in ("low", "high"):
            variants[f"cour_des_comptes_elasticity_{bound}"] = (
                "central", {"fr_supply_elasticity": elasticity[bound]},
            )
    if s.mode == "bus" and s.scenario in {"ps1", "ps2"}:
        if s.fr_tcsp_network is not None:
            growth = p["opex_growth_high_sensitivity"][s.fr_tcsp_network]
            for bound in ("low", "high"):
                variants[f"cerema_growth_cost_{bound}"] = (
                    "high" if bound == "low" else "low", {"fr_opex_growth": growth},
                )
        if s.fr_tcu_tier in {"a", "b", "c"}:
            variants["tcu_opex_2022"] = ("central", {"fr_use_tcu_opex": "opex_tcu_2022"})
    results = _france_sensitivity_unavailable(
        "Needs an applicable bus intervention and documented French network category.",
    )
    for name, (case, overrides) in variants.items():
        alternative = _case(s, {**p, **overrides}, case)
        if "fr_supply_elasticity" in overrides and alternative["additional_trips"] is None:
            reason = elasticity.get("reason")
            if reason:
                alternative["unavailable"]["additional_trips"] = reason
        results[name] = {**alternative, "price_year": s.price_year}
    if s.mode == "bus" and s.scenario in {"ps1", "ps2"} and s.fr_tcu_tier in {"a", "b", "c"}:
        # The 2019 charges include depreciation and can overlap with scheme capital costs.
        annual = s.forecasts.get(s.opening_year, s.annual) or AnnualInputs()
        cost = _cost(
            s, annual, None, s.opening_year, {**p, "fr_use_tcu_opex": "opex_tcu_2019"},
            "central", set(),
        )
        field = "operating_cost_including_depreciation"
        observed = cost if annual.local_operating_cost is None else None
        results["tcu_charges_2019"] = {
            field: observed,
            "price_year": s.price_year,
            "unavailable": (
                {field: "Needs traced service kilometres and the TCU charge basis."}
                if observed is None else {}
            ),
        }
    return results


def appraise(country: Country, scenario: Scenario, scheme: Scheme | None = None) -> dict:
    """Return opening-year components and lifetime PVs for three alternative cases."""
    profile = parameters(country)
    if scheme is not None and (country, scenario) != (scheme.country, scheme.scenario):
        raise ValueError("Scheme country/scenario mismatch")
    if scenario not in SCENARIOS.values():
        raise ValueError("Unknown bus scenario")
    p = {key: row.value for key, row in profile.items()}
    if country == "france":
        p["fr_profile"] = profile
        p["price_bases"] = {key: row.price_base for key, row in profile.items()}
        if scheme is not None:
            scheme = common_price_scheme(scheme, profile)
            if scheme.fr_asset_type is not None:
                p["period"] = p["period_by_asset"][scheme.fr_asset_type]
    if scheme is None:
        central = dict.fromkeys((*REASONS, "pv_net_public_expenditure"))
        central.update(indicative=False, qualifications=[], unavailable=dict(REASONS))
        if country == "france":
            central.update(noise_benefit=None, public_tax_loss=None)
            central["unavailable"].update(
                noise_benefit="Needs a documented inventory of road noise exposure.",
                public_tax_loss="Needs scheme-specific fuel quantities, VAT and tax receipts.",
            )
        if country != "england":
            central["unavailable"]["vfm_band"] = "National guidance has no categorical VfM bands."
        cases = {k: {**central, "unavailable": central["unavailable"].copy()} for k in CASES}
    else:
        cases = {k: _case(scheme, p, k) for k in CASES}
        if country == "france":
            for result in cases.values():
                result["price_year"] = scheme.price_year
    if country != "england":
        missing_contingency = country == "ireland" and not (scheme and scheme.capital_risk_adjusted)
        risk_note = {
            "ireland": ("TAF requires scheme-specific contingency; none available" if missing_contingency
                        else "TAF scheme-specific contingency included in the supplied capital costs"),
            "france": ("Capital estimates should include a marge pour aléas. The discount rate includes "
                       "the macroeconomic risk premium. No separate capital uplift applies."),
            "netherlands": ("Use expected capital costs with implicit risk margins removed. The discount "
                            "rate accounts for macroeconomic risk. No separate capital uplift applies."),
        }[country]
        for result in cases.values():
            result["qualifications"] = sorted([*result["qualifications"], risk_note])
            result["indicative"] = result["indicative"] or missing_contingency
    result = {
        **cases["central"], "sensitivity": cases, "scenario_id": scenario, "country": country,
        "currency": "GBP" if country == "england" else "EUR",
        "price_year": scheme.price_year if scheme else p.get("price_year", PRICE_YEAR[country]),
        "opening_year": scheme.opening_year if scheme else None,
        "appraisal_years": (scheme.years if scheme else None) or p["period"],
        "appraisal_method": "bus_scheme_v1",
        "appraisal_source": scheme.url if scheme else None,
        "scheme_evidence": scheme.model_dump(include={"source_title", "url", "table_page"}) if scheme else None,
        "parameter_sources": {
            key: row.model_dump() for key, row in profile.items() if key != TCSP393_SOURCE_ID
        },
        "reason": cases["central"]["unavailable"].get("bcr"),
    }
    if country == "france":
        missing = p["unavailable_inputs"]
        result.update(
            parameter_sensitivity=(
                _france_sensitivities(scheme, p) if scheme else _france_sensitivity_unavailable(
                    "Needs a reviewed scheme appraisal for this filter.",
                )
            ),
            missing_inputs={
                **dict.fromkeys(missing),
                "unavailable": missing.copy(),
            },
        )
    return result
