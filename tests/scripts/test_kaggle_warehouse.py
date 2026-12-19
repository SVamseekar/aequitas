import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from zipfile import ZipFile

import duckdb
import geopandas as gpd
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from shapely import box

from aequitas.france import network, pipeline, reach, schemes
from aequitas.france.constants import (
    IGN_IRIS_ARCHIVE_SHA256,
    IGN_IRIS_ARCHIVE_URL,
    IGN_IRIS_EDITION,
    IRIS_POLYGONS_FILE,
    IRIS_POLYGONS_RECEIPT,
)
from aequitas.france.feed_selection import select_nap_feeds
from scripts.kaggle import build_bundle, rerun
from scripts.kaggle.kernel import run_reach, warehouse_worker


def _pin_polygons(raw: Path) -> None:
    """Bind the fixture polygon bytes to the pinned IGN edition, as download_iris_polygons does."""
    digest = run_reach.sha256(raw / IRIS_POLYGONS_FILE)
    (raw / IRIS_POLYGONS_RECEIPT).write_text(json.dumps({
        "edition": IGN_IRIS_EDITION, "url": IGN_IRIS_ARCHIVE_URL,
        "archive_sha256": IGN_IRIS_ARCHIVE_SHA256, "parquet_sha256": digest,
    }))


@pytest.fixture
def warehouse_data(tmp_path: Path) -> Path:
    raw = tmp_path / "raw/france"
    feeds = raw / "nap_gtfs"
    feeds.mkdir(parents=True)
    for name in (*build_bundle.WAREHOUSE_RAW, "fr1_cog_movements_2026.csv", "cerema_aom_2026.bin"):
        (raw / name).write_text(name)
    _pin_polygons(raw)
    (raw / "france-latest.osm.pbf").touch()
    (raw / "nap_gtfs_manifest.json").write_text(json.dumps({"feeds": [
        {"status": "present", "path": "kept.zip"},
        {"status": "orphan", "path": "orphan.zip"},
    ]}))
    _write_bus_feed(feeds / "kept.zip")
    _write_bus_feed(feeds / "orphan.zip", dates=())
    processed = tmp_path / "processed/france"
    processed.mkdir(parents=True)
    origin = pd.DataFrame({"iris_code": ["123"], "lat": [48.0], "lon": [2.0], "origin_rank": [0]})
    origin.to_parquet(processed / "iris_origins.parquet")
    stale = pd.DataFrame({"route_id": ["stale:route"]})
    for mode in ("bus", "all"):
        origin.to_parquet(processed / f"iris_table_{mode}.parquet")
        network.write_route_tables(
            network.NetworkTables(stale, stale, stale, {}), tmp_path / "processed",
            mode=mode, fingerprint="centroids",
        )
    for region in ("corse", "bretagne"):
        regional = processed / "reach" / region
        regional.mkdir(parents=True)
        (regional / "reach_france.parquet").write_text(region)
    for name in ("reach_france.parquet", "bus_appraisals.yaml"):
        (processed / name).write_text(name)
    _write_scheme_sources(tmp_path)
    _write_snapshot_artifacts(tmp_path)
    return tmp_path


# Inputs of schemes.build beyond the warehouse inputs, by staged name and data path.
SCHEME_SOURCES = {
    "schemes-SOURCES.txt": "raw/france/schemes/SOURCES.txt",
    "schemes-bhns_routes.csv": "raw/france/schemes/bhns_routes.csv",
    "schemes-utpf-SOURCE.json": "raw/france/schemes/utpf/SOURCE.json",
    "schemes-utpf-utpf_2023_networks.csv": "raw/france/schemes/utpf/utpf_2023_networks.csv",
    "schemes-utpf-network_aom.csv": "raw/france/schemes/utpf/network_aom.csv",
    "schemes-aom_reports-report.pdf": "raw/france/schemes/aom_reports/report.pdf",
    "schemes-open-data-tcu-dataenq.csv": "raw/france/schemes/open-data-tcu-dataenq.csv",
    "aom_outturn.csv": "processed/france/aom_outturn.csv",
    "bus_route_scope.csv": "processed/france/bus_route_scope.csv",
    "aom_feed_links.csv": "processed/france/aom_feed_links.csv",
}


def _write_scheme_sources(data: Path) -> None:
    for relative in SCHEME_SOURCES.values():
        path = data / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name)
    (data / "processed/france/aom_outturn.csv").write_text(
        "aom,year,voyages,veh_km,source_file,page\n"
        "200000001,2024,1,1,aom_reports/report.pdf,p. 1\n"
        "200000002,2016,1,1,open-data-tcu-dataenq.csv,row 2\n"
    )


