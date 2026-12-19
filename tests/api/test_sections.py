def test_get_sections_returns_dimension(api_client):
    resp = api_client.get("/api/sections", params={"dimension": "equity"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["dimension"] == "equity"
    assert len(data["sections"]) >= 1
    section = data["sections"][0]
    assert section["section_id"] == "f1_gini"
    assert section["dimension"] == "equity"
    assert "gini" in section["stats"]
    assert section["narrative"].startswith("**")


def test_get_sections_missing_dimension_returns_422(api_client):
    resp = api_client.get("/api/sections")
    assert resp.status_code == 422


def test_get_sections_unknown_dimension_returns_empty(api_client):
    resp = api_client.get("/api/sections", params={"dimension": "nonexistent"})
    assert resp.status_code == 200
    assert resp.json()["sections"] == []


def test_service_sections_serialize_unknown_and_keep_zero():
    import duckdb
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from aequitas.api.deps import country_warehouse
    from aequitas.api.routers import overview, sections

    app = FastAPI()
    app.include_router(sections.router)
    app.include_router(overview.router)
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE TABLE section_results (
                region VARCHAR, urban_rural VARCHAR, section_id VARCHAR,
                stats JSON, chart_data JSON, narrative VARCHAR
            );
            INSERT INTO section_results VALUES
                ('all', 'all', 'b1_frequency', '{"national_avg":NaN}', '{}', ''),
                ('all', 'all', 'b2_operating_hours', '{"n_evening_isolated":0}', '{}', ''),
                ('all', 'all', 'b3_weekend_penalty', '{"n_sunday_desert":null}',
                 '{"series":[{"values":[NaN,0]}]}', '');
        """)
        app.dependency_overrides[country_warehouse] = lambda: db
        with TestClient(app) as client:
            response = client.get("/sections", params={"dimension": "service_quality"})
            headlines = client.get("/overview")
            db.execute("""UPDATE section_results SET stats = '{"national_avg":0}' WHERE section_id = 'b1_frequency'""")
            zero_headlines = client.get("/overview")
    assert response.status_code == 200
    b1, b2, b3 = response.json()["sections"]
    assert b1["stats"]["national_avg"] is None
    assert b2["stats"]["n_evening_isolated"] == 0
    assert b3["stats"]["n_sunday_desert"] is None
    assert b3["chart_data"]["series"][0]["values"] == [None, 0]
    assert headlines.status_code == zero_headlines.status_code == 200
    for result, expected in [(headlines, None), (zero_headlines, 0)]:
        summary = next(row for row in result.json()["dimensions"] if row["id"] == "service_quality")
        assert summary["headline_stat"]["value"] == expected
