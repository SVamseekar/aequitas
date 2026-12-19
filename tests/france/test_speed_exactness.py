"""Exactness checks for France warehouse build shortcuts and concurrency."""

import fcntl
import json
import os
import platform
import shutil
import sys
import time
from collections.abc import Callable
from concurrent.futures import Future, ProcessPoolExecutor
from hashlib import sha256
from pathlib import Path
from subprocess import run
from sys import executable
from zipfile import ZipFile

import duckdb
import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from conftest import mock_pack_demographics
from shapely import box
from sklearn.ensemble import RandomForestRegressor

from aequitas.analytics import coverage_model, ml_anomaly, ml_prediction
from aequitas.api.services.warehouse import query_provenance
from aequitas.core.config import PipelineConfig
from aequitas.france import network, pipeline, process, warehouse
from aequitas.france.constants import (
    COG_GEOGRAPHY_YEAR,
    IGN_IRIS_ARCHIVE_SHA256,
    IGN_IRIS_ARCHIVE_URL,
    IGN_IRIS_EDITION,
    IRIS_POLYGONS_FILE,
    IRIS_POLYGONS_RECEIPT,
)


def _feed(path: Path, *, weekend: int, route_type: int = 3) -> Path:
    with ZipFile(path, "w") as feed:
        feed.writestr("routes.txt", f"route_id,route_type\nR,{route_type}\n")
        feed.writestr("trips.txt", "route_id,service_id,trip_id\nR,SV,T\n")
        feed.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nS1,48.8,2.3\nS2,48.81,2.31\n")
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\nT,1,S1,08:00:00\nT,2,S2,08:10:00\n",
        )
        feed.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            f"SV,1,1,1,1,1,{weekend},{weekend},20261101,20261231\n",
        )
    return path


def _rewrite_feed(path: Path) -> None:
    before = path.stat()
    _feed(path, weekend=1)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    assert path.stat().st_mtime_ns == before.st_mtime_ns


def test_feed_caches_follow_content_instead_of_mtime(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "100.zip", weekend=0)
    cache = tmp_path / "cache"
    first_counts = process._counts_cached(feed, cache, "bus")
    dates = {"weekday": "2026-12-02", "saturday": "2026-12-05", "sunday": "2026-12-06"}
    first_scan = network.scan_feed(feed, dates, cache, "bus")

    saved = feed.stat()
    os.utime(feed, ns=(saved.st_atime_ns, saved.st_mtime_ns + 1_000_000))
    assert network.scan_feed(feed, dates, cache, "bus").get("cached")
    pd.testing.assert_series_equal(first_counts, process._counts_cached(feed, cache, "bus"))
    assert len(list((cache / "ref_counts").glob("*.parquet"))) == 1

    _rewrite_feed(feed)
    changed_counts = process._counts_cached(feed, cache, "bus")
    changed_scan = network.scan_feed(feed, dates, cache, "bus")
    assert not first_counts.equals(changed_counts)
    assert not changed_scan.get("cached")
    assert not first_scan["trips"].equals(changed_scan["trips"])


