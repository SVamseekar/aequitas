"""Expose typed evidence from the selected warehouse without recomputing it."""

from __future__ import annotations

import re
from typing import Any, Literal

import duckdb

from aequitas.analytics.appraisal import SCENARIOS
from aequitas.api.models.reach import ReachStatus
from aequitas.api.models.sections import (
    FieldState,
    FieldStates,
    NullField,
    PartialField,
    RangeField,
    Scalar,
    SchemeScreen,
    SectionAppraisal,
    SectionEvidence,
    SectionScope,
    SectionsResponse,
    ValueField,
)
from aequitas.api.services.reach_query import snapshot_status
from aequitas.api.services.warehouse import query_sections_with_mode
from aequitas.france.carbon_evidence import public_carbon_evidence, uses_tcsp393_diversion

_EXHIBITS = {
    "a7": "a7_investment_gap",
    "j1": "j1_economic_value",
    "j2": "j2_bcr",
    "j3": "j3_carbon",
    **{short: exhibit for exhibit, short in SCENARIOS.items()},
    "ps5": "ps5_scenario_comparison",
}
_SCREENS = {
    **{exhibit: short for short, exhibit in _EXHIBITS.items()},
    "g5_scenario_model": "ps1",
    "bsa1_franchising_readiness": "ps4",
    "bsa2_operator_concentration": "ps4",
    "bsa3_tier_distribution": "ps4",
}
_LOW_ENDPOINT = re.compile(r"^(.+)_low((?:_.*)?)$")
_NO_REASON = "The selected pack does not supply a value for this field."
_NO_PARTIAL_REASON = "The available evidence covers only part of the requested field."
_PRICED_COHORT_FIELDS = {"value", "annual_operating_cost_eur", "opex_low_eur", "opex_high_eur"}
_NET_CARBON_RANGES = ("net_tonnes_saved_", "net_carbon_value_")
_BUS_DIVERSION_RANGES = ("car_trips_replaced_", "avoided_car_", *_NET_CARBON_RANGES)


def _message(*values: object) -> str | None:
    return next((value for value in values if isinstance(value, str) and value.strip()), None)


def _pointer(path: str, key: str) -> str:
    return path + "/" + key.replace("~", "~0").replace("/", "~1")


def _number(value: object) -> int | float | None:
    return value if type(value) in (int, float) else None


def _ranges(row: dict[str, Any], gaps: dict[str, Any]) -> dict[str, tuple[str, str]]:
    keys = dict.fromkeys((*row, *gaps))
    pairs = {}
    if "low" in keys and "high" in keys:
        pairs["range"] = ("low", "high")
    for key in keys:
        match = _LOW_ENDPOINT.fullmatch(key)
        if match:
            stem, suffix = match.groups()
            high = f"{stem}_high{suffix}"
            if high in keys:
                pairs[stem + suffix] = (key, high)
    return pairs


def _range_state(
    low: int | float | None,
    high: int | float | None,
    reason: str | None,
    partial: str | None,
) -> FieldState:
    if low is None and high is None:
        return NullField(state="null", value=None, reason=reason or _NO_REASON)
    if low is not None and high is not None:
        if low > high:
            return NullField(
                state="null",
                value=None,
                reason="The supplied lower bound exceeds the upper bound.",
            )
        if not partial:
            return RangeField(state="range", low=low, high=high)
    return PartialField(
        state="partial",
        low=low,
        high=high,
        value=None,
        reason=partial or reason or "The selected pack supplies only one endpoint.",
    )


def _scalar(value: object) -> Scalar | None:
    return value if isinstance(value, (str, int, float, bool)) else None


def _coverage_reason(
    row: dict[str, Any],
    gaps: dict[str, Any],
    key: str,
    reason: str | None,
) -> str | None:
    if key.startswith("partial_"):
        return _message(gaps.get(key.removeprefix("partial_")), reason) or _NO_PARTIAL_REASON
    if row.get("complete_cost_scope") is False and key in _PRICED_COHORT_FIELDS:
        return _message(gaps.get(key), reason) or _NO_PARTIAL_REASON
    if not key.startswith("covered_"):
        return None
    full = key.removeprefix("covered_")
    if full == "annual_time_benefit_eur" and full not in row and "value" in row:
        full = "value"
    missing_lengths = _number(row.get("missing_route_length_iris_count"))
    if (
        row.get("complete_cost_scope") is False
        or (missing_lengths or 0) > 0
        or ((full in row or full in gaps) and row.get(full) is None)
    ):
        return _message(gaps.get(full), reason) or _NO_PARTIAL_REASON
    return None


