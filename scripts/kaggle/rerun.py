"""Audit existing Kaggle inputs and prepare warehouse or submit regional reach kernels."""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from aequitas.france.constants import REGION_NAME_BY_SLUG
from scripts.kaggle.build_bundle import ROOT, large_input
from scripts.kaggle.kernel.run_reach import (
    MANIFEST,
    REGIONS_FILE,
    WAREHOUSE_FILE,
    manifest_entries,
    sha256,
)

KERNEL = Path(__file__).with_name("kernel")
LOG = ROOT / "docs/plan/live/kaggle-rerun.log"
POLL_SECONDS = 300
MAX_ACTIVE = 5
OWNER = os.environ.get("KAGGLE_OWNER") or os.environ.get("KAGGLE_USERNAME", "owner")
DEFAULT_DATASETS = [
    f"{OWNER}/{base}{part}"
    for base, last in (("fr-reach-input", 1), ("fr-reach-in-b1", 5), ("fr-reach-gtfs9", 5))
    for part in ("", *(f"-p{index:02d}" for index in range(2, last + 1)))
]
LOGGING = logging.getLogger(__name__)
ACTIVE = {"queued", "running", "new_script", "cancel_requested"}
TERMINAL = {"complete", "error", "cancel_acknowledged", "failed", "canceled", "cancelled"}
HTTP_429 = re.compile(r"\b429\s+(?:Client Error|Too Many Requests)|\bHTTP(?: Error)?\s+429\b", re.I)
DATASET_ABSENT = re.compile(
    r"\b(?:403|404)\s+(?:Client Error|Forbidden|Not Found)|\bHTTP(?: Error)?\s+(?:403|404)\b"
    r"|^\s*(?:not found|dataset\b[^\n]*\bnot found)\.?\s*$", re.I | re.M,
)
KERNEL_STATUS = re.compile(r'has status "(?:KernelWorkerStatus\.)?([a-z_]+)"', re.I)
REF = re.compile(r"[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9-]{2,45}")


class DatasetNotFound(RuntimeError):
    pass


def kaggle(*args: str) -> subprocess.CompletedProcess:
    for attempt in range(6):
        result = subprocess.run(["kaggle", *args], text=True, capture_output=True, timeout=180)
        output = result.stdout + result.stderr
        if not HTTP_429.search(output):
            return result
        if attempt < 5:
            delay = POLL_SECONDS * 2 ** min(attempt, 3)
            LOGGING.warning("HTTP 429 during %s %s; retry in %s seconds", *args[:2], delay)
            time.sleep(delay)
    raise RuntimeError(f"Kaggle rate limit persisted during {' '.join(args[:2])}")


def list_dataset(ref: str) -> dict[str, str | None]:
    files = {}
    token = None
    seen_tokens = set()
    while True:
        page = ["--page-token", token] if token else []
        result = kaggle("datasets", "files", ref, "--csv", "--page-size", "50", *page)
        output = result.stdout.strip()
        diagnostic = f"{result.stderr}\n{output}"
        if result.returncode:
            if not page and DATASET_ABSENT.search(diagnostic):
                raise DatasetNotFound(ref)
            reason = diagnostic.strip().splitlines()[-1:] or ["no diagnostic"]
            raise RuntimeError(f"listing failed: {reason[0]}")
        if output == "No files found":
            return files
        token = None
        if output.startswith("Next Page Token = "):
            token_line, _, output = output.partition("\n")
            token = token_line.removeprefix("Next Page Token = ").strip()
            if not token or token in seen_tokens:
                raise RuntimeError("invalid dataset pagination token")
            seen_tokens.add(token)
        reader = csv.DictReader(output.splitlines())
        if not reader.fieldnames or "name" not in reader.fieldnames:
            # Kaggle can print API errors in stdout and exit successfully.
            if not page and DATASET_ABSENT.search(diagnostic):
                raise DatasetNotFound(ref)
            raise RuntimeError("expected a Kaggle CSV file listing")
        for row in reader:
            digest = (row.get("sha256") or "").lower()
            files[row["name"]] = digest if re.fullmatch(r"[0-9a-f]{64}", digest) else None
        if not token:
            return files


