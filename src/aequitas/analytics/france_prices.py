"""Convert reviewed French scheme cash flows to the common INSEE price base."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aequitas.analytics.appraisal import AnnualInputs, Parameter, Scheme


ANNUAL_MONEY_FIELDS = (
    "local_operating_cost", "local_fare_per_trip", "public_operating_subsidy",
    "public_tax_loss", "net_other_external_benefits", "carbon_price",
    "carbon_tax_per_tonne", "later_capital_cost", "adjusted_congestion_noise_per_car_km",
    "fr_general_vat_base_change_ht", "fr_pt_vat_base_change_ht",
    "fr_electricity_fixed_base_change_ht", "fr_electricity_fixed_reduced_base_change_ht",
    "fr_electricity_usage_base_change_ht",
    "fr_household_transport_spend_change_ttc", "fr_other_tax_receipts_change",
)


def rebase_euros(
    value: float | None, source_year: int | str, profile: dict[str, Parameter],
    *, target_year: int | None = None,
) -> float | None:
    target = profile["price_year"].value if target_year is None else target_year
    if value is None or value == 0 or str(source_year) == str(target):
        return value
    indices = profile["indices"].value
    source_index = indices.get(str(source_year))
    target_index = indices.get(str(target))
    if source_index is None or target_index is None:
        return None
    return value * target_index / source_index


def _quinet_2019_price(year: int, trajectory: dict) -> float | None:
    anchors = trajectory["anchors"]
    if str(year) in anchors:
        return anchors[str(year)]
    if year > 2060:
        return anchors["2060"]
    if year > 2040:
        start = 2050 if year > 2050 else 2040
        return anchors[str(start)] * (1 + trajectory["annual_growth_after_2040"]) ** (year - start)
    for start, end in ((2018, 2030), (2030, 2040)):
        if start < year < end:
            first, last = anchors[str(start)], anchors[str(end)]
            return first + (last - first) * (year - start) / (end - start)
    return None


def carbon_unit_price(
    year: int, profile: dict[str, Parameter], *, historic: bool = False,
    target_year: int | None = None,
) -> float | None:
    if historic:
        source = profile["carbon_quinet_2019_sensitivity"]
        value = _quinet_2019_price(year, source.value)
    else:
        source = profile["carbon"]
        reference = profile["carbon_year"].value
        if year < reference:
            return None
        plateau = profile["carbon_plateau"]
        if year >= plateau.value["from_year"]:
            return rebase_euros(
                plateau.value["price"], plateau.price_base, profile, target_year=target_year,
            )
        value = source.value * (1 + profile["carbon_growth"].value) ** (year - reference)
    return rebase_euros(value, source.price_base, profile, target_year=target_year)


def common_price_scheme(scheme: Scheme, profile: dict[str, Parameter]) -> Scheme:
    target = profile["price_year"].value
    if scheme.price_year == target:
        return scheme
    indices = profile["indices"].value
    source_index, target_index = indices.get(str(scheme.price_year)), indices.get(str(target))
    factor = None if source_index is None or target_index is None else target_index / source_index
    reason = f"No INSEE CPI conversion from {scheme.price_year} to {target} euros."

    def money_updates(inputs: Scheme | AnnualInputs, fields: tuple[str, ...]) -> dict:
        updates = {}
        unavailable = inputs.fr_unavailable_money.copy()
        for name in fields:
            amount = getattr(inputs, name)
            if amount is None or (name == "later_capital_cost" and amount == 0):
                continue  # The default schedule has no later investment.
            updates[name] = None if factor is None else amount * factor
            if factor is None:
                unavailable[name] = reason
        return {**updates, "fr_unavailable_money": unavailable}

    def annual(inputs: AnnualInputs) -> AnnualInputs:
        return inputs.model_copy(update=money_updates(inputs, ANNUAL_MONEY_FIELDS))

    return scheme.model_copy(update={
        **money_updates(scheme, ("capital_cost", "residual_value", "wider_benefit")),
        "price_year": target,
        "annual": None if scheme.annual is None else annual(scheme.annual),
        "forecasts": {year: annual(inputs) for year, inputs in scheme.forecasts.items()},
    })
