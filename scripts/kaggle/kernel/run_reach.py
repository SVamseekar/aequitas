"""Run a France reach or warehouse bundle on Kaggle CPU."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import traceback
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

WORKING = Path("/kaggle/working")
INPUT = Path("/kaggle/input")
MANIFEST = "MANIFEST.sha256"
REGIONS_OVERRIDE: list[str] | None = None
BUNDLE_MANIFEST_SHA256: str | None = None
SHARED = "shared/"
CODE = "aequitas-code.tar.gz.bin"
REGIONS_FILE = "REGIONS.json"
WAREHOUSE_FILE = "WAREHOUSE.json"
WAREHOUSE_MODE = False
WAREHOUSE_WORKER: str | None = None
CHECKPOINTS = "checkpoints"
# Leave time for cleanup and output collection before Kaggle's 12-hour cutoff.
RUN_SECONDS = 11 * 3600 + 45 * 60
JAVA_ASSETS = (
    "https://api.adoptium.net/v3/assets/latest/21/hotspot"
    "?architecture=x64&heap_size=normal&image_type=jre&os=linux&vendor=eclipse"
)
OSMIUM = (
    "osmium==4.3.1 --hash=sha256:2ca8d9ab7595b17cc0eba608a5de66ee346ee1eacb32634688aa808f5b3bdbc7"
)
EXCEL_PINS = (
    "openpyxl==3.1.5 --hash=sha256:"
    "5282c12b107bffeef825f4617dc029afaf41d0ea60823bbb665ef3079dc79de2\n"
    "et-xmlfile==2.0.0 --hash=sha256:"
    "7a91720bc756843502c3b7504c77b8fe44217c85c537d85037f0f536151b2caa"
)
WAREHOUSE_NAME = "aequitas_france.duckdb"
# Scheme screen and the service and route tables it was rebuilt from, for the Mac to install.
REBUILT_DIR = "rebuilt-processed-france"
REBUILT_REQUIRED = ("schemes.parquet", "iris_table_bus.parquet", "iris_table_all.parquet")
REBUILT_OPTIONAL = ("route_*.parquet", "route_tables_*.key.json", "gtfs_reference_dates_*.json")

def java_max_memory(meminfo: str = "/proc/meminfo") -> str:
    """75% of the machine's RAM for R5, so it fits whatever Kaggle grants (16 or 30 GB)."""
    try:
        for line in Path(meminfo).read_text().splitlines():
            if line.startswith("MemTotal:"):
                return f"{max(2, int(int(line.split()[1]) * 0.75 / 1024 / 1024))}G"
    except OSError:
        pass
    return "12G"


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def mounted_files(inputs: Path) -> Iterator[Path]:
    # Kaggle can expose mounted directories through symlinks. Visit each tree once.
    visited = set()
    for directory, subdirs, filenames in os.walk(inputs, followlinks=True):
        folder = Path(directory)
        real = folder.resolve()
        if real in visited:
            subdirs.clear()
            continue
        visited.add(real)
        subdirs.sort()
        yield from (folder / name for name in sorted(filenames))


def find_bundle(
    inputs: Path, expected_digest: str | None = None, *, spec: str = REGIONS_FILE,
) -> Path:
    bundles = {}
    for manifest in mounted_files(inputs):
        if manifest.name != MANIFEST:
            continue
        if not (manifest.parent / spec).is_file():
            continue
        if expected_digest is None or sha256(manifest) == expected_digest:
            bundles.setdefault(manifest.parent.resolve(), manifest.parent)
    candidates = list(bundles.values())
    if expected_digest is None and len(candidates) > 1:
        shared = [b for b in candidates if SHARED in (b / MANIFEST).read_text()]
        if len(shared) == 1:
            return shared[0]
    if len(candidates) != 1:
        raise ValueError(
            f"Expected one France bundle with {spec} under {inputs} for manifest "
            f"{expected_digest or '(legacy)'}, found {len(candidates)}"
        )
    return candidates[0]


