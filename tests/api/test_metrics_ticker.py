"""Ticker reads observations for the active slice and preserves missing values."""

import json

import duckdb
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aequitas.analytics.equity import DEPRIVATION_RANK_ORDER
from aequitas.api.deps import country_warehouse
from aequitas.api.routers import metrics, provenance, sections
from aequitas.warehouse.schema import CORE_TABLES


@pytest.mark.parametrize("warehouse_state", ["absent", "missing-table", "empty-filter"])
def test_ticker_missing_data_is_json_null(warehouse_state: str) -> None:
    app = FastAPI()
    app.include_router(metrics.router)
    with duckdb.connect() as db:
        if warehouse_state == "empty-filter":
            db.execute(CORE_TABLES["section_results"])
        app.dependency_overrides[country_warehouse] = lambda: None if warehouse_state == "absent" else db
        with TestClient(app) as client:
            response = client.get("/metrics/ticker?region=missing")
    assert response.status_code == 200
    assert len(response.json()) == 6
    assert all(row["value"] is None for row in response.json())


def test_ticker_reads_current_filter_and_deprivation_labels() -> None:
    metrics_rows = metrics._build_live_ticker({
        "f1_gini": {"gini": 0.4, "palma": 0, "concentration_index": -0.25,
                    "deprivation_rank_order": DEPRIVATION_RANK_ORDER},
        "b1_frequency": {"value": 63.44, "national_avg": 65.42},
        "b2_operating_hours": {"n_evening_isolated": 0, "pct_evening_isolated": 0},
        "b3_weekend_penalty": {"n_sunday_desert": None, "pct_sunday_desert": None},
    })
    by_key = {row["key"]: row for row in metrics_rows}
    assert by_key["gini"]["value"] == "0.4000"
    assert by_key["palma"]["value"] == "0.000×"
    assert by_key["palma"]["sub"] == "service share of the least-deprived 10% / service share of the most-deprived 40%"
    assert by_key["concentration_index"]["value"] == "-0.2500"
    assert by_key["concentration_index"]["sub"] == "concentrated among more deprived people"
    assert by_key["evening_isolated"]["value"] == "0.0%"
    assert by_key["sunday_deserts"]["value"] is None
    assert by_key["mean_sqi"]["value"] == "63.4"


def test_empty_filter_does_not_use_leaked_or_national_sqi() -> None:
    rows = metrics._build_live_ticker({"b1_frequency": {"value": 82.21, "national_avg": 65.42}})
    assert next(row for row in rows if row["key"] == "mean_sqi")["value"] is None


def test_stale_equity_and_bcr_are_unavailable_through_api() -> None:
    app = FastAPI()
    for router in (metrics.router, provenance.router, sections.router):
        app.include_router(router)
    with duckdb.connect() as db:
        db.execute(CORE_TABLES["section_results"])
        db.execute(CORE_TABLES["provenance"])
        db.executemany(
            "INSERT INTO section_results VALUES ('all', 'all', ?, ?, ?, ?)",
            [
                ("f1_gini", '{"gini": 0.4, "palma": 0, "concentration_index": 0.25}',
                 '{"type":"lorenz_curve"}', "Old sign and Palma"),
                ("j2_bcr", '{"bcr": 1.118, "vfm_band": "Low"}', '{"type":"gauge"}', "Old BCR"),
            ],
        )
        db.execute(
            "INSERT INTO provenance VALUES ('palma_ratio', 0, 'legacy mean ratio', '{}', [])"
        )
        app.dependency_overrides[country_warehouse] = lambda: db
        with TestClient(app) as client:
            ticker = {chip["key"]: chip for chip in client.get("/metrics/ticker").json()}
            equity = client.get("/sections?dimension=equity").json()["sections"][0]
            bcr = client.get("/sections?dimension=economic").json()["sections"][0]
            palma = client.get("/provenance/palma")
            assert ticker["concentration_index"]["value"] is None
            assert ticker["palma"]["value"] is None
            assert equity["stats"] == {"gini": 0.4, "palma": None, "concentration_index": None}
            assert equity["chart_data"]["type"] == "lorenz_curve"
            assert not equity["suppressed"]
            assert bcr["stats"]["bcr"] is None
            assert bcr["chart_data"] == {}
            assert "unavailable" in bcr["narrative"]
            assert palma.status_code == 200
            assert palma.json()["value"] is None
            assert palma.json()["formula"] == ticker["palma"]["sub"]

            db.execute(
                "UPDATE section_results SET stats = ? WHERE section_id = 'f1_gini'",
                [json.dumps({"gini": 0.4, "palma": None, "concentration_index": -0.25,
                             "deprivation_rank_order": DEPRIVATION_RANK_ORDER})],
            )
            ticker = {chip["key"]: chip for chip in client.get("/metrics/ticker").json()}
            assert ticker["concentration_index"]["value"] == "-0.2500"
            assert ticker["palma"]["value"] is None
