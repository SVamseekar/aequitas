"""Sections expose the same evidence contract for every warehouse."""

import json
from collections.abc import Iterator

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
        "car_diversion_share": [0.024, 0.038],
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
