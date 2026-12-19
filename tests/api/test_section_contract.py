"""Sections expose the same evidence contract for every warehouse."""

import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import duckdb
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aequitas.api.app import create_app
from aequitas.api.deps import country_warehouse
from aequitas.api.routers.sections import router
from aequitas.api.services import reach_query

COUNTRIES = [
    ("england", "E12000005"),
    ("netherlands", "utrecht"),
    ("ireland", "Cork"),
    ("france", "bretagne"),
]


@pytest.fixture(params=COUNTRIES, ids=[country for country, _ in COUNTRIES])
def scoped_sections(request: pytest.FixtureRequest) -> Iterator[tuple[TestClient, str, str]]:
    country, region = request.param
    app = FastAPI()
    app.include_router(router)
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE TABLE section_results (
                region VARCHAR, urban_rural VARCHAR, mode VARCHAR, section_id VARCHAR,
                stats JSON, chart_data JSON, narrative VARCHAR
            )
        """)
        rows = [
            (
                region,
                "rural",
                "bus",
                "b1_frequency",
                {
                    "frequency": 0,
                    "missing": None,
                    "available_low": 4,
                    "available_high": 8,
                    "uncertain_low": 2,
                    "uncertain_high": None,
                    "unavailable": {
                        "missing": "No observed service date.",
                        "uncertain_high": "Upper bound absent.",
                        "unstored": "Missing input.",
                    },
                    "rows": [{"rate": None, "unavailable": {"rate": "No denominator."}}],
                    "a/b~c": False,
                },
                {"rows": [{"value": None}, {"value": 0}], "empty_reason": "Calendar missing."},
            ),
            (
                region,
                "rural",
                "bus",
                "j2_bcr",
                {
                    "bcr": 900,
                    "scheme_screen": {
                        "value": None,
                        "reason": "Range only.",
                        "bcr_low": 1,
                        "bcr_high": 2,
                        "unstored_sources": [{"title": "Unstored receipt"}],
                    },
                },
                {"values": [900]},
            ),
            (
                region,
                "rural",
                "bus",
                "j1_economic_value",
                {
                    "appraisal_method": "bus_scheme_v1",
                    "appraisal_source": "https://study.example",
                    "annual_benefit": 90,
                    "time_benefit": 90,
                    "sensitivity": {
                        "central": {
                            "time_benefit": None,
                            "indicative": True,
                            "unavailable": {"time_benefit": "Full-scope demand unavailable."},
                        }
                    },
                    "scheme_screen": {
                        "value": None,
                        "reason": "Full-scope demand unavailable.",
                        "covered_annual_time_benefit_eur": 40,
                    },
                },
                {},
            ),
            (
                region,
                "rural",
                "all",
                "j2_bcr",
                {
                    "scheme_screen": {"value": 3, "reason": None},
                },
                {},
            ),
            ("all", "all", "bus", "j2_bcr", {"scheme_screen": {"value": 8}}, {}),
            (
                region,
                "rural",
                "bus",
                "ps1_freq_restoration",
                {
                    "scenario": {
                        "id": "ps1",
                        "population_affected": 0,
                        "estimated_annual_cost_m": 900,
                    },
                    "appraisal": {
                        "appraisal_method": "bus_scheme_v1",
                        "appraisal_source": "https://study.example",
                        "operating_cost": 5000,
                    },
                    "scheme_screen": {
                        "value": 1700,
                        "complete_cost_scope": False,
                        "covered_opex_low_eur": 800,
                        "covered_opex_high_eur": 1200,
                    },
                },
                {},
            ),
            (
                region,
                "rural",
                "bus",
                "ps2_evening_extension",
                {
                    "scenario": {
                        "id": "ps2",
                        "population_affected": None,
                        "estimated_annual_cost_m": 900,
                        "unavailable": {"population_affected": "Calendar unavailable."},
                    },
                    "scheme_screen": {"value": 1700},
                },
                {},
            ),
            (
                region,
                "rural",
                "bus",
                "ps5_scenario_comparison",
                {
                    "rows": [{"id": "ps4", "cost_m": 900}],
                    "scheme_screen": {
                        "value": None,
                        "rows": [
                            {"section_id": "ps1", "low": 1, "high": 2, "unit": "EUR/year"},
                            {
                                "section_id": "ps4",
                                "procurement_low_eur": 3,
                                "procurement_high_eur": 4,
                                "unit": "EUR one-off",
                            },
                        ],
                        "ranking": [{"section_id": "ps1", "rank_low": 1, "rank_high": 2}],
                    },
                },
                {},
            ),
        ]
        db.executemany(
            "INSERT INTO section_results VALUES (?, ?, ?, ?, ?, ?, 'Fixture narrative')",
            [(*scope, json.dumps(stats), json.dumps(chart)) for *scope, stats, chart in rows],
        )
        app.dependency_overrides[country_warehouse] = lambda: db
        yield TestClient(app), country, region


def _sections(fixture: tuple[TestClient, str, str], dimension: str, mode: str = "bus") -> dict:
    client, country, region = fixture
    response = client.get(
        "/sections",
        params={
            "country": country,
            "dimension": dimension,
            "region": region,
            "urban_rural": "rural",
            "mode": mode,
            "pack": "fixture-pack",
        },
    )
    assert response.status_code == 200
    return response.json()


def test_field_states_keep_scope_reasons_and_chart_cells(scoped_sections: tuple) -> None:
    body = _sections(scoped_sections, "service_quality")
    _, country, region = scoped_sections
    assert body["scope"] == {
        "country": country,
        "region": region,
        "urban_rural": "rural",
        "mode": "bus",
        "pack": "fixture-pack",
    }
    (section,) = body["sections"]
    fields = section["fields"]
    assert fields["/frequency"] == {"state": "value", "value": 0}
    assert fields["/missing"] == {
        "state": "null",
        "value": None,
        "reason": "No observed service date.",
    }
    assert fields["/unstored"]["reason"] == "Missing input."
    assert fields["/rows/0/rate"]["reason"] == "No denominator."
    assert fields["/a~1b~0c"] == {"state": "value", "value": False}
    assert fields["/available"] == {"state": "range", "low": 4, "high": 8}
    assert fields["/uncertain"] == {
        "state": "partial",
        "value": None,
        "low": 2,
        "high": None,
        "reason": "Upper bound absent.",
    }
    assert section["chart_fields"]["/rows/0/value"]["reason"] == "Calendar missing."
    assert section["chart_fields"]["/rows/1/value"]["value"] == 0


def test_screen_survives_legacy_guard_without_becoming_reviewed(scoped_sections: tuple) -> None:
    body = _sections(scoped_sections, "economic")
    section = next(row for row in body["sections"] if row["section_id"] == "j2_bcr")
    assert section["stats"]["bcr"] is None
    assert section["chart_data"] == {}
    assert section["appraisal"] is None
    screen = section["scheme_screen"]
    assert screen["section_id"] == "j2"
    assert screen["exhibit_id"] == "j2_bcr"
    assert screen["scope"] == body["scope"]
    assert screen["fields"]["/value"]["reason"] == "Range only."
    assert screen["fields"]["/bcr"] == {"state": "range", "low": 1, "high": 2}
    assert screen["fields"]["/unstored_sources/0/title"]["value"] == "Unstored receipt"
    (other,) = _sections(scoped_sections, "economic", mode="all")["sections"]
    assert other["scheme_screen"]["fields"]["/value"]["value"] == 3


def test_reviewed_appraisal_and_comparison_screen_stay_separate(scoped_sections: tuple) -> None:
    first, second, comparison = _sections(scoped_sections, "scenarios")["sections"]
    assert first["appraisal"]["kind"] == "reviewed"
    assert first["appraisal"]["fields"]["/operating_cost"]["value"] == 5000
    assert first["scheme_screen"]["fields"]["/value"]["value"] == 1700
    assert first["scheme_screen"]["fields"]["/value"]["state"] == "partial"
    assert first["scheme_screen"]["fields"]["/covered_opex_eur"]["state"] == "partial"
    assert second["stats"]["scenario"]["estimated_annual_cost_m"] is None
    assert second["fields"]["/scenario/population_affected"]["reason"] == "Calendar unavailable."
    assert second["scheme_screen"]["fields"]["/value"]["value"] == 1700
    assert comparison["stats"]["rows"][0]["cost_m"] is None
    screen = comparison["scheme_screen"]
    assert screen["row_exhibits"] == {"ps1": "ps1_freq_restoration", "ps4": "ps4_franchise"}
    assert screen["fields"]["/rows/0/range"] == {"state": "range", "low": 1, "high": 2}
    assert screen["fields"]["/rows/1/procurement_eur"] == {"state": "range", "low": 3, "high": 4}
    assert screen["fields"]["/ranking/0/section_id"]["value"] == "ps1"


def test_openapi_exposes_discriminated_field_states_and_reach_status() -> None:
    schema = create_app().openapi()
    models = schema["components"]["schemas"]
    assert models["FieldState"]["discriminator"]["propertyName"] == "state"
    assert set(models["FieldState"]["discriminator"]["mapping"]) == {
        "value",
        "range",
        "null",
        "partial",
    }
    assert "mixed_snapshot" in models["ReachStatus"]["enum"]
    for path in (
        "/api/sections",
        "/api/reach",
        "/api/map",
        "/api/score",
        "/api/time",
        "/api/ops",
        "/api/packs",
        "/api/reach/bands",
        "/api/destinations",
    ):
        response_schema = schema["paths"][path]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        assert response_schema["$ref"].startswith("#/components/schemas/")


@pytest.mark.parametrize("country,region", COUNTRIES)
@pytest.mark.parametrize(
    "scenario,status",
    [
        ("observed", "available"),
        ("mixed", "mixed_snapshot"),
        ("missing", "missing_data"),
        ("empty", "empty_scope"),
    ],
)
def test_reach_status_is_shared(
    monkeypatch: pytest.MonkeyPatch,
    country: str,
    region: str,
    scenario: str,
    status: str,
) -> None:
    if scenario in {"observed", "empty"}:
        frame = pd.DataFrame(
            {
                "lsoa": ["origin"],
                "region": [region],
                "dest_type": ["jobs"],
                "t_45": [0],
            }
        )
    else:
        frame = pd.DataFrame()
        if scenario == "mixed":
            frame.attrs.update(reach_status="mixed_snapshot", reach_reason="Mixed checkpoints.")
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: frame)
    client = TestClient(create_app())
    result = client.get(
        "/api/reach",
        params={
            "country": country,
            "region": "elsewhere" if scenario == "empty" else region,
        },
    ).json()
    assert result["status"] == status
    assert result["median"] == (0 if scenario == "observed" else None)
    assert result["available"] is (scenario == "observed")
    if scenario == "mixed":
        assert result["note"] == "Mixed checkpoints."


def test_all_france_catalogue_exhibits_are_addressable() -> None:
    from aequitas.api.services.warehouse import DIMENSION_PREFIXES
    from aequitas.france.sections import SECTION_REGISTRY

    screen_ids = {
        "a7_investment_gap": "a7",
        "g5_scenario_model": "ps1",
        "j1_economic_value": "j1",
        "j2_bcr": "j2",
        "j3_carbon": "j3",
        "ps1_freq_restoration": "ps1",
        "ps2_evening_extension": "ps2",
        "ps3_drt_rural": "ps3",
        "ps4_franchise": "ps4",
        "ps5_scenario_comparison": "ps5",
        "bsa1_franchising_readiness": "ps4",
        "bsa2_operator_concentration": "ps4",
        "bsa3_tier_distribution": "ps4",
    }
    app = FastAPI()
    app.include_router(router)
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE TABLE section_results (
                region VARCHAR, urban_rural VARCHAR, mode VARCHAR, section_id VARCHAR,
                stats JSON, chart_data JSON, narrative VARCHAR
            )
        """)
        rows = (
            (
                section_id,
                json.dumps(
                    {
                        "metric": 0,
                        **({"scheme_screen": {"value": 0}} if section_id in screen_ids else {}),
                    }
                ),
            )
            for section_id in SECTION_REGISTRY
        )
        db.executemany(
            "INSERT INTO section_results VALUES ('all', 'all', 'bus', ?, ?, '{}', 'Fixture')",
            rows,
        )
        app.dependency_overrides[country_warehouse] = lambda: db
        client = TestClient(app)
        sections = {}
        for dimension in DIMENSION_PREFIXES:
            response = client.get("/sections", params={"country": "france", "dimension": dimension})
            assert response.status_code == 200
            sections.update(
                (section["section_id"], section) for section in response.json()["sections"]
            )
    assert sections.keys() == SECTION_REGISTRY.keys()
    assert {
        section_id: section["scheme_screen"]["section_id"]
        for section_id, section in sections.items()
        if section["scheme_screen"]
    } == screen_ids


