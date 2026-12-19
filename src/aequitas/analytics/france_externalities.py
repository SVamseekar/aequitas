"""DGITM road-noise and tax accounts for reviewed French scheme evidence."""
from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from aequitas.analytics.appraisal import AnnualInputs

Convert = Callable[[float, int], float | None]
Result = tuple[float | None, str | None]


class NoiseExposure(BaseModel):
    """One homogeneous road segment. Positive vehicle-km mean reference minus project."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    road: Literal["communal", "national_departmental", "motorway"]
    density: Literal["interurban", "diffuse", "urban", "dense", "very_dense"]
    basis: Literal["marginal", "mean"]  # Small traffic change or new infrastructure (V.1 p.12).
    capacity_share: float = Field(ge=0)  # Can exceed one on a congested road.
    urban_road: bool | None = None  # Required for dense traffic on non-motorways.
    vl_km_saved: float
    pl_km_saved: float


class FuelTaxExposure(BaseModel):
    """Net fuel quantity saved for one documented tax treatment, including refunds."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    fuel: Literal[
        "petrol", "diesel", "professional_diesel", "electricity", "professional_gnv",
        "hgv_after_refund", "e5", "e10",
    ]
    quantity_saved: float  # Litres of liquid fuel, kWh of electricity, kg of GNV.
    zone: Literal["corse", "idf", "ara", "other"] | None = None  # 2023/24 statutory rates.
    # Reviewed amounts per unit in evaluation-year euros. The pre-duty price
    # describes this exposure's operating year and may vary across forecasts.
    evaluation_duty_per_unit: float | None = Field(default=None, ge=0)
    pre_duty_price_per_unit: float | None = Field(default=None, ge=0)


def noise_benefit(inputs: AnnualInputs, year: int, p: dict, convert: Convert) -> Result:
    if inputs.fr_noise_segments is None:
        return None, "Needs road class, density, traffic regime and net VL/PL vehicle-km."
    total = 0.
    dense = p["noise_dense_traffic"]
    for segment in inputs.fr_noise_segments:
        if not (segment.vl_km_saved or segment.pl_km_saved):
            continue
        rates = p["noise"][segment.road][segment.density]
        vl, pl = rates[f"{segment.basis}_vl"], rates[f"{segment.basis}_pl"]
        if segment.capacity_share > dense["capacity_share_threshold"]:
            if segment.basis == "mean":
                return None, "DGITM V.2 gives dense-traffic adjustments only for marginal noise."
            if segment.road == "motorway":
                group = "motorway"
            elif segment.urban_road is None:
                return None, "Dense traffic needs the urban/nonurban classification of the road."
            else:
                group = "urban" if segment.urban_road else "nonurban"
            vl *= dense[group]["vl"]
            pl *= dense[group]["pl"]
        total += (vl * segment.vl_km_saved + pl * segment.pl_km_saved) / 1000
    if not total:
        return 0., None
    if not 2015 <= year <= 2070:
        return None, f"The DGITM total-GDP trajectory for noise does not cover {year}."
    base = p["price_bases"]["noise"]
    value = convert(total * (1 + p["noise_gdp_growth"]) ** (year - base), base)
    return (value, None) if value is not None else (None, "Needs a common price index for noise.")


def _scenario_fuel_rate(fuel: str, year: int, table: dict) -> float | None:
    duty = table["duty"].get(fuel, {})
    vat = table["vat"].get(fuel, {})
    rates = {int(y): (duty[y], vat[y]) for y in duty.keys() & vat.keys()}
    rate = rates.get(year)
    if rate is None:
        # Scenario fiche pp. 5, 9. A flat interval uses its shared published level.
        # Unequal anchors give no annual schedule (V.8 p. 1).
        before = max((y for y in rates if y < year), default=None)
        after = min((y for y in rates if y > year), default=None)
        if before is None or after is None or rates[before] != rates[after]:
            return None
        rate = rates[before]
    excise, vat_per_unit = rate
    # Electricity duty is per MWh, electricity VAT and exposure are per kWh.
    return (excise / 1000 if fuel == "electricity" else excise) + vat_per_unit


def _evaluation_duty(exposure: FuelTaxExposure, year: int, p: dict) -> float | None:
    if exposure.evaluation_duty_per_unit is not None:
        return exposure.evaluation_duty_per_unit
    if year == p["price_bases"]["fuel_duty_2018"]:
        return p["fuel_duty_2018"].get(exposure.fuel)
    if year in {2023, 2024}:
        per_hl = p["fuel_duty_2023_2024"].get(exposure.zone, {}).get(exposure.fuel)
        return None if per_hl is None else per_hl / 100
    return None


