"""Score API serialisation and compare labels stay English."""

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest
from fastapi.testclient import TestClient

from aequitas.analytics.score import compute_score
from aequitas.api.deps import _state


def test_score_payload_schema() -> None:
    payload = compute_score(
        {
            "pop_within_400m": 0.9,
            "evening_served": 0.8,
            "weekday_frequency": 0.6,
            "deprivation_service": 0.7,
        },
        n_areas=100,
        region="E12000005",
        urban_rural="urban",
    ).to_dict()
    assert set(payload) >= {"score", "components", "filter", "n_areas", "dropped", "formula"}
    assert payload["filter"] == {"region": "E12000005", "urban_rural": "urban"}
    assert payload["n_areas"] == 100
    assert isinstance(payload["score"], float)
    assert len(payload["components"]) == 4


def test_score_endpoint_on_client(api_client: TestClient) -> None:
    resp = api_client.get("/api/score?region=all&urban_rural=all")
    assert resp.status_code == 200
    body = resp.json()
    assert "score" in body
    assert "components" in body
    assert "filter" in body
    assert body['coverage_basis'] == 'area_share'
    assert 'rather than population-weighted' in body['coverage_note']
    coverage = next(c for c in body['components'] if c['id'] == 'pop_within_400m')
    assert coverage['label'] == 'Share of LSOAs with a non-zero access score'


@pytest.mark.parametrize(
    ("country", "db_key", "d1", "reason"),
    [
        (
            "ireland",
            "ie_db_path",
            {"unavailable": {"hp_relative": "No Pobal HP score matched this area."}},
            "No Pobal HP score matched this area.",
        ),
        (
            "france",
            "fr_db_path",
            {"unavailable": {"r": "There are too few paired IRIS observations."}},
            "There are too few paired IRIS observations.",
        ),
        (
            "netherlands",
            "nl_db_path",
            {"reason": "CBS SES-WOA is missing for this filter."},
            "CBS SES-WOA is missing for this filter.",
        ),
    ],
)
def test_score_response_reports_deprivation_reason(
    api_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    country: str, db_key: str, d1: dict[str, Any], reason: str,
) -> None:
    db_path = tmp_path / "score.duckdb"
    with duckdb.connect(str(db_path)) as db:
        db.execute("CREATE TABLE section_results (region TEXT, urban_rural TEXT, "
                   "section_id TEXT, stats JSON)")
        db.executemany("INSERT INTO section_results VALUES ('all', 'all', ?, ?)", [
            ("a3_walking_distance", json.dumps({"pct_covered": 70, "n_lsoas": 10})),
            ("d1_coverage_deprivation", json.dumps({"r": None, **d1})),
        ])

    monkeypatch.setitem(_state, db_key, db_path)
    response = api_client.get("/api/score", params={"country": country})
    assert response.status_code == 200
    body = response.json()
    assert body["score"] == 70
    assert "deprivation_service" in body["dropped"]
    assert "Deprivation–service gap" in body["note"]
    assert reason in body["note"]