def test_explicit_partial_values_and_incomplete_endpoint_fields() -> None:
    from aequitas.api.services.section_evidence import field_states

    fields = field_states(
        {
            "missing_upper_low": 0,
            "unavailable": {"missing_upper_high": "Upper endpoint was not supplied."},
            "nested": {"state": "partial", "value": 0, "reason": "Some responses are absent."},
            "sensitivity": {"low": {"bcr": 1}, "high": {"bcr": 5}},
        }
    )
    assert fields["/missing_upper"].state == "partial"
    assert fields["/nested"].state == "partial"
    assert fields["/nested"].value == 0
    assert "/sensitivity/range" not in fields


def test_all_mode_carbon_discards_legacy_bus_diversion() -> None:
    from aequitas.api.models.sections import SectionScope
    from aequitas.api.services.section_evidence import _evidence

    endpoints = {
        "car_trips_replaced": ("car_trips_replaced_low", "car_trips_replaced_high"),
        "avoided_car_km": ("avoided_car_km_low", "avoided_car_km_high"),
        "avoided_car_tonnes": ("avoided_car_tonnes_low", "avoided_car_tonnes_high"),
        "avoided_car_value_eur": ("avoided_car_value_low_eur", "avoided_car_value_high_eur"),
    }
    covered = {
        "car_diversion_share": [0.031, 0.042],
        "car_diversion_source_id": "tcsp393_modal_transfer_sensitivity",
        **{low: 2 for low, _ in endpoints.values()},
        **{high: 4 for _, high in endpoints.values()},
    }
    scope = SectionScope(country="france", region="all", urban_rural="all", mode="all", pack=None)
    evidence = _evidence({
        "section_id": "j3_carbon",
        "dimension": "economic",
        "suppressed": False,
        "stats": {"scheme_screen": {"car_diversion_share": None, "covered_avoided_car": covered}},
        "chart_data": {},
        "narrative": "Fixture",
    }, scope)

    assert evidence.scheme_screen is not None
    for metric, (low, high) in endpoints.items():
        field = evidence.scheme_screen.fields[f"/covered_avoided_car/{metric}"]
        assert field.state == "null"
        assert "car-diversion share for the added service mix" in field.reason
        raw = evidence.stats["scheme_screen"]["covered_avoided_car"]
        assert raw[low] is raw[high] is None