def _write_snapshot_artifacts(data: Path) -> None:
    processed = data / "processed/france"
    areas = pd.read_parquet(processed / "iris_table_bus.parquet")
    service_snapshot = select_nap_feeds(data / "raw/france/nap_gtfs").service_snapshot()
    scores = areas[["iris_code"]].assign(sfca_score_norm=0.5)
    scores.attrs.update(
        demand_sha256=reach._sfca_demand_sha256(areas), service_snapshot=service_snapshot,
    )
    scores.to_parquet(processed / "iris_2sfca.parquet")
    metadata = {
        "appraisal_method_sha256": schemes.appraisal_method_sha256(),
        "service_sha256_by_mode": {
            mode: schemes.scheme_service_sha256(
                pd.read_parquet(processed / f"iris_table_{mode}.parquet"),
            )
            for mode in ("bus", "all")
        },
        "service_snapshot": service_snapshot,
    }
    table = pa.Table.from_pylist([
        *({"record_type": "section", "mode": mode, "section_id": section,
           "region": "all", "urban_rural": "all", "opening_year": 2027}
          for mode in ("bus", "all") for section in schemes.SCHEME_SECTIONS),
        {"record_type": "aom_validation", "mode": "bus", "opening_year": 2027},
    ])
    pq.write_table(
        table.replace_schema_metadata({schemes.SCHEME_METADATA: json.dumps(metadata).encode()}),
        processed / "schemes.parquet",
    )


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_warehouse_bundle_stages_a_stale_scheme_service_pin_for_the_kernel(
    warehouse_data: Path, mode: str, capsys: pytest.CaptureFixture[str],
) -> None:
    # FR-09a: the kernel rebuilds a screen whose only staleness is its service pin.
    processed = warehouse_data / "processed/france"
    service = processed / f"iris_table_{mode}.parquet"
    pd.read_parquet(service).assign(trips_per_capita=0.1).to_parquet(service)
    inputs = build_bundle.warehouse_inputs(warehouse_data)
    assert "schemes.parquet" in inputs
    assert "Stale France scheme service snapshot" in capsys.readouterr().err


def test_warehouse_bundle_rejects_stale_scheme_appraisal_method(warehouse_data: Path) -> None:
    path = warehouse_data / "processed/france/schemes.parquet"
    table = pq.read_table(path)
    schema_metadata = dict(table.schema.metadata or {})
    metadata = json.loads(schema_metadata[schemes.SCHEME_METADATA])
    metadata["appraisal_method_sha256"] = "0" * 64
    schema_metadata[schemes.SCHEME_METADATA] = json.dumps(metadata).encode()
    pq.write_table(table.replace_schema_metadata(schema_metadata), path)

    with pytest.raises(ValueError, match="Stale France scheme appraisal method"):
        build_bundle.build_warehouse_bundle(
            build_bundle.ROOT, warehouse_data, warehouse_data / "stage",
        )


def test_warehouse_bundle_requires_all_mode_sections(warehouse_data: Path) -> None:
    path = warehouse_data / "processed/france/schemes.parquet"
    table = pq.read_table(path, filters=[("mode", "=", "bus")])
    pq.write_table(table, path)
    with pytest.raises(ValueError, match="Incomplete France scheme screens"):
        build_bundle.warehouse_inputs(warehouse_data)


def test_warehouse_bundle_requires_ign_polygons(warehouse_data: Path) -> None:
    polygon = warehouse_data / "raw/france/fr1_iris_polygons_2154.parquet"
    polygon.unlink()
    with pytest.raises(FileNotFoundError, match=polygon.name):
        build_bundle.warehouse_inputs(warehouse_data)


@pytest.mark.parametrize("defect", ["other bytes", "other edition"])
def test_warehouse_bundle_requires_pinned_ign_edition(warehouse_data: Path, defect: str) -> None:
    raw = warehouse_data / "raw/france"
    if defect == "other bytes":
        (raw / IRIS_POLYGONS_FILE).write_text("2026 edition")
    else:
        receipt = json.loads((raw / IRIS_POLYGONS_RECEIPT).read_text())
        (raw / IRIS_POLYGONS_RECEIPT).write_text(json.dumps({**receipt, "edition": "2026-01-01"}))
    with pytest.raises(ValueError, match="pinned"):
        build_bundle.warehouse_inputs(warehouse_data)


@pytest.mark.parametrize("drift", ["population", "service_snapshot"])
def test_warehouse_bundle_rejects_stale_2sfca(warehouse_data: Path, drift: str) -> None:
    processed = warehouse_data / "processed/france"
    path = processed / "iris_2sfca.parquet"
    assert build_bundle.warehouse_inputs(warehouse_data)[path.name] == path
    scores = pd.read_parquet(path)
    if drift == "population":
        areas = pd.read_parquet(processed / "iris_table_bus.parquet").assign(population=100)
        scores.attrs["demand_sha256"] = reach._sfca_demand_sha256(areas)
    else:
        scores.attrs["service_snapshot"]["weekday"] = "2026-12-01"
    scores.to_parquet(path)
    with pytest.raises(ValueError, match="Stale France 2SFCA snapshot"):
        build_bundle.warehouse_inputs(warehouse_data)