def warehouse_sources(defaults: bool, extra: list[str]) -> list[str]:
    owner = os.environ.get("KAGGLE_OWNER") or os.environ.get("KAGGLE_USERNAME")
    if defaults and not owner:
        raise ValueError("Set KAGGLE_OWNER to look up the existing France datasets")
    refs = []
    if defaults:
        refs = [f"{owner}/{ref.split('/', 1)[1]}" for ref in DEFAULT_DATASETS]
        refs.extend(
            f"{owner}/fr-rerun-input-6c5c986{part}" for part in ("", "-p02", "-p03", "-p04")
        )
    return list(dict.fromkeys([*refs, *extra]))


def dataset_manifest(ref: str) -> dict[str, tuple[str, str]]:
    """Fetch only the published checksum receipt, never the dataset payload."""
    with TemporaryDirectory(prefix="kaggle-checksums-") as temp:
        result = kaggle("datasets", "download", ref, "-f", MANIFEST, "-p", temp, "--quiet")
        path = Path(temp) / MANIFEST
        zipped = path.with_suffix(path.suffix + ".zip")
        if result.returncode:
            raise RuntimeError("checksum receipt download failed")
        if not path.is_file() and zipped.is_file():
            with ZipFile(zipped) as archive:
                path.write_bytes(archive.read(MANIFEST))
        return manifest_entries(path, spec=None)


def warehouse_reuse(expected: dict[str, str], refs: list[str]) -> dict[str, str]:
    """Use file SHA metadata or the publishing dataset's own manifest and listing."""
    listings = {}
    for ref in refs:
        if not REF.fullmatch(ref):
            raise ValueError(f"Expected a Kaggle OWNER/SLUG ref: {ref}")
        try:
            listings[ref] = list_dataset(ref)
        except DatasetNotFound:
            continue
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"Could not list {ref}: {exc}", file=sys.stderr)
    for ref, listing in listings.items():
        if MANIFEST not in listing:
            continue
        try:
            receipt = dataset_manifest(ref)
        except (OSError, RuntimeError, ValueError, KeyError, BadZipFile,
                subprocess.SubprocessError) as exc:
            print(f"Could not read the checksum receipt for {ref}: {exc}", file=sys.stderr)
            continue
        for filename, (name, digest) in receipt.items():
            if filename not in expected or name.startswith("shared/"):
                continue
            part = re.match(r"part-([0-9]{2})/", name)
            target = listings.get(f"{ref}-p{part[1]}", {}) if part else listing
            if filename in target and target[filename] is None:
                target[filename] = digest

    shared = {}
    for ref, listing in listings.items():
        for name, digest in expected.items():
            if listing.get(name) == digest:
                shared.setdefault(name, ref)
    return shared


def prepare_warehouse(stage: Path, dataset: str, ref: str, out: Path) -> None:
    manifest = stage / MANIFEST
    entries = manifest_entries(manifest, spec=WAREHOUSE_FILE)
    spec = stage / WAREHOUSE_FILE
    if sha256(spec) != entries[WAREHOUSE_FILE][1]:
        raise ValueError("WAREHOUSE.json no longer matches the manifest")
    parts = sorted({
        name.split("/", 1)[0].removeprefix("part-")
        for name, _ in entries.values() if name.startswith("part-")
    })
    inputs = [dataset, *(f"{dataset}-p{part}" for part in parts)]
    existing = json.loads(spec.read_text())["datasets"]
    if set(inputs) & set(existing):
        raise ValueError("The new dataset and its shards must be separate from reused datasets")
    datasets = list(dict.fromkeys([*inputs, *existing]))
    if any(not REF.fullmatch(value) for value in [ref, *datasets]):
        raise ValueError("Expected Kaggle OWNER/SLUG refs (slugs are 3–46 characters)")
    script = (KERNEL / "run_reach.py").read_text()
    script, mode = re.subn(r"(?m)^WAREHOUSE_MODE = False$", "WAREHOUSE_MODE = True", script)
    script, pin = re.subn(
        r"(?m)^BUNDLE_MANIFEST_SHA256:.*$", f"BUNDLE_MANIFEST_SHA256 = {sha256(manifest)!r}", script,
    )
    worker_source = (KERNEL / "warehouse_worker.py").read_text()
    script, worker = re.subn(
        r"(?m)^WAREHOUSE_WORKER:.*$", lambda _: f"WAREHOUSE_WORKER = {worker_source!r}", script,
    )
    if (mode, pin, worker) != (1, 1, 1):
        raise ValueError("Expected one warehouse mode, manifest pin and worker in the template")
    metadata = json.loads((KERNEL / "kernel-metadata.json").read_text())
    metadata.update(
        id=ref, title=ref.split("/")[1].replace("-", " "), dataset_sources=datasets,
        code_file="run_warehouse.py",
    )
    out.mkdir(parents=True)
    (out / metadata["code_file"]).write_text(script)
    (out / "kernel-metadata.json").write_text(json.dumps(metadata, indent=2) + "\n")