@pytest.fixture
def legacy_france_carbon() -> Iterator[TestClient]:
    caveat = "TCSP 393 modal transfer was 2.4–3.8%. The screen treats it as car."
    covered = {
        "car_diversion_share": [0.031, 0.042],
        "diversion_label": "observed in Île-de-France",
        "diversion_caveat": caveat,
        "car_diversion_sources": [
            {"source_title": "IGEDD ex-post Bilan LOTI", "table_page": caveat},
            {"source_title": "ADEME Base Carbone"},
        ],
        "car_trips_replaced_low": 100,
        "car_trips_replaced_high": 200,
        "avoided_car_km_low": 400,
        "avoided_car_km_high": 800,
        "avoided_car_tonnes_low": 9,
        "avoided_car_tonnes_high": 14,
        "avoided_car_value_low_eur": 2419,
        "avoided_car_value_high_eur": 3830,
    }
    legacy = {
        "diversion_label": covered["diversion_label"],
        "diversion_caveat": caveat,
        "scheme_screen": {
            **covered,
            "covered_avoided_car": covered,
            "gross_bus_tonnes": 1.5,
            "hypothetical_modal_transfer_percent_low": 2.4,
            "hypothetical_modal_transfer_percent_high": 3.8,
            "hypothetical_modal_transfer_note": caveat,
            "car_diversion_sources": [
                *covered["car_diversion_sources"],
                {"source_title": "IGEDD Bilan LOTI Métro 8 and TCSP 393"},
            ],
        },
    }
    appraisal = {
        "appraisal_method": "bus_scheme_v1",
        "appraisal_source": "https://study.example/reviewed",
        "net_tonnes_saved": 21,
    }
    reviewed = {
        "co2_saving_tonnes": 21,
        "appraisal": appraisal,
        "scheme_screen": {
            "appraisal_source": appraisal["appraisal_source"],
            "value": 21,
            "car_diversion_share": [0.024, 0.038],
            "avoided_car_km_low": 950,
            "avoided_car_km_high": 1000,
            "covered_avoided_car": covered,
        },
    }
    with duckdb.connect(":memory:", config={"threads": 2}) as db:
        db.execute("""
            CREATE TABLE section_results (
                region VARCHAR, urban_rural VARCHAR, mode VARCHAR, section_id VARCHAR,
                stats JSON, chart_data JSON, narrative VARCHAR
            )
        """)
        reviewed_covered = {
            "car_diversion_share": [0.024, 0.038],
            "avoided_car_km_low": 950,
            "avoided_car_km_high": 1000,
            "avoided_car_evidence": {
                "source_title": "Covered-cohort car diversion survey",
                "url": "https://study.example/covered",
                "table_page": "Table 2",
            },
            "car_diversion_sources": covered["car_diversion_sources"],
        }
        with_reviewed_covered = {
            **reviewed,
            "scheme_screen": {**reviewed["scheme_screen"], "covered_avoided_car": reviewed_covered},
        }
        db.executemany(
            "INSERT INTO section_results VALUES (?, 'all', 'bus', 'j3_carbon', ?, '{}', 'Fixture')",
            [
                ("all", json.dumps(legacy)),
                ("bretagne", json.dumps(reviewed)),
                ("occitanie", json.dumps(with_reviewed_covered)),
            ],
        )
        with _section_export_client(db) as client:
            yield client


