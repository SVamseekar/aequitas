"""FR-10 verify A fixes: j3 bus bounds, cited inputs and one outturn sentence per cause."""
from __future__ import annotations

import json

import pandas as pd
import pytest

from aequitas.france import schemes, sections
from tests.france.test_schemes import _scheme_areas

CITED_MARKERS = ("are cited", "Searched the IGF", "Published values are local")


def _exhibit_areas() -> pd.DataFrame:
    return pd.DataFrame({
        "iris_code": ["350010001", "350010002", "350010003"],
        "com": ["35001"] * 3,
        "region": ["bretagne"] * 3,
        "urban_rural": ["urban"] * 3,
        "population": [100, 200, 300],
        "lat": [48.0, 48.1, 48.2],
        "lon": [-1.0, -1.1, -1.2],
        "trips_per_capita": [0.1, 0.2, 0.3],
        "fedi_decile": [1, 2, 3],
        "within_400m": [True, True, True],
        "headway_min": [30.0, 10.0, 10.0],
        "scheduled_km": [100.0, 25.0, 25.0],
        "baseline_boardings": [200.0, 100.0, 100.0],
        "aom_id": ["123"] * 3,
        "aom_name": ["Fixture AOM"] * 3,
        "aom_outturn": [[{"aom_id": "123", "source_file": "fixture.pdf"}]] * 3,
    })


@pytest.mark.parametrize("built", [False, True])
def test_j3_bus_factor_sensitivity_is_present_without_an_annual_scheme(built: bool) -> None:
    areas = _exhibit_areas()
    extras: dict = {}
    if built:
        screens = {}
        for row in schemes.section_rows(areas, 2027):
            key = (row["region"], row["urban_rural"], row["mode"], row["section_id"])
            screens[key] = {
                **json.loads(row["stats_json"]),
                **{name: row[name] for name in ("value", "reason", "price_year", "opening_year")},
            }
        extras = {"scheme_screens_built": True, "scheme_screens": screens}
    rows = sections.precompute_france(areas, extras)
    carbon = [r["stats"] for r in rows if r["section_id"] == "j3_carbon"]
    assert carbon
    for stats in carbon:
        bounds = stats["bus_factor_sensitivity"]
        for field in ("gross_bus_tonnes_low", "gross_bus_tonnes_high"):
            assert bounds[field] is not None or bounds["unavailable"][field]


def _reasons(node: object) -> list[str]:
    """Every published null or partial reason in a stats payload."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "reason" and isinstance(value, str):
                found.append(value)
            elif key in ("unavailable", "partial") and isinstance(value, dict):
                found += [text for text in value.values() if isinstance(text, str)]
            found += _reasons(value)
    elif isinstance(node, list):
        for item in node:
            found += _reasons(item)
    return found


def _rows(mode: str) -> list[tuple[dict, dict]]:
    return [
        (row, json.loads(row["stats_json"]))
        for row in schemes.section_rows(_scheme_areas(), 2027, mode=mode)
    ]


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_null_reasons_hold_no_informational_sentence(mode: str) -> None:
    for row, stats in _rows(mode):
        for reason in [*_reasons(stats), row["reason"] or ""]:
            for text in CITED_MARKERS:
                assert text not in reason, (row["section_id"], reason)


def test_informational_sentences_move_to_inputs_cited() -> None:
    rows = {
        row["section_id"]: stats for row, stats in _rows("bus")
        if row["region"] == row["urban_rural"] == "all"
    }
    assert any("CATP 2024" in text for text in rows["j2"]["inputs_cited"])
    assert "fleet size" in rows["j2"]["unavailable"]["value"]
    assert any(text.startswith("Searched the IGF") for text in rows["ps4"]["inputs_cited"])
    change = rows["ps4"]["unavailable"]["operating_cost_change_eur"]
    assert "rail forecast does not transfer" in change
    assert any(text.startswith("Searched the IGF") for text in rows["ps5"]["inputs_cited"])


def test_published_sections_keep_the_cited_inputs_beside_the_reason() -> None:
    areas = _exhibit_areas()
    screen = {
        "value": None, "reason": "Needs the scheme fleet size.", "inputs_cited": ["Cited."],
        "unavailable": {"value": "Needs the scheme fleet size."},
    }
    rows = sections.precompute_france(
        areas, {"scheme_screens": {("all", "all", "bus", "j2"): screen}},
    )
    stats = next(
        r["stats"] for r in rows
        if r["section_id"] == "j2_bcr" and r["region"] == r["urban_rural"] == "all"
    )
    assert stats["inputs_cited"] == ["Cited."]


def test_local_rate_values_are_cited_beside_the_absence() -> None:
    reason, cited = schemes.split_cited(schemes._local_rate_trail("GTFS route type 2"))
    assert reason == (
        "No applicable operating-cost rate for GTFS route type 2: no national rail value per "
        "train-km. No screened route is matched to a local published value."
    )
    assert cited[0].startswith("Published values are local (Grand Est TER")


def test_outturn_reason_names_each_aom_once_in_the_verified_format() -> None:
    band = "Scheduled-to-outturn bus-km ratio is outside 77.2%–91.6%."
    items = [
        {"aom_id": aom, "year": 2023, "scope": "bus", "calibration_reason": band}
        for aom in ("1", "3", "1")
    ]
    reason = schemes.outturn_reason(items, 0)
    # Verify A proves one "AOM <id> (<year>, <scope>): <cause>" sentence per AOM.
    assert reason.count("AOM 1 (2023, bus): " + band) == 1
    assert "AOM 3 (2023, bus): " + band in reason