def manifest_entries(
    path: Path, *, spec: str | None = REGIONS_FILE,
) -> dict[str, tuple[str, str]]:
    entries = {}
    for line in path.read_text().splitlines():
        match = re.fullmatch(
            r"([0-9a-f]{64})  ((?:shared/|part-[0-9]{2}/)?([A-Za-z0-9_-][A-Za-z0-9_.-]*))",
            line,
        )
        if match is None:
            raise ValueError(f"Invalid manifest entry: {line!r}")
        digest, name, filename = match.groups()
        if filename in entries:
            raise ValueError(f"Duplicate manifest filename: {filename}")
        entries[filename] = (name, digest)
    if spec is not None:
        for required in (CODE, spec):
            if required not in entries:
                raise ValueError(f"Missing manifest entry: {required}")
    return entries


def resolve_mounts(bundle: Path, inputs: Path, spec: str) -> dict[str, Path]:
    entries = manifest_entries(bundle / MANIFEST, spec=spec)
    candidates: dict[str, list[Path]] = {name: [] for name in entries}
    for source in mounted_files(inputs):
        if source.name in entries and source.is_file():
            candidates[source.name].append(source)

    files = {}
    errors = []
    for filename, (name, digest) in entries.items():
        # Prefer the manifest's dataset for local entries, including the fresh parquets.
        matches = candidates[filename]
        if not matches:
            errors.append(f"Missing file: {name} (expected SHA-256 {digest})")
            continue
        mismatches = []
        for source in sorted(matches, key=lambda path: path.parent != bundle):
            try:
                actual = sha256(source)
            except OSError as exc:
                mismatches.append(f"{source}: {exc}")
                continue
            if actual == digest:
                files[filename] = source
                break
            mismatches.append(f"{source}: {actual}")
        else:
            errors.append(
                f"Checksum mismatch: {name} (expected SHA-256 {digest}; "
                f"candidates: {', '.join(mismatches)})"
            )
    if errors:
        raise ValueError("France bundle verification failed:\n" + "\n".join(errors))
    return files


def verify_bundle(bundle: Path, inputs: Path | None = None) -> tuple[Path, Path, dict[Path, Path]]:
    files = resolve_mounts(bundle, inputs if inputs is not None else bundle.parent, REGIONS_FILE)
    code = files.pop(CODE)
    region_file = files.pop(REGIONS_FILE)
    links = {}
    for name, source in files.items():
        if name.endswith(".zip.bin"):
            relative = Path("raw/france/nap_gtfs", name.removesuffix(".bin"))
        elif name == "france-latest.osm.pbf":
            relative = Path("raw/france", name)
        elif name == "schedule.json":
            relative = Path("processed/france/fr3_cache", name)
        elif name.endswith(".parquet"):
            relative = Path("processed/france", name)
        else:
            raise ValueError(f"Unexpected bundle input: {name}")
        links[relative] = source
    return code, region_file, links


def install_java(work: Path, env: dict[str, str]) -> None:
    command = ["curl", "--fail", "--silent", "--show-error", "--location", "--retry", "3"]
    assets = subprocess.check_output([*command, JAVA_ASSETS], env=env)
    package = json.loads(assets)[0]["binary"]["package"]
    archive = work / "tmp/java.tar.gz"
    subprocess.run([*command, "-o", str(archive), package["link"]], env=env, check=True)
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != package["checksum"]:
            raise ValueError("Java 21 archive checksum mismatch")
    java = work / "java"
    with tarfile.open(archive) as tar:
        tar.extractall(java, filter="data")
    archive.unlink()
    java_home, = (path.parent for path in java.glob("*/release"))
    env.update(JAVA_HOME=str(java_home), PATH=f"{java_home / 'bin'}:{env['PATH']}")


