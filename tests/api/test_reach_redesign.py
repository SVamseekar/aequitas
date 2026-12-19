"""Reach must keep current-only calculations and origin filters explicit."""

import csv
import hashlib
import io
import json
import os
from pathlib import Path

import duckdb
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from aequitas.api.app import create_app
from aequitas.api.services import reach_query


@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/reach",
        "/api/reach/bands",
        "/api/export/pack.csv",
        "/api/export/pack.html",
        "/api/export/pack.pdf",
        "/api/export/pack.json",
    ],
)
def test_rejects_historical_cache_under_dated_label(
    endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aequitas.warehouse import packs

    monkeypatch.setattr(
        packs, "resolve_pack", lambda *args: {"current": False, "pack_id": "2020-01-01"}
    )
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    response = TestClient(create_app()).get(endpoint, params={"pack": "2020-01-01"})
    assert response.status_code == 400
    assert "current" in response.json()["detail"].lower()


def test_reach_filters_origins_with_official_area_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reach = pd.DataFrame(
        {
            "lsoa": ["a", "b", "c"],
            "region": ["E12000005"] * 3,
            "dest_type": ["jobs"] * 3,
            "t_15": [0, 1, 2],
            "t_30": [0, 5, 50],
            "t_45": [0, 10, 100],
        }
    )
    bands = pd.DataFrame({"lsoa": ["a", "b", "c"], "urban_rural_norm": ["urban", "urban", "rural"]})
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: reach)
    monkeypatch.setattr(reach_query, "load_bands_frame", lambda **kwargs: bands)
    result = reach_query.query_reach("jobs", 45, "E12000005", "urban")
    assert result["n_areas"] == 2
    assert result["median"] == 5  # Zero-count origins stay in the denominator.
    assert sum(row["n"] for row in result["histogram"]) == 2


def test_missing_origin_classification_cannot_return_all_area_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        reach_query,
        "load_reach_frame",
        lambda **kwargs: pd.DataFrame(
            {
                "lsoa": ["a"],
                "region": ["E12000005"],
                "dest_type": ["jobs"],
                "t_15": [1],
                "t_30": [2],
                "t_45": [3],
            }
        ),
    )
    monkeypatch.setattr(reach_query, "load_bands_frame", lambda **kwargs: pd.DataFrame())
    result = reach_query.query_reach("jobs", 45, "all", "rural")
    assert result["available"] is False
    assert result["status"] == "classification_unavailable"
    assert result["median"] is None
    assert "classification" in result["note"].lower()


def test_missing_bands_read_does_not_build_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aequitas.analytics import bands
    from aequitas.core.config import PipelineConfig

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("GET must not generate user-owned band files")

    monkeypatch.setattr(bands, "write_access_bands", forbidden)
    cfg = PipelineConfig(processed_dir=tmp_path, raw_dir=tmp_path / "raw")
    assert reach_query.load_bands_frame(cfg).empty
    assert not list(Path(tmp_path).rglob("*.parquet"))


def test_france_reach_endpoint_rejects_stale_national_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    processed = tmp_path / "processed/france"
    regional = processed / "reach/bretagne/reach_france.parquet"
    regional.parent.mkdir(parents=True)
    frame = pd.DataFrame(
        {
            "iris_code": ["123456789"],
            "lsoa": ["123456789"],
            "region": ["bretagne"],
            "dest_type": ["jobs"],
            "t_15": [1],
            "t_30": [2],
            "t_45": [3],
            "reason": [None],
            "reference_date": ["2026-08-19"],
        }
    )
    frame.attrs["input_fingerprint"] = "old-inputs"
    for path in (regional, processed / "reach_france.parquet", processed / "access_times.parquet"):
        frame.to_parquet(path)
    client = TestClient(create_app())
    url = "/api/reach?country=france"
    valid = client.get(url).json()
    assert valid["median"] == 3
    assert valid["status"] == "available"

    frame.attrs["input_fingerprint"] = "new-inputs"
    frame["t_45"] = 42
    frame.to_parquet(regional)
    response = client.get(url)
    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is False
    assert payload["status"] == "invalid_snapshot"
    assert payload["median"] is None
    assert "fingerprint" in payload["note"]

    second = processed / "reach/normandie/reach_france.parquet"
    second.parent.mkdir()
    frame.attrs["input_fingerprint"] = "old-inputs"
    frame.to_parquet(second)
    mixed = client.get(url).json()
    assert mixed["status"] == "mixed_snapshot"
    assert mixed["median"] is None
    assert mixed["n_areas"] is None
    assert not mixed["ranked"]