def test_warehouse_bundle_checks_2sfca_against_processed_origins(warehouse_data: Path) -> None:
    processed = warehouse_data / "processed/france"
    origins = processed / "iris_origins.parquet"
    pd.read_parquet(origins).assign(lon=2.1).to_parquet(origins)
    path = processed / "iris_2sfca.parquet"
    scores = pd.read_parquet(path)
    areas = pd.read_parquet(processed / "iris_table_bus.parquet").assign(lon=2.1)
    scores.attrs["demand_sha256"] = reach._sfca_demand_sha256(areas)
    scores.to_parquet(path)
    assert build_bundle.warehouse_inputs(warehouse_data)[path.name] == path


def test_warehouse_bundle_resolves_verified_reuse_and_excludes_unrelated_files(
    warehouse_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = warehouse_data / "raw/france"
    processed = warehouse_data / "processed/france"
    digest = run_reach.sha256(raw / "nap_gtfs/kept.zip")
    iris_digest = run_reach.sha256(processed / "iris_origins.parquet")
    real_run = subprocess.run

    def mock_cli(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        if command[0] != "kaggle":
            return real_run(command, **kwargs)
        assert command[:2] == ["kaggle", "datasets"]
        ref = command[3]
        if command[2] == "files":
            output = {
                "me/input": f"name,sha256\niris_origins.parquet,{iris_digest}\nMANIFEST.sha256,\n",
                "me/input-p02": "name,sha256\nkept.zip.bin,\niris_2sfca.parquet,\n",
            }[ref]
        else:
            assert command[2] == "download"
            assert command[4:6] == ["-f", "MANIFEST.sha256"]
            Path(command[7], "MANIFEST.sha256").write_text(
                f"{digest}  part-02/kept.zip.bin\n"
                f"{run_reach.sha256(processed / 'iris_2sfca.parquet')}  shared/iris_2sfca.parquet\n"
            )
            output = ""
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(rerun.subprocess, "run", mock_cli)
    monkeypatch.setenv("KAGGLE_OWNER", "me")
    assert rerun.warehouse_sources(True, ["someone/extra"])[0] == "me/fr-reach-input"
    assert rerun.warehouse_sources(True, ["someone/extra"])[-1] == "someone/extra"

    mounts = warehouse_data / "mounts"
    stage = mounts / "fresh"
    build_bundle.build_warehouse_bundle(
        build_bundle.ROOT, warehouse_data, stage, datasets=["me/input", "me/input-p02"],
    )
    entries = run_reach.manifest_entries(stage / run_reach.MANIFEST, spec=run_reach.WAREHOUSE_FILE)
    assert entries["kept.zip.bin"] == ("shared/kept.zip.bin", digest)
    assert entries["iris_origins.parquet"] == ("shared/iris_origins.parquet", iris_digest)
    assert entries["iris_2sfca.parquet"][0] == "iris_2sfca.parquet"
    assert "orphan.zip.bin" not in entries and "france-latest.osm.pbf" not in entries
    assert "iris_table.parquet" not in entries
    polygon = Path("raw/france/fr1_iris_polygons_2154.parquet")
    assert entries[polygon.name] == (polygon.name, run_reach.sha256(warehouse_data / polygon))
    assert not any(name.startswith("route_") for name in entries)
    assert (stage / "bus_appraisals.yaml").resolve() == processed / "bus_appraisals.yaml"
    assert (stage / "bus_appraisals.yaml").is_symlink()

    p2 = mounts / "input-p02"
    p2.mkdir()
    (p2 / "kept.zip.bin").symlink_to(raw / "nap_gtfs/kept.zip")
    original = mounts / "input"
    original.mkdir()
    (original / "iris_origins.parquet").symlink_to(processed / "iris_origins.parquet")
    wrong = mounts / "aaa"
    wrong.mkdir()
    (wrong / "kept.zip.bin").write_text("older bytes")
    bundle_pin = run_reach.sha256(stage / run_reach.MANIFEST)
    assert run_reach.find_bundle(mounts, bundle_pin, spec=run_reach.WAREHOUSE_FILE) == stage
    code, revision, links = run_reach.verify_warehouse(stage, mounts)
    assert code == stage / run_reach.CODE
    assert revision == subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    assert links[Path("raw/france/nap_gtfs/kept.zip")] == p2 / "kept.zip.bin"
    assert links[polygon].resolve() == warehouse_data / polygon
    assert links[Path("processed/france/reach/corse/reach_france.parquet")].read_text() == "corse"
    assert (
        links[Path("processed/france/schemes.parquet")].resolve() == processed / "schemes.parquet"
    )
    (p2 / "kept.zip.bin").unlink()
    with pytest.raises(ValueError, match="Checksum mismatch: shared/kept.zip.bin"):
        run_reach.verify_warehouse(stage, mounts)


def test_warehouse_requires_schemes_unless_cli_explicitly_allows_missing(
    warehouse_data: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    (warehouse_data / "processed/france/schemes.parquet").unlink()
    stage = warehouse_data / "stage"
    args = ["build_bundle", "--warehouse", "--out", str(stage), "--manifest-only"]
    monkeypatch.setattr(build_bundle, "data_dir", lambda: warehouse_data)
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit, match="1"):
        build_bundle.main()
    assert "schemes.parquet" in capsys.readouterr().err
    assert not stage.exists()
    monkeypatch.setattr(sys, "argv", [*args, "--allow-missing-schemes"])
    build_bundle.main()
    assert "scheme screen not built" in capsys.readouterr().err
    spec = json.loads((stage / run_reach.WAREHOUSE_FILE).read_text())
    assert spec["scheme_screen_unavailable_reason"] == "scheme screen not built"
    assert "schemes.parquet" not in spec["inputs"]


def test_warehouse_plan_rebuilds_stale_schemes_in_kernel_from_staged_inputs(
    warehouse_data: Path,
) -> None:
    stage = warehouse_data / "stage"
    build_bundle.build_warehouse_bundle(build_bundle.ROOT, warehouse_data, stage)
    spec = json.loads((stage / run_reach.WAREHOUSE_FILE).read_text())
    plan = spec["scheme_rebuild"]
    assert plan["when"] == "stale scheme service snapshot"
    assert plan["opening_year"] == 2027
    assert set(plan["inputs"]) == set(SCHEME_SOURCES)
    for name, relative in SCHEME_SOURCES.items():
        assert spec["inputs"][name]["path"] == relative
    _, _, links = run_reach.verify_warehouse(stage, stage.parent)
    for relative in SCHEME_SOURCES.values():
        assert links[Path(relative)].resolve() == warehouse_data / relative


def test_warehouse_plan_stages_cerema_ods_beside_its_archive(warehouse_data: Path) -> None:
    ods = warehouse_data / "raw/france/cerema_aom_2026/base-rt-2026.ods"
    ods.parent.mkdir()
    ods.write_text("ods")
    inputs = build_bundle.warehouse_inputs(warehouse_data)
    assert inputs["cerema_aom_2026.bin"] == warehouse_data / "raw/france/cerema_aom_2026.bin"
    assert inputs["base-rt-2026.ods"] == ods


@pytest.mark.parametrize("relative", [
    "raw/france/schemes/bhns_routes.csv",
    "raw/france/schemes/utpf/network_aom.csv",
    "raw/france/schemes/aom_reports/report.pdf",
    "processed/france/aom_feed_links.csv",
])
def test_warehouse_plan_requires_scheme_rebuild_inputs(warehouse_data: Path, relative: str) -> None:
    (warehouse_data / relative).unlink()
    with pytest.raises(FileNotFoundError, match=Path(relative).name):
        build_bundle.warehouse_inputs(warehouse_data)


def test_warehouse_plan_requires_one_scheme_opening_year(warehouse_data: Path) -> None:
    path = warehouse_data / "processed/france/schemes.parquet"
    table = pq.read_table(path)
    years = pa.array([2027] * (len(table) - 1) + [2030], pa.int64())
    table = table.set_column(table.schema.get_field_index("opening_year"), "opening_year", years)
    pq.write_table(table, path)
    with pytest.raises(ValueError, match="one opening year"):
        build_bundle.warehouse_inputs(warehouse_data)


def _rebuild_case(data: Path) -> tuple[pipeline.PipelineConfig, dict, dict, object]:
    """New in-kernel service (weekday trips changed) against the staged schemes pins."""
    processed = data / "processed/france"
    areas_by_mode = {
        mode: pd.read_parquet(processed / f"iris_table_{mode}.parquet").assign(
            weekday_trips=5.0, population=100, fedi_decile=1, region="corse", name="IRIS",
        )
        for mode in ("bus", "all")
    }
    stale = pd.DataFrame({"route_id": ["kept:R"]})
    networks = {mode: network.NetworkTables(stale, stale, stale, {}) for mode in areas_by_mode}
    cfg = pipeline.PipelineConfig(raw_dir=data / "raw", processed_dir=data / "processed")
    return cfg, areas_by_mode, networks, select_nap_feeds(data / "raw/france/nap_gtfs")


def _guarded_load(directory: Path, *, areas_by_mode: dict, selection: object) -> dict:
    schemes.verify_scheme_snapshot(
        directory / "france/schemes.parquet", areas_by_mode=areas_by_mode, selection=selection,
    )
    return {"screens": "checked"}


def test_pipeline_rebuilds_stale_schemes_from_new_service_then_rechecks(
    warehouse_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    processed = warehouse_data / "processed/france"
    # Kaggle mounts are read-only: the staged tables are symlinks to files nobody may change.
    mount = warehouse_data / "mount"
    mount.mkdir()
    for name in ("iris_table_bus.parquet", "iris_table_all.parquet", "schemes.parquet"):
        (processed / name).replace(mount / name)
        (processed / name).symlink_to(mount / name)
    originals = {name: run_reach.sha256(mount / name) for name in os.listdir(mount)}
    cfg, areas_by_mode, networks, selection = _rebuild_case(warehouse_data)
    calls = []

    def fake_build(raw: Path, processed_dir: Path, output: Path, *, year: int, scratch: Path,
                   selection: object = None) -> None:
        calls.append(year)
        assert (raw, processed_dir, output) == (
            warehouse_data / "raw/france", processed, processed / "schemes.parquet",
        )
        assert selection is None and scratch.is_dir()
        for mode, areas in areas_by_mode.items():
            written = pd.read_parquet(processed / f"iris_table_{mode}.parquet")
            assert written["weekday_trips"].tolist() == areas["weekday_trips"].tolist()
            tables = network.read_route_tables(processed.parent, mode, "route-key")
            assert tables is not None and tables.route_geometries["route_id"].tolist() == ["kept:R"]
            assert areas.attrs["route_fallback"] == {"fingerprint": "route-key", "inputs": {"x": 1}}
        assert not output.exists() and not output.is_symlink()  # read-only link removed first
        _write_snapshot_artifacts(warehouse_data)

    monkeypatch.setattr(pipeline, "load_france_scheme_data", _guarded_load)
    monkeypatch.setattr(pipeline, "build_schemes", fake_build)
    kwargs = dict(route_fingerprint="route-key", fallback_inputs={"x": 1}, persisted=False)
    with pytest.raises(ValueError, match="Stale France scheme service snapshot"):
        pipeline._load_scheme_data(
            cfg, areas_by_mode, networks, selection, rebuild_year=None, **kwargs,
        )
    assert calls == []
    result = pipeline._load_scheme_data(
        cfg, areas_by_mode, networks, selection, rebuild_year=2027, **kwargs,
    )
    assert result == {"screens": "checked"} and calls == [2027]
    assert originals == {name: run_reach.sha256(mount / name) for name in originals}
    assert not (processed / "schemes.parquet").is_symlink()


def test_pipeline_keeps_scheme_guard_when_the_rebuild_misses_the_service(
    warehouse_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, areas_by_mode, networks, selection = _rebuild_case(warehouse_data)
    monkeypatch.setattr(pipeline, "load_france_scheme_data", _guarded_load)
    monkeypatch.setattr(pipeline, "build_schemes", lambda *_, **__: None)
    with pytest.raises(ValueError, match="Stale France scheme service snapshot"):
        pipeline._load_scheme_data(
            cfg, areas_by_mode, networks, selection, rebuild_year=2027,
            route_fingerprint="route-key", fallback_inputs={}, persisted=True,
        )


def test_pipeline_rebuilds_schemes_only_for_a_stale_service(
    warehouse_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = warehouse_data / "processed/france/schemes.parquet"
    table = pq.read_table(path)
    schema_metadata = dict(table.schema.metadata or {})
    metadata = json.loads(schema_metadata[schemes.SCHEME_METADATA])
    metadata["appraisal_method_sha256"] = "0" * 64
    schema_metadata[schemes.SCHEME_METADATA] = json.dumps(metadata).encode()
    pq.write_table(table.replace_schema_metadata(schema_metadata), path)
    cfg, areas_by_mode, networks, selection = _rebuild_case(warehouse_data)

    def never(*_: object, **__: object) -> None:
        raise AssertionError("schemes rebuilt for a stale appraisal method")

    monkeypatch.setattr(pipeline, "build_schemes", never)
    with pytest.raises(ValueError, match="Stale France scheme appraisal method"):
        pipeline._load_scheme_data(
            cfg, areas_by_mode, networks, selection, rebuild_year=2027,
            route_fingerprint="route-key", fallback_inputs={}, persisted=True,
        )


def _write_bus_feed(
    path: Path, *, dates: tuple[str, ...] = ("20261202",), arrival: str = "08:10:00",
) -> None:
    with ZipFile(path, "w") as feed:
        feed.writestr(
            "agency.txt",
            "agency_name,agency_url,agency_timezone\nTest,https://example.test,Europe/Paris\n",
        )
        feed.writestr("routes.txt", "route_id,route_type\nR,3\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nR,SV,T\n")
        feed.writestr(
            "stops.txt", "stop_id,stop_name,stop_lat,stop_lon\nS1,One,48,2\nS2,Two,48.01,2\n",
        )
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,arrival_time,departure_time\n"
            f"T,1,S1,08:00:00,08:00:00\nT,2,S2,{arrival},{arrival}\n",
        )
        if dates:
            feed.writestr(
                "calendar_dates.txt", "service_id,date,exception_type\n"
                + "".join(f"SV,{day},1\n" for day in dates),
            )


def _warehouse_mount(data: Path) -> tuple[Path, str]:
    stage = data / "mounts/bundle"
    build_bundle.build_warehouse_bundle(build_bundle.ROOT, data, stage)
    _, revision, links = run_reach.verify_warehouse(stage, stage.parent)
    worker_data = data / "worker"
    for relative, source in links.items():
        target = worker_data / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source)
    return worker_data, revision


def test_warehouse_worker_selects_catalogue_feeds_like_local(warehouse_data: Path) -> None:
    raw = warehouse_data / "raw/france"
    feeds = raw / "nap_gtfs"
    _write_bus_feed(feeds / "orphan.zip", arrival="08:15:00")
    (raw / "nap_gtfs_catalog.json").write_text(json.dumps([
        {"resource_id": "kept", "is_available": True},
        {"resource_id": "orphan", "is_available": True},
    ]))
    local = select_nap_feeds(feeds)
    assert [path.name for path in local.paths] == ["kept.zip", "orphan.zip"]
    _write_snapshot_artifacts(warehouse_data)
    worker_data, _ = _warehouse_mount(warehouse_data)
    worker = select_nap_feeds(worker_data / "raw/france/nap_gtfs")
    assert [path.name for path in worker.paths] == [path.name for path in local.paths]
    assert worker.weekday == local.weekday


def test_warehouse_worker_keeps_weekday_votes_from_rejected_feeds(warehouse_data: Path) -> None:
    raw = warehouse_data / "raw/france"
    feeds = raw / "nap_gtfs"
    (raw / "nap_gtfs_catalog.json").write_text("[]")
    _write_bus_feed(feeds / "kept.zip", dates=("20261201", "20261202"))
    _write_bus_feed(feeds / "orphan.zip", arrival="08:15:00")
    local = select_nap_feeds(feeds)
    assert [path.name for path in local.paths] == ["kept.zip"]
    assert local.weekday == "2026-12-02"
    _write_snapshot_artifacts(warehouse_data)
    worker_data, _ = _warehouse_mount(warehouse_data)
    worker = select_nap_feeds(worker_data / "raw/france/nap_gtfs")
    assert [path.name for path in worker.paths] == ["kept.zip"]
    assert worker.weekday == local.weekday


def test_warehouse_fresh_worker_passes_iris_guard_with_processed_cache_hit(
    warehouse_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = warehouse_data / "raw/france"
    (raw / "cerema_aom_2026.bin").unlink()
    # The first GTFS stop is inside; the second is nearby but outside.
    gpd.GeoDataFrame(
        {"code_iris": ["750560001"], "code_insee": ["75056"]},
        geometry=[box(1.995, 47.995, 2.005, 48.005)], crs=4326,
    ).to_crs(2154).to_parquet(raw / "fr1_iris_polygons_2154.parquet")
    _pin_polygons(raw)
    (raw / "fr1_cog_2025.csv").write_text("TYPECOM,COM,COMPARENT,REG\nCOM,75056,,11\n")
    processed = warehouse_data / "processed/france"
    base = pd.DataFrame({
        "iris_code": [f"75056{i:04d}" for i in range(20_000)],
        "com": "75056", "region": "ile-de-france", "lat": 48.0, "lon": 2.0,
        "population": 100, "fedi_score": 1.0, "density_level": 1.0,
    })
    coords = base[["iris_code", "lat", "lon"]]
    coords.assign(origin_rank=0).to_parquet(processed / "iris_origins.parquet")
    coords.attrs["fr6_service_inputs"] = {"n_feeds": 1}
    for mode in ("bus", "all"):
        coords.to_parquet(processed / f"iris_table_{mode}.parquet")

    _write_snapshot_artifacts(warehouse_data)
    worker_data, revision = _warehouse_mount(warehouse_data)
    assert not (worker_data / "processed/france/nap_cache").exists()
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(worker_data))
    density = base[["com", "density_level"]].drop_duplicates()
    monkeypatch.setattr(pipeline, "_load_demographics", lambda *_: (base, {"density": density}))
    monkeypatch.setattr(pipeline, "_load_access", lambda *_: (pd.DataFrame(), pd.DataFrame(), {}))
    monkeypatch.setattr(pipeline, "load_france_scheme_data", lambda *_, **__: {})

    def write_warehouse(
        areas_by_mode: dict[str, pd.DataFrame], dest: Path, *,
        stops_by_mode: dict[str, pd.DataFrame], extras_by_mode: dict[str, dict], **_: object,
    ) -> Path:
        assert set(areas_by_mode) == {"bus", "all"}
        assert len(areas_by_mode["bus"]) == 20_000
        assert len(stops_by_mode["bus"]) == 2
        for mode in ("bus", "all"):
            tables = extras_by_mode[mode]["network"]
            assert tables.route_geometries["route_id"].tolist() == ["kept:R"]
            assert tables.route_geometries["n_placed"].tolist() == [1]
            assert tables.route_geometries["primary_region_slug"].tolist() == ["ile-de-france"]
            assert tables.route_trip_frequency["route_id"].tolist() == ["kept:R"]
            assert tables.route_urban_rural["route_id"].tolist() == ["kept:R"]
        with duckdb.connect(str(dest)) as db:
            db.execute("CREATE TABLE iris_access_bands AS SELECT 'bus' AS mode, 'IRIS' AS lsoa")
        return dest

    monkeypatch.setattr(pipeline, "build_france_warehouse", write_warehouse)
    out = warehouse_data / "out"
    out.mkdir()
    warehouse_worker.build_warehouse(out, revision)
    assert (out / run_reach.WAREHOUSE_NAME).is_file()


def test_warehouse_inputs_include_pm25_merger_weights(warehouse_data: Path) -> None:
    weights = {
        name: warehouse_data / "raw/france" / name
        for name in ("grille_densite_7_niveaux_2024.xlsx", "fr1_commune_areas_2024.csv")
    }
    for path in weights.values():
        path.write_text(path.name)
    receipt = warehouse_data / "raw/france/commune_areas/latest.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({
        "csv_sha256": run_reach.sha256(weights["fr1_commune_areas_2024.csv"]),
    }))

    inputs = build_bundle.warehouse_inputs(warehouse_data)
    assert {name: inputs.get(name) for name in weights} == weights
    worker_data, _ = _warehouse_mount(warehouse_data)
    worker_receipt = worker_data / "raw/france/commune_areas/latest.json"
    assert worker_receipt.read_bytes() == receipt.read_bytes()