def install_runtime(
    work: Path, code: Path, env: dict[str, str], *, warehouse: bool = False,
) -> tuple[Path, Path]:
    setup_tmp = work / "tmp"
    setup_tmp.mkdir()
    env.update(TMPDIR=str(setup_tmp), UV_PYTHON_INSTALL_DIR=str(work / "python"), UV_NO_CACHE="1")
    if not warehouse:
        install_java(work, env)
    uv = shutil.which("uv", path=env["PATH"])
    if uv is None:
        bootstrap = work / "uv"
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--no-deps", "--no-cache-dir",
             "--target", str(bootstrap), "uv==0.10.8"],
            env=env, check=True,
        )
        uv = str(bootstrap / "bin/uv")

    project = work / "code"
    with tarfile.open(code, "r:gz") as tar:
        tar.extractall(project, filter="data")
    venv = work / "venv"
    subprocess.run([uv, "venv", "--python", "3.12", str(venv)], cwd=project, env=env, check=True)
    python = venv / "bin/python"
    # The unrelated sentence-transformers branch pulls in Torch and CUDA wheels on Linux.
    requirements = subprocess.check_output(
        [uv, "export", "--frozen", "--no-dev", "--no-emit-project",
         "--prune", "sentence-transformers", *([] if warehouse else ["--extra", "reach"])],
        cwd=project, env=env, text=True,
    )
    pins = work / "requirements.txt"
    # Excel readers for the FR-1 sources and pyosmium for FR-3 are outside the lock.
    pins.write_text(requirements.rstrip() + "\n" + (EXCEL_PINS if warehouse else OSMIUM) + "\n")
    subprocess.run(
        [uv, "pip", "sync", "--python", str(python), "--require-hashes", "--only-binary", ":all:",
         str(pins)],
        cwd=project, env=env, check=True,
    )
    return project, python


def reach_command(python: Path, region: str) -> list[str]:
    return [str(python), "-u", "-m", "aequitas.france.reach", "--region", region]


def status(out: Path, region: str, state: str, exit_code: int | None, error: str = "") -> None:
    target = out / "status" / f"{region}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_suffix(".tmp")
    staged.write_text(json.dumps({
        "region": region,
        "state": state,
        "exit_code": exit_code,
        "error": error or None,
        "updated_at": datetime.now(UTC).isoformat(),
    }, indent=2) + "\n")
    staged.replace(target)
    print(f"{region}: {state}" + (f" ({error})" if error else ""), flush=True)


def restore_checkpoints(inputs: Path, out: Path, regions: list[str]) -> None:
    """Copy published SQLite checkpoints from a previous output mounted as input."""
    published = f"{out.name}/{CHECKPOINTS}"
    previous_outputs = [
        *inputs.glob(f"*/{published}"),
        *inputs.glob(f"notebooks/*/*/{published}"),
        *inputs.glob(f"datasets/*/*/{published}"),
    ]
    for previous in previous_outputs:
        for region in regions:
            target_dir = out / CHECKPOINTS / region
            for checkpoint in (previous / region).glob("*/origins.sqlite3"):
                key = checkpoint.parent.name
                target = target_dir / key
                if not re.fullmatch(r"[0-9a-f]{64}", key) or target.exists():
                    continue
                target_dir.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=target_dir) as temp:
                    staged = Path(temp) / key
                    staged.mkdir()
                    filenames = ("origins.sqlite3", "origins.sqlite3-journal", "gtfs_excluded.json")
                    for name in filenames:
                        source = checkpoint.with_name(name)
                        if source.is_file():
                            shutil.copyfile(source, staged / name)
                    staged.replace(target)


