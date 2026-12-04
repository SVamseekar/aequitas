"""Stage the committed FR-3 code and its read-only inputs for Kaggle."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from aequitas.core.datastore import data_dir
from aequitas.france import reach

ROOT = Path(__file__).resolve().parents[2]
CODE = "aequitas-code.tar.gz.bin"
REGIONS_FILE = "REGIONS.json"
MANIFEST = "MANIFEST.sha256"
MAX_DATASET_FILES = 50
RERUN_COMMIT: str | None = None  # pin a commit; None = current HEAD


def large_input(name: str) -> bool:
    return name == "france-latest.osm.pbf" or name.endswith(".zip.bin")


def select_inputs(data: Path, regions: list[str]) -> dict[str, Path]:
    raw, processed = data / "raw/france", data / "processed/france"
    schedule = processed / "fr3_cache/schedule.json"
    origins = reach.load_origins(processed)
    inputs = {
        path.name: path
        for path in (
            raw / "france-latest.osm.pbf",
            schedule,
            processed / "iris_table.parquet",
            processed / "iris_2sfca.parquet",
            *(processed / f"destinations_{kind}.parquet" for kind in reach.DEST_TYPES),
        )
    }
    pieces = processed / reach.ORIGINS_FILE
    if pieces.is_file():
        inputs[pieces.name] = pieces

    feeds = json.loads(schedule.read_text())["feeds"]
    for slug in regions:
        located = origins.loc[origins.region.eq(slug) & reach.metropolitan(origins)]
        if located.empty:
            continue
        west, south, east, north = reach.routing_bounds(located)
        for name, row in feeds.items():
            if "bounds" not in row:
                continue
            w, s, e, n = row["bounds"]
            if e < west or w > east or n < south or s > north:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.zip", name):
                raise ValueError(f"Unexpected GTFS filename in {schedule}: {name!r}")
            inputs[f"{name}.bin"] = raw / "nap_gtfs" / name

    missing = [str(path) for path in inputs.values() if not path.is_file()]
    if missing:
        raise FileNotFoundError("Missing France reach inputs:\n" + "\n".join(missing))
    return inputs


def shard_paths(names: Iterable[str]) -> list[Path]:
    # Root also contains the code, region list and manifest. Kaggle skips directories.
    result = []
    for index, name in enumerate(names, start=3):
        part = index // MAX_DATASET_FILES + 1
        result.append(Path(name) if part == 1 else Path(f"part-{part:02d}", name))
    return result


def archive_code(
    repo: Path, destination: BinaryIO | None, revision: str = "HEAD",
) -> tuple[int, str]:
    # Restrict the archive to project code and packaging files. HEAD also tracks data.
    command = [
        "git", "archive", "--format=tar.gz", revision, "--",
        "src", "pyproject.toml", "uv.lock", "LICENSE",
    ]
    digest = hashlib.sha256()
    size = 0
    with subprocess.Popen(command, cwd=repo, stdout=subprocess.PIPE) as archive:
        assert archive.stdout is not None
        for chunk in iter(lambda: archive.stdout.read(1024 * 1024), b""):
            size += len(chunk)
            digest.update(chunk)
            if destination is not None:
                destination.write(chunk)
        if archive.wait():
            raise subprocess.CalledProcessError(archive.returncode, command)
    return size, digest.hexdigest()


def build_bundle(repo: Path, data: Path, regions: list[str], out: Path, dry_run: bool,
                 shared: bool = False, *, rerun: bool = False, manifest_only: bool = False,
                 include_missing: Path | None = None) -> None:
    if include_missing is not None and not rerun:
        raise ValueError("--include-missing requires --rerun")
    if rerun:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        if RERUN_COMMIT is not None and head != RERUN_COMMIT:
            raise ValueError(f"France rerun requires HEAD at {RERUN_COMMIT}; found {head}")
    revision = (RERUN_COMMIT or head) if rerun else "HEAD"
    inputs = select_inputs(data, regions)
    if rerun and reach.ORIGINS_FILE not in inputs:
        raise FileNotFoundError(f"France rerun requires current {reach.ORIGINS_FILE}")
    shared_inputs = {}
    if shared:  # big common inputs already on Kaggle: list them by hash only
        shared_inputs = {n: p for n, p in inputs.items() if not n.endswith(".zip.bin")}
        inputs = {n: p for n, p in inputs.items() if n.endswith(".zip.bin")}
    if rerun:
        shared_inputs = {n: p for n, p in inputs.items() if large_input(n)}
        inputs = {n: p for n, p in inputs.items() if not large_input(n)}
    report = None
    missing = set()
    if include_missing is not None:
        report = json.loads(include_missing.read_text())
        missing = set(report["missing"])
        if missing - shared_inputs.keys():
            raise ValueError("Audit lists missing files outside the rerun's shared inputs")
        for name in sorted(missing):
            inputs[name] = shared_inputs.pop(name)
    files = list(zip(shard_paths(inputs), inputs.values(), strict=True))
    region_bytes = (json.dumps(regions, indent=2) + "\n").encode()
    if not dry_run and (out.exists() or out.is_symlink()):
        raise FileExistsError(f"Choose a new staging directory: {out}")

    def manifest(code_hash: str) -> str:
        hashes = {CODE: code_hash, REGIONS_FILE: hashlib.sha256(region_bytes).hexdigest()}
        sources = [(f"shared/{name}", source) for name, source in shared_inputs.items()]
        sources += [(name.as_posix(), source) for name, source in files]
        for name, source in sources:
            with source.open("rb") as stream:
                hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        if report is not None:
            audited = {
                f"shared/{Path(name).name}" if Path(name).name in missing else name: digest
                for name, digest in hashes.items()
            }
            original = "".join(f"{digest}  {name}\n" for name, digest in sorted(audited.items()))
            if hashlib.sha256(original.encode()).hexdigest() != report["manifest_sha256"]:
                raise ValueError("Audit does not match the rerun inputs. Generate a fresh audit.")
        return "".join(f"{digest}  {name}\n" for name, digest in sorted(hashes.items()))

    if dry_run:
        code_size, code_hash = archive_code(repo, None, revision)
        manifest_text = manifest(code_hash)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".kaggle-bundle-", dir=out.parent) as temp:
            stage = Path(temp) / "stage"
            stage.mkdir()
            with (stage / CODE).open("wb") as archive:
                code_size, code_hash = archive_code(repo, archive, revision)
            (stage / REGIONS_FILE).write_bytes(region_bytes)
            for name, source in files:
                target = stage / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(source.resolve(strict=True))
            manifest_text = manifest(code_hash)
            (stage / MANIFEST).write_text(manifest_text)
            stage.rename(out)

    if manifest_only:
        print(manifest_text, end="")
        return
    total = code_size + len(region_bytes) + len(manifest_text.encode())
    print(f"{CODE} ({code_size:,} bytes, git archive HEAD)")
    print(f"{REGIONS_FILE} ({', '.join(regions)})")
    for name, source in files:
        size = source.stat().st_size
        print(f"{name} -> {source} ({size:,} bytes)")
        total += size
    print(MANIFEST)
    print(f"Total: {total / 1e9:.6f} GB ({total:,} bytes)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--regions", nargs="+", choices=[*reach.REGION_NAME_BY_SLUG, "all"], required=True,
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--manifest-only", action="store_true", help="print the SHA-256 manifest")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--shared", action="store_true",
                      help="stage GTFS only; PBF/schedule/parquets come from an attached dataset")
    mode.add_argument("--rerun", action="store_true",
                      help="stage current processed inputs and code; reuse GTFS and PBF")
    parser.add_argument("--include-missing", type=Path, metavar="AUDIT",
                        help="stage shared files reported missing in this rerun audit")
    args = parser.parse_args()
    regions = list(dict.fromkeys(args.regions))
    if "all" in regions:
        regions = list(reach.REGION_NAME_BY_SLUG)
    try:
        build_bundle(ROOT, data_dir(), regions, args.out.expanduser(), args.dry_run, args.shared,
                     rerun=args.rerun, manifest_only=args.manifest_only,
                     include_missing=args.include_missing)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
