import argparse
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

from scripts.kaggle import build_bundle, rerun
from scripts.kaggle.kernel import run_reach


@pytest.fixture
def france_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    monkeypatch.setattr(build_bundle, "RERUN_COMMIT", head)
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
    _, _, links = run_reach.verify_bundle(bundle)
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
import re
pattern = r"max-memory: \\d+G\\ntemporary-directory: " + re.escape(str(scratch)) + r"\\n"
assert re.fullmatch(pattern, config.read_text())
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
        command: list[str], *, env: dict[str, str], timeout: float, **kwargs: object,
    ) -> subprocess.CompletedProcess:
        nonlocal resumed
        data = Path(env["AEQUITAS_DATA_DIR"])
        db_path = data / "processed/france/fr3_cache" / relative
        if first == run_reach.WORKING:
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
    monkeypatch.setattr(run_reach, "find_bundle", lambda *args: bundle)
    monkeypatch.setattr(
        run_reach, "verify_bundle",
        lambda *args: (bundle / "code", bundle / run_reach.REGIONS_FILE, {}),
    )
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


def test_java_max_memory_uses_75_percent(tmp_path: Path) -> None:
    m16 = tmp_path / "m16"
    m16.write_text("MemTotal:       16384000 kB\n")
    m30 = tmp_path / "m30"
    m30.write_text("MemTotal:       31457280 kB\n")
    assert run_reach.java_max_memory(str(m16)) == "11G"
    assert run_reach.java_max_memory(str(m30)) == "22G"
    assert run_reach.java_max_memory(str(tmp_path / "missing")) == "12G"


def test_shared_inputs_found_in_other_dataset(tmp_path: Path) -> None:
    inputs = tmp_path / "input"
    base = inputs / "fr-reach-input"
    gtfs = inputs / "fr-reach-gtfs"
    base.mkdir(parents=True)
    gtfs.mkdir()
    (base / "france-latest.osm.pbf").write_bytes(b"pbf")
    (base / "MANIFEST.sha256").write_text("x  REGIONS.json\n")
    (base / "REGIONS.json").write_text("[]")
    (gtfs / "aequitas-code.tar.gz.bin").write_bytes(b"code")
    (gtfs / "REGIONS.json").write_text('["bretagne"]')
    (gtfs / "1.zip.bin").write_bytes(b"zip")
    files = {file.name: file for file in gtfs.iterdir()}
    files["shared/france-latest.osm.pbf"] = base / "france-latest.osm.pbf"
    (gtfs / "MANIFEST.sha256").write_text("".join(
        f"{run_reach.sha256(path)}  {name}\n" for name, path in files.items()
    ))
    assert run_reach.find_bundle(inputs) == gtfs
    code, _, links = run_reach.verify_bundle(gtfs, inputs)
    assert code == gtfs / "aequitas-code.tar.gz.bin"
    assert links[Path("raw/france/france-latest.osm.pbf")] == base / "france-latest.osm.pbf"
    assert links[Path("raw/france/nap_gtfs/1.zip")] == gtfs / "1.zip.bin"