def run_regions(
    regions: list[str],
    work: Path,
    out: Path,
    project: Path,
    python: Path,
    inputs: dict[Path, Path],
    env: dict[str, str],
    deadline: float,
) -> int:
    logs = out / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    result_code = 0
    for region in regions:
        log_path = logs / f"{region}.log"
        code, error = None, ""
        with log_path.open("wb") as log:
            status(out, region, "running", None)
            try:
                with TemporaryDirectory(prefix=f"{region}-", dir=work) as temp:
                    run = Path(temp)
                    data = run / "data"
                    scratch, config, cache = (run / name for name in ("tmp", "config", "cache"))
                    for directory in (scratch, config, cache, data):
                        directory.mkdir()
                    (config / "r5py.yml").write_text(
                        f"max-memory: {java_max_memory()}\ntemporary-directory: {scratch}\n"
                    )
                    timings = logs / region
                    timings.mkdir(exist_ok=True)
                    (data / "logs").symlink_to(timings, target_is_directory=True)
                    for relative, source in inputs.items():
                        target = data / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.symlink_to(source)
                    checkpoints = out / CHECKPOINTS / region
                    checkpoints.mkdir(parents=True, exist_ok=True)
                    minute_cache = data / "processed/france/fr3_cache/origin-minutes-v1"
                    minute_cache.mkdir(parents=True, exist_ok=True)
                    (minute_cache / region).symlink_to(
                        checkpoints.resolve(), target_is_directory=True
                    )
                    run_env = dict(
                        env, AEQUITAS_DATA_DIR=str(data), PYTHONPATH=str(project / "src"),
                        TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch),
                        XDG_CONFIG_HOME=str(config), APPDATA=str(config),
                        XDG_CACHE_HOME=str(cache), LOCALAPPDATA=str(cache),
                        JAVA_TOOL_OPTIONS="-XX:ActiveProcessorCount=4",
                        OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1",
                    )
                    remaining = deadline - time.monotonic()
                    command = reach_command(python, region)
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, 0)
                    code = subprocess.run(
                        command, cwd=project, env=run_env, stdout=log, stderr=subprocess.STDOUT,
                        timeout=remaining, check=False,
                    ).returncode
                    processed = data / "processed/france"
                    result = processed / "reach" / region / "reach_france.parquet"
                    if code == 0:
                        target = out / "reach" / region / result.name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        result.replace(target)
                    for audit in (processed / "fr3_cache").glob(f"*/{region}/gtfs_excluded.json"):
                        audit.replace(timings / audit.name)
                    if code:
                        error = f"reach exited {code}; see {log_path.name}"
            except subprocess.TimeoutExpired:
                code, error = 124, "Kaggle session time budget exhausted"
            except OSError as exc:
                if code in (None, 0):
                    code = 1
                error = str(exc)
            if error:
                log.write(f"\n{error}\n".encode())
        status(out, region, "failed" if error else "succeeded", code, error)
        if error:
            result_code = max(result_code, 124 if code == 124 else 1)
            # Failed Kaggle versions may expose the console but lack downloadable files.
            with log_path.open("rb") as log:
                log.seek(max(0, log_path.stat().st_size - 4096))
                print(log.read().decode(errors="replace"), file=sys.stderr, flush=True)
    return result_code


def verify_warehouse(bundle: Path, inputs: Path) -> tuple[Path, str, dict[Path, Path]]:
    files = resolve_mounts(bundle, inputs, WAREHOUSE_FILE)
    code = files.pop(CODE)
    spec = json.loads(files.pop(WAREHOUSE_FILE).read_text())
    revision = spec["revision"]
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Expected a full Git commit in WAREHOUSE.json")
    if files.keys() != spec["inputs"].keys():
        raise ValueError("WAREHOUSE.json inputs must match the manifest")
    links = {}
    for name, source in files.items():
        relative = Path(spec["inputs"][name]["path"])
        if (
            relative.parts[:2] not in {("raw", "france"), ("processed", "france")}
            or len(relative.parts) < 3 or ".." in relative.parts or relative in links
        ):
            raise ValueError(f"Invalid or duplicate warehouse input path: {relative}")
        links[relative] = source
    return code, revision, links


def export_rebuilt_schemes(processed: Path, destination: Path) -> None:
    """Copy the in-kernel scheme rebuild and its inputs. Staged files stay links."""
    schemes = processed / "schemes.parquet"
    if not schemes.is_file() or schemes.is_symlink():
        return
    files = [processed / name for name in REBUILT_REQUIRED]
    missing = [path.name for path in files if not path.is_file() or path.is_symlink()]
    if missing:
        raise FileNotFoundError(f"Rebuilt schemes.parquet lacks its rebuilt inputs: {missing}")
    for pattern in REBUILT_OPTIONAL:
        files += sorted(path for path in processed.glob(pattern) if not path.is_symlink())
    destination.mkdir()
    for path in files:
        shutil.copy2(path, destination / path.name)
    print(f"Rebuilt scheme screen exported to {destination}", flush=True)


