"""Stage committed code and read-only inputs for France reach or warehouse on Kaggle."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

import pandas as pd
import pyarrow.parquet as pq

from aequitas.core.datastore import data_dir
from aequitas.france import reach, utpf
from aequitas.france.constants import (
    COG_GEOGRAPHY_YEAR,
    FR_MODES,
    IRIS_POLYGONS_FILE,
    IRIS_POLYGONS_RECEIPT,
    IRIS_TABLE_FILE,
)
from aequitas.france.demographics import BUS_SERVICE_FILE, ORIGINS_FILE, apply_processed_origins
from aequitas.france.download import pinned_iris_polygons
from aequitas.france.environment_download import (
    COG_DATASET,
    COMMUNE_AREAS_DATASET,
    COMMUNE_AREAS_FILENAME,
)
from aequitas.france.feed_selection import CATALOGUE_NAME, MANIFEST_NAME, select_nap_feeds
from aequitas.france.pipeline import STALE_SCHEME_SERVICE
from aequitas.france.process import verify_weekday_bus_subset
from aequitas.france.schemes import BHNS_ROUTES_CSV, LINKS_CSV, verify_scheme_snapshot

ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT))

from scripts.kaggle.kernel.run_reach import WAREHOUSE_FILE, sha256  # noqa: E402

CODE = "aequitas-code.tar.gz.bin"
REGIONS_FILE = "REGIONS.json"
MANIFEST = "MANIFEST.sha256"
MAX_DATASET_FILES = 50
RERUN_COMMIT: str | None = None  # pin a commit; None = current HEAD
WAREHOUSE_RAW = (
    IRIS_POLYGONS_FILE, IRIS_POLYGONS_RECEIPT, f"fr1_cog_{COG_GEOGRAPHY_YEAR}.csv",
    *(f"fr1_{theme}_2023_melodi.zip"
      for theme in ("population", "employment", "activity", "housing")),
    "fr1_filosofi_disposable_2021.zip", "fr1_fedi_2021.xlsx", "fr1_bpe_counts_2025.zip",
    "fr1_density_2025.xlsx", "iris_centroids.parquet", "fr1_apl.xlsx", "fr1_crime_2025.parquet",
)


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
            processed / IRIS_TABLE_FILE,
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


SCHEME_REBUILD_WHEN = "stale scheme service snapshot"
# schemes.build() inputs that the warehouse does not stage itself, under data/<path>.
SCHEME_REBUILD_REQUIRED = (
    "raw/france/schemes/SOURCES.txt",
    f"raw/france/schemes/{BHNS_ROUTES_CSV}",
    f"raw/france/{utpf.UTPF_SUBDIR}/SOURCE.json",
    f"raw/france/{utpf.UTPF_SUBDIR}/{utpf.NETWORKS_CSV}",
    f"raw/france/{utpf.UTPF_SUBDIR}/{utpf.CROSSWALK_CSV}",
    f"processed/france/{LINKS_CSV}",
)
SCHEME_REBUILD_OPTIONAL = (
    "processed/france/aom_outturn.csv",
    "processed/france/bus_route_scope.csv",
    "raw/france/cerema_aom_2026/base-rt-2026.ods",
)


def scheme_opening_year(schemes: Path) -> int:
    """The single opening year the staged scheme screen was built for."""
    years = pq.read_table(schemes, columns=["opening_year"]).column("opening_year")
    found = {int(year) for year in years.drop_null().to_pylist()}
    if len(found) != 1:
        raise ValueError(f"Expected one opening year in {schemes}; found {sorted(found)}")
    return found.pop()


def scheme_rebuild_inputs(data: Path) -> dict[str, Path]:
    """Files schemes.build() reads beyond the warehouse inputs, by staged name."""
    paths = [data / relative for relative in SCHEME_REBUILD_REQUIRED]
    paths += [
        data / relative for relative in SCHEME_REBUILD_OPTIONAL if (data / relative).is_file()
    ]
    # read_outturn() checks each cited source file against its receipt.
    outturn = data / "processed/france/aom_outturn.csv"
    if outturn.is_file():
        cited = pd.read_csv(outturn, dtype=str, keep_default_na=False, encoding="utf-8-sig")
        sources = data / "raw/france/schemes"
        for name in sorted(set(cited["source_file"])):
            path = sources / name
            if not path.resolve().is_relative_to(sources.resolve()):
                raise ValueError(f"Outturn source outside {sources}: {name}")
            paths.append(path)
    inputs = {}
    for path in paths:
        relative = path.relative_to(data)
        if relative.parts[:3] == ("raw", "france", "schemes"):
            name = "-".join(("schemes", *relative.parts[3:]))
        else:
            name = path.name
        inputs[name] = path
    return inputs


def warehouse_inputs(data: Path, *, allow_missing_schemes: bool = False) -> dict[str, Path]:
    """Select the inputs of the FR-6 processed rebuild, including its NAP fallback."""
    raw, processed = data / "raw/france", data / "processed/france"
    inputs: dict[str, Path] = {}

    def add(path: Path, *, name: str | None = None) -> None:
        filename = name or path.name
        if path.suffix == ".zip":
            filename += ".bin"
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", filename) or filename in inputs:
            raise ValueError(f"Invalid or duplicate warehouse filename: {filename}")
        if not path.is_file():
            raise FileNotFoundError(f"Missing France warehouse input: {path}")
        inputs[filename] = path

    schemes = processed / "schemes.parquet"
    if schemes.is_file():
        add(schemes)
    elif not allow_missing_schemes:
        raise FileNotFoundError(
            f"Missing France warehouse input: {schemes} (scheme screen not built). "
            "Build it or pass --allow-missing-schemes."
        )

    for name in WAREHOUSE_RAW:
        add(raw / name)
    # Only the pinned IGN CONTOURS-IRIS edition matches the RP 2023 IRIS geography.
    pinned_iris_polygons(raw)
    for name in ("grille_densite_7_niveaux_2024.xlsx", COMMUNE_AREAS_FILENAME):
        if (raw / name).is_file():
            add(raw / name)
    area_receipt = raw / COMMUNE_AREAS_DATASET / "latest.json"
    if COMMUNE_AREAS_FILENAME in inputs and area_receipt.is_file():
        add(area_receipt, name=f"{COMMUNE_AREAS_DATASET}-latest.json")
    movements = sorted(raw.glob("fr1_cog_movements_*.csv"))
    if not movements:
        raise FileNotFoundError(f"Missing INSEE commune movements under {raw}")
    for path in movements:
        add(path)
    for aom in (raw / "cerema_aom_2026.bin", raw / "cerema_aom_2026/base-rt-2026.ods"):
        if aom.is_file():
            add(aom)
            break
    pm25 = None
    for dataset in ("ademe", "pm25", COG_DATASET):
        if dataset == COG_DATASET and (pm25 is None or pm25.get("resolution") != "commune"):
            continue
        pointer = raw / dataset / "latest.json"
        if pointer.is_file():
            receipt = json.loads(pointer.read_text())
            filename = receipt["file"]
            if Path(filename).name != filename:
                raise ValueError(f"Invalid snapshot filename in {pointer}")
            add(pointer, name=f"{dataset}-latest.json")
            add(pointer.with_name(filename))
            if dataset == "pm25":
                pm25 = receipt

    add(processed / ORIGINS_FILE)
    for name in ("iris_2sfca.parquet", "reach_france.parquet", "bus_appraisals.yaml"):
        if (processed / name).is_file():
            add(processed / name)
    regional_reach = sorted((processed / "reach").glob("*/reach_france.parquet"))
    for path in regional_reach:
        add(path, name=f"reach-{path.parent.name}.parquet")
    legacy_reach = processed / "access_times.parquet"
    if not regional_reach and "reach_france.parquet" not in inputs and legacy_reach.is_file():
        add(legacy_reach)

    for mode in FR_MODES:
        service = processed / f"iris_table_{mode}.parquet"
        if service.is_file() or schemes.name in inputs:
            add(service)

    # The worker builds service, stops and route tables from GTFS and the staged geography.
    gtfs = raw / "nap_gtfs"
    selection = select_nap_feeds(gtfs)
    if not selection.paths:
        raise FileNotFoundError(f"France service/network build has no active feeds under {gtfs}")
    if schemes.name in inputs:
        areas_by_mode = {
            mode: pd.read_parquet(inputs[f"iris_table_{mode}.parquet"]) for mode in FR_MODES
        }
        verify_weekday_bus_subset(areas_by_mode)
        try:
            verify_scheme_snapshot(schemes, areas_by_mode=areas_by_mode, selection=selection)
        except ValueError as exc:
            # Only a stale service pin is staged: the kernel rebuilds that case (FR-09a).
            # Any other staleness (appraisal method, missing screens) still stops here.
            if not str(exc).startswith(STALE_SCHEME_SERVICE):
                raise
            print(f"{exc} The kernel rebuilds it from its own service tables.", file=sys.stderr)
    if "iris_2sfca.parquet" in inputs:
        if BUS_SERVICE_FILE not in inputs:
            add(processed / BUS_SERVICE_FILE)
        bus_areas = pd.read_parquet(inputs[BUS_SERVICE_FILE])
        scores = pd.read_parquet(inputs["iris_2sfca.parquet"])
        demand = apply_processed_origins(bus_areas, processed)
        reach.verify_sfca_snapshot(scores, demand, selection)
    for name in (CATALOGUE_NAME, MANIFEST_NAME):
        if (raw / name).is_file():
            add(raw / name)
    if schemes.name in inputs:
        # The kernel rebuilds schemes.parquet when its own service tables differ (FR-09a).
        scheme_opening_year(schemes)
        for name, path in scheme_rebuild_inputs(data).items():
            if inputs.get(name) != path:  # the Cerema ODS may already be the AOM input
                add(path, name=name)
    # Some dated candidates contribute to the weekday vote before being rejected.
    feeds = {path.name for path in selection.paths}
    feeds.update(
        name for name, row in selection.records.items()
        if row["reference_day_departures"] is not None
    )
    for name in sorted(feeds):
        add(gtfs / name)
    return inputs


def build_warehouse_bundle(
    repo: Path, data: Path, out: Path, *, dry_run: bool = False, manifest_only: bool = False,
    reuse: bool = False, datasets: list[str] | None = None, allow_missing_schemes: bool = False,
) -> None:
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True,
    ).strip()
    inputs = warehouse_inputs(data, allow_missing_schemes=allow_missing_schemes)
    hashes = {name: sha256(path) for name, path in inputs.items()}
    sizes = {name: path.stat().st_size for name, path in inputs.items()}
    shared: dict[str, str] = {}
    if reuse or datasets:
        from scripts.kaggle.rerun import warehouse_reuse, warehouse_sources

        shared = warehouse_reuse(hashes, warehouse_sources(reuse, datasets or []))
    local = sorted(inputs.keys() - shared.keys())
    files = dict(zip(local, shard_paths(local), strict=True))
    spec = {
        "revision": revision,
        "inputs": {name: {"path": str(path.relative_to(data)), "bytes": sizes[name]}
                   for name, path in sorted(inputs.items())},
        "datasets": sorted(set(shared.values())),
    }
    if "schemes.parquet" in inputs:
        # Kernel plan: after it rebuilds service, a stale scheme pin triggers schemes.build().
        spec["scheme_rebuild"] = {
            "when": SCHEME_REBUILD_WHEN,
            "opening_year": scheme_opening_year(inputs["schemes.parquet"]),
            "inputs": sorted(scheme_rebuild_inputs(data)),
        }
    else:
        reason = "scheme screen not built"
        spec["scheme_screen_unavailable_reason"] = reason
        print(f"France warehouse staging without schemes.parquet ({reason}).", file=sys.stderr)
    spec_bytes = (json.dumps(spec, indent=2) + "\n").encode()

    def manifest(code_hash: str) -> str:
        entries = {CODE: code_hash, WAREHOUSE_FILE: hashlib.sha256(spec_bytes).hexdigest()}
        entries.update({f"shared/{name}": hashes[name] for name in shared})
        entries.update({path.as_posix(): hashes[name] for name, path in files.items()})
        return "".join(f"{digest}  {name}\n" for name, digest in sorted(entries.items()))

    if dry_run:
        code_size, code_hash = archive_code(repo, None, revision)
        manifest_text = manifest(code_hash)
    else:
        if out.exists() or out.is_symlink():
            raise FileExistsError(f"Choose a new staging directory: {out}")
        out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".kaggle-warehouse-", dir=out.parent) as temp:
            stage = Path(temp) / "stage"
            stage.mkdir()
            with (stage / CODE).open("wb") as archive:
                code_size, code_hash = archive_code(repo, archive, revision)
            (stage / WAREHOUSE_FILE).write_bytes(spec_bytes)
            for name, relative in files.items():
                target = stage / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(inputs[name].resolve(strict=True))
            manifest_text = manifest(code_hash)
            (stage / MANIFEST).write_text(manifest_text)
            stage.rename(out)

    if manifest_only:
        print(manifest_text, end="")
        return
    for name, source in sorted(inputs.items()):
        destination = f"shared/{name} ({shared[name]})" if name in shared else files[name]
        print(f"{destination} -> {source} ({sizes[name]:,} bytes)")
    total = code_size + len(spec_bytes) + len(manifest_text.encode()) + sum(sizes[n] for n in local)
    print(f"{CODE} ({code_size:,} bytes, git archive {revision})")
    print(f"Reused: {len(shared)} files ({sum(sizes[n] for n in shared):,} bytes)")
    print(f"Total upload payload: {total / 1e9:.6f} GB ({total:,} bytes)")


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
        "--regions", nargs="+", choices=[*reach.REGION_NAME_BY_SLUG, "all"],
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--manifest-only", action="store_true", help="print the SHA-256 manifest")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--shared", action="store_true",
                      help="stage GTFS only; PBF/schedule/parquets come from an attached dataset")
    mode.add_argument("--rerun", action="store_true",
                      help="stage current processed inputs and code; reuse GTFS and PBF")
    mode.add_argument("--warehouse", action="store_true", help="stage a France warehouse rebuild")
    parser.add_argument(
        "--allow-missing-schemes", action="store_true",
        help="allow warehouse staging without schemes.parquet and record why",
    )
    parser.add_argument("--reuse", action="store_true", help="check existing KAGGLE_OWNER datasets")
    parser.add_argument(
        "--dataset", action="append", default=[], help="additional SHA reuse candidate",
    )
    parser.add_argument("--include-missing", type=Path, metavar="AUDIT",
                        help="stage shared files reported missing in this rerun audit")
    args = parser.parse_args()
    if args.warehouse:
        if args.regions or args.include_missing:
            parser.error("--warehouse builds all France without --regions or --include-missing")
    elif not args.regions or args.reuse or args.dataset or args.allow_missing_schemes:
        parser.error("Reach mode needs --regions; warehouse options require --warehouse")
    regions = list(dict.fromkeys(args.regions or []))
    if "all" in regions:
        regions = list(reach.REGION_NAME_BY_SLUG)
    try:
        if args.warehouse:
            build_warehouse_bundle(ROOT, data_dir(), args.out.expanduser(), dry_run=args.dry_run,
                                   manifest_only=args.manifest_only, reuse=args.reuse,
                                   datasets=args.dataset,
                                   allow_missing_schemes=args.allow_missing_schemes)
        else:
            build_bundle(
                ROOT, data_dir(), regions, args.out.expanduser(), args.dry_run, args.shared,
                rerun=args.rerun, manifest_only=args.manifest_only,
                include_missing=args.include_missing,
            )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