@pytest.mark.parametrize("observed", [None, 0])
def test_reach_preserves_stored_routing_reason(
    monkeypatch: pytest.MonkeyPatch, observed: int | None
) -> None:
    frame = pd.DataFrame(
        {
            "lsoa": ["first", "second"],
            "dest_type": ["jobs", "jobs"],
            "t_45": [observed, None],
            "reason": [None, "No stop could be snapped to the routing network."],
        }
    )
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: frame)
    result = reach_query.read_reach("jobs", 45, "all", "all")
    assert result.status == ("missing_data" if observed is None else "partial")
    assert result.median == observed
    assert result.n_areas == (None if observed is None else 1)
    assert "No stop could be snapped to the routing network." in (result.note or "")


def test_region_filter_without_origin_geography_does_not_return_national_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = pd.DataFrame({"lsoa": ["origin"], "dest_type": ["jobs"], "t_45": [0]})
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: frame)
    response = TestClient(create_app()).get(
        "/api/reach",
        params={
            "country": "netherlands",
            "region": "groningen",
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "missing_data"
    assert result["median"] is None
    assert not result["histogram"] and not result["ranked"]
    assert "region" in result["note"].lower()


def test_missing_destination_is_distinct_from_empty_geography(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = pd.DataFrame(
        {"lsoa": ["origin"], "region": ["dublin"], "dest_type": ["gp"], "t_45": [0]}
    )
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: frame)
    bands = pd.DataFrame({"lsoa": ["origin"], "urban_rural": ["urban"]})
    monkeypatch.setattr(reach_query, "load_bands_frame", lambda **kwargs: bands)
    missing = reach_query.read_reach("jobs", 45, "dublin", "all", "ireland")
    empty = reach_query.read_reach("gp", 45, "cork", "all", "ireland")
    empty_area = reach_query.read_reach("gp", 45, "dublin", "rural", "ireland")
    assert (missing.status, empty.status) == ("missing_data", "empty_scope")
    assert (missing.n_areas, empty.n_areas) == (None, 0)
    assert (empty_area.status, empty_area.n_areas) == ("empty_scope", 0)
    assert missing.note and "jobs" in missing.note and "uv run" not in missing.note


def test_all_mode_request_does_not_relabel_stored_travel_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = pd.DataFrame(
        {"lsoa": ["origin"], "region": ["groningen"], "dest_type": ["jobs"], "t_45": [7]}
    )
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: frame)
    response = TestClient(create_app()).get(
        "/api/reach", params={"country": "netherlands", "region": "groningen", "mode": "all"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "mode_unavailable"
    assert body["median"] is None and body["n_areas"] is None
    assert not body["histogram"] and not body["ranked"]


def test_england_band_map_keeps_missing_weights_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = pd.DataFrame(
        {
            "lsoa": ["a", "b"],
            "region": ["North West", "Unknown"],
            "region_code": ["E12000002", "Unknown"],
            "band": [2, 2],
            "population": [None, None],
            "scheme": ["service", "service"],
            "why": ["Stored class", "Stored class"],
            "stop_count": [1, 1],
        }
    )
    monkeypatch.setattr(reach_query, "load_bands_frame", lambda **kwargs: frame)
    payload = reach_query.query_bands("all", "all")
    (region,) = payload["map"]["data"]
    assert region["value"] is None and region["value_reason"]
    assert payload["unmatched_people"] is None and payload["unmatched_note"]
    assert payload["coverage_400m_share"] is None


def test_bands_keep_area_with_stop_share_as_a_separate_measure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = pd.DataFrame(
        {
            "lsoa": ["a", "b"],
            "band": [2, 4],
            "population": [10, 30],
            "stop_count": [1, 0],
        }
    )
    monkeypatch.setattr(reach_query, "load_bands_frame", lambda **kwargs: frame)
    payload = reach_query.query_bands("all", "all")
    assert payload["coverage_400m_share"] is None
    assert payload["population_with_area_stop_share"] == 0.25


@pytest.mark.parametrize(
    "country,region,filename,geography",
    [
        ("ireland", "dublin", "sa_access_bands.parquet", "ireland_county"),
        ("netherlands", "groningen", "buurt_access_bands.parquet", "netherlands_provincie"),
        ("france", "bretagne", "iris_access_bands.parquet", "france_region"),
    ],
)
def test_stored_service_bands_survive_rejected_travel_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    country: str,
    region: str,
    filename: str,
    geography: str,
) -> None:
    if country == "netherlands":
        from aequitas.netherlands import pipeline

        monkeypatch.setattr(pipeline, "check_population_conservation", lambda total: None)
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    path = tmp_path / "processed" / country / filename
    path.parent.mkdir(parents=True)
    pd.DataFrame(
        {
            "lsoa": ["a", "b", "c"],
            "region": [region, region, region],
            "urban_rural": ["urban", "rural", "rural"],
            "population": [20, 30, None],
            "band": [2, 4, 2],
            "imd_decile": [1, None, 8],
            "scheme": ["service", "service", "service"],
        }
    ).to_parquet(path)
    rejected = pd.DataFrame()
    rejected.attrs.update(reach_status="mixed_snapshot", reach_reason="Inputs differ.")
    monkeypatch.setattr(reach_query, "load_reach_frame", lambda **kwargs: rejected)
    client = TestClient(create_app())
    scope = {"country": country, "region": region, "urban_rural": "urban"}
    assert client.get("/api/reach", params=scope).json()["status"] == "mixed_snapshot"
    bands = client.get("/api/reach/bands", params=scope).json()
    assert not bands["empty"] and bands["mode"] == "service"
    assert bands["n_areas"] == 1 and bands["pct_worst_two"] == 100
    assert bands["map"]["geography"] == geography
    assert bands["map"]["data"][0]["area_code"] == region
    rural = client.get("/api/reach/bands", params={**scope, "urban_rural": "rural"}).json()
    assert rural["people"] is None and rural["pct_worst_two"] is None
    assert rural["people_reason"]
    (unlinked,) = [row for row in rural["people_by_band_decile"] if row["imd_decile"] is None]
    assert (unlinked["people"], unlinked["n_areas"]) == (30, 1)
    (missing,) = [row for row in rural["people_by_band_decile"] if row["imd_decile"] == 8]
    assert missing["people"] is None and missing["people_reason"]


def test_dutch_bands_keep_classifications_when_population_fails_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frame = pd.DataFrame(
        {
            "lsoa": ["a"],
            "region": ["groningen"],
            "urban_rural": ["urban"],
            "population": [45_000_000],
            "band": [2],
            "imd_decile": [1],
            "scheme": ["service"],
        }
    )
    monkeypatch.setattr(reach_query, "load_bands_frame", lambda **kwargs: frame)
    payload = reach_query.query_bands("groningen", "all", country="netherlands")
    assert payload["n_areas"] == 1 and payload["band_totals"][0]["band"] == 2
    assert payload["people"] is None and payload["pct_worst_two"] is None
    assert "conservation" in payload["people_reason"]
    assert payload["map"]["data"][0]["value"] is None


@pytest.mark.parametrize(
    "country,warehouse",
    [("england", False), ("england", True), ("ireland", False), ("netherlands", False)],
)
def test_legacy_reach_rejects_mixed_routing_dates_before_filtering(
    api_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    country: str,
    warehouse: bool,
) -> None:
    from aequitas.analytics.reach import checkpoint_reach, reach_output_path
    from aequitas.core.config import PipelineConfig

    config = PipelineConfig(
        processed_dir=tmp_path / "processed",
        warehouse_path=tmp_path / "reach.duckdb",
    )
    monkeypatch.setattr(reach_query, "PipelineConfig", lambda: config)
    path = reach_output_path(config.processed_dir, country=country)
    path.parent.mkdir(parents=True)
    frame = pd.DataFrame(
        {
            "lsoa": ["a", "b"],
            "region": ["region-a", "region-b"],
            "dest_type": ["jobs", "jobs"],
            "t_45": [12, 42],
            "reference_date": ["2026-05-01", "2026-05-02"],
        }
    )

    def write(rows: pd.DataFrame) -> None:
        if warehouse:
            with duckdb.connect(str(config.warehouse_path)) as db:
                db.register("reach_rows", rows)
                db.execute("CREATE OR REPLACE TABLE lsoa_reach AS SELECT * FROM reach_rows")
        else:
            checkpoint_reach(path, rows, region=None)

    write(frame)
    for region in ("all", "region-a"):
        result = api_client.get("/api/reach", params={"country": country, "region": region}).json()
        assert result["status"] == "mixed_snapshot"
        assert result["median"] is None and result["n_areas"] is None
        assert "differing reference_date" in result["note"]
    frame["reference_date"] = "2026-05-01"
    write(frame)
    assert api_client.get("/api/reach", params={"country": country}).json()["median"] == 27
    write(frame.drop(columns="reference_date"))
    result = api_client.get("/api/reach", params={"country": country}).json()
    assert result["status"] == "invalid_snapshot"
    assert result["n_areas"] is None and "reference_date" in result["note"]


@pytest.mark.parametrize("country", ["england", "ireland", "netherlands"])
@pytest.mark.parametrize(
    "row_dates,manifest_rows,old_manifest,has_checksum,expected,reason",
    [
        (None, 2, False, True, "available", None),
        (["2026-05-01", None], 2, False, True, "available", None),
        (["2026-05-02", None], 2, False, True, "mixed_snapshot", "reference_date"),
        (["2026-05-01"] * 2, 1, False, True, "invalid_snapshot", "row count"),
        (["2026-05-01"] * 2, 2, True, True, "invalid_snapshot", "older than"),
        (["2026-05-01"] * 2, 2, False, False, "invalid_snapshot", "SHA-256"),
        (["2026-05-01", "invalid"], 2, False, True, "invalid_snapshot", "reference_date"),
        (["2026-05-01", " "], 2, False, True, "invalid_snapshot", "reference_date"),
    ],
)
def test_legacy_reach_uses_snapshot_wide_routing_date_from_manifest(
    api_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    country: str,
    row_dates: list[str | None] | None,
    manifest_rows: int,
    old_manifest: bool,
    has_checksum: bool,
    expected: str,
    reason: str | None,
) -> None:
    from aequitas.analytics.reach import reach_output_path
    from aequitas.core.config import PipelineConfig

    config = PipelineConfig(processed_dir=tmp_path / "processed")
    monkeypatch.setattr(reach_query, "PipelineConfig", lambda: config)
    path = reach_output_path(config.processed_dir, country=country)
    path.parent.mkdir(parents=True)
    frame = pd.DataFrame({"lsoa": ["a", "b"], "dest_type": ["jobs", "jobs"], "t_45": [12, 42]})
    if row_dates is not None:
        frame["reference_date"] = row_dates
    frame.to_parquet(path)
    manifest = path.parent / "lsoa_access_times.meta.json"
    metadata = {"reference_date": "2026-05-01", "rows": manifest_rows}
    if has_checksum:
        metadata["parquet_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(metadata), encoding="utf-8")
    if old_manifest:
        os.utime(manifest, (1, 1))

    result = api_client.get("/api/reach", params={"country": country}).json()
    assert result["status"] == expected
    if expected == "available":
        assert result["reference_date"] == "2026-05-01"
        assert result["n_areas"] == 2 and result["median"] == 27
    else:
        assert result["n_areas"] is None
        assert reason is not None and reason in result["note"]


@pytest.mark.parametrize("country", ["england", "ireland", "netherlands"])
def test_reach_rejects_restored_parquet_under_newer_manifest(
    api_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, country: str
) -> None:
    from aequitas.analytics.reach import checkpoint_reach, reach_output_path
    from aequitas.core.config import PipelineConfig

    config = PipelineConfig(processed_dir=tmp_path / "processed")
    monkeypatch.setattr(reach_query, "PipelineConfig", lambda: config)
    path = reach_output_path(config.processed_dir, country=country)
    backup = tmp_path / "older.parquet"
    older = pd.DataFrame({"lsoa": ["a", "b"], "dest_type": ["jobs", "jobs"], "t_45": [3, 7]})
    older.to_parquet(backup)
    os.utime(backup, (1, 1))
    checkpoint_reach(path, older.assign(t_45=[12, 42]), region=None)
    manifest = path.parent / "lsoa_access_times.meta.json"
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    metadata["reference_date"] = "2026-05-01"
    manifest.write_text(json.dumps(metadata), encoding="utf-8")

    params = {"country": country}
    valid = api_client.get("/api/reach", params=params).json()
    assert valid["status"] == "available" and valid["median"] == 27
    assert valid["reference_date"] == "2026-05-01"

    os.replace(backup, path)
    response = api_client.get("/api/reach", params=params)
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "invalid_snapshot"
    assert not result["available"]
    assert result["n_areas"] is None and result["median"] is None
    assert "reference_date" not in result
    assert "SHA-256" in result["note"]


@pytest.mark.parametrize("mode,band,share", [("bus", 1, 0), ("all", 5, 1)])
def test_netherlands_bands_preview_and_csv_keep_the_selected_mode(
    api_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    band: int,
    share: int,
) -> None:
    from aequitas.core.config import PipelineConfig

    config = PipelineConfig(processed_dir=tmp_path / "processed")
    monkeypatch.setattr(reach_query, "PipelineConfig", lambda: config)
    folder = config.processed_dir / "netherlands"
    folder.mkdir(parents=True)
    pd.DataFrame(
        {
            "lsoa": ["a"],
            "region": ["groningen"],
            "population": [18_000_000.0],
            "urban_rural": ["urban"],
            "imd_decile": [1],
            "stop_count": [0],
            "band": [1],
            "scheme": ["service"],
        }
    ).to_parquet(folder / "buurt_access_bands.parquet")
    pd.DataFrame(
        {
            "buurt_code": ["a"],
            "region": ["groningen"],
            "population": [18_000_000.0],
            "urban_rural": ["urban"],
            "ses_decile": [1],
            "imd_decile": [1],  # The producer keeps a compatibility alias alongside SES-WOA.
            "stop_count": [2],
            "no_service": [False],
            "evening_isolated": [False],
            "sunday_desert": [False],
            "sqi": [65],
        }
    ).to_parquet(folder / "buurt_table_all.parquet")
    scope = {"country": "netherlands", "region": "groningen", "mode": mode}
    response = api_client.get("/api/reach/bands", params=scope)
    assert response.status_code == 200
    bands = response.json()
    assert bands["population_with_area_stop_share"] == share
    band_deciles = [(row["band"], row["imd_decile"]) for row in bands["people_by_band_decile"]]
    assert band_deciles == [(band, 1)]
    response = api_client.get("/api/export/pack.json", params=scope)
    assert response.status_code == 200
    preview = response.json()
    assert preview["bands"] == bands
    assert preview["reach"]["status"] == ("mode_unavailable" if mode == "all" else "missing_data")
    assert preview["filter"]["mode"] == mode
    params = {**scope, "snapshot_id": preview["snapshot_id"]}
    response = api_client.get("/api/export/pack.csv", params=params)
    assert response.status_code == 200
    table = csv.reader(io.StringIO(response.text))
    next(table)
    rows = {(group, item): value for group, item, value in table}
    assert float(rows["Bands", "Population in areas with a stop (%)"]) == share * 100
    assert any(item == f"Band {band} · decile 1" for _, item in rows)