@pytest.mark.parametrize("missing", [
    "grille_densite_7_niveaux_2024.xlsx", "fr1_commune_areas_2024.csv",
])
def test_warehouse_merger_weights_are_optional(warehouse_data: Path, missing: str) -> None:
    weights = {"grille_densite_7_niveaux_2024.xlsx", "fr1_commune_areas_2024.csv"}
    for name in weights - {missing}:
        (warehouse_data / "raw/france" / name).touch()
    (warehouse_data / "raw/france" / missing).unlink(missing_ok=True)
    assert build_bundle.warehouse_inputs(warehouse_data).keys() & weights == weights - {missing}


def test_warehouse_push_uses_private_pinned_kernel_and_waits_for_all_shards(
    warehouse_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(build_bundle, "MAX_DATASET_FILES", 20)
    stage = warehouse_data / "stage"
    build_bundle.build_warehouse_bundle(build_bundle.ROOT, warehouse_data, stage)
    digest = run_reach.sha256(stage / run_reach.MANIFEST)
    run_log = warehouse_data / "calls"
    cli = warehouse_data / "kaggle"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "with Path(os.environ['MOCK_KAGGLE_LOG']).open('a') as stream:\n"
        "    stream.write(json.dumps(args[:2]) + '\\n')\n"
        "if args[:2] == ['datasets', 'create']:\n"
        "    folder = Path(args[3])\n"
        "    assert json.loads((folder / 'dataset-metadata.json').read_text())['title']"
        ".startswith('France warehouse')\n"
        "elif args[:2] == ['datasets', 'status']:\n"
        "    print(json.dumps({'status': 'ready', 'current_version_number': 1}))\n"
        "elif args[:2] == ['kernels', 'push']:\n"
        "    folder = Path(args[3])\n"
        "    metadata = json.loads((folder / 'kernel-metadata.json').read_text())\n"
        "    assert metadata['id'] == 'me/fr-warehouse-run' and metadata['is_private']\n"
        "    assert metadata['dataset_sources'] == "
        "['me/fr-warehouse-data', 'me/fr-warehouse-data-p02']\n"
        "    script = (folder / metadata['code_file']).read_text()\n"
        "    assert 'WAREHOUSE_MODE = True' in script\n"
        f"    assert {digest!r} in script\n"
        "    runner = {'__name__': 'prepared_kernel'}\n"
        "    exec(compile(script, metadata['code_file'], 'exec'), runner)\n"
        "    compile(runner['WAREHOUSE_WORKER'], 'warehouse_worker.py', 'exec')\n"
        "    print('Kernel version 1 successfully pushed')\n"
        "else:\n"
        "    raise AssertionError(args)\n"
    )
    cli.chmod(0o755)
    env = dict(
        os.environ, PATH=f"{warehouse_data}:{os.environ['PATH']}", MOCK_KAGGLE_LOG=str(run_log),
    )
    subprocess.run(
        ["bash", "scripts/kaggle/push.sh", "warehouse", str(stage),
         "me/fr-warehouse-data", "me/fr-warehouse-run"],
        cwd=build_bundle.ROOT, env=env, check=True, capture_output=True, text=True, timeout=30,
    )
    assert [json.loads(line) for line in run_log.read_text().splitlines()] == [
        ["datasets", "create"], ["datasets", "status"],
        ["datasets", "create"], ["datasets", "status"], ["kernels", "push"],
    ]
    (warehouse_data / "raw/france/nap_gtfs/kept.zip").write_text("modified after staging")
    changed = subprocess.run(
        ["bash", "scripts/kaggle/push.sh", "warehouse", str(stage),
         "me/fr-warehouse-data", "me/fr-warehouse-run"],
        cwd=build_bundle.ROOT, env=env, capture_output=True, text=True, timeout=30,
    )
    assert changed.returncode and "Staged file changed" in changed.stderr
    assert len(run_log.read_text().splitlines()) == 5


