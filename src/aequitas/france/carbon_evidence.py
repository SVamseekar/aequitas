"""Public France carbon evidence from current and legacy appraisals."""

import re
from typing import Any

TCSP393_SOURCE_ID = "tcsp393_modal_transfer_sensitivity"
_TCSP393_IDS = {TCSP393_SOURCE_ID, "tcsp393", "tcsp_393", "tcsp-393", "tcsp 393"}
_TCSP393_NAME = re.compile(r"\bTCSP\s+393\b", re.IGNORECASE)
_INTERNAL_FIELDS = {
    "hypothetical_modal_transfer_percent",
    "hypothetical_modal_transfer_percent_low",
    "hypothetical_modal_transfer_percent_high",
    "hypothetical_modal_transfer_note",
}


def _mentions_tcsp393(value: object) -> bool:
    return isinstance(value, str) and _TCSP393_NAME.search(value) is not None


def _is_tcsp393_id(value: object) -> bool:
    return isinstance(value, str) and value.strip().casefold() in _TCSP393_IDS


def _tcsp393_receipt(receipt: object) -> bool:
    return isinstance(receipt, dict) and (
        any(_is_tcsp393_id(receipt.get(key)) for key in ("id", "source_id"))
        or any(_mentions_tcsp393(receipt.get(key)) for key in ("source_title", "table_page"))
    )


def uses_tcsp393_diversion(evidence: dict[str, Any]) -> bool:
    """Identify the source of this block's avoided-car estimates."""
    if isinstance(receipt := evidence.get("avoided_car_evidence"), dict):
        return _tcsp393_receipt(receipt)
    if isinstance(source_id := evidence.get("car_diversion_source_id"), str):
        return _is_tcsp393_id(source_id)
    sources = evidence.get("car_diversion_sources")
    return isinstance(sources, list) and any(_tcsp393_receipt(source) for source in sources)


def public_carbon_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """Strip the observation before raw stats and typed evidence are published."""
    excluded = _INTERNAL_FIELDS
    if _mentions_tcsp393(evidence.get("diversion_caveat")):
        excluded = excluded | {"diversion_label", "diversion_caveat"}
    public = {key: value for key, value in evidence.items() if key not in excluded}
    if _is_tcsp393_id(public.get("car_diversion_source_id")):
        public.pop("car_diversion_source_id")
    if _tcsp393_receipt(public.get("avoided_car_evidence")):
        public.pop("avoided_car_evidence")
    for key in ("car_diversion_sources", "other_diversion_contexts"):
        if isinstance(sources := public.get(key), list):
            public[key] = [source for source in sources if not _tcsp393_receipt(source)]
    if isinstance(sources := public.get("parameter_sources"), dict):
        public["parameter_sources"] = {
            key: receipt for key, receipt in sources.items()
            if not _is_tcsp393_id(key) and not _tcsp393_receipt(receipt)
        }
    for key in ("unavailable", "partial"):
        if isinstance(annotations := public.get(key), dict):
            public[key] = {
                field: reason for field, reason in annotations.items() if field not in excluded
            }
    return {key: _public_value(value) for key, value in public.items()}


def _public_value(value: object) -> object:
    if isinstance(value, dict):
        return public_carbon_evidence(value)
    if isinstance(value, list):
        return [_public_value(item) for item in value]
    return value