def test_rerun_dry_run_matches_small_stage(
    france_data: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    stage = france_data / "rerun"
    opts = dict(rerun=True, manifest_only=True)
    build_bundle.build_bundle(build_bundle.ROOT, france_data, ["corse"], stage, True, **opts)
    preview = capsys.readouterr().out
    assert not stage.exists()
    build_bundle.build_bundle(build_bundle.ROOT, france_data, ["corse"], stage, False, **opts)
    assert preview == capsys.readouterr().out == (stage / build_bundle.MANIFEST).read_text()
    entries = run_reach.manifest_entries(stage / build_bundle.MANIFEST)
    assert {name for name, (path, _) in entries.items() if path.startswith("shared/")} == {
        "france-latest.osm.pbf", "corsica.zip.bin", "national.zip.bin",
    }
    assert {path.name for path in stage.iterdir()} == {
        build_bundle.MANIFEST, *(name for name in entries if not build_bundle.large_input(name)),
    }
    assert (stage / "iris_origins.parquet").is_symlink()
    assert (stage / "iris_2sfca.parquet").is_symlink()


def test_rerun_resolves_duplicate_names_and_reports_bad_inputs(france_data: Path) -> None:
    inputs = france_data / "input"
    bundle = inputs / "datasets/owner/fresh"
    bundle.parent.mkdir(parents=True)
    build_bundle.build_bundle(build_bundle.ROOT, france_data, ["corse"], bundle, False, rerun=True)
    stale = inputs / "a-stale"
    stale.mkdir()
    for name in (run_reach.MANIFEST, run_reach.REGIONS_FILE, "iris_2sfca.parquet",
                 "corsica.zip.bin", "national.zip.bin", "france-latest.osm.pbf"):
        (stale / name).write_bytes(b"stale")
    (inputs / "b-mount").symlink_to(france_data / "raw/france", target_is_directory=True)
    gtfs = inputs / "datasets/owner/gtfs-p02"
    gtfs.mkdir()
    for name in ("corsica.zip", "national.zip"):
        (gtfs / f"{name}.bin").symlink_to(france_data / "raw/france/nap_gtfs" / name)

    fingerprint = run_reach.sha256(bundle / run_reach.MANIFEST)
    assert run_reach.find_bundle(inputs, fingerprint) == bundle
    _, regions, links = run_reach.verify_bundle(bundle, inputs)
    assert regions == bundle / run_reach.REGIONS_FILE
    assert links[Path("processed/france/iris_2sfca.parquet")] == bundle / "iris_2sfca.parquet"
    pbf = Path("raw/france/france-latest.osm.pbf")
    assert links[pbf] == inputs / "b-mount/france-latest.osm.pbf"
    assert links[Path("raw/france/nap_gtfs/corsica.zip")] == gtfs / "corsica.zip.bin"

    (gtfs / "corsica.zip.bin").unlink()
    (gtfs / "national.zip.bin").unlink()
    (stale / "national.zip.bin").unlink()
    with pytest.raises(ValueError) as failure:
        run_reach.verify_bundle(bundle, inputs)
    message = str(failure.value)
    assert "Checksum mismatch: shared/corsica.zip.bin (expected SHA-256 " in message
    assert str(stale / "corsica.zip.bin") in message
    assert "Missing file: shared/national.zip.bin (expected SHA-256 " in message


@pytest.mark.parametrize(("status", "message"), [
    (1, "404 Client Error: Not Found"),
    (1, "403 Client Error: Forbidden"),
    (0, "Dataset owner/absent not found"),
])
def test_audit_distinguishes_pagination_missing_and_unverified(
    france_data: Path, monkeypatch: pytest.MonkeyPatch, status: int, message: str,
) -> None:
    stage = france_data / "rerun"
    build_bundle.build_bundle(build_bundle.ROOT, france_data, ["corse"], stage, False, rerun=True)
    pbf = france_data / "raw/france/france-latest.osm.pbf"
    calls = []

    def mock_cli(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        assert command[:3] == ["kaggle", "datasets", "files"]
        calls.append(command)
        ref = command[3]
        if ref.endswith("/absent"):
            return subprocess.CompletedProcess(command, status, message, "")
        if "--page-token" in command:
            output = f"name,size,sha256\nfrance-latest.osm.pbf,12,{run_reach.sha256(pbf)}\n"
        else:
            output = "Next Page Token = second\nname,size\ncorsica.zip.bin,11\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(rerun.subprocess, "run", mock_cli)
    report = rerun.audit(stage / build_bundle.MANIFEST, ["owner/existing", "owner/absent"])
    assert report["matched"] == {"france-latest.osm.pbf": ["owner/existing"]}
    assert report["listed_unverified"] == {"corsica.zip.bin": ["owner/existing"]}
    assert report["missing"] == ["national.zip.bin"]
    assert report["unknown"] == []
    assert report["listing_errors"] == {}
    assert report["absent_datasets"] == ["owner/absent"]
    assert report["datasets"] == ["owner/existing"]
    assert calls[1][-2:] == ["--page-token", "second"]


def test_rerun_stages_missing_feeds_and_attaches_parts(
    france_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = france_data / "raw/france"
    schedule = france_data / "processed/france/fr3_cache/schedule.json"
    schedule_data = json.loads(schedule.read_text())
    missing = {f"feed-{index:03}.zip.bin" for index in range(143)}
    for name in missing:
        filename = name.removesuffix(".bin")
        schedule_data["feeds"][filename] = schedule_data["feeds"]["corsica.zip"]
        (raw / "nap_gtfs" / filename).write_text(filename)
    schedule.write_text(json.dumps(schedule_data))
    regions = list(rerun.REGION_NAME_BY_SLUG)
    original = france_data / "original"
    build_bundle.build_bundle(build_bundle.ROOT, france_data, regions, original, False, rerun=True)

    def mock_cli(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        assert command[:3] == ["kaggle", "datasets", "files"]
        if command[3] == "owner/absent":
            return subprocess.CompletedProcess(command, 1, "", "403 Forbidden")
        assert command[3] == "owner/existing"
        if "--page-token" not in command:
            output = "Next Page Token = more\nname,size\nfrance-latest.osm.pbf,12\n"
        else:
            assert command[-2:] == ["--page-token", "more"]
            output = "name,size\ncorsica.zip.bin,11\nnational.zip.bin,12\nbrittany.zip.bin,12\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    with monkeypatch.context() as patch:
        patch.setattr(rerun.subprocess, "run", mock_cli)
        report = rerun.audit(original / build_bundle.MANIFEST, ["owner/existing", "owner/absent"])
        assert set(report["missing"]) == missing
        assert report["unknown"] == []
    audit_file = france_data / "audit.json"
    audit_file.write_text(json.dumps(report))
    mounts = france_data / "mounts"
    stage = mounts / "fresh"
    build_bundle.build_bundle(build_bundle.ROOT, france_data, regions, stage, False, rerun=True,
                              include_missing=audit_file)
    manifest = stage / build_bundle.MANIFEST
    entries = run_reach.manifest_entries(manifest)
    assert all(entries[name][0].startswith("shared/") for name in report["listed_unverified"])
    for name in missing:
        relative, digest = entries[name]
        path = stage / relative
        assert path.is_symlink()
        assert path.resolve() == raw / "nap_gtfs" / name.removesuffix(".bin")
        assert run_reach.sha256(path) == digest
    parts = sorted(stage.glob("part-*"))
    assert [part.name for part in parts] == ["part-02", "part-03", "part-04"]
    for folder in [stage, *parts]:
        assert sum(path.is_file() for path in folder.iterdir()) <= 50
    for part in parts:
        part.rename(mounts / f"fresh-p{part.name.removeprefix('part-')}")
    existing = mounts / "existing"
    existing.mkdir()
    inventory = france_data / "inventory.txt"
    inventory.write_text("".join(
        f"owner/existing {name}\n" for name in report["listed_unverified"]
    ))
    for name in report["listed_unverified"]:
        source = raw / name
        if name.endswith(".bin"):
            source = raw / "nap_gtfs" / name.removesuffix(".bin")
        (existing / name).symlink_to(source)
    audit_file.write_text(json.dumps(rerun.audit(manifest, [], inventory)))
    assert not rerun.missing_coverage(json.loads(audit_file.read_text()))
    digest = run_reach.sha256(manifest)
    assert run_reach.find_bundle(mounts, digest) == stage
    _, _, links = run_reach.verify_bundle(stage, mounts)
    assert sum(path.name.endswith(".zip.bin") for path in links.values()) == 146

    def mock_queue(kernels: dict, datasets: list[str], fingerprint: str, watch: list[str]) -> dict:
        assert datasets == ["owner/fresh", "owner/fresh-p02", "owner/fresh-p03", "owner/fresh-p04",
                            "owner/existing"]
        assert fingerprint == digest
        return dict.fromkeys(kernels, "complete")

    monkeypatch.setattr(rerun, "LOG", france_data / "queue.log")
    monkeypatch.setattr(rerun, "queue", mock_queue)
    assert rerun.submit(argparse.Namespace(
        stage=stage, dataset="owner/fresh", audit=audit_file, verify_on_kaggle=True,
        kernel_prefix="test-rerun", watch=[],
    )) == 0

    audit_file.write_text(json.dumps({**report, "manifest_sha256": "0" * 64}))
    rejected = france_data / "rejected"
    with pytest.raises(ValueError, match="Audit does not match the rerun inputs"):
        build_bundle.build_bundle(build_bundle.ROOT, france_data, regions, rejected, False,
                                  rerun=True, include_missing=audit_file)
    assert not rejected.exists()


def test_audit_leaves_failed_listings_unknown(
    france_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = france_data / "rerun"
    build_bundle.build_bundle(build_bundle.ROOT, france_data, ["corse"], stage, False, rerun=True)

    def mock_cli(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, 1, "", "DNS lookup failed")

    monkeypatch.setattr(rerun.subprocess, "run", mock_cli)
    report = rerun.audit(stage / build_bundle.MANIFEST, ["owner/existing"])
    assert report["listing_errors"] == {"owner/existing": "listing failed: DNS lookup failed"}
    assert report["missing"] == []
    assert report["unknown"] == ["corsica.zip.bin", "france-latest.osm.pbf", "national.zip.bin"]


@pytest.mark.parametrize("watch", [[], ["owner/older-job"]])
def test_queue_runs_thirteen_regional_kernels_at_most_five_at_a_time(
    monkeypatch: pytest.MonkeyPatch, watch: list[str],
) -> None:
    kernels = {f"owner/fr-rerun-{slug}": slug for slug in rerun.REGION_NAME_BY_SLUG}
    datasets = ["owner/fresh", "owner/old-p02"]
    digest = "a" * 64
    clock = 0
    active = dict.fromkeys(watch, 0)
    pushes, sleeps = [], []
    retired = {}
    rate_limited = False
    peak = len(active)
    failure = next(iter(kernels))

    def sleep(seconds: int) -> None:
        nonlocal clock
        sleeps.append(seconds)
        clock += seconds

    def mock_cli(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        nonlocal peak, rate_limited
        assert command[:2] == ["kaggle", "kernels"]
        if command[2] == "push":
            folder = Path(command[command.index("-p") + 1])
            spec = json.loads((folder / "kernel-metadata.json").read_text())
            ref = spec["id"]
            assert spec["dataset_sources"] == datasets
            assert spec["is_private"] and not spec["enable_gpu"]
            assert command[-2:] == ["--timeout", "43200"]
            script = (folder / spec["code_file"]).read_text()
            assert f"REGIONS_OVERRIDE = {[kernels[ref]]!r}" in script
            assert f"BUNDLE_MANIFEST_SHA256 = {digest!r}" in script
            if not rate_limited:
                rate_limited = True
                return subprocess.CompletedProcess(command, 1, "", "429 Client Error")
            pushes.append((ref, clock))
            assert ref not in active
            active[ref] = clock
            peak = max(peak, len(active))
            assert len(active) <= 5
            return subprocess.CompletedProcess(command, 0, "Kernel successfully pushed.", "")
        ref = command[3]
        state = "running"
        if clock - active[ref] >= 600:
            state = "error" if ref == failure else "complete"
            retired[ref] = clock
            del active[ref]
        return subprocess.CompletedProcess(
            command, 0, f'{ref} has status "KernelWorkerStatus.{state.upper()}"', "",
        )

    monkeypatch.setattr(rerun.time, "sleep", sleep)
    monkeypatch.setattr(rerun.subprocess, "run", mock_cli)
    results = rerun.queue(kernels, datasets, digest, watch)
    assert peak == 5
    assert [ref for ref, _ in pushes] == list(kernels)
    assert pushes[5 - len(watch)][1] == min(retired.values())
    assert sleeps[:2] == [300, 300]  # 429 retry, then first status poll.
    assert results == {ref: "error" if ref == failure else "complete" for ref in kernels}
