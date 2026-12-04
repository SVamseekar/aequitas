import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import time
from contextlib import closing
from pathlib import Path

import pandas as pd
import pytest

from scripts.kaggle import build_bundle
from scripts.kaggle.kernel import run_reach


@pytest.fixture
def france_data(tmp_path: Path) -> Path:
    raw = tmp_path / "raw/france/nap_gtfs"
    raw.mkdir(parents=True)
    (raw.parent / "france-latest.osm.pbf").write_bytes(b"national PBF")
    processed = tmp_path / "processed/france"
    (processed / "fr3_cache").mkdir(parents=True)
    pd.DataFrame({
        "iris_code": ["2A0040101", "352380101"],
        "region": ["corse", "bretagne"],
        "lat": [41.92, 48.12],
        "lon": [8.74, -1.68],
        "population": [100, 200],
    }).to_parquet(processed / "iris_table.parquet")
    for name in (
        "iris_2sfca.parquet", "iris_origins.parquet", "unrelated.parquet",
        *(f"destinations_{kind}.parquet" for kind in build_bundle.reach.DEST_TYPES),
    ):
        (processed / name).write_bytes(name.encode())

    feeds = {
        "corsica.zip": {"bounds": [8.72, 41.90, 8.76, 41.94]},
        "brittany.zip": {"bounds": [-1.75, 48.00, -1.66, 48.18]},
        "national.zip": {"bounds": [-5, 41.50, 9.5, 51]},
        "inactive.zip": {},
    }
    for name in (*feeds, "unscheduled.zip"):
        (raw / name).write_bytes(name.encode())
    (processed / "fr3_cache/schedule.json").write_text(json.dumps({"feeds": feeds}))
    (processed / "fr3_cache/stale.osm.pbf").write_bytes(b"unrelated OSM cut")
    return tmp_path


def test_bundle_uses_symlinks_and_hashes_exact_inputs(france_data: Path) -> None:
    stage = france_data / "stage"
    build_bundle.build_bundle(build_bundle.ROOT, france_data, ["corse"], stage, dry_run=False)
    manifest = {
        name: digest
        for digest, name in (
            line.split("  ", 1) for line in (stage / build_bundle.MANIFEST).read_text().splitlines()
        )
    }
    expected = {
        "france-latest.osm.pbf", "iris_table.parquet", "iris_origins.parquet", "iris_2sfca.parquet",
        "schedule.json", "corsica.zip.bin", "national.zip.bin", "destinations_jobs.parquet",
        "destinations_gp.parquet", "destinations_school.parquet", "destinations_hospital.parquet",
        "destinations_supermarket.parquet",
    }
    generated = {build_bundle.CODE, build_bundle.REGIONS_FILE}
    assert set(manifest) == expected | generated
    assert {path.name for path in stage.iterdir()} == expected | generated | {build_bundle.MANIFEST}
    for name, digest in manifest.items():
        path = stage / name
        assert path.is_symlink() == (name in expected)
        assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert (stage / "corsica.zip.bin").resolve() == france_data / "raw/france/nap_gtfs/corsica.zip"
    assert json.loads((stage / build_bundle.REGIONS_FILE).read_text()) == ["corse"]
    with tarfile.open(stage / build_bundle.CODE, "r:gz") as archive:
        assert {name.split("/")[0] for name in archive.getnames()} == {
            "src", "pyproject.toml", "uv.lock", "LICENSE",
        }
        reach = "src/aequitas/france/reach.py"
        archived = archive.extractfile(reach)
        assert archived is not None
        assert archived.read() == subprocess.check_output(
            ["git", "show", f"HEAD:{reach}"], cwd=build_bundle.ROOT,
        )


