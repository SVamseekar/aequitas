"""Run the regions listed in the attached bundle's REGIONS.json on Kaggle CPU."""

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
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

WORKING = Path("/kaggle/working")
INPUT = Path("/kaggle/input")
MANIFEST = "MANIFEST.sha256"
REGIONS_OVERRIDE: list[str] | None = None  # set per kernel by push_regions.sh
SHARED = "shared/"
CODE = "aequitas-code.tar.gz.bin"
REGIONS_FILE = "REGIONS.json"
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



def java_max_memory(meminfo: str = "/proc/meminfo") -> str:
    """75% of the machine's RAM for R5, so it fits whatever Kaggle grants (16 or 30 GB)."""
    try:
        for line in Path(meminfo).read_text().splitlines():
            if line.startswith("MemTotal:"):
                return f"{max(2, int(int(line.split()[1]) * 0.75 / 1024 / 1024))}G"
    except OSError:
        pass
    return "12G"

def find_bundle(inputs: Path) -> Path:
    manifests = [*inputs.glob(f"*/{MANIFEST}"), *inputs.glob(f"datasets/*/*/{MANIFEST}")]
    bundles = {
        path.parent.resolve(): path.parent
        for path in manifests
        if (path.parent / REGIONS_FILE).is_file()
    }
    if len(bundles) > 1:
        # a GTFS-only bundle names its big inputs as shared/<file>; prefer it
        own = [b for b in bundles.values() if SHARED in (b / MANIFEST).read_text()]
        if len(own) == 1:
            return own[0]
    if len(bundles) != 1:
        raise ValueError(f"Expected one France reach bundle under {inputs}, found {len(bundles)}")
    return next(iter(bundles.values()))


def find_shared(filename: str, bundle: Path, inputs: Path = INPUT) -> Path:
    """Locate a shared input in another attached dataset (not the GTFS bundle)."""
    found = [
        path for path in (*inputs.glob(f"*/{filename}"), *inputs.glob(f"datasets/*/*/{filename}"))
        if path.parent.resolve() != bundle.resolve()
    ]
    if not found:
        raise FileNotFoundError(f"Shared input {filename} not found under {inputs}")
    return found[0]


def verify_bundle(bundle: Path, inputs: Path = INPUT) -> tuple[Path, dict[Path, Path]]:
    files = {}
    for line in (bundle / MANIFEST).read_text().splitlines():
        digest, name = line.split("  ", 1)
        if name.startswith(SHARED):
            filename = name.removeprefix(SHARED)
            source = find_shared(filename, bundle, inputs)
            with source.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != digest or filename in files:
                raise ValueError(f"Checksum mismatch or duplicate shared file: {source}")
            files[filename] = source
            continue
        match = re.fullmatch(r"(?:part-([0-9]{2})/)?([A-Za-z0-9_-][A-Za-z0-9_.-]*)", name)
        if not match:
            raise ValueError(f"Invalid manifest path: {name!r}")
        part, filename = match.groups()
        directory = bundle.with_name(f"{bundle.name}-p{part}") if part else bundle
        source = directory / filename
        with source.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != digest or filename in files:
            raise ValueError(f"Checksum mismatch or duplicate bundle file: {source}")
        files[filename] = source
    code = files.pop(CODE)
    files.pop(REGIONS_FILE)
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
    return code, links


def install_runtime(work: Path, code: Path, env: dict[str, str]) -> tuple[Path, Path]:
    setup_tmp = work / "tmp"
    setup_tmp.mkdir()
    env.update(TMPDIR=str(setup_tmp), UV_PYTHON_INSTALL_DIR=str(work / "python"), UV_NO_CACHE="1")
    command = ["curl", "--fail", "--silent", "--show-error", "--location", "--retry", "3"]
    assets = subprocess.check_output([*command, JAVA_ASSETS], env=env)
    package = json.loads(assets)[0]["binary"]["package"]
    archive = setup_tmp / "java.tar.gz"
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
        [uv, "export", "--frozen", "--no-dev", "--extra", "reach", "--no-emit-project",
         "--prune", "sentence-transformers"],
        cwd=project, env=env, text=True,
    )
    pins = work / "requirements.txt"
    # Pyosmium is required for cold FR-3 cuts and is absent from the project lock.
    pins.write_text(requirements.rstrip() + "\n" + OSMIUM + "\n")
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
                    for name in ("origins.sqlite3", "origins.sqlite3-journal", "gtfs_excluded.json"):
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


def main() -> int:
    deadline = time.monotonic() + RUN_SECONDS
    out = WORKING / "out"
    out.mkdir(parents=True, exist_ok=True)
    regions = []
    try:
        bundle = find_bundle(INPUT)
        regions = json.loads((bundle / REGIONS_FILE).read_text())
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
        code, inputs = verify_bundle(bundle, INPUT)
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