def test_saved_service_refuses_changed_feed_at_same_mtime_and_coordinates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = PipelineConfig(raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed")
    feeds = cfg.raw_dir / "france" / "nap_gtfs"
    feeds.mkdir(parents=True)
    feed = _feed(feeds / "100.zip", weekend=0)
    base = pd.DataFrame(
        {
            "iris_code": ["750560001"],
            "com": ["75056"],
            "region": ["ile-de-france"],
            "lat": [48.8],
            "lon": [2.3],
            "population": [100],
            "fedi_score": [1.0],
            "density_level": [1.0],
        }
    )
    density = base[["com", "density_level"]]
    processed = cfg.processed_dir / "france"
    processed.mkdir(parents=True)
    stops, trips, _ = process.merge_nap_feeds(feeds, mode="bus")
    stale = process.build_fr_areas(areas=base, stops=stops, stop_times=trips, density=density)
    stale.attrs["fr6_service_inputs"] = {"n_feeds": 1}
    stale.to_parquet(processed / "iris_table_bus.parquet")
    monkeypatch.setattr(pipeline, "FR_MODES", ("bus",))
    mock_pack_demographics(monkeypatch, base, density)
    monkeypatch.setattr(pipeline, "_load_access", lambda *_: (pd.DataFrame(), pd.DataFrame(), {}))

    class StopAtRoutes(Exception):
        pass

    def stop_at_routes(
        _cfg: PipelineConfig, _mode: str, geography: network.FrGeography, *_: object,
    ) -> None:
        placed = geography.assign(np.array([48.80]), np.array([2.30]))
        assert placed["com"].tolist() == ["75056"]
        raise StopAtRoutes

    monkeypatch.setattr(pipeline, "_network_tables", stop_at_routes)
    original_merge = pipeline.merge_nap_feeds
    original_join = pipeline._join_access
    seen = []
    built = []

    def record_merge(*args: object, **kwargs: object) -> tuple:
        seen.append(kwargs["mode"])
        return original_merge(*args, **kwargs)

    def record_areas(areas: pd.DataFrame, sfca: pd.DataFrame) -> pd.DataFrame:
        built.append(areas)
        return original_join(areas, sfca)

    monkeypatch.setattr(pipeline, "merge_nap_feeds", record_merge)
    monkeypatch.setattr(pipeline, "_join_access", record_areas)

    def build() -> None:
        with pytest.raises(StopAtRoutes):
            pipeline._build_pack(cfg, tmp_path / "fixture.duckdb", cache_dir=processed / "cache")

    build()
    assert seen == ["bus"]
    seen.clear()
    build()
    assert seen == []
    pd.testing.assert_frame_equal(built[0], built[1], check_exact=True)
    assert built[0].attrs == built[1].attrs
    assert pd.isna(built[1]["sunday_trips"].iloc[0])
    _rewrite_feed(feed)
    build()
    assert seen == ["bus"]
    assert built[2]["sunday_trips"].iloc[0] == 1


def test_service_is_built_from_the_feed_bytes_its_fingerprint_hashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = PipelineConfig(raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed")
    feeds = cfg.raw_dir / "france" / "nap_gtfs"
    feeds.mkdir(parents=True)
    feed = _feed(feeds / "100.zip", weekend=0)
    newer = _feed(tmp_path / "newer.zip", weekend=1)
    base = pd.DataFrame(
        {
            "iris_code": ["750560001"],
            "com": ["75056"],
            "region": ["ile-de-france"],
            "lat": [48.8],
            "lon": [2.3],
            "population": [100],
            "fedi_score": [1.0],
            "density_level": [1.0],
        }
    )
    density = base[["com", "density_level"]]
    cache = cfg.processed_dir / "france" / "cache"
    monkeypatch.setattr(pipeline, "FR_MODES", ("bus",))
    mock_pack_demographics(monkeypatch, base, density)
    monkeypatch.setattr(pipeline, "_load_access", lambda *_: (pd.DataFrame(), pd.DataFrame(), {}))

    class StopAtRoutes(Exception):
        pass

    def stop_at_routes(*_: object) -> None:
        raise StopAtRoutes

    monkeypatch.setattr(pipeline, "_network_tables", stop_at_routes)
    original_fingerprint = pipeline._service_fingerprint
    change: list[Callable[[], None]] = []

    def fingerprint_then_refresh(*args: object) -> str:
        key = original_fingerprint(*args)
        # A concurrent refresh changes the catalog after it was hashed.
        while change:
            change.pop()()
        return key

    monkeypatch.setattr(pipeline, "_service_fingerprint", fingerprint_then_refresh)

    def build() -> None:
        with pytest.raises(StopAtRoutes):
            pipeline._build_pack(cfg, tmp_path / "fixture.duckdb", cache_dir=cache)

    def cached_sunday() -> list:
        values = []
        for entry in sorted((cache / "service").iterdir()):
            values.append(pd.read_parquet(entry / "iris.parquet")["sunday_trips"].iloc[0])
        return values

    # The harvest replaces a feed by renaming a new file over it.
    change.append(lambda: os.replace(newer, feed))
    build()
    (old_entry,) = cached_sunday()
    assert pd.isna(old_entry)
    # The next build hashes and reads the new feed.
    build()
    assert sorted(map(pd.isna, cached_sunday())) == [False, True]

    # A feed rewritten in place after hashing is refused, not cached under the old key.
    shutil.rmtree(cache / "service")
    change.append(lambda: _feed(feed, weekend=0))
    with pytest.raises(RuntimeError, match="changed"):
        pipeline._build_pack(cfg, tmp_path / "fixture.duckdb", cache_dir=cache)
    assert not (cache / "service").exists() or not any((cache / "service").iterdir())
    assert not list((cfg.raw_dir / "france").glob(".aequitas-feeds-*"))


def _section_areas() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "iris_code": ["750560001"],
            "com": ["75056"],
            "region": ["ile-de-france"],
            "urban_rural": ["urban"],
            "name": ["Fixture IRIS"],
            "lat": [48.8],
            "lon": [2.3],
            "population": [100],
            "fedi_score": [1.0],
            "fedi_decile": [1],
            "trips_per_capita": [0.1],
        }
    )