def field_states(payload: dict[str, Any], reason: str | None = None) -> FieldStates:
    """Index scalar leaves and producer-defined endpoint pairs by JSON Pointer.

    Endpoint pairs have a combined key. If a central value shares that key
    (for example /bcr), its interval goes under /bcr_range.
    """
    fields: FieldStates = {}

    def visit(value: object, path: str, inherited: str | None, partial: str | None = None) -> None:
        if isinstance(value, dict):
            unavailable = value.get("unavailable")
            gaps = unavailable if isinstance(unavailable, dict) else {}
            annotations = value.get("partial")
            partials = annotations if isinstance(annotations, dict) else {}
            why = _message(
                value.get("reason"), value.get("empty_reason"), value.get("omit_reason"), inherited
            )
            state = value.get("state")
            if state == "partial" or (value.get("partial") is True and "value" in value):
                fields[path] = PartialField(
                    state="partial",
                    value=_scalar(value.get("value")),
                    low=_number(value.get("low")),
                    high=_number(value.get("high")),
                    reason=_message(gaps.get("value"), why) or _NO_PARTIAL_REASON,
                )
            elif state == "range":
                fields[path] = _range_state(
                    _number(value.get("low")),
                    _number(value.get("high")),
                    why,
                    partial,
                )
            elif state == "value" and (scalar := _scalar(value.get("value"))) is not None:
                fields[path] = ValueField(state="value", value=scalar)
            elif state == "null":
                fields[path] = NullField(state="null", value=None, reason=why or _NO_REASON)
            for key in dict.fromkeys((*value, *gaps)):
                if key == "unavailable" or (key == "partial" and partials):
                    continue
                visit(
                    value.get(key),
                    _pointer(path, key),
                    _message(gaps.get(key), value.get(f"{key}_reason"), why),
                    _message(partials.get(key), _coverage_reason(value, gaps, key, why)),
                )
            for key, (low_key, high_key) in _ranges(value, gaps).items():
                raw_low, raw_high = value.get(low_key), value.get(high_key)
                low, high = _number(raw_low), _number(raw_high)
                if (raw_low is not None and low is None) or (raw_high is not None and high is None):
                    continue
                combined_key = f"{key}_range" if key in value else key
                combined = _pointer(path, combined_key)
                partial_reason = _message(
                    partials.get(key),
                    partials.get(low_key),
                    partials.get(high_key),
                    _coverage_reason(value, gaps, low_key, why),
                    _coverage_reason(value, gaps, high_key, why),
                )
                field_reason = _message(gaps.get(low_key), gaps.get(high_key), gaps.get(key), why)
                fields[combined] = _range_state(low, high, field_reason, partial_reason)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, _pointer(path, str(index)), inherited)
        elif value is None:
            fields[path] = NullField(state="null", value=None, reason=inherited or _NO_REASON)
        elif (scalar := _scalar(value)) is not None:
            fields[path] = (
                PartialField(state="partial", value=scalar, low=None, high=None, reason=partial)
                if partial
                else ValueField(state="value", value=scalar)
            )

    visit(payload, "", reason)
    return fields


def _screen(section_id: str, raw: object, scope: SectionScope) -> SchemeScreen | None:
    short = _SCREENS.get(section_id)
    if short is None or not isinstance(raw, dict):
        return None
    rows = (
        row for key in ("rows", "ranking") for row in (raw.get(key) or []) if isinstance(row, dict)
    )
    ids = {row.get("section_id", row.get("id")) for row in rows}
    return SchemeScreen(
        section_id=short,
        exhibit_id=_EXHIBITS[short],
        scope=scope,
        fields=field_states(raw),
        row_exhibits={
            short_id: exhibit for short_id, exhibit in _EXHIBITS.items() if short_id in ids
        },
    )


def _appraisal(stats: dict[str, Any]) -> SectionAppraisal | None:
    raw = stats.get("appraisal")
    scenario = stats.get("scenario")
    if not isinstance(raw, dict) and isinstance(scenario, dict):
        raw = scenario.get("appraisal")
    if not isinstance(raw, dict):
        # j1/j2 use flat stats. Their sensitivity cases retain the appraisal
        # inputs and results even where the exhibit headline uses a screen.
        cases = stats.get("sensitivity")
        if stats.get("appraisal_method") != "bus_scheme_v1" or not stats.get("appraisal_source"):
            return None
        if isinstance(cases, dict) and isinstance(cases.get("central"), dict):
            raw = {
                **{
                    key: stats[key]
                    for key in (
                        "appraisal_method",
                        "appraisal_source",
                        "scheme_evidence",
                        "parameter_sources",
                        "price_year",
                        "opening_year",
                        "currency",
                        "scenario_id",
                        "appraisal_years",
                        "frequency_screening",
                    )
                    if key in stats
                },
                **cases["central"],
                "sensitivity": cases,
            }
        elif "scheme_screen" not in stats:
            raw = stats
        else:
            return None
    if raw.get("appraisal_method") != "bus_scheme_v1":
        return None
    kind: Literal["reviewed", "indicative", "unavailable"]
    if not raw.get("appraisal_source"):
        kind = "unavailable"
    elif raw.get("frequency_screening"):
        kind = "indicative"
    else:
        kind = "reviewed"
    return SectionAppraisal(kind=kind, fields=field_states(raw))