def read_inventory(path: Path) -> dict[str, dict[str, None]]:
    listings: dict[str, dict[str, None]] = {}
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        fields = line.split(maxsplit=1)
        if len(fields) != 2:
            raise ValueError(f"Expected dataset and filename at {path}:{number}")
        ref, name = fields
        if "/" not in ref:
            ref = f"{OWNER}/{ref}"
        listings.setdefault(ref, {})[name.strip()] = None
    if not listings:
        raise ValueError(f"Empty Kaggle inventory: {path}")
    return listings


def audit(manifest: Path, refs: list[str], inventory: Path | None = None) -> dict:
    expected = {
        filename: digest
        for filename, (name, digest) in manifest_entries(manifest).items()
        if name.startswith("shared/") and large_input(filename)
    }
    listings, absent, errors = {}, [], {}
    if inventory is not None:
        listings = read_inventory(inventory)
        refs = list(listings)
    else:
        for ref in refs:
            try:
                listings[ref] = list_dataset(ref)
            except DatasetNotFound:
                absent.append(ref)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                errors[ref] = str(exc)

    report = {
        "manifest_sha256": sha256(manifest), "datasets": [], "absent_datasets": absent,
        "listing_errors": errors, "matched": {}, "listed_unverified": {}, "mismatched": {},
        "missing": [], "unknown": [],
    }
    selected = set()
    for name, digest in sorted(expected.items()):
        found = {ref: listing[name] for ref, listing in listings.items() if name in listing}
        matched = [ref for ref, actual in found.items() if actual == digest]
        unverified = [ref for ref, actual in found.items() if actual is None]
        if matched:
            report["matched"][name] = matched
            selected.update(matched)
        elif unverified:
            report["listed_unverified"][name] = unverified
            selected.update(unverified)
        elif errors:
            report["unknown"].append(name)
        elif found:
            report["mismatched"][name] = found
        else:
            report["missing"].append(name)
    report["datasets"] = [ref for ref in refs if ref in selected]
    return report


def write_kernel(folder: Path, ref: str, region: str, datasets: list[str], digest: str) -> None:
    template = json.loads((KERNEL / "kernel-metadata.json").read_text())
    template.update(id=ref, title=ref.split("/")[1].replace("-", " "), dataset_sources=datasets)
    (folder / "kernel-metadata.json").write_text(json.dumps(template, indent=2) + "\n")
    script = (KERNEL / "run_reach.py").read_text()
    script, regions = re.subn(
        r"(?m)^REGIONS_OVERRIDE:.*$", f"REGIONS_OVERRIDE = {[region]!r}", script,
    )
    script, pinned = re.subn(
        r"(?m)^BUNDLE_MANIFEST_SHA256:.*$", f"BUNDLE_MANIFEST_SHA256 = {digest!r}", script,
    )
    if (regions, pinned) != (1, 1):
        raise ValueError("Kernel template must define region and manifest overrides exactly once")
    (folder / template["code_file"]).write_text(script)


def queue(
    kernels: dict[str, str], datasets: list[str], digest: str, watch: list[str],
) -> dict[str, str]:
    pending = deque(kernels.items())
    active = set(watch)
    finished = {}
    while pending or active:
        while pending and len(active) < MAX_ACTIVE:
            ref, region = pending.popleft()
            LOGGING.info("Pushing %s (%s)", ref, region)
            with TemporaryDirectory(prefix="fr-reach-kernel-") as temp:
                write_kernel(Path(temp), ref, region, datasets, digest)
                result = kaggle("kernels", "push", "-p", temp, "--timeout", "43200")
            output = result.stdout.strip()
            if result.returncode or "successfully pushed" not in result.stdout:
                raise RuntimeError(f"Push outcome for {ref}: {output} {result.stderr.strip()}")
            LOGGING.info("%s %s", ref, output)
            if "not valid dataset sources" in result.stdout:
                raise RuntimeError(f"Kaggle rejected dataset attachments for {ref}")
            active.add(ref)
        if not active:
            break
        time.sleep(POLL_SECONDS)
        for ref in sorted(active):
            try:
                result = kaggle("kernels", "status", ref)
            except subprocess.TimeoutExpired:
                LOGGING.warning("Status timed out for %s; keeping its slot", ref)
                continue
            match = KERNEL_STATUS.search(result.stdout)
            if result.returncode or not match:
                LOGGING.warning("Status unavailable for %s; keeping its slot", ref)
                continue
            state = match[1].lower()
            LOGGING.info("%s %s", ref, state)
            if state in TERMINAL:
                active.remove(ref)
                if ref in kernels:
                    finished[ref] = state
            elif state not in ACTIVE:
                LOGGING.warning("Unrecognized status for %s; keeping its slot", ref)
    return finished