def _fuel_tax_loss(
    inputs: AnnualInputs, year: int, p: dict, convert: Convert, evaluation_year: int | None,
) -> Result:
    if inputs.fr_fuel_quantities_saved is None:
        return None, "Needs the complete net fuel quantities and their tax treatments."
    total = 0.
    for exposure in inputs.fr_fuel_quantities_saved:
        if exposure.quantity_saved == 0:
            continue
        fuel = exposure.fuel
        basis = inputs.fr_fuel_tax_basis
        if basis is None:
            return None, f"Needs a published fuel-tax basis applicable to {year}."
        scenario = basis != "statutory"
        rate = (
            _scenario_fuel_rate(fuel, year, p["fuel_tax_trajectory"][basis]) if scenario else None
        )
        base = p["price_bases"]["fuel_tax_trajectory"]
        if rate is None:
            # V.8 p. 1 holds the evaluation-date duty constant in the absence
            # of a published multiyear schedule. Preserve dated statutory inputs.
            needs_evaluation_year = scenario or exposure.evaluation_duty_per_unit is not None
            if evaluation_year is None and needs_evaluation_year:
                return None, f"Needs the documented fiscal evaluation year for {fuel} in {year}."
            base = evaluation_year if evaluation_year is not None else year
            rate = _evaluation_duty(exposure, base, p)
            if rate is None:
                return None, f"Needs the statutory {fuel} duty for the tax zone in {base}."
            vat_recoverable = fuel in {
                "professional_diesel", "professional_gnv", "hgv_after_refund",
            }
            if scenario and not vat_recoverable:
                # V.8 pp. 15–16. Professional exposures recover VAT. HGV duty
                # in the statutory table is already net of the reimbursement.
                price = exposure.pre_duty_price_per_unit
                if price is None:
                    return None, f"Needs the {year} pre-duty {fuel} price in {base} euros for VAT."
                rate += (price + rate) * p["vat_rates"]["general"]
        value = convert(exposure.quantity_saved * rate, base)
        if value is None:
            return None, f"Needs a common price index for the {base} fuel-tax rate."
        total += value
    return total, None


def public_tax_loss(
    inputs: AnnualInputs, year: int, p: dict, convert: Convert, *,
    evaluation_year: int | None = None,
) -> Result:
    """Positive = foregone public receipts. Local VAT bases are signed, project minus reference.

    The general and electricity VAT bases include taxable energy for statutory duty and
    exclude energy whose VAT is already included under the scenario or its fiscal fallback.
    All bases cover nonrecoverable VAT only. The other-receipts change reconciles the
    remainder of the project's V.8 tax inventory, including any refund differences.
    """
    if inputs.public_tax_loss is not None:
        return inputs.public_tax_loss, None
    money = inputs.fr_unavailable_money
    fields = (
        "public_tax_loss", "fr_general_vat_base_change_ht", "fr_pt_vat_base_change_ht",
        "fr_electricity_fixed_base_change_ht", "fr_electricity_usage_base_change_ht",
        "fr_household_transport_spend_change_ttc", "fr_other_tax_receipts_change",
    )
    if year == date.fromisoformat(p["electricity_vat"]["change_date"]).year:
        fields += ("fr_electricity_fixed_reduced_base_change_ht",)
    if unavailable := next((money[field] for field in fields if field in money), None):
        return None, unavailable
    fuel, reason = _fuel_tax_loss(inputs, year, p, convert, evaluation_year)
    if fuel is None:
        return None, reason
    rates = p["vat_rates"]
    bases = {
        "general": inputs.fr_general_vat_base_change_ht,
        "public_transport": inputs.fr_pt_vat_base_change_ht,
        "electricity_fixed": inputs.fr_electricity_fixed_base_change_ht,
        "electricity_usage": inputs.fr_electricity_usage_base_change_ht,
    }
    missing = [name for name, amount in bases.items() if amount is None]
    if missing:
        return None, "Needs net taxable expenditure changes (HT) for " + ", ".join(missing) + "."
    spending = inputs.fr_household_transport_spend_change_ttc
    other = inputs.fr_other_tax_receipts_change
    if spending is None or other is None:
        return None, "Needs household TTC transport spending change and remaining tax receipts."
    electricity = p["electricity_vat"]
    change = date.fromisoformat(electricity["change_date"])
    fixed = bases["electricity_fixed"]
    reduced = inputs.fr_electricity_fixed_reduced_base_change_ht
    if year == change.year and reduced is None:
        return None, (
            f"Needs the fixed electricity VAT base split at 5.5% and 20% for subscription "
            f"periods before and from {change:%d %B %Y}."
        )
    if year < change.year and reduced is None:
        reduced = fixed  # The original field describes subscriptions in the reduced-rate regime.
    if year > change.year:
        reduced = 0.
    vat_gain = sum(
        amount * rates.get(name, electricity["standard"])
        for name, amount in bases.items() if amount is not None
    )
    vat_gain += (reduced or 0.) * (electricity["fixed_reduced_before"] - electricity["standard"])
    # Higher household transport spending reduces spending on the ordinary consumption basket.
    basket_loss = spending * rates["household_basket"] / (1 + rates["household_basket"])
    return fuel - vat_gain + basket_loss - other, None
