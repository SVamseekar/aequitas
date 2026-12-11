"""FR-04b: the verifier's own AOM SIREN -> GTFS feed map from PAN dataset metadata.

Rule: a public-transit dataset tagged with the "urban" sub-type whose only legal
owner is the AOM links that AOM to the dataset's own GTFS resources.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pandas as pd

from aequitas.verify.france import feed_links, null_reasons
from aequitas.verify.france.a7 import annual_scheduled_bus_km
from aequitas.verify.france.policy import utpf_calibration

SIREN = "200000001"
OTHER = "200000002"


def _dataset(
    did: str = "d1",
    owners: tuple[str, ...] = (SIREN,),
    sub_types: tuple[str, ...] = ("urban",),
    kind: str = "public-transit",
    resources: tuple[dict[str, Any], ...] | None = None,
) -> dict[str, Any]:
    if resources is None:
        resources = ({"id": 101, "format": "GTFS"}, {"id": 102, "format": "gtfs-rt"})
    return {
        "id": did,
        "page_url": f"https://transport.data.gouv.fr/datasets/{did}",
        "type": kind,
        "sub_types": list(sub_types),
        "legal_owners": [{"name": f"AOM {s}", "siren": s, "type": "aom"} for s in owners],
        "resources": list(resources),
        "community_resources": [],
    }


def test_sole_owner_urban_dataset_links_its_gtfs() -> None:
    link = feed_links.classify(_dataset())
    assert (link.aom_siren, link.resource_ids, link.reason) == (SIREN, (101,), None)


def test_urban_with_other_sub_type_still_links() -> None:
    link = feed_links.classify(_dataset(sub_types=("urban", "intercity")))
    assert link.reason is None


def test_two_owners_not_linked_with_reason() -> None:
    link = feed_links.classify(_dataset(owners=(SIREN, OTHER)))
    assert link.aom_siren is None
    assert link.reason == null_reasons.FEED_SHARED_OWNER


def test_no_owner_not_linked_with_reason() -> None:
    link = feed_links.classify(_dataset(owners=()))
    assert link.reason == null_reasons.FEED_NO_OWNER


def test_non_urban_not_linked_with_reason() -> None:
    link = feed_links.classify(_dataset(sub_types=("intercity",)))
    assert link.aom_siren is None
    assert link.reason == null_reasons.FEED_NOT_URBAN


def test_not_public_transit_not_linked_with_reason() -> None:
    link = feed_links.classify(_dataset(kind="road-data"))
    assert link.reason == null_reasons.FEED_NOT_TRANSIT


def test_no_gtfs_resource_not_linked_with_reason() -> None:
    link = feed_links.classify(_dataset(resources=({"id": 9, "format": "NeTEx"},)))
    assert link.reason == null_reasons.FEED_NO_GTFS


def test_community_gtfs_is_not_the_owners_feed() -> None:
    resources = (
        {"id": 101, "format": "GTFS"},
        {"id": 103, "format": "GTFS", "community_resource_publisher": "Google Maps"},
    )
    assert feed_links.classify(_dataset(resources=resources)).resource_ids == (101,)


def test_links_union_datasets_of_one_aom() -> None:
    datasets = [
        _dataset("a"),
        _dataset("b", resources=({"id": 201, "format": "GTFS"},)),
        _dataset("c", owners=(SIREN, OTHER), resources=({"id": 301, "format": "GTFS"},)),
    ]
    assert feed_links.aom_resources(datasets) == {SIREN: (101, 201)}


REFERENCE_DAY = "2026-12-08"  # a Tuesday


def _gtfs(path: Path, start: str = "20260101", end: str = "20271231") -> None:
    """A minimal zip whose calendar runs every day from ``start`` to ``end``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    days = "1,1,1,1,1,1,1"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
            f"start_date,end_date\ns,{days},{start},{end}\n",
        )


def _refresh_log(root: Path) -> None:
    from aequitas.verify.france import pan_stops

    (root / pan_stops.REFRESH_LOG).parent.mkdir(parents=True, exist_ok=True)
    (root / pan_stops.REFRESH_LOG).write_text(
        json.dumps({"reference_day": REFERENCE_DAY}), encoding="utf-8"
    )


def _write_inputs(root: Path, datasets: list[dict[str, Any]], harvested: dict[int, str]) -> None:
    (root / feed_links.DATASETS).parent.mkdir(parents=True, exist_ok=True)
    (root / feed_links.DATASETS).write_text(json.dumps(datasets), encoding="utf-8")
    feeds = [{"resource_id": rid, "path": path} for rid, path in harvested.items()]
    (root / feed_links.MANIFEST).write_text(json.dumps({"feeds": feeds}), encoding="utf-8")
    for path in harvested.values():
        _gtfs(root / path)
    _refresh_log(root)