def _write_polygon_receipt(folder: Path, digest: str) -> None:
    (folder / IRIS_POLYGONS_RECEIPT).write_text(json.dumps({
        "edition": IGN_IRIS_EDITION, "url": IGN_IRIS_ARCHIVE_URL,
        "archive_sha256": IGN_IRIS_ARCHIVE_SHA256, "parquet_sha256": digest,
    }), encoding="utf-8")


def test_polygon_replacement_changes_warehouse_provenance(tmp_path: Path) -> None:
    path = tmp_path / IRIS_POLYGONS_FILE
    (tmp_path / f"fr1_cog_{COG_GEOGRAPHY_YEAR}.csv").write_text(
        "TYPECOM,COM,COMPARENT,REG\nCOM,75056,,11\n", encoding="utf-8",
    )
    records = []
    for width in (100, 200):
        gpd.GeoDataFrame(
            {"code_iris": ["750560001"]}, geometry=[box(0, 0, width, 100)], crs=2154,
        ).to_parquet(path)
        digest = sha256(path.read_bytes()).hexdigest()
        _write_polygon_receipt(tmp_path, digest)
        geography, source = pipeline._load_iris_geography(tmp_path)
        assert geography.geometry.area.iloc[0] == width * 100
        dest = warehouse.build_france_warehouse(
            {"bus": _section_areas()}, tmp_path / f"{width}.duckdb", iris_polygons=source,
        )
        with duckdb.connect(str(dest), read_only=True) as conn:
            record = query_provenance(conn, "iris_polygons")["inputs"]
            metadata = conn.execute(
                "SELECT value FROM metadata WHERE key = 'small_areas'",
            ).fetchone()[0]
        assert record["url"] == IGN_IRIS_ARCHIVE_URL and record["sha256"] == digest
        assert record["archive_sha256"] == IGN_IRIS_ARCHIVE_SHA256
        assert record["vintage"] == IGN_IRIS_EDITION
        assert digest in metadata and IGN_IRIS_ARCHIVE_URL in metadata
        assert f"IGN CONTOURS-IRIS {IGN_IRIS_EDITION}" in metadata
        assert f"INSEE COG {COG_GEOGRAPHY_YEAR}" in metadata
        records.append(record)
    assert records[0]["sha256"] != records[1]["sha256"]


@pytest.mark.parametrize("defect", ["no receipt", "other bytes", "other edition"])
def test_unpinned_polygons_fail_loudly(tmp_path: Path, defect: str) -> None:
    path = tmp_path / IRIS_POLYGONS_FILE
    gpd.GeoDataFrame(
        {"code_iris": ["750560001"]}, geometry=[box(0, 0, 100, 100)], crs=2154,
    ).to_parquet(path)
    if defect != "no receipt":
        _write_polygon_receipt(tmp_path, sha256(path.read_bytes()).hexdigest())
    if defect == "other bytes":
        gpd.GeoDataFrame(
            {"code_iris": ["750560001"]}, geometry=[box(0, 0, 200, 100)], crs=2154,
        ).to_parquet(path)
    if defect == "other edition":
        receipt_path = tmp_path / IRIS_POLYGONS_RECEIPT
        receipt = json.loads(receipt_path.read_text())
        receipt_path.write_text(json.dumps({**receipt, "edition": "2026-01-01"}))
    with pytest.raises(ValueError, match="pinned"):
        pipeline._load_iris_geography(tmp_path)


def test_pack_writes_section_child_stage_timings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    areas = _section_areas()

    def build(_cfg: PipelineConfig, dest: Path, *, scheme_opening_year: int | None) -> Path:
        assert scheme_opening_year is None  # only the Kaggle kernel rebuilds schemes
        return warehouse.build_france_warehouse({"bus": areas}, dest)

    monkeypatch.setattr(pipeline, "_rebuild_from_processed", build)
    pipeline.run_france_pack(skip_download=True, dest=tmp_path / "fixture.duckdb")
    records = json.loads((tmp_path / "timings.json").read_text())["stages"]
    child = {row["stage"]: row for row in records if row["source"] == "section_child"}
    families = {
        "sections",
        "national_ml",
        "area_sections",
        "access_summary",
        "equity_sections",
        "correlation_sections",
        "route_sections",
        "coverage_fit",
        "policy_sections",
        "environment",
        "carbon",
    }
    assert {f"fr6_{family}[bus]" for family in families} <= child.keys()
    assert child["fr6_sections[bus]"]["cpu_s"] > 0
    for row in child.values():
        assert row["wall_s"] >= 0 and row["cpu_s"] >= 0 and row["peak_rss_mb"] > 0