def _section_export_client(db: duckdb.DuckDBPyConnection) -> TestClient:
    from aequitas.api.auth.dependencies import require_session
    from aequitas.api.routers import export

    app = FastAPI()
    app.include_router(router)
    app.include_router(export.router)
    app.dependency_overrides[require_session] = lambda: {"tenant_id": "unit", "user_id": "unit"}
    app.dependency_overrides[country_warehouse] = lambda: db
    return TestClient(app)


def test_legacy_france_bus_carbon_clears_raw_and_typed_evidence(
    legacy_france_carbon: TestClient,
) -> None:
    response = legacy_france_carbon.get("/sections", params={
        "country": "france", "dimension": "economic", "mode": "bus",
    })
    assert response.status_code == 200
    assert "hypothetical_modal_transfer" not in response.text
    assert "TCSP 393" not in response.text
    assert "diversion_caveat" not in response.text
    section = response.json()["sections"][0]
    raw = section["stats"]["scheme_screen"]
    fields = section["scheme_screen"]["fields"]
    assert fields["/gross_bus_tonnes"]["value"] == 1.5
    for block, path in ((raw, ""), (raw["covered_avoided_car"], "/covered_avoided_car")):
        assert block["car_diversion_sources"] == [{"source_title": "ADEME Base Carbone"}]
        for metric, suffix in (
            ("car_trips_replaced", ""), ("avoided_car_km", ""), ("avoided_car_tonnes", ""),
            ("avoided_car_value", "_eur"),
        ):
            low, high = (f"{metric}_{end}{suffix}" for end in ("low", "high"))
            assert block[low] is block[high] is None
            reason = block["unavailable"][low]
            assert "scope-matched published car-diversion evidence" in reason
            assert fields[f"{path}/{metric}{suffix}"] == {
                "state": "null", "value": None, "reason": reason,
            }
        assert block["car_diversion_share"] is None
        assert fields[f"{path}/car_diversion_share"]["state"] == "null"


