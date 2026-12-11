"""Verifier AOM SIREN -> raw GTFS feed map for the UTPF calibration (FR-04b).

Built only from transport.data.gouv.fr (PAN) dataset metadata and the
2026-12-02 harvest manifest. Rule: a dataset of type ``public-transit`` that
carries the ``urban`` sub-type and lists exactly one legal owner with a SIREN
links that owner to the dataset's own GTFS resources (community resources are
excluded). Every other dataset stays unlinked with a field-level reason.

The UTPF calibration uses this map only for scope (``aom_scope``, DECISIONS
2026-12-10); its rate takes no GTFS km. Linked there also needs a resource file
on disk from the harvest manifest (``harvested``). ``SERVICE_YEAR`` (365 days from the
harvest date) remains only for ``scheduled_feeds`` km checks.
"""

from __future__ import annotations

import json
import zipfile
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from aequitas.verify.france import null_reasons

DATASETS = Path("data/raw/france/nap_api/datasets_20261210.json")
MANIFEST = Path("data/raw/france/nap_gtfs_manifest.json")
HARVEST = date(2026, 12, 2)  # pan_stops.REFERENCE_DATE: the manifest's harvest day
SERVICE_YEAR = (HARVEST, HARVEST + timedelta(days=364))


class DatasetLink(BaseModel):
    dataset_id: str
    page_url: str | None
    aom_siren: str | None
    resource_ids: tuple[int, ...]
    reason: str | None


def _own_gtfs(dataset: Mapping[str, Any]) -> tuple[int, ...]:
    return tuple(sorted(
        int(r["id"]) for r in dataset.get("resources") or []
        if str(r.get("format", "")).upper() == "GTFS"
        and not r.get("community_resource_publisher")
    ))


def classify(dataset: Mapping[str, Any]) -> DatasetLink:
    """Link one PAN dataset to its sole AOM owner, or leave it unlinked with a reason."""
    owners = [o for o in dataset.get("legal_owners") or [] if str(o.get("siren") or "").strip()]
    resources = _own_gtfs(dataset)
    reason = None
    if dataset.get("type") != "public-transit":
        reason = null_reasons.FEED_NOT_TRANSIT
    elif "urban" not in (dataset.get("sub_types") or []):
        reason = null_reasons.FEED_NOT_URBAN
    elif len(dataset.get("legal_owners") or []) > 1:
        reason = null_reasons.FEED_SHARED_OWNER
    elif not owners:
        reason = null_reasons.FEED_NO_OWNER
    elif not resources:
        reason = null_reasons.FEED_NO_GTFS
    return DatasetLink(
        dataset_id=str(dataset.get("id")),
        page_url=dataset.get("page_url"),
        aom_siren=None if reason else str(owners[0]["siren"]).strip(),
        resource_ids=resources,
        reason=reason,
    )


def aom_resources(datasets: Iterable[Mapping[str, Any]]) -> dict[str, tuple[int, ...]]:
    """AOM SIREN -> GTFS resource ids of every dataset linked to it."""
    out: dict[str, set[int]] = defaultdict(set)
    for dataset in datasets:
        link = classify(dataset)
        if link.aom_siren:
            out[link.aom_siren].update(link.resource_ids)
    return {siren: tuple(sorted(ids)) for siren, ids in sorted(out.items())}


def sole_owner_resources(datasets: Iterable[Mapping[str, Any]]) -> dict[str, tuple[int, ...]]:
    """SIREN -> own GTFS resource ids of every dataset with that single legal owner.

    Wider than ``aom_resources`` (any sub-type): it attributes a cited feed, such as a
    Cerema BHNS census line's, to its owner, not a calibration link.
    """
    out: dict[str, set[int]] = defaultdict(set)
    for dataset in datasets:
        owners = {
            str(o.get("siren") or "").strip() for o in dataset.get("legal_owners") or []
        } - {""}
        if len(owners) == 1:
            out[owners.pop()].update(_own_gtfs(dataset))
    return {siren: tuple(sorted(ids)) for siren, ids in sorted(out.items())}


def harvested(root: Path) -> set[int]:
    """Manifest GTFS resource ids on disk that run any service on the reference day.

    The reference day is the raw FR-06d refresh log's; an expired edition on disk
    (Chatellerault 82166 ends 2026-07-05) serves nobody, so it links no AOM.
    """
    from aequitas.verify.france import pan_stops

    day = pan_stops.reference_day(root / pan_stops.REFRESH_LOG)
    manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    out: set[int] = set()
    for f in manifest["feeds"]:
        if not f.get("path") or not (path := root / f["path"]).exists():
            continue
        try:
            with zipfile.ZipFile(path) as zf:
                if pan_stops.active_services(zf, day):
                    out.add(int(f["resource_id"]))
        except (zipfile.BadZipFile, KeyError):
            continue
    return out


def aom_scope(
    datasets: Iterable[Mapping[str, Any]], on_disk: Collection[int]
) -> tuple[set[str], dict[str, str]]:
    """Linked AOM SIRENs, and a field-level reason for each owner SIREN never linked.

    This is the UTPF calibration scope (DECISIONS 2026-12-10): no GTFS km is read.
    An AOM is linked when one of its sole-owner urban datasets has a resource in
    ``on_disk`` (``harvested``); else its reason names those datasets. An owner seen
    only in unclassified datasets takes the reason of its first dataset by id.
    """
    rows = sorted(datasets, key=lambda d: str(d.get("id")))
    owned: dict[str, list[DatasetLink]] = defaultdict(list)
    for link in map(classify, rows):
        if link.aom_siren:
            owned[link.aom_siren].append(link)
    linked: set[str] = set()
    reasons: dict[str, str] = {}
    for siren, links in owned.items():
        if any(rid in on_disk for link in links for rid in link.resource_ids):
            linked.add(siren)
        else:
            reasons[siren] = null_reasons.feed_not_on_disk(link.dataset_id for link in links)
    for dataset in rows:
        link = classify(dataset)
        if link.reason is None:
            continue
        for owner in dataset.get("legal_owners") or []:
            siren = str(owner.get("siren") or "").strip()
            if siren and siren not in linked:
                reasons.setdefault(siren, link.reason)
    return linked, reasons


def scheduled_feeds(root: Path) -> tuple[dict[str, list[Path]], dict[str, str]]:
    """AOM SIREN -> harvested GTFS zips, and SIREN -> reason for AOMs left unresolved.

    An AOM is resolved only if every linked resource is on disk; a partial list
    would understate its scheduled km.
    """
    datasets = json.loads((root / DATASETS).read_text(encoding="utf-8"))
    manifest = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    local = {
        int(f["resource_id"]): root / f["path"]
        for f in manifest["feeds"]
        if f.get("path") and (root / f["path"]).exists()
    }
    feeds: dict[str, list[Path]] = {}
    reasons: dict[str, str] = {}
    for siren, ids in aom_resources(datasets).items():
        if all(rid in local for rid in ids):
            feeds[siren] = [local[rid] for rid in ids]
        else:
            reasons[siren] = null_reasons.FEED_NOT_HARVESTED
    return feeds, reasons