def missing_coverage(report: dict) -> bool:
    return any(report[key] for key in ("missing", "mismatched", "unknown"))


def submit(args: argparse.Namespace) -> int:
    report = json.loads(args.audit.read_text())
    manifest = args.stage / MANIFEST
    digest = sha256(manifest)
    if digest != report["manifest_sha256"] or missing_coverage(report):
        raise ValueError("Audit must cover all required files in the staged manifest")
    if report["listed_unverified"] and not args.verify_on_kaggle:
        raise ValueError("Use --verify-on-kaggle to check listed inputs without SHA-256 metadata")
    regions = json.loads((args.stage / REGIONS_FILE).read_text())
    if not regions or len(set(regions)) != len(regions) or not set(regions) <= set(REGION_NAME_BY_SLUG):
        raise ValueError("REGIONS.json must list distinct metropolitan France region slugs")
    owner = args.dataset.split("/")[0]
    kernels = {f"{owner}/{args.kernel_prefix}-{region}": region for region in regions}
    parts = sorted({
        name.split("/", 1)[0].removeprefix("part-")
        for name, _ in manifest_entries(manifest).values() if name.startswith("part-")
    })
    datasets = list(dict.fromkeys([
        args.dataset, *(f"{args.dataset}-p{part}" for part in parts), *report["datasets"],
    ]))
    refs = [*datasets, *kernels, *args.watch]
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9-]{2,45}", ref) for ref in refs):
        raise ValueError("Expected Kaggle OWNER/SLUG refs (slugs are 3–46 characters)")
    if len(set(args.watch)) != len(args.watch) or set(args.watch) & kernels.keys():
        raise ValueError("Watch refs must be unique and separate from the new kernel refs")
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as log:
        fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
            handlers=[logging.StreamHandler(log), logging.StreamHandler()],
        )
        LOGGING.info("Starting %s using %s", args.kernel_prefix, args.dataset)
        try:
            results = queue(kernels, datasets, digest, args.watch)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            LOGGING.exception("Queue stopped")
            raise
        LOGGING.info("Queue finished: %s", results)
    return int(any(state != "complete" for state in results.values()))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("audit", help="list files using read-only Kaggle CLI calls")
    listing.add_argument("manifest", type=Path)
    sources = listing.add_mutually_exclusive_group()
    sources.add_argument("--dataset", action="append", default=[], help="additional existing mount")
    sources.add_argument("--inventory", type=Path, help="complete dataset/filename inventory file")
    start = commands.add_parser("submit", help="push regions after the small dataset is uploaded")
    start.add_argument("stage", type=Path)
    start.add_argument("dataset", help="new, ready dataset in OWNER/SLUG form")
    start.add_argument("audit", type=Path)
    start.add_argument("--kernel-prefix", required=True)
    start.add_argument("--watch", action="append", default=[], help="count an existing session")
    start.add_argument("--verify-on-kaggle", action="store_true", help="hash listed files on mount")
    warehouse = commands.add_parser("prepare-warehouse", help="write a warehouse kernel locally")
    warehouse.add_argument("stage", type=Path)
    warehouse.add_argument("dataset", help="new dataset in OWNER/SLUG form")
    warehouse.add_argument("kernel", help="kernel in OWNER/SLUG form")
    warehouse.add_argument("out", type=Path, help="new local kernel directory")
    args = parser.parse_args()
    try:
        if args.command == "audit":
            report = audit(args.manifest, list(dict.fromkeys([*DEFAULT_DATASETS, *args.dataset])),
                           args.inventory)
            print(json.dumps(report, indent=2))
            return int(missing_coverage(report))
        if args.command == "prepare-warehouse":
            prepare_warehouse(args.stage, args.dataset, args.kernel, args.out)
            return 0
        return submit(args)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    sys.exit(main())