@pytest.mark.parametrize("region", ["bretagne", "occitanie"])
def test_france_bus_carbon_keeps_scope_matched_appraisal(
    legacy_france_carbon: TestClient, region: str,
) -> None:
    response = legacy_france_carbon.get("/sections", params={
        "country": "france", "dimension": "economic", "region": region, "mode": "bus",
    })
    assert response.status_code == 200
    section = response.json()["sections"][0]
    assert section["stats"]["co2_saving_tonnes"] == 21
    assert section["appraisal"]["kind"] == "reviewed"
    assert section["appraisal"]["fields"]["/net_tonnes_saved"]["value"] == 21
    fields = section["scheme_screen"]["fields"]
    assert fields["/value"]["value"] == 21
    assert fields["/avoided_car_km"] == {"state": "range", "low": 950, "high": 1000}
    covered_km = fields["/covered_avoided_car/avoided_car_km"]
    if region == "bretagne":
        assert covered_km["state"] == "null"
    else:
        assert covered_km == {"state": "range", "low": 950, "high": 1000}
        raw = section["stats"]["scheme_screen"]["covered_avoided_car"]
        assert (raw["avoided_car_km_low"], raw["avoided_car_km_high"]) == (950, 1000)
        assert raw["car_diversion_share"] == [0.024, 0.038]
        assert raw["avoided_car_evidence"]["url"] == "https://study.example/covered"
        assert "unavailable" not in raw