def test_shards_and_dry_run(france_data: Path, capsys: pytest.CaptureFixture[str]) -> None:
    processed = france_data / "processed/france"
    schedule = processed / "fr3_cache/schedule.json"
    feeds = json.loads(schedule.read_text())["feeds"]
    for index in range(50):
        name = f"extra-{index}.zip"
        feeds[name] = feeds["corsica.zip"]
        (france_data / "raw/france/nap_gtfs" / name).write_bytes(b"extra feed")
    schedule.write_text(json.dumps({"feeds": feeds}))
    stage = france_data / "fr-reach"
    build_bundle.build_bundle(build_bundle.ROOT, france_data, ["corse"], stage, dry_run=True)
    preview = capsys.readouterr().out
    assert "part-02/extra-" in preview
    assert not stage.exists()

    build_bundle.build_bundle(build_bundle.ROOT, france_data, ["corse"], stage, dry_run=False)
    assert preview == capsys.readouterr().out
    assert len([path for path in stage.iterdir() if path.is_file()]) == 50
    (stage / "part-02").rename(stage.with_name("fr-reach-p02"))
    bundle = run_reach.find_bundle(france_data)
    _, links = run_reach.verify_bundle(bundle)
    assert links[Path("raw/france/nap_gtfs/extra-49.zip")].is_symlink()
    assert links[Path("raw/france/nap_gtfs/extra-49.zip")].parent.name == "fr-reach-p02"


def test_run_regions_records_failed_command_and_continues(tmp_path: Path) -> None:
    project = tmp_path / "code"
    module = project / "src/aequitas/france"
    module.mkdir(parents=True)
    (module.parent / "__init__.py").touch()
    (module / "reach.py").write_text("""\
import os
import sys
from pathlib import Path

assert sys.argv[1] == "--region"
region = sys.argv[2]
data = Path(os.environ["AEQUITAS_DATA_DIR"])
assert (data / "raw/france/france-latest.osm.pbf").is_symlink()
scratch = Path(os.environ["TMPDIR"])
config = Path(os.environ["XDG_CONFIG_HOME"]) / "r5py.yml"
import re; assert re.fullmatch(r"max-memory: \\d+G\\ntemporary-directory: " + re.escape(str(scratch)) + r"\\n", config.read_text())
print(f"fake reach {region}")
if region == "corse":
    raise SystemExit(7)
result = data / "processed/france/reach" / region / "reach_france.parquet"
result.parent.mkdir(parents=True)
result.write_bytes(b"test output")
""")
    source = tmp_path / "pbf"
    source.touch()
    work, out = tmp_path / "work", tmp_path / "out"
    work.mkdir()
    python = Path(sys.executable)
    assert run_reach.reach_command(python, "corse") == [
        str(python), "-u", "-m", "aequitas.france.reach", "--region", "corse",
    ]
    result = run_reach.run_regions(
        ["corse", "bretagne"], work, out, project, python,
        {Path("raw/france/france-latest.osm.pbf"): source},
        os.environ.copy(), time.monotonic() + 30,
    )

    assert result == 1
    failure = json.loads((out / "status/corse.json").read_text())
    success = json.loads((out / "status/bretagne.json").read_text())
    assert (failure["state"], failure["exit_code"]) == ("failed", 7)
    assert (success["state"], success["exit_code"]) == ("succeeded", 0)
    assert "fake reach corse" in (out / "logs/corse.log").read_text()
    assert (out / "reach/bretagne/reach_france.parquet").read_bytes() == b"test output"
    assert list(work.iterdir()) == []