def test_rebuild_passes_cpu_count_and_uses_a_persistent_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = PipelineConfig(raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed")
    modern_input = cfg.raw_dir / "france" / "fr1_iris_polygons_2154.parquet"
    modern_input.parent.mkdir(parents=True)
    modern_input.touch()
    calls = []

    def build(
        _cfg: PipelineConfig, dest: Path, *, workers: int, cache_dir: Path,
        scheme_opening_year: int | None,
    ) -> Path:
        assert scheme_opening_year is None
        calls.append((workers, cache_dir))
        return dest

    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    monkeypatch.setattr(pipeline, "_build_pack", build)
    dest = tmp_path / "fixture.duckdb"
    pipeline._rebuild_from_processed(cfg, dest)
    pipeline._rebuild_from_processed(cfg, dest, workers=1)
    assert calls == [
        (2, cfg.processed_dir / "france" / "nap_cache"),
        (1, cfg.processed_dir / "france" / "nap_cache"),
    ]


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_nap_merge_workers_are_exact(tmp_path: Path, mode: str) -> None:
    feeds = tmp_path / "feeds"
    feeds.mkdir()
    _feed(feeds / "100.zip", weekend=0)
    _feed(feeds / "200.zip", weekend=1)
    _feed(feeds / "300.zip", weekend=1, route_type=2)
    serial = process.merge_nap_feeds(feeds, mode=mode, workers=1, cache_dir=tmp_path / "serial")
    parallel = process.merge_nap_feeds(feeds, mode=mode, workers=2, cache_dir=tmp_path / "parallel")
    for left, right in zip(serial[:2], parallel[:2], strict=True):
        pd.testing.assert_frame_equal(
            left.sort_values("stop_id", ignore_index=True),
            right.sort_values("stop_id", ignore_index=True),
            check_exact=True,
        )
        assert json.dumps(left.attrs, sort_keys=True) == json.dumps(right.attrs, sort_keys=True)
    assert json.dumps(serial[2], sort_keys=True) == json.dumps(parallel[2], sort_keys=True)


def test_warehouse_submits_both_modes_before_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    areas = _section_areas()
    by_mode = {"bus": areas, "all": areas.assign(trips_per_capita=0.2)}
    submitted = []

    class SerialPool(ProcessPoolExecutor):
        def __init__(self, **kwargs: object) -> None:
            super().__init__(**{**kwargs, "max_workers": 1})

    class ObservedPool(ProcessPoolExecutor):
        def submit(self, fn: Callable, areas: pd.DataFrame, extras: dict) -> Future:
            submitted.append(extras["mode"])
            future = super().submit(fn, areas, extras)
            get_result = future.result

            def result(timeout: float | None = None) -> tuple:
                assert submitted == ["bus", "all"]
                assert self._max_workers == 2
                return get_result(timeout)

            future.result = result
            return future

    monkeypatch.setattr(warehouse, "ProcessPoolExecutor", SerialPool)
    serial = warehouse.build_france_warehouse(by_mode, tmp_path / "serial.duckdb")
    monkeypatch.setattr(warehouse, "ProcessPoolExecutor", ObservedPool)
    parallel = warehouse.build_france_warehouse(by_mode, tmp_path / "parallel.duckdb")
    script = Path(__file__).resolve().parents[2] / "scripts" / "warehouse_table_hash.py"
    serial_hashes = run([executable, str(script), str(serial)], check=True, capture_output=True)
    parallel_hashes = run([executable, str(script), str(parallel)], check=True, capture_output=True)
    assert serial_hashes.stdout == parallel_hashes.stdout


def _route_tables(route_id: str) -> network.NetworkTables:
    frame = pd.DataFrame({"route_id": [route_id]})
    return network.NetworkTables(frame, frame.copy(), frame.copy(), extras={})


def test_saved_route_tables_are_reused_only_under_the_service_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = PipelineConfig(raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed")
    fresh = _route_tables("new")
    built = []

    def build(*_args: object, **_kwargs: object) -> network.NetworkTables:
        built.append(True)
        return fresh

    monkeypatch.setattr(pipeline, "build_network", build)

    def tables(fingerprint: str) -> tuple[network.NetworkTables, bool]:
        return pipeline._network_tables(cfg, "bus", None, tmp_path / "cache", False, fingerprint)

    network.write_route_tables(
        _route_tables("old"), cfg.processed_dir, mode="bus", fingerprint="key-a"
    )
    saved, rebuilt = tables("key-a")
    assert not rebuilt
    assert built == []
    assert saved.route_geometries["route_id"].tolist() == ["old"]

    # A feed or code change gives a new service key: the old route tables are refused.
    saved, rebuilt = tables("key-b")
    assert rebuilt and saved is fresh and built == [True]

    # Tables written without a key (network CLI, older builds) are never trusted.
    network.write_route_tables(_route_tables("old"), cfg.processed_dir, mode="bus")
    assert not network.route_tables_key_path(cfg.processed_dir, "bus").exists()
    saved, rebuilt = tables("key-a")
    assert rebuilt and saved is fresh and len(built) == 2


def test_route_tables_publish_one_generation_and_readers_refuse_mixed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    processed = tmp_path / "processed"
    folder = processed / "france"
    geometries = folder / "route_geometries_bus.parquet"
    network.write_route_tables(_route_tables("a"), processed, mode="bus", fingerprint="key")
    saved = network.read_route_tables(processed, "bus", "key")
    assert saved is not None and saved.route_geometries["route_id"].tolist() == ["a"]
    assert saved.route_geometries.attrs == {}
    assert network.read_route_tables(processed, "bus", "other-key") is None

    # A second writer replaces the files after a reader trusted the sidecar,
    # so the reader sees one file from the older generation: it must refuse.
    older = geometries.read_bytes()
    network.write_route_tables(_route_tables("b"), processed, mode="bus", fingerprint="key")
    geometries.write_bytes(older)
    assert network.read_route_tables(processed, "bus", "key") is None
    cfg = PipelineConfig(raw_dir=tmp_path / "raw", processed_dir=processed)
    rebuilt = _route_tables("rebuilt")
    monkeypatch.setattr(pipeline, "build_network", lambda *_args, **_kwargs: rebuilt)
    tables, cache_miss = pipeline._network_tables(cfg, "bus", None, tmp_path / "cache", False, "key")
    assert tables is rebuilt and cache_miss

    # A writer that fails part-way leaves every published file whole and no temp files.
    network.write_route_tables(_route_tables("c"), processed, mode="bus", fingerprint="key")
    published = {path.name: path.read_bytes() for path in folder.glob("*.parquet")}
    original = pd.DataFrame.to_parquet
    calls = []

    def fail_second(self: pd.DataFrame, path: object, *args: object, **kwargs: object) -> None:
        calls.append(path)
        if len(calls) == 2:
            raise OSError("disk full")
        return original(self, path, *args, **kwargs)

    monkeypatch.setattr(pd.DataFrame, "to_parquet", fail_second)
    with pytest.raises(OSError, match="disk full"):
        network.write_route_tables(_route_tables("d"), processed, mode="bus", fingerprint="key")
    monkeypatch.setattr(pd.DataFrame, "to_parquet", original)
    assert {path.name: path.read_bytes() for path in folder.glob("*.parquet")} == published
    assert sorted(path.name for path in folder.iterdir()) == sorted(published)
    assert network.read_route_tables(processed, "bus", "key") is None


@pytest.mark.parametrize("change", ["sidecar removed", "feed rewritten"])
def test_skip_download_handles_changes_around_a_cached_service_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    cfg = PipelineConfig(raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed")
    feeds = cfg.raw_dir / "france" / "nap_gtfs"
    feeds.mkdir(parents=True)
    feed = _feed(feeds / "100.zip", weekend=0)
    (feeds.parent / "fr1_iris_polygons_2154.parquet").touch()
    cache = cfg.processed_dir / "france" / "nap_cache"
    base = _section_areas().assign(density_level=1)
    density = base[["com", "density_level"]]
    fingerprint = pipeline._service_fingerprint(feeds, base, density)
    cached = pd.concat([base] * 20_000, ignore_index=True)
    pipeline._save_service(cache / "service" / f"bus-{fingerprint}", cached, pd.DataFrame())
    monkeypatch.setattr(pipeline, "FR_MODES", ("bus",))
    mock_pack_demographics(monkeypatch, base, density)
    monkeypatch.setattr(pipeline, "_load_access", lambda *_: (pd.DataFrame(), pd.DataFrame(), {}))
    monkeypatch.setattr(pipeline, "_attach_environment_sources", lambda *_: None)

    def rebuild(*_args: object, **_kwargs: object) -> network.NetworkTables:
        if change == "feed rewritten":
            _rewrite_feed(feed)
        return _route_tables("rebuilt")

    def publish(_areas: dict, dest: Path, *, extras_by_mode: dict, **_kwargs: object) -> Path:
        routes = extras_by_mode["bus"]["network"].route_geometries
        dest.write_text(routes["route_id"].iloc[0])
        return dest

    monkeypatch.setattr(pipeline, "build_network", rebuild)
    monkeypatch.setattr(pipeline, "build_france_warehouse", publish)
    dest = tmp_path / "fixture.duckdb"
    if change == "feed rewritten":
        with pytest.raises(RuntimeError, match="changed in place"):
            pipeline.run_france_pack(cfg, skip_download=True, dest=dest)
        assert not dest.exists()
    else:
        route_key = sha256(f"{fingerprint}:fixture".encode()).hexdigest()
        network.write_route_tables(
            _route_tables("cached"), cfg.processed_dir, mode="bus", fingerprint=route_key,
        )
        sidecar = network.route_tables_key_path(cfg.processed_dir, "bus")
        original = Path.read_text

        def remove_sidecar(path: Path, *args: object, **kwargs: object) -> str:
            if path == sidecar:
                path.unlink(missing_ok=True)
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", remove_sidecar)
        assert pipeline.run_france_pack(cfg, skip_download=True, dest=dest) == dest
        assert dest.read_text() == "rebuilt"


@pytest.mark.parametrize("entry", ["pack refresh", "pack skip-download", "network CLI"])
def test_france_build_entry_points_hold_the_same_exclusive_cache_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    monkeypatch.setenv("AEQUITAS_DATA_DIR", str(tmp_path))
    cfg = PipelineConfig(raw_dir=tmp_path / "raw", processed_dir=tmp_path / "processed")
    cache = cfg.processed_dir / "france" / "nap_cache"
    cache.mkdir(parents=True)
    lock = cache / ".lock"
    dest = tmp_path / "pack.duckdb"
    out = tmp_path / "network.json"
    stages = []
    raw = cfg.raw_dir / "france"
    stale = raw / ".aequitas-feeds-stale" / "nap_gtfs"
    stale.mkdir(parents=True)
    (stale / "100.zip").write_bytes(b"stale snapshot")
    catalogue = raw / "nap_gtfs"
    catalogue.mkdir()
    (catalogue / "100.zip").write_bytes(b"current catalogue")

    def record(stage: str) -> None:
        stages.append(stage)
        with lock.open("a") as contender:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def build(*_args: object, **_kwargs: object) -> Path:
        record("pack")
        assert not stale.parent.exists()
        return dest

    def load(_gtfs: Path, *, mode: str, **_kwargs: object) -> dict:
        record(mode)
        return {}

    def write_timing(*_args: object) -> None:
        record("timing")

    def write_summary(path: Path, contents: str, **kwargs: object) -> int:
        if path == out:
            record("summary")
        return original_write(path, contents, **kwargs)

    original_write = Path.write_text
    monkeypatch.setattr(pipeline, "atomic_json", write_timing)
    monkeypatch.setattr(pipeline, "_build_pack", build)
    monkeypatch.setattr(pipeline, "_rebuild_from_processed", build)
    for step in ("download_fr1_sources", "download_iris_origins", "download_region_geojson",
                 "harvest", "download_cerema_aom", "refresh_environment_sources"):
        monkeypatch.setattr(pipeline, step, lambda *_args, _step=step, **_kwargs: record(_step))
    monkeypatch.setattr(network, "load_nap_network", load)
    monkeypatch.setattr(Path, "write_text", write_summary)
    monkeypatch.setattr(sys, "argv", ["network", "--raw-dir", str(cfg.raw_dir), "--out", str(out)])

    def invoke() -> None:
        if entry == "network CLI":
            network.main()
        else:
            pipeline.run_france_pack(cfg, skip_download=entry == "pack skip-download", dest=dest)

    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="NAP cache.*already"):
            invoke()
        assert not stages
        assert stale.is_dir()
    invoke()
    assert (catalogue / "100.zip").read_bytes() == b"current catalogue"
    if entry == "network CLI":
        assert stages == ["bus", "all", "summary"]
    else:
        assert stages[-2:] == ["pack", "timing"]
        assert ("download_fr1_sources" in stages) == (entry == "pack refresh")
    with lock.open("a") as released:
        fcntl.flock(released, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _coverage_frame(n: int = 600) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    features = rng.normal(size=(n, 3))
    target = np.exp(0.4 * features[:, 0] - 0.2 * features[:, 1]) + rng.gamma(2.0, 0.1, n)
    return pd.DataFrame(
        {
            "iris_code": [f"{i:09d}" for i in range(n)],
            "trips_per_capita": target,
            "a": features[:, 0],
            "b": features[:, 1],
            "c": features[:, 2],
        }
    )


def test_coverage_fit_is_bit_identical_and_predicts_on_one_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    predict_jobs = []
    original_predict = RandomForestRegressor.predict

    def predict(self: RandomForestRegressor, X: object) -> np.ndarray:
        predict_jobs.append(self.n_jobs)
        return original_predict(self, X)

    monkeypatch.setattr(RandomForestRegressor, "predict", predict)
    frame = _coverage_frame()
    fits = []
    try:
        for _ in range(2):
            coverage_model._fit.cache_clear()
            fits.append(coverage_model.fit_coverage_model(frame, features=("a", "b", "c")))
    finally:
        coverage_model._fit.cache_clear()
    assert fits[0].reason is None
    # Threaded predict adds tree outputs in completion order, so its floats can drift.
    assert predict_jobs and set(predict_jobs) == {1}
    assert fits[0] == fits[1]


def test_national_forest_and_anomaly_scores_are_bit_identical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    predict_jobs = []
    original_predict = RandomForestRegressor.predict

    def predict(self: RandomForestRegressor, X: object) -> np.ndarray:
        predict_jobs.append(self.n_jobs)
        return original_predict(self, X)

    monkeypatch.setattr(RandomForestRegressor, "predict", predict)
    frame = _coverage_frame()
    X, y = frame[["a", "b", "c"]], frame["trips_per_capita"].to_numpy()
    runs = []
    for _ in range(2):
        model, metrics = ml_prediction.train_coverage_model(X, y)
        shap = ml_prediction.compute_shap_importance(model, X)
        anomalies = ml_anomaly.detect_anomalies(frame, ["a", "b", "c"])
        runs.append((metrics, shap, anomalies))
    assert predict_jobs and set(predict_jobs) == {1}
    assert runs[0][0] == runs[1][0]
    pd.testing.assert_frame_equal(runs[0][1], runs[1][1], check_exact=True)
    pd.testing.assert_frame_equal(runs[0][2], runs[1][2], check_exact=True)


def test_warehouse_children_cap_sklearn_jobs_to_the_cpu_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pools = []

    class RecordingPool(ProcessPoolExecutor):
        def __init__(self, **kwargs: object) -> None:
            pools.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(os, "cpu_count", lambda: 5)
    monkeypatch.setattr(warehouse, "ProcessPoolExecutor", RecordingPool)
    areas = _section_areas()
    warehouse.build_france_warehouse({"bus": areas, "all": areas}, tmp_path / "w.duckdb")
    (pool,) = pools
    (n_jobs,) = pool["initargs"]
    assert pool["max_workers"] == 2
    assert n_jobs == 2 and pool["max_workers"] * n_jobs <= 5

    # The child initializer is what the forests read; restore the variable afterwards.
    monkeypatch.setenv(ml_prediction.SKLEARN_JOBS_ENV, "-1")
    pool["initializer"](n_jobs)
    assert ml_prediction.fit_jobs() == 2
    monkeypatch.delenv(ml_prediction.SKLEARN_JOBS_ENV)
    assert ml_prediction.fit_jobs() == -1


def test_nap_cache_version_tracks_the_python_version(monkeypatch: pytest.MonkeyPatch) -> None:
    process.nap_cache_version.cache_clear()
    try:
        current = process.nap_cache_version()
        monkeypatch.setattr(platform, "python_version", lambda: "0.0.0")
        process.nap_cache_version.cache_clear()
        assert process.nap_cache_version() != current
    finally:
        monkeypatch.undo()
        process.nap_cache_version.cache_clear()


def test_feed_sha256_is_memoised_until_the_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = _feed(tmp_path / "100.zip", weekend=0)
    process.nap_cache_version()
    calls = []
    original = process.sha256_file

    def counted(path: Path) -> str:
        calls.append(path)
        return original(path)

    monkeypatch.setattr(process, "sha256_file", counted)
    first = process.feed_sha256(feed)
    assert process.feed_sha256(feed) == first
    # Just written: the change time is too recent to trust, so it is hashed again.
    assert len(calls) == 2
    monkeypatch.setattr(process, "_RACY_NS", 0)
    assert process.feed_sha256(feed) == first
    assert process.feed_sha256(feed) == first
    assert len(calls) == 3
    # Let the change time move past coarse filesystem clocks before the in-place rewrite.
    time.sleep(0.05)
    _rewrite_feed(feed)
    assert process.feed_sha256(feed) != first
    assert len(calls) == 4


def test_cache_hits_mark_entries_as_used(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "100.zip", weekend=0)
    cache = tmp_path / "cache"
    dates = {"weekday": "2026-12-02", "saturday": "2026-12-05", "sunday": "2026-12-06"}
    process._counts_cached(feed, cache, "bus")
    network.scan_feed(feed, dates, cache, "bus")
    service = cache / "service" / "bus-key"
    pipeline._save_service(service, _section_areas(), pd.DataFrame({"stop_id": ["S1"]}))
    (counts,) = (cache / "ref_counts").glob("*.parquet")
    (scan,) = (cache / "scan").iterdir()
    old = time.time() - 3600
    for entry in (counts, scan, service):
        os.utime(entry, (old, old))
    process._counts_cached(feed, cache, "bus")
    assert network.scan_feed(feed, dates, cache, "bus").get("cached")
    pipeline._read_service(service)
    for entry in (counts, scan, service):
        assert entry.stat().st_mtime > old + 1800


def test_nap_cache_eviction_removes_only_unused_entries_of_the_given_kinds(
    tmp_path: Path,
) -> None:
    cache = tmp_path / "cache"
    old = time.time() - 3600
    stale, kept = [], []
    for kind in ("service", "scan", "ref_counts"):
        for name, bucket in (("old", stale), ("new", kept)):
            if kind == "ref_counts":
                entry = cache / kind / f"{name}.parquet"
                entry.parent.mkdir(parents=True, exist_ok=True)
                entry.write_bytes(b"x")
            else:
                entry = cache / kind / name
                entry.mkdir(parents=True)
                (entry / "meta.json").write_text("{}")
            bucket.append(entry)
    commune_aom = cache / "commune_aom_x.parquet"
    commune_aom.write_bytes(b"x")
    for entry in (*stale, commune_aom):
        os.utime(entry, (old, old))
    used_since = time.time() - 60

    pipeline._evict_nap_cache(cache, used_since, ("service",))
    assert not stale[0].exists() and stale[1].exists() and stale[2].exists()

    pipeline._evict_nap_cache(cache, used_since, ("service", "scan", "ref_counts"))
    assert not any(entry.exists() for entry in stale)
    assert all(entry.exists() for entry in kept)
    assert commune_aom.exists()


def test_eviction_hides_the_key_before_deleting_its_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = tmp_path / "cache"
    entry = cache / "service" / "bus-key"
    pipeline._save_service(entry, pd.DataFrame({"iris": ["A"]}), pd.DataFrame())
    seen = []

    def interrupted(path: Path) -> None:
        seen.append(path)
        (path / "iris.parquet").unlink()
        raise OSError("simulated partial removal")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", interrupted)
        pipeline._evict_nap_cache(cache, time.time() + 1, ("service",))
    assert len(seen) == 1
    assert not entry.exists()
    assert pipeline._read_service(entry) is None
    pipeline._save_service(entry, pd.DataFrame({"iris": ["A"]}), pd.DataFrame())
    pipeline._evict_nap_cache(cache, 0, ("service",))
    assert not seen[0].exists()
    assert pipeline._read_service(entry)[0]["iris"].tolist() == ["A"]


@pytest.mark.parametrize("filename", ["routes.parquet", "trips.parquet", "route_stops.parquet"])
def test_scan_rebuilds_incomplete_cache(tmp_path: Path, filename: str) -> None:
    feed = _feed(tmp_path / "100.zip", weekend=0)
    cache = tmp_path / "cache"
    dates = {"weekday": "2026-12-02", "saturday": "2026-12-05", "sunday": "2026-12-06"}
    expected = network.scan_feed(feed, dates, cache, "bus")
    (entry,) = (cache / "scan").iterdir()
    (entry / filename).unlink()
    rebuilt = network.scan_feed(feed, dates, cache, "bus")
    assert not rebuilt.get("cached")
    pd.testing.assert_frame_equal(rebuilt["routes"], expected["routes"])
    assert network.scan_feed(feed, dates, cache, "bus").get("cached")


@pytest.mark.parametrize("filename", ["iris.parquet", "stops.parquet", "object_columns.json"])
def test_incomplete_service_cache_is_a_miss_and_can_be_republished(
    tmp_path: Path, filename: str,
) -> None:
    entry = tmp_path / "service" / "bus-key"
    areas = pd.DataFrame({"iris": ["A"]})
    stops = pd.DataFrame({"stop_id": ["S1"]})
    pipeline._save_service(entry, areas, stops)
    (entry / filename).unlink()
    assert pipeline._read_service(entry) is None
    pipeline._save_service(entry, areas, stops)
    rebuilt_areas, rebuilt_stops = pipeline._read_service(entry)
    pd.testing.assert_frame_equal(rebuilt_areas, areas)
    pd.testing.assert_frame_equal(rebuilt_stops, stops)


def test_nap_build_lock_is_per_directory_and_released_on_error(tmp_path: Path) -> None:
    cache, other = tmp_path / "cache", tmp_path / "other"
    with pytest.raises(ValueError, match="build failed"):
        with network.nap_build_lock(cache), network.nap_build_lock(other):
            raise ValueError("build failed")
    # Both locks can be acquired again on the same persistent files.
    with network.nap_build_lock(cache), network.nap_build_lock(other):
        assert (cache / ".lock").is_file() and (other / ".lock").is_file()