def _pdf_text(client: TestClient, dimension: str, params: dict[str, str]) -> str:
    converter = shutil.which("pdftotext")
    if converter is None:
        pytest.skip("pdftotext is needed to inspect PDF text")
    response = client.get(f"/export/{dimension}", params=params)
    assert response.status_code == 200
    extracted = subprocess.check_output([converter, "-", "-"], input=response.content)
    return " ".join(extracted.decode().split())


def test_france_carbon_pdf_omits_tcsp_evidence(legacy_france_carbon: TestClient) -> None:
    report = _pdf_text(legacy_france_carbon, "economic", {"country": "france", "mode": "bus"})
    for text in ("TCSP 393", "Hypothetical Modal Transfer", "2.4–3.8", "2419", "3830"):
        assert text not in report
    assert "ADEME Base Carbone" in report
    assert "scope-matched published car-diversion evidence" in report


_TCSP393_PUBLIC_TEXT = re.compile(
    r"\b(?:tcsp[\s_-]*393|hypothetical[\s_-]+modal[\s_-]+transfer)"
    r"|015448-01_rapport_publie_cle51f8d7"
    r"|\b(?:2\.4\s*%?\s*[–—-]\s*3\.8|0\.024\s*[–—-]\s*0\.038)\b"
    r"|(?:without identifying the originating mode|the screen treats it as car)",
    re.IGNORECASE,
)
_TCSP393_RANGES = [(2.4, 3.8), (0.024, 0.038)]


def _assert_no_tcsp393(value: object) -> None:
    if isinstance(value, dict):
        assert (value.get("low"), value.get("high")) not in _TCSP393_RANGES
        for key, item in value.items():
            _assert_no_tcsp393(key)
            _assert_no_tcsp393(item)
    elif isinstance(value, list):
        assert tuple(value) not in _TCSP393_RANGES
        for item in value:
            _assert_no_tcsp393(item)
    elif isinstance(value, str):
        assert not _TCSP393_PUBLIC_TEXT.search(value), value


@pytest.fixture(params=[
    "legacy", "fresh", pytest.param("installed", marks=pytest.mark.requires_data),
])
def france_appraisal_export(request: pytest.FixtureRequest) -> Iterator[TestClient]:
    from aequitas.analytics.appraisal import appraise, parameters
    from aequitas.france.schemes import carbon_screen

    if request.param == "installed":
        warehouse = Path("data/aequitas_france.duckdb")
        if not warehouse.is_file():
            pytest.skip("France warehouse is not installed")
        with (
            duckdb.connect(str(warehouse), read_only=True, config={"threads": 2}) as db,
            _section_export_client(db) as client,
        ):
            yield client
        return

    appraisal = appraise("france", "ps1")
    _assert_no_tcsp393(appraisal)
    if request.param == "legacy":
        # The older warehouse stored the bus and BHNS assumption in this mixed receipt.
        source = parameters("france")["car_diversion"].model_dump()
        appraisal["parameter_sources"]["car_diversion"] = {
            **source,
            "value": {**source["value"], "bhns": [0.024, 0.038], "bus": [0.024, 0.038]},
            "table_page": "TCSP 393 remains the regular-bus screening sensitivity (2.4–3.8%).",
        }
    scenario = {"appraisal": appraisal}
    sections = {
        "j1_economic_value": appraisal,
        "j2_bcr": {**appraisal, "appraisal_source": "https://study.example/reviewed"},
        "j3_carbon": {"scheme_screen": carbon_screen("bus", 2027, gross_tonnes=1.5)},
        "ps1_freq_restoration": {"scenario": scenario},
        "ps5_scenario_comparison": {"appraisal_method": "bus_scheme_v1", "rows": [scenario]},
        "g5_scenario_model": {"scenario": scenario, "appraisal": appraisal},
    }
    with duckdb.connect(":memory:", config={"threads": 2}) as db:
        db.execute("""
            CREATE TABLE section_results (
                region VARCHAR, urban_rural VARCHAR, mode VARCHAR, section_id VARCHAR,
                stats JSON, chart_data JSON, narrative VARCHAR
            )
        """)
        db.executemany(
            "INSERT INTO section_results VALUES ('all', 'all', ?, ?, ?, '{}', 'Fixture')",
            [(mode, key, json.dumps(stats))
             for mode in ("bus", "all") for key, stats in sections.items()],
        )
        with _section_export_client(db) as client:
            yield client


