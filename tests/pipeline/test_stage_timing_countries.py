"""IE / NL / FR packs record per-stage timings (heavy functions mocked)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely import box

from aequitas.core.config import PipelineConfig


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    return PipelineConfig(project_root=tmp_path)


def _stages(tmp_path, country):
    files = list((tmp_path / "logs" / "timings").glob(f"{country}-*.json"))
    assert len(files) == 1
    doc = json.loads(files[0].read_text())
    assert doc["country"] == country
    return [s["stage"] for s in doc["stages"]], doc


def test_ireland_pack_records_stages(cfg, tmp_path, monkeypatch):
    import aequitas.ireland.pipeline as p

    sa = cfg.raw_dir / "ireland" / "sa_2022.geojson"
    sa.parent.mkdir(parents=True)
    sa.write_text("{}")
    gtfs = tmp_path / "gtfs.zip"
    gtfs.write_text("x")
    areas = pd.DataFrame({"sa_code": ["a", "b"], "population": [10, 20]})
    (cfg.processed_dir / "ireland").mkdir(parents=True)

    monkeypatch.setattr(p, "tfi_gtfs_path", lambda raw: gtfs)
    monkeypatch.setattr(p, "load_tfi_stops", lambda g: pd.DataFrame({"stop_id": [1]}))
    monkeypatch.setattr(p, "load_tfi_stop_times_sample", lambda g: pd.DataFrame({"stop_id": [1, 1]}))
    monkeypatch.setattr(p, "_load_sa_geojson", lambda path: areas.copy())
    monkeypatch.setattr(p, "_attach_population", lambda a, saps: a)
    monkeypatch.setattr(p, "build_ireland_areas", lambda **kw: areas.copy())
    monkeypatch.setattr(p, "write_processed", lambda built, processed: None)
    monkeypatch.setattr(p, "build_ireland_warehouse", lambda *a, **kw: tmp_path / "ie.duckdb")
    monkeypatch.setattr("aequitas.ireland.network.load_tfi_network", lambda g: {})
    monkeypatch.setattr("aequitas.ireland.bands.write_ireland_bands", lambda c: None)

    out = p.run_ireland_pack(cfg, skip_download=True)
    assert out == tmp_path / "ie.duckdb"
    names, doc = _stages(tmp_path, "ireland")
    assert names == [
        "load_gtfs",
        "load_stop_times",
        "network",
        "load_geography_population_deprivation",
        "build_areas",
        "write_processed",
        "warehouse",
        "bands",
    ]
    by = {s["stage"]: s for s in doc["stages"]}
    assert by["load_gtfs"]["rows_out"] == 1 and by["build_areas"]["rows_out"] == 2


def test_ireland_download_stage_when_not_skipped(cfg, tmp_path, monkeypatch):
    import aequitas.ireland.pipeline as p

    for name in ("download_tfi_gtfs", "download_pobal_hp", "download_cso_sa_geojson", "download_cso_saps"):
        monkeypatch.setattr(p, name, lambda *a, **k: None)
    monkeypatch.setattr("aequitas.ireland.download.download_ireland_counties", lambda *a, **k: None)
    monkeypatch.setattr(p, "tfi_gtfs_path", lambda raw: None)  # stop right after download
    with pytest.raises(FileNotFoundError):
        p.run_ireland_pack(cfg)
    names, _ = _stages(tmp_path, "ireland")
    assert names == ["download"]


def test_netherlands_pack_records_stages(cfg, tmp_path, monkeypatch):
    import aequitas.netherlands.pipeline as p

    gtfs = tmp_path / "gtfs-nl.zip"
    gtfs.write_text("x")
    n = 5_000
    areas = pd.DataFrame(
        {
            "buurt_code": [f"b{i}" for i in range(n)],
            "region": ["noord-holland", "groningen"] * (n // 2),
            "population": 100.0,
        }
    )
    monkeypatch.setattr(p, "ovapi_gtfs_path", lambda raw: gtfs)
    monkeypatch.setattr(p, "_load_buurt_geometry", lambda wb: areas.copy())
    monkeypatch.setattr(p, "_attach_provincie", lambda a: a)
    monkeypatch.setattr(p, "load_ovapi_stops", lambda g, mode: pd.DataFrame({"s": [1]}))
    monkeypatch.setattr(p, "load_ovapi_stop_times", lambda g, mode: pd.DataFrame({"s": [1, 2]}))
    monkeypatch.setattr(p, "build_nl_areas", lambda **kw: areas.copy())
    monkeypatch.setattr(p, "write_processed", lambda built, d, mode: None)
    monkeypatch.setattr(p, "load_ovapi_network", lambda g, mode: {})
    monkeypatch.setattr(p, "_score_terms", lambda df: {})
    scores = iter([10.0, 50.0])
    monkeypatch.setattr(p, "compute_score", lambda terms: SimpleNamespace(score=next(scores)))
    monkeypatch.setattr(p, "write_download_manifest", lambda raw, payload: None)
    monkeypatch.setattr(p, "build_netherlands_warehouse", lambda *a, **kw: tmp_path / "nl.duckdb")
    monkeypatch.setattr("aequitas.warehouse.packs.ensure_current_registered", lambda *a, **kw: None)

    p.run_netherlands_pack(cfg, skip_download=True)
    names, _ = _stages(tmp_path, "netherlands")
    assert names == [
        "load_geography_population_deprivation",
        "load_gtfs[bus]",
        "build_areas[bus]",
        "write_processed[bus]",
        "network[bus]",
        "load_gtfs[all]",
        "build_areas[all]",
        "write_processed[all]",
        "network[all]",
        "warehouse",
    ]


def test_france_pack_records_stages(cfg, tmp_path, monkeypatch):
    import aequitas.france.pipeline as p

    raw_fr = cfg.raw_dir / "france"
    raw_fr.mkdir(parents=True)
    (raw_fr / p.IRIS_POLYGONS_FILE).touch()
    n = 20_000
    areas = pd.DataFrame({
        "iris_code": [f"{i:09d}" for i in range(n)],
        "com": "75056",
        "fedi_score": np.linspace(0, 1, n),
    })
    polygons = gpd.GeoDataFrame(
        areas[["iris_code", "com"]].head(1),
        geometry=[box(2.3, 48.8, 2.4, 48.9)],
        crs=4326,
    )
    stops = pd.DataFrame({"stop_id": ["s"]})
    service_info = {
        "n_feeds": 1,
        p.NATIONAL_REFERENCE_DATES: {},
        "n_fallback_feeds": 0,
        "n_undated_feeds": 0,
        "feed_selection": {},
    }
    monkeypatch.setattr(p, "_load_iris_geography", lambda _: (polygons, {"sha256": "fixture"}))
    monkeypatch.setattr(p, "_load_demographics", lambda *args: (areas, {"density": pd.DataFrame()}))
    monkeypatch.setattr(p.FrGeography, "from_tables", lambda *args: None)
    monkeypatch.setattr(p, "_service_fingerprint", lambda *args: "fixture")
    monkeypatch.setattr(p, "merge_nap_feeds", lambda *args, **kw: (stops, stops, service_info))
    monkeypatch.setattr(p, "build_fr_areas", lambda **kw: areas.copy())
    monkeypatch.setattr(p, "_save_service", lambda *args: None)
    monkeypatch.setattr(p, "build_network", lambda *args, **kwargs: None)
    monkeypatch.setattr(p, "_attach_environment_sources", lambda *args: None)
    monkeypatch.setattr(p, "build_france_warehouse", lambda areas_by_mode, dest, **kw: dest)

    dest = tmp_path / "fr.duckdb"
    assert p.run_france_pack(cfg, skip_download=True, dest=dest) == dest
    names, doc = _stages(tmp_path, "france")
    assert names == [
        "fr1_demographics",
        "fr2_supply_fingerprint",
        "fr2_service[bus]",
        "fr2_routes[bus]",
        "fr2_service[all]",
        "fr2_routes[all]",
        "fr6_warehouse",
    ]
    assert all(stage["ok"] for stage in doc["stages"])
    assert [stage["stage"] for stage in json.loads(dest.with_name("timings.json").read_text())[
        "stages"
    ]] == names


def test_pipeline_config_redacts_api_key(monkeypatch, tmp_path):
    key = "test-secret-canary"
    monkeypatch.setenv("GEMINI_API_KEY", key)
    config = PipelineConfig(project_root=tmp_path)
    assert config.gemini_api_key.get_secret_value() == key
    rendered = (repr(config), str(config), repr(vars(config)), str(config.gemini_api_key))
    assert not any(key in text for text in rendered)