def _reach_status(stats: dict[str, Any]) -> ReachStatus | None:
    if "reach_n_iris" not in stats and "reach_reason" not in stats:
        return None
    reason = _message(stats.get("reach_reason"))
    if reason:
        return snapshot_status(reason) or (
            ReachStatus.EMPTY_SCOPE
            if "no observed travel counts for this filter" in reason
            else ReachStatus.MISSING_DATA
        )
    return ReachStatus.AVAILABLE if stats.get("reach_n_iris") else ReachStatus.MISSING_DATA


def _null_legacy_bus_carbon(
    evidence: dict[str, Any], fields: set[str], reason: str,
) -> dict[str, Any]:
    return {
        **evidence,
        **dict.fromkeys(fields),
        "unavailable": {
            **evidence.get("unavailable", {}),
            **dict.fromkeys(fields, reason),
        },
    }


def _guard_legacy_france_carbon(
    stats: dict[str, Any], mode: Literal["bus", "all"] | None,
) -> dict[str, Any]:
    screen = stats.get("scheme_screen")
    if not isinstance(screen, dict):
        return stats

    reason = (
        "Needs a reviewed car-diversion share for the added service mix." if mode == "all"
        else "Needs scope-matched published car-diversion evidence for the added bus service."
    )

    def clear_diversion(block: dict[str, Any]) -> dict[str, Any]:
        fields = {key for key in block if key.startswith(_BUS_DIVERSION_RANGES)}
        cleared = _null_legacy_bus_carbon(block, fields | {"car_diversion_share"}, reason)
        if isinstance(historic := block.get("quinet_2019_sensitivity"), dict):
            historic_fields = {key for key in historic if key.startswith("net_carbon_value_")}
            cleared["quinet_2019_sensitivity"] = _null_legacy_bus_carbon(
                historic, historic_fields, reason,
            )
        return cleared

    if screen.get("car_diversion_share") is not None and uses_tcsp393_diversion(screen):
        # The exhibit mirrors the indicative bounds. The reviewed headline is independent.
        mirrored = {key for key in stats if key in screen and key.startswith(_NET_CARBON_RANGES)}
        stats = _null_legacy_bus_carbon(stats, mirrored, reason)
        screen = clear_diversion(screen)
    covered = screen.get("covered_avoided_car")
    if (
        isinstance(covered, dict)
        and covered.get("car_diversion_share") is not None
        and uses_tcsp393_diversion(covered)
    ):
        screen = {**screen, "covered_avoided_car": clear_diversion(covered)}
    return {**stats, "scheme_screen": screen}


def _evidence(row: dict[str, Any], scope: SectionScope) -> SectionEvidence:
    stats, chart = row["stats"], row["chart_data"]
    exhibit = row["section_id"]
    if scope.country == "france":
        if exhibit == "j3_carbon":
            stats = _guard_legacy_france_carbon(stats, scope.mode)
        stats = public_carbon_evidence(stats)
    primary_stats = {
        key: value for key, value in stats.items() if key not in {"appraisal", "scheme_screen"}
    }
    if isinstance(primary_stats.get("scenario"), dict):
        primary_stats["scenario"] = {
            key: value for key, value in primary_stats["scenario"].items() if key != "appraisal"
        }
    reach_reason = _message(stats.get("reach_reason"))
    if reach_reason and isinstance(primary_stats.get("reach"), dict):
        primary_stats["reach"] = {**primary_stats["reach"], "reason": reach_reason}
    return SectionEvidence(
        **{**row, "stats": stats},
        fields=field_states(primary_stats),
        chart_fields=field_states(chart, _message(stats.get("reason"), stats.get("empty_reason"))),
        scheme_screen=_screen(exhibit, stats.get("scheme_screen"), scope),
        appraisal=_appraisal(stats),
        reach_status=_reach_status(stats),
    )


def query_section_evidence(
    db: duckdb.DuckDBPyConnection | None,
    dimension: str,
    scope: SectionScope,
) -> SectionsResponse:
    rows, mode = (
        ([], None)
        if db is None
        else query_sections_with_mode(
            db,
            dimension,
            scope.region,
            scope.urban_rural,
            scope.mode,
            scope.country,
        )
    )
    scope = scope.model_copy(update={"mode": mode})
    return SectionsResponse(
        dimension=dimension,
        scope=scope,
        sections=[_evidence(row, scope) for row in rows],
    )