def test_scheduled_feeds_resolve_harvested_paths(tmp_path: Path) -> None:
    _write_inputs(tmp_path, [_dataset()], {101: "data/raw/france/nap_gtfs/101.zip"})
    feeds, reasons = feed_links.scheduled_feeds(tmp_path)
    assert feeds == {SIREN: [tmp_path / "data/raw/france/nap_gtfs/101.zip"]}
    assert reasons == {}


def test_missing_harvest_file_nulls_the_aom(tmp_path: Path) -> None:
    datasets = [_dataset(resources=({"id": 101, "format": "GTFS"}, {"id": 104, "format": "GTFS"}))]
    _write_inputs(tmp_path, datasets, {101: "data/raw/france/nap_gtfs/101.zip"})
    feeds, reasons = feed_links.scheduled_feeds(tmp_path)
    # One unharvested feed would undercount km, so the AOM gets no partial feed list.
    assert feeds == {}
    assert reasons == {SIREN: null_reasons.FEED_NOT_HARVESTED}


def test_harvested_needs_a_file_on_disk(tmp_path: Path) -> None:
    _write_inputs(tmp_path, [_dataset()], {101: "data/raw/france/nap_gtfs/101.zip"})
    manifest = json.loads((tmp_path / feed_links.MANIFEST).read_text(encoding="utf-8"))
    manifest["feeds"] += [
        {"resource_id": 104, "path": "data/raw/france/nap_gtfs/104.zip"},
        {"resource_id": 105, "path": None},
    ]
    (tmp_path / feed_links.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    assert feed_links.harvested(tmp_path) == {101}


def test_harvested_drops_an_edition_with_no_reference_day_service(tmp_path: Path) -> None:
    # Chatellerault 82166: the file is on disk but every edition ended in July.
    _write_inputs(tmp_path, [_dataset()], {101: "data/raw/france/nap_gtfs/101.zip"})
    _gtfs(tmp_path / "data/raw/france/nap_gtfs/101.zip", end="20260705")
    assert feed_links.harvested(tmp_path) == set()


def test_scope_links_an_aom_with_one_resource_on_disk() -> None:
    datasets = [_dataset(resources=({"id": 101, "format": "GTFS"}, {"id": 104, "format": "GTFS"}))]
    linked, reasons = feed_links.aom_scope(datasets, {104})
    assert linked == {SIREN}
    assert reasons == {}


def test_scope_reason_names_the_dataset_without_a_file() -> None:
    datasets = [_dataset("d1"), _dataset("d2", resources=({"id": 201, "format": "GTFS"},))]
    linked, reasons = feed_links.aom_scope(datasets, set())
    assert linked == set()
    assert reasons == {SIREN: null_reasons.feed_not_on_disk(["d1", "d2"])}
    assert "d1, d2" in reasons[SIREN]
    # A shared dataset of the same owner does not override the on-disk reason.
    shared = [*datasets, _dataset("d0", owners=(SIREN, OTHER))]
    _, reasons = feed_links.aom_scope(shared, set())
    assert reasons[SIREN] == null_reasons.feed_not_on_disk(["d1", "d2"])
    assert reasons[OTHER] == null_reasons.FEED_SHARED_OWNER


def test_service_year_window_is_one_year_from_harvest() -> None:
    start, end = feed_links.SERVICE_YEAR
    assert start == date(2026, 12, 2)
    assert (end - start).days == 364


def test_flex_stop_times_without_stop_id_is_untraced(tmp_path: Path) -> None:
    feed = tmp_path / "flex.zip"
    with ZipFile(feed, "w") as z:
        z.writestr("routes.txt", "route_id,route_type\nR,3\n")
        z.writestr("trips.txt", "route_id,service_id,trip_id\nR,S,T\n")
        z.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
            "start_date,end_date\nS,1,1,1,1,1,0,0,20260101,20281231\n",
        )
        z.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nA,49.0,2.0\n")
        # GTFS-Flex: stop_times name a zone (location_id), not a stop.
        z.writestr("stop_times.txt", "trip_id,location_id,stop_sequence\nT,Z,1\nT,Z,2\n")
    assert annual_scheduled_bus_km([feed], feed_links.SERVICE_YEAR) == (
        None, null_reasons.UTPF_GTFS_UNTRACED,
    )


def test_calibration_keeps_the_link_reason() -> None:
    utpf = pd.DataFrame({
        "network": ["Busville"], "aom_siren": [SIREN], "bus_only": [True], "not_in_panel": [False],
        "trips_k": [1000.0], "km_produced_k": [500.0],
    })
    table = utpf_calibration(
        utpf, set(), unmapped_reasons={SIREN: null_reasons.FEED_SHARED_OWNER},
    )
    assert table.loc[0, "rate_reason"] == null_reasons.FEED_SHARED_OWNER
    plain = utpf_calibration(utpf, set())
    assert plain.loc[0, "rate_reason"] == null_reasons.UTPF_GTFS_UNMAPPED
    linked = utpf_calibration(utpf, {SIREN})
    assert linked.loc[0, "rate"] == 2.0