def test_timed_out_run_resumes_from_previous_kernel_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = tmp_path / "input"
    bundle = inputs / "bundle"
    bundle.mkdir(parents=True)
    (bundle / run_reach.REGIONS_FILE).write_text('["corse"]')
    project, python = tmp_path / "code", Path(sys.executable)
    first, retry = tmp_path / "first", tmp_path / "retry"
    routing_key = "a" * 64
    relative = Path("origin-minutes-v1", "corse", routing_key, "origins.sqlite3")
    resumed = False

    def run_region(
        command: list[str], *, env: dict[str, str], timeout: float, **kwargs
    ) -> subprocess.CompletedProcess:
        nonlocal resumed
        data = Path(env["AEQUITAS_DATA_DIR"])
        db_path = data / "processed/france/fr3_cache" / relative
        if run_reach.WORKING == first:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute("CREATE TABLE completed (id INTEGER)")
                db.execute("INSERT INTO completed VALUES (7)")
            raise subprocess.TimeoutExpired(command, timeout)
        assert db_path.is_file()
        with closing(sqlite3.connect(db_path)) as db, db:
            assert db.execute("SELECT id FROM completed").fetchall() == [(7,)]
            db.execute("INSERT INTO completed VALUES (8)")
        resumed = True
        output = data / "processed/france/reach/corse/reach_france.parquet"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"finished")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(run_reach, "INPUT", inputs)
    monkeypatch.setattr(run_reach, "WORKING", first)
    monkeypatch.setattr(run_reach, "find_bundle", lambda _: bundle)
    monkeypatch.setattr(run_reach, "verify_bundle", lambda *args: (bundle / "code", {}))
    monkeypatch.setattr(run_reach, "install_runtime", lambda *args: (project, python))
    monkeypatch.setattr(run_reach.subprocess, "run", run_region)

    code = run_reach.main()
    checkpoint, = first.rglob("origins.sqlite3")
    checkpoint_bytes = checkpoint.read_bytes()
    assert code == 0  # Kaggle saves output from this controlled exit.
    status = json.loads((first / "out/status/corse.json").read_text())
    assert (status["state"], status["exit_code"]) == ("failed", 124)

    previous = inputs / "notebooks/owner/france-reach"
    previous.parent.mkdir(parents=True)
    first.rename(previous)
    monkeypatch.setattr(run_reach, "WORKING", retry)
    assert run_reach.main() == 0
    assert resumed
    assert (previous / checkpoint.relative_to(first)).read_bytes() == checkpoint_bytes
    assert (retry / "out/reach/corse/reach_france.parquet").read_bytes() == b"finished"


def test_java_max_memory_uses_75_percent(tmp_path):
    import runpy
    mod = runpy.run_path("scripts/kaggle/kernel/run_reach.py", run_name="not_main")
    m16 = tmp_path / "m16"; m16.write_text("MemTotal:       16384000 kB\n")
    m30 = tmp_path / "m30"; m30.write_text("MemTotal:       31457280 kB\n")
    assert mod["java_max_memory"](str(m16)) == "11G"
    assert mod["java_max_memory"](str(m30)) == "22G"
    assert mod["java_max_memory"](str(tmp_path / "missing")) == "12G"


def test_shared_inputs_found_in_other_dataset(tmp_path):
    import hashlib, runpy
    mod = runpy.run_path("scripts/kaggle/kernel/run_reach.py", run_name="not_main")
    inputs = tmp_path / "input"
    base = inputs / "fr-reach-input"; gtfs = inputs / "fr-reach-gtfs"
    base.mkdir(parents=True); gtfs.mkdir()
    (base / "france-latest.osm.pbf").write_bytes(b"pbf")
    (base / "MANIFEST.sha256").write_text("x  REGIONS.json\n"); (base / "REGIONS.json").write_text("[]")
    (gtfs / "aequitas-code.tar.gz.bin").write_bytes(b"code"); (gtfs / "REGIONS.json").write_text('["bretagne"]')
    (gtfs / "1.zip.bin").write_bytes(b"zip")
    h = lambda b: hashlib.sha256(b).hexdigest()
    (gtfs / "MANIFEST.sha256").write_text(
        f"{h(b'code')}  aequitas-code.tar.gz.bin\n{h(b'[\"bretagne\"]')}  REGIONS.json\n"
        f"{h(b'zip')}  1.zip.bin\n{h(b'pbf')}  shared/france-latest.osm.pbf\n")
    assert mod["find_bundle"](inputs) == gtfs
    code, links = mod["verify_bundle"](gtfs, inputs)
    from pathlib import Path
    assert links[Path("raw/france/france-latest.osm.pbf")] == base / "france-latest.osm.pbf"
    assert links[Path("raw/france/nap_gtfs/1.zip")] == gtfs / "1.zip.bin"