def run_warehouse(out: Path, deadline: float) -> None:
    if WAREHOUSE_WORKER is None:
        raise ValueError("Prepare a warehouse kernel before running it")
    bundle = find_bundle(INPUT, BUNDLE_MANIFEST_SHA256, spec=WAREHOUSE_FILE)
    code, revision, links = verify_warehouse(bundle, INPUT)
    # verify_warehouse checked WAREHOUSE.json against the pinned manifest.
    plan = json.loads((bundle / WAREHOUSE_FILE).read_text()).get("scheme_rebuild")
    opening_year = "" if plan is None else str(int(plan["opening_year"]))
    with TemporaryDirectory(prefix=".warehouse-", dir=WORKING) as temp:
        work = Path(temp)
        data = work / "data"
        for relative, source in links.items():
            target = data / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source)
        env = dict(os.environ, OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")
        project, python = install_runtime(work, code, env, warehouse=True)
        env.update(AEQUITAS_DATA_DIR=str(data), PYTHONPATH=str(project / "src"))
        command = [str(python), "-u", "-c", WAREHOUSE_WORKER, str(out), revision, opening_year]
        try:
            subprocess.run(command, cwd=project, env=env, check=True,
                           timeout=max(0, deadline - time.monotonic()))
        finally:
            for report in (data / "logs/timings").glob("france-*.json"):
                report.replace(out / "timings.json")
        export_rebuilt_schemes(data / "processed/france", out / REBUILT_DIR)
        for name in (WAREHOUSE_NAME, "iris_access_bands.parquet", "timings.json"):
            if not (out / name).is_file():
                raise FileNotFoundError(f"Warehouse build did not write {name}")


def main() -> int:
    deadline = time.monotonic() + RUN_SECONDS
    out = WORKING / "out"
    out.mkdir(parents=True, exist_ok=True)
    regions = []
    try:
        if WAREHOUSE_MODE:
            run_warehouse(out, deadline)
            return 0
        bundle = find_bundle(INPUT, BUNDLE_MANIFEST_SHA256)
        code, region_file, inputs = verify_bundle(bundle, INPUT)
        regions = json.loads(region_file.read_text())
        if REGIONS_OVERRIDE:
            missing = set(REGIONS_OVERRIDE) - set(regions)
            if missing:
                raise ValueError(f"Regions not in bundle: {sorted(missing)}")
            regions = list(REGIONS_OVERRIDE)
        if (
            not isinstance(regions, list) or not regions
            or not all(
                isinstance(slug, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug)
                for slug in regions
            )
            or len(regions) != len(set(regions))
        ):
            regions = []
            raise ValueError("REGIONS.json must be a nonempty list of unique region slugs")
        for region in regions:
            status(out, region, "pending", None)
        restore_checkpoints(INPUT, out, regions)
        with TemporaryDirectory(prefix=".reach-", dir=WORKING) as temp:
            work = Path(temp)
            env = os.environ.copy()
            project, python = install_runtime(work, code, env)
            result = run_regions(regions, work, out, project, python, inputs, env, deadline)
        if result == 124:
            print(
                "Time budget reached. Attach this run's output to resume from checkpoints.",
                flush=True,
            )
            # Kaggle may withhold outputs for failed runs. Per-region status retains exit 124.
            return 0
        return result
    except Exception:
        trace = traceback.format_exc()
        (out / "runner-error.log").write_text(trace)
        print(trace, file=sys.stderr, flush=True)
        for region in regions:
            path = out / "status" / f"{region}.json"
            state = json.loads(path.read_text())["state"] if path.is_file() else "pending"
            if state in {"pending", "running"}:
                status(out, region, "failed", None, "Runner stopped; see runner-error.log")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