@pytest.mark.parametrize("mode", ["bus", "all"])
@pytest.mark.parametrize("dimension", ["economic", "scenarios", "correlations"])
def test_france_appraisal_exports_omit_tcsp393(
    france_appraisal_export: TestClient, dimension: str, mode: str,
) -> None:
    params = {"country": "france", "mode": mode}
    response = france_appraisal_export.get("/sections", params={**params, "dimension": dimension})
    assert response.status_code == 200
    payload = response.json()
    assert payload["sections"] and payload["scope"]["mode"] == mode
    assert "parameter_sources" in response.text
    _assert_no_tcsp393(payload)
    report = _pdf_text(france_appraisal_export, dimension, params)
    assert re.search(r"National|Parameter Sources", report)
    assert "Value Of Time" in report or "Vot /" in report
    _assert_no_tcsp393(report)


def test_flat_reviewed_case_does_not_take_its_value_from_screen(scoped_sections: tuple) -> None:
    client, country, region = scoped_sections
    body = client.get(
        "/sections",
        params={
            "country": country,
            "dimension": "economic",
            "region": region,
            "urban_rural": "rural",
        },
    ).json()
    section = next(row for row in body["sections"] if row["section_id"] == "j1_economic_value")
    assert section["fields"]["/annual_benefit"]["value"] == 90
    assert section["scheme_screen"]["fields"]["/value"]["state"] == "null"
    appraisal = section["appraisal"]
    assert appraisal["kind"] == "reviewed"
    assert appraisal["fields"]["/time_benefit"]["reason"] == "Full-scope demand unavailable."
    assert appraisal["fields"]["/sensitivity/central/time_benefit"]["state"] == "null"


def test_legacy_pack_does_not_claim_a_mode_filter(api_client: TestClient) -> None:
    response = api_client.get("/api/sections", params={"dimension": "equity", "mode": "all"})
    assert response.status_code == 200
    assert response.json()["sections"]
    assert response.json()["scope"]["mode"] is None


def test_covered_time_benefit_marks_the_scope_limit(scoped_sections: tuple) -> None:
    shows_screen = _sections(scoped_sections, "economic")["sections"][0]["scheme_screen"]
    assert shows_screen["fields"]["/covered_annual_time_benefit_eur"] == {
        "state": "partial",
        "value": 40,
        "low": None,
        "high": None,
        "reason": "Full-scope demand unavailable.",
    }


@pytest.mark.parametrize(
    "counts,status,median",
    [
        ([pd.NA], "missing_data", None),
        ([pd.NA, 0], "partial", 0),
    ],
)
def test_reach_handles_matched_origins_without_observed_counts(
    monkeypatch: pytest.MonkeyPatch,
    counts: list,
    status: str,
    median: int | None,
) -> None:
    frame = pd.DataFrame(
        {
            "lsoa": [str(index) for index in range(len(counts))],
            "region": "bretagne",
            "dest_type": "jobs",
            "t_45": counts,
        }
    )
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: frame)
    response = TestClient(create_app(), raise_server_exceptions=False).get(
        "/api/reach",
        params={"country": "france", "region": "bretagne"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == status
    assert body["median"] == median
    assert body["ranked"] == ([] if median is None else [{"lsoa": "1", "value": 0}])
    assert body["n_areas"] == (None if median is None else 1)
    assert body["note"]
