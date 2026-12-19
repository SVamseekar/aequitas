import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    "path",
    [
        "/api/export/equity",
        "/api/export/pack.pdf",
        "/api/export/pack.json?studio_job=fixture",
        "/api/export/pack.csv?studio_job=fixture",
        "/api/export/pack.html?studio_job=fixture",
    ],
)
def test_export_without_auth_returns_401(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    """Export must require auth like chat/conversations do."""
    monkeypatch.delenv("DEV_AUTH_BYPASS", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SUPABASE_JWT_SECRET", "test-secret")
    resp = api_client.get(path)
    assert resp.status_code == 401


def test_export_with_dev_bypass_succeeds(api_client: TestClient) -> None:
    """With dev bypass enabled (set in conftest), export still works."""
    resp = api_client.get("/api/export/equity")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"


def test_dimension_pdf_preserves_null_reason_range_partial_and_zero() -> None:
    from aequitas.api.models.sections import SectionEvidence, SectionScope
    from aequitas.api.routers.export import _build_pdf

    converter = shutil.which("pdftotext")
    if converter is None:
        pytest.skip("pdftotext is needed to inspect PDF text")
    section = {
        "section_id": "a4_reach",
        "narrative": "Stored scope.",
        "stats": {"median": None, "observed_zero": 0},
        "fields": {
            "/median": {"state": "null", "value": None, "reason": "Mixed snapshots <2026>."},
            "/observed_zero": {"state": "value", "value": 0},
            "/interval": {"state": "range", "low": 2.5, "high": 5},
            "/cohort": {
                "state": "partial",
                "value": 4,
                "low": None,
                "high": None,
                "reason": "One origin is missing.",
            },
        },
        "reach_status": "mixed_snapshot",
        "dimension": "accessibility",
        "suppressed": False,
        "chart_data": {},
        "chart_fields": {},
        "scheme_screen": None,
        "appraisal": None,
    }
    scope = SectionScope(country="england", region="all", urban_rural="all", mode="bus", pack=None)
    pdf = _build_pdf("accessibility", [SectionEvidence.model_validate(section)], scope)
    result = " ".join(subprocess.check_output([converter, "-", "-"], input=pdf).decode().split())
    assert "Mixed snapshots <2026>." in result
    assert "2.5–5" in result
    assert "One origin is missing." in result
    assert "Observed Zero" in result and " 0 " in result


def test_dimension_pdf_serves_each_country_with_its_chart_field_reasons(
    api_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import duckdb

    from aequitas.api.deps import _state

    converter = shutil.which("pdftotext")
    if converter is None:
        pytest.skip("pdftotext is needed to inspect PDF text")
    for country, key in (
        ("england", "db_path"),
        ("ireland", "ie_db_path"),
        ("netherlands", "nl_db_path"),
        ("france", "fr_db_path"),
    ):
        path = tmp_path / f"{country}.duckdb"
        reason = f"Chart-only missing value for {country}."
        with duckdb.connect(str(path)) as db:
            db.execute("""
                CREATE TABLE section_results (
                    region VARCHAR, urban_rural VARCHAR, section_id VARCHAR,
                    stats JSON, chart_data JSON, narrative VARCHAR
                )
            """)
            db.execute(
                "INSERT INTO section_results VALUES ('all', 'all', 'f1_gini', '{}', ?, '')",
                [json.dumps({"data": [{"coverage": None, "unavailable": {"coverage": reason}}]})],
            )
        monkeypatch.setitem(_state, key, path)
        response = api_client.get("/api/export/equity", params={"country": country})
        assert response.status_code == 200, country
        report = subprocess.check_output([converter, "-", "-"], input=response.content).decode()
        assert reason in " ".join(report.split())
        assert f"Country: {country.title()}" in report