def test_warehouse_worker_instrumentation_targets_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aequitas.france import pipeline

    class PackReached(Exception):
        pass

    def stop_before_build(*args: object, **kwargs: object) -> None:
        raise PackReached

    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "run_france_pack", stop_before_build)
    # The worker resolves every instrumentation target before calling the pack.
    with pytest.raises(PackReached):
        warehouse_worker.build_warehouse(tmp_path, "test-revision")


@pytest.mark.parametrize("rebuilt", [False, True])
def test_warehouse_worker_exports_pipeline_stages_and_bands(
    warehouse_data: Path, rebuilt: bool,
) -> None:
    mounts = warehouse_data / "mounts"
    stage = mounts / "bundle"
    build_bundle.build_warehouse_bundle(build_bundle.ROOT, warehouse_data, stage)
    prepared = warehouse_data / "prepared"
    rerun.prepare_warehouse(stage, "me/fixture-data", "me/fixture-run", prepared)
    namespace = {"__name__": "prepared_kernel"}
    exec((prepared / "run_warehouse.py").read_text(), namespace)

    def fixture_runtime(
        work: Path, code: Path, env: dict[str, str], *, warehouse: bool,
    ) -> tuple[Path, Path]:
        assert warehouse
        project = work / "repo"
        with tarfile.open(code) as source:
            source.extractall(project, filter="data")
        (project / "fixture_section.py").write_text(
            "def precompute(areas, extras):\n    return len(areas)\n"
        )
        return project, Path(sys.executable)

    fixture = """
import duckdb
from multiprocessing import get_context
from aequitas.france import pipeline, warehouse
from fixture_section import precompute

def fixture_build(cfg, *, skip_download, dest, scheme_opening_year):
    assert skip_download and (cfg.raw_dir / "france/nap_gtfs/kept.zip").is_symlink()
    assert scheme_opening_year == 2027
    if REBUILT:
        for name in ("schemes.parquet", "iris_table_bus.parquet", "iris_table_all.parquet",
                     "route_tables_bus.key.json"):
            path = cfg.processed_dir / "france" / name
            path.unlink(missing_ok=True)
            path.write_text("rebuilt " + name)
    pipeline._load_access(cfg.processed_dir / "absent")
    pipeline.load_france_scheme_data(cfg.processed_dir / "absent")
    with warehouse.ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        assert pool.submit(precompute, ["IRIS"], {"mode": "bus"}).result() == 1
    with duckdb.connect(str(dest)) as conn:
        conn.execute("CREATE TABLE iris_access_bands AS SELECT 'bus' AS mode, 'IRIS' AS lsoa")
    return dest

pipeline.run_france_pack = fixture_build
"""
    worker = namespace["WAREHOUSE_WORKER"].replace(
        'if __name__ == "__main__":',
        f"REBUILT = {rebuilt}\n" + fixture + '\nif __name__ == "__main__":',
    )
    out = warehouse_data / "out"
    out.mkdir()
    namespace.update(INPUT=mounts, WORKING=warehouse_data, WAREHOUSE_WORKER=worker,
                     install_runtime=fixture_runtime)
    namespace["run_warehouse"](out, time.monotonic() + 30)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    timings = json.loads((out / "timings.json").read_text())
    assert timings["git"] == {"rev": revision, "dirty": False}
    assert [stage["stage"] for stage in timings["stages"]] == [
        "fr3_access", "fr6_appraisals", "fr6_sections[bus]", "france_pack", "france_bands_export",
    ]
    assert (out / run_reach.WAREHOUSE_NAME).stat().st_size > 0
    bands = pd.read_parquet(out / "iris_access_bands.parquet")
    assert bands.to_dict("records") == [{"lsoa": "IRIS"}]
    # Rebuilt scheme inputs come back for the Mac to install; staged copies never do.
    exported = out / run_reach.REBUILT_DIR
    if rebuilt:
        assert {path.name: path.read_text() for path in exported.iterdir()} == {
            name: "rebuilt " + name
            for name in ("schemes.parquet", "iris_table_bus.parquet", "iris_table_all.parquet",
                         "route_tables_bus.key.json")
        }
    else:
        assert not exported.exists()


def test_warehouse_bundle_rejects_all_mode_missing_bus_departures(warehouse_data: Path) -> None:
    processed = warehouse_data / "processed/france"
    for mode, departures in (("bus", 18), ("all", 17)):
        path = processed / f"iris_table_{mode}.parquet"
        areas = pd.read_parquet(path).assign(iris_code="120260000", weekday_trips=departures)
        areas.to_parquet(path)
    _write_snapshot_artifacts(warehouse_data)
    with pytest.raises(ValueError, match="120260000"):
        build_bundle.warehouse_inputs(warehouse_data)
