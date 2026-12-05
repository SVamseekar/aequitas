import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pandas as pd
import pytest

from scripts.kaggle import build_bundle, rerun
from scripts.kaggle.kernel import run_reach


@pytest.fixture
def warehouse_data(tmp_path: Path) -> Path:
    raw = tmp_path / "raw/france"
    feeds = raw / "nap_gtfs"
    feeds.mkdir(parents=True)
    for name in (*build_bundle.WAREHOUSE_RAW, "fr1_cog_movements_2026.csv", "cerema_aom_2026.bin"):
        (raw / name).write_text(name)
    (raw / "france-latest.osm.pbf").touch()
    (raw / "nap_gtfs_manifest.json").write_text(json.dumps({"feeds": [
        {"status": "present", "path": "kept.zip"},
        {"status": "orphan", "path": "orphan.zip"},
    ]}))
    for name in ("kept.zip", "orphan.zip"):
        (feeds / name).write_text(name)
    processed = tmp_path / "processed/france"
    processed.mkdir(parents=True)
    origin = pd.DataFrame({"iris_code": ["123"], "lat": [48.0], "lon": [2.0], "origin_rank": [0]})
    origin.to_parquet(processed / "iris_origins.parquet")
    for mode in ("bus", "all"):
        origin.to_parquet(processed / f"iris_table_{mode}.parquet")
        for route in build_bundle.ROUTE_TABLES:
            (processed / f"{route}_{mode}.parquet").write_text(route)
    for region in ("corse", "bretagne"):
        regional = processed / "reach" / region
        regional.mkdir(parents=True)
        (regional / "reach_france.parquet").write_text(region)
    for name in (
        "reach_france.parquet", "iris_2sfca.parquet", "bus_appraisals.yaml", "schemes.parquet",
    ):
        (processed / name).write_text(name)
    return tmp_path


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


def test_warehouse_skips_gtfs_for_both_current_service_and_route_caches(
    warehouse_data: Path,
) -> None:
    processed = warehouse_data / "processed/france"
    for mode in ("bus", "all"):
        service = processed / f"iris_table_{mode}.parquet"
        frame = pd.read_parquet(service)
        frame.attrs["fr6_service_inputs"] = {"n_feeds": 1}
        frame.to_parquet(service)
    inputs = build_bundle.warehouse_inputs(warehouse_data)
    assert "kept.zip.bin" not in inputs
    assert "nap_gtfs_manifest.json" not in inputs
    (processed / "route_geometries_all.parquet").unlink()
    inputs = build_bundle.warehouse_inputs(warehouse_data)
    assert "kept.zip.bin" in inputs
    assert "route_trip_frequency_all.parquet" not in inputs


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


def test_warehouse_worker_exports_pipeline_stages_and_bands(warehouse_data: Path) -> None:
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

def fixture_build(cfg, *, skip_download, dest):
    assert skip_download and (cfg.raw_dir / "france/nap_gtfs/kept.zip").is_symlink()
    pipeline._load_access(cfg.processed_dir / "absent")
    with warehouse.ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        assert pool.submit(precompute, ["IRIS"], {"mode": "bus"}).result() == 1
    with duckdb.connect(str(dest)) as conn:
        conn.execute("CREATE TABLE iris_access_bands AS SELECT 'bus' AS mode, 'IRIS' AS lsoa")
    return dest

pipeline.run_france_pack = fixture_build
"""
    worker = namespace["WAREHOUSE_WORKER"].replace(
        'if __name__ == "__main__":', fixture + '\nif __name__ == "__main__":',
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
        "fr3_access", "fr6_sections[bus]", "france_pack", "france_bands_export",
    ]
    assert (out / run_reach.WAREHOUSE_NAME).stat().st_size > 0
    bands = pd.read_parquet(out / "iris_access_bands.parquet")
    assert bands.to_dict("records") == [{"lsoa": "IRIS"}]
