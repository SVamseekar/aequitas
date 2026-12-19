"""FR-3 known network, catchment arithmetic and interrupted writes."""

import hashlib
import json
import os
import shutil
import sys
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from types import ModuleType, SimpleNamespace
from urllib.request import Request
from zipfile import ZipFile

import joblib
import numpy as np
import pandas as pd
import pytest
from conftest import (
    FakeRouter,
    make_feed,
    run_small_reach,
    write_iris_inputs,
    write_pinned_grid,
)
from pyproj import Transformer

from aequitas.france import demographics
from aequitas.france import destinations as dest
from aequitas.france import network, process, reach
from aequitas.france.feed_selection import select_nap_feeds

DAY = "2026-08-19"


def test_catalogue_exceptions_share_repaired_weekday_selection(tmp_path: Path) -> None:
    folder = tmp_path / "nap_gtfs"

    def feed(
        resource: int, trips: int, *, agency: str = "Test", route: str = "12",
        exceptions: str = "w,20260819,1\n", stops: str | None = None,
        shape: str | None = None,
    ) -> None:
        original = folder / "source.zip"
        make_feed(original, trips)
        overrides = {
            "agency.txt": "agency_name,agency_url,agency_timezone\n"
            f"{agency},https://example.test,Europe/Paris\n",
            "routes.txt": f"route_id,route_type,route_short_name\nr,3,{route}\n",
            "calendar_dates.txt": "service_id,date,exception_type\n" + exceptions,
        }
        if stops is not None:
            overrides["stops.txt"] = "stop_id,stop_lat,stop_lon\n" + stops
        if shape is not None:
            overrides["shapes.txt"] = (
                "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n" + shape
            )
        with ZipFile(original) as source, ZipFile(folder / f"{resource}.zip", "w") as target:
            for name in source.namelist():
                target.writestr(name, overrides.pop(name, source.read(name)))
            for name, contents in overrides.items():
                target.writestr(name, contents)
        original.unlink()

    feed(100, 2)
    feed(1, 1)  # Same agency, routes and stops, but not an exact timetable copy.
    feed(2, 3, route="15")
    feed(3, 4, agency="Other", exceptions="w,20260819,1\nw,20260819,1\n")
    feed(4, 5, route="42", exceptions="w,20260819,1\nw,20260819,2\n")
    feed(5, 6, route="11", exceptions="w,20260820,1\n")
    feed(6, 7, route="13", exceptions="w,20260820,1\n")
    feed(7, 2, route="18", stops="a,4.7,-52.3\nb,4.8,-52.4\n")
    feed(8, 2, route="18", stops="a,,\nb,nan,inf\n")
    feed(9, 2, stops="a,47,3\nb,47.1,3.1\n")  # Same labels, different geography.
    feed(10, 5, shape="x,48.8,2.3,1\nx,48.81,2.31,2\n")
    feed(101, 1, route="20", exceptions="w,20260818,1\n")
    for copy in (102, 103, 104):
        shutil.copyfile(folder / "100.zip", folder / f"{copy}.zip")
    feed(84305, 7, route="44")
    (tmp_path / "nap_gtfs_catalog.json").write_text(json.dumps([
        {"resource_id": 100, "is_available": True, "url": "https://example.test/current"},
        {"resource_id": 101, "is_available": True},
        {"resource_id": 102, "is_available": True},
        {"resource_id": 103, "is_available": False},
        {"resource_id": 3, "is_available": False, "updated": "2026-08-18"},
    ]))
    (tmp_path / process.MANIFEST_NAME).write_text(json.dumps({"feeds": [
        {"status": "present", "path": "100.zip", "source_url": "https://example.test/download",
         "sha256": dest.sha256(folder / "100.zip")},
        {"status": "orphan", "path": "2.zip"},
    ]}))

    day, feeds = reach._calendar_index(tmp_path)
    selection = select_nap_feeds(folder)
    assert feeds is selection.records
    assert day == DAY
    assert {name for name, row in feeds.items() if "reason" not in row} == {
        "100.zip", "2.zip", "3.zip", "9.zip", "10.zip",
    }
    assert feeds["1.zip"]["reason"].endswith("_as_100.zip")
    for copy in (102, 103, 104):
        assert feeds[f"{copy}.zip"]["reason"] == "same_timetable_as_100.zip"
    assert feeds["100.zip"]["url"] == "https://example.test/download"
    assert feeds["84305.zip"]["reason"] == "modified_copy_of_publisher_timetable"
    for name in ("4.zip", "5.zip", "6.zip"):
        assert feeds[name]["reason"] == "inactive_on_shared_reference_weekday"
        assert feeds[name]["reference_day_departures"] == 0
    assert feeds["2.zip"]["catalogue_status"] == "missing"
    assert feeds["2.zip"]["last_catalogue_update"] is None
    assert feeds["2.zip"]["url"] is None
    assert feeds["2.zip"]["url_reason"] == "harvest_receipt_missing_download_url"
    assert feeds["2.zip"]["reference_day_departures"] == 3
    assert feeds["3.zip"]["catalogue_status"] == "flagged_unavailable"
    assert feeds["3.zip"]["last_catalogue_update"] == "2026-08-18"
    assert feeds["3.zip"]["reference_day_departures"] == 4
    assert feeds["7.zip"]["reason"] == "no_metropolitan_stops"
    assert feeds["8.zip"]["reason"] == "no_metropolitan_stops"
    assert feeds["8.zip"]["reference_day_departures"] is None
    assert {path.name for path in process.select_feed_zips(folder)} == {
        "100.zip", "2.zip", "3.zip", "9.zip", "10.zip",
    }
    _, service, extras = process.merge_nap_feeds(folder, mode="all", dedup=False)
    assert service.loc[service.stop_id.eq("3:a"), "weekday"].item() == 4
    assert extras[reach.calendar.NATIONAL_REFERENCE_DATES]["weekday"] == DAY
    assert extras["feed_selection"]["2.zip"]["reference_day_departures"] == 3
    tables = network.build_network(folder, mode="all")
    assert set(tables.extras[reach.calendar.REFERENCE_DATES]) == {
        "100.zip", "2.zip", "3.zip", "9.zip", "10.zip",
    }
    assert tables.extras[reach.calendar.NATIONAL_REFERENCE_DATES]["weekday"] == DAY


def origins() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "iris_code": ["A", "B", "C", "D", "E"],
            "region": "ile-de-france",
            "lon": [2.3, 2.31, 2.32, None, 2.34],
            "lat": 48.8,
            "population": 100,
        }
    )


def points() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "dest_id": ["J", "K", "G", "S", "H", "M"],
            "dest_type": ["jobs", "jobs", "gp", "school", "hospital", "supermarket"],
            "lat": 48.8,
            "lon": [2.30, 2.301, 2.302, 2.303, 2.304, 2.305],
        }
    )


class Timetable:
    # A--15--J--15--K--15--G--1--S. B starts at K, E is a disconnected walk component.
    minutes = {"A": [15, 30, 45, 46, None, None], "B": [15, 0, 15, 16, None, None], "E": [None] * 6}

    def __init__(self) -> None:
        self.calls = []

    def routable(self, frame: pd.DataFrame) -> pd.Series:
        return ~frame.iris_code.str.startswith("C")

    def matrix(self, starts: pd.DataFrame, ends: pd.DataFrame, day: str) -> pd.DataFrame:
        assert day == DAY
        self.calls.extend(starts.iris_code)
        return pd.DataFrame(
            [
                (code, dest_id, time)
                for code in starts.iris_code
                # run_reach keys origins "<iris>#<rank>".
                for dest_id, time in zip(
                    ends.dest_id, self.minutes[code.split("#", 1)[0]], strict=True
                )
            ],
            columns=["from_id", "to_id", "travel_time"],
        )


def test_reach_cutoffs_and_unroutable() -> None:
    counts = reach.route_chunk(origins(), points(), Timetable(), DAY).set_index(
        ["lsoa", "dest_type"]
    )
    assert len(counts) == 25
    assert counts.loc[("A", "jobs"), reach.COUNT_COLS].tolist() == [1, 2, 2]
    assert counts.loc[("A", "gp"), reach.COUNT_COLS].tolist() == [0, 0, 1]
    assert counts.loc[("A", "school"), reach.COUNT_COLS].tolist() == [0, 0, 0]
    assert counts.loc[("B", "jobs"), reach.COUNT_COLS].tolist() == [2, 2, 2]
    assert counts.loc[("B", "school"), reach.COUNT_COLS].tolist() == [0, 1, 1]
    assert counts.loc["E", reach.COUNT_COLS].eq(0).all().all()
    assert counts.loc["E", "reason"].isna().all()
    for code, reason in [("C", "no_walk_link_to_network"), ("D", "missing_or_invalid_origin")]:
        assert counts.loc[code, reach.COUNT_COLS].isna().all().all()
        assert counts.loc[code, "reason"].eq(reason).all()


def test_checkpoint_resume_after_interruption(tmp_path: Path) -> None:
    router = Timetable()
    original = router.matrix

    def interrupt(starts: pd.DataFrame, ends: pd.DataFrame, day: str) -> pd.DataFrame:
        if "B" in set(starts.iris_code):
            raise InterruptedError
        return original(starts, ends, day)

    router.matrix = interrupt
    with pytest.raises(InterruptedError):
        reach.route_batches(origins(), points(), DAY, tmp_path, lambda: router, chunk_size=1)
    router.matrix = original
    result = reach.route_batches(origins(), points(), DAY, tmp_path, lambda: router, chunk_size=3)
    assert router.calls == ["A", "B", "E"]
    cached = reach.route_batches(origins(), points(), DAY, tmp_path, pytest.fail, chunk_size=1)
    pd.testing.assert_frame_equal(
        cached.sort_values(["iris_code", "dest_type"]).reset_index(drop=True),
        result.sort_values(["iris_code", "dest_type"]).reset_index(drop=True),
    )


def test_killed_run_resumes_identically(tmp_path: Path, fake_router: FakeRouter) -> None:
    full = run_small_reach(tmp_path / "full", fake_router)
    interrupted = tmp_path / "interrupted"
    with pytest.raises(KeyboardInterrupt):
        run_small_reach(interrupted, fake_router, interrupt_after_origins=2)
    extract = next((interrupted / "processed/fr3_cache/osm").glob("fr3-corse-*.osm.pbf"))
    extract.with_name(extract.name + ".partial").write_bytes(b"half")
    resumed = run_small_reach(interrupted, fake_router)
    pd.testing.assert_frame_equal(resumed, full, check_exact=True)
    assert resumed.attrs == full.attrs
    assert fake_router.calls_after_resume == fake_router.total_origins - 2

    fake_router.jar.write_bytes(b"replacement jar at the same path and r5py version")
    refreshed = run_small_reach(interrupted, fake_router)
    assert fake_router.calls_after_resume == fake_router.total_origins
    assert refreshed.attrs["input_fingerprint"] != resumed.attrs["input_fingerprint"]


def test_run_reach_reweights_cached_minutes_and_rejects_changed_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_router: FakeRouter
) -> None:
    run_small_reach(tmp_path, fake_router)
    processed = tmp_path / "processed"
    areas = reach.load_origins(processed)
    origin_path = processed / "iris_origins.parquet"
    primary = areas[["iris_code", "lat", "lon"]].assign(origin_rank=0, weight=1.0)
    current_weight = 0.634730539
    primary.loc[primary.iris_code.eq("0"), "weight"] = current_weight
    second = primary.loc[primary.iris_code.eq("0")].assign(
        lon=9.105, origin_rank=1, weight=1 - current_weight
    )
    pieces = pd.concat([primary, second], ignore_index=True)
    pieces.to_parquet(origin_path)
    reach.prepare_supply(tmp_path / "raw", processed)

    matrix = fake_router.matrix

    def route(starts: pd.DataFrame, ends: pd.DataFrame, day: str) -> pd.DataFrame:
        times = matrix(starts, ends, day)
        return times.assign(travel_time=times.travel_time.mask(times.from_id.eq("0#1"), 46))

    monkeypatch.setattr(fake_router, "matrix", route)
    published = run_small_reach(tmp_path, fake_router)
    first_jobs = published.set_index(["iris_code", "dest_type"]).loc[("0", "jobs")]
    assert first_jobs[reach.COUNT_COLS].tolist() == [current_weight] * 3

    new_weight = 0.62712584
    pieces.loc[pieces.iris_code.eq("0"), "weight"] = [new_weight, 1 - new_weight]
    pieces.iloc[::-1].to_parquet(origin_path)
    weighted = run_small_reach(tmp_path, fake_router)
    assert fake_router.calls_after_resume == 0
    assert weighted.attrs["input_fingerprint"] != published.attrs["input_fingerprint"]
    starts = reach.load_origin_points(processed, areas)
    ends = pd.concat(
        [pd.read_parquet(processed / f"destinations_{kind}.parquet") for kind in reach.DEST_TYPES]
    )
    expected = reach.combine_origins(reach.route_chunk(starts, ends, fake_router, DAY), starts)
    pd.testing.assert_frame_equal(weighted[expected.columns], expected, check_exact=True)

    # Rewriting the same table changes its file digest and leaves the computed counts intact.
    pieces.to_parquet(origin_path)
    repacked = run_small_reach(tmp_path, fake_router)
    assert fake_router.calls_after_resume == 0
    assert repacked.attrs["input_fingerprint"] != weighted.attrs["input_fingerprint"]
    pd.testing.assert_frame_equal(repacked, weighted, check_exact=True)

    output = processed / "reach/corse/reach_france.parquet"
    published_bytes = output.read_bytes()
    # Even a move to a coordinate that already has cached minutes changes the point set.
    pieces.loc[pieces.origin_rank.eq(1), "lon"] = areas.loc[areas.iris_code.eq("1"), "lon"].item()
    pieces.to_parquet(origin_path)
    with pytest.raises(ValueError, match="Origin points changed.*--supply-only"):
        run_small_reach(tmp_path, fake_router)
    assert output.read_bytes() == published_bytes


def test_legacy_schedule_rejects_moved_origins_on_cache_hit(
    tmp_path: Path, fake_router: FakeRouter
) -> None:
    run_small_reach(tmp_path, fake_router)
    processed = tmp_path / "processed"
    areas = reach.load_origins(processed)
    path = processed / reach.ORIGINS_FILE
    primary = areas[["iris_code", "lat", "lon"]].assign(origin_rank=0, weight=1.0)
    primary.loc[primary.iris_code.eq("0"), "weight"] = 0.5
    secondary = primary.loc[primary.iris_code.eq("0")].assign(origin_rank=1, lon=9.11)
    pieces = pd.concat([primary, secondary], ignore_index=True)
    pieces.to_parquet(path)

    schedule_file = processed / "fr3_cache/schedule.json"
    schedule = json.loads(schedule_file.read_text())
    schedule.pop("origin_geometry_sha256")
    schedule["origin_points_sha256"] = dest.sha256(path)
    reach.atomic_json(schedule, schedule_file)
    scores_file = processed / "iris_2sfca.parquet"
    scores = pd.read_parquet(scores_file)
    schedule_bytes = json.dumps(schedule, sort_keys=True).encode()
    scores.attrs["snapshot"] = hashlib.sha256(schedule_bytes).hexdigest()
    reach.atomic_parquet(scores, scores_file)

    run_small_reach(tmp_path, fake_router)
    assert fake_router.calls_after_resume == 0
    output = processed / "reach/corse/reach_france.parquet"
    published = output.read_bytes()
    pieces.loc[pieces.origin_rank.eq(1), "lon"] = 9.12
    pieces.to_parquet(path)
    with pytest.raises(ValueError, match="Origin points changed.*--supply-only"):
        run_small_reach(tmp_path, fake_router)
    assert output.read_bytes() == published


def test_full_cache_hit_rechecks_gtfs_before_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_router: FakeRouter
) -> None:
    run_small_reach(tmp_path, fake_router)
    output = tmp_path / "processed/reach/corse/reach_france.parquet"
    published = output.read_bytes()
    calls = fake_router.calls.copy()
    route_batches = reach.route_batches

    def replace_feed_after_reading_cache(*args, **kwargs) -> pd.DataFrame:
        counts = route_batches(*args, **kwargs)
        make_feed(tmp_path / "raw/nap_gtfs/1.zip", trips=3)
        return counts

    monkeypatch.setattr(reach, "route_batches", replace_feed_after_reading_cache)
    with pytest.raises(ValueError, match="Changed GTFS 1.zip"):
        run_small_reach(tmp_path, fake_router)
    assert fake_router.calls == calls
    assert output.read_bytes() == published


def test_stale_supply_snapshot_requires_rebuild_and_readmits_feeds(
    tmp_path: Path, fake_router: FakeRouter,
) -> None:
    run_small_reach(tmp_path, fake_router)
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    schedule_path = processed / "fr3_cache/schedule.json"
    scores_path = processed / "iris_2sfca.parquet"
    stale = json.loads(schedule_path.read_text())
    retained = stale["feeds"]["1.zip"]
    new_feed = raw / "nap_gtfs/84267.zip"
    make_feed(new_feed, trips=3)
    (raw / "nap_gtfs_catalog.json").write_text(
        '[{"resource_id":1,"url":"fixture"},{"resource_id":84267,"url":"fixture"}]'
    )
    stale["feeds"][new_feed.name] = {
        "reason": "invalid_gtfs: conflicting duplicate trip_id", "sha256": dest.sha256(new_feed),
    }
    day = stale["weekday"]
    for event_version in (1, 2):
        cache = processed / "fr3_cache" / f"events-v{event_version}" / day
        cache.mkdir(parents=True, exist_ok=True)
        for record in (retained, stale["feeds"][new_feed.name]):
            (cache / f"{record['sha256']}.parquet").write_bytes(b"obsolete event cache")
    retained["events"] = f"fr3_cache/events-v1/{day}/{retained['sha256']}.parquet"
    scores = pd.read_parquet(scores_path)
    for version in (None, 2):
        stale.pop("event_version", None)
        if version is not None:
            stale["event_version"] = version
        reach.atomic_json(stale, schedule_path)
        scores.attrs["snapshot"] = hashlib.sha256(
            json.dumps(stale, sort_keys=True).encode()
        ).hexdigest()
        reach.atomic_parquet(scores, scores_path)
        with pytest.raises(ValueError, match="snapshot.*--supply-only"):
            run_small_reach(tmp_path, fake_router)

    refreshed = reach.prepare_supply(raw, processed)
    assert refreshed == json.loads(schedule_path.read_text())
    for name in ("1.zip", new_feed.name):
        record = refreshed["feeds"][name]
        assert "reason" not in record
        assert Path(record["events"]).parts[1] == f"events-v{refreshed['event_version']}"
        assert not pd.read_parquet(processed / record["events"]).empty
    run_small_reach(tmp_path, fake_router)


def test_empty_regional_destination_clip_is_unrouted(
    tmp_path: Path, fake_router: FakeRouter
) -> None:
    run_small_reach(tmp_path, fake_router)
    calls = fake_router.calls.copy()
    for kind in reach.DEST_TYPES:
        path = tmp_path / "processed" / f"destinations_{kind}.parquet"
        pd.read_parquet(path).assign(lon=2.3, lat=48.8).to_parquet(path)

    result = run_small_reach(tmp_path, fake_router)
    cached = run_small_reach(tmp_path, fake_router)
    pd.testing.assert_frame_equal(cached, result)
    assert fake_router.calls == calls
    assert result[reach.COUNT_COLS].isna().all().all()
    assert result.reason.eq("no_regional_destinations").all()
    assert result.n_origins_routed.eq(0).all()


@pytest.fixture
def r5_network_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    cache = tmp_path / "r5py-cache"
    cache.mkdir()
    jar = tmp_path / "r5.jar"
    jar.write_bytes(b"first jar")
    state = SimpleNamespace(cache=cache, jar=jar, inputs=[], loads=[], saves=[])

    class TransportNetwork:
        def __init__(self, pbf: Path, gtfs: list[Path]) -> None:
            for source in map(Path, [pbf, *gtfs]):
                target = cache / source.name
                if not target.exists():
                    try:
                        target.symlink_to(source)
                    except OSError:
                        shutil.copyfile(source, target)
                assert target.read_bytes() == source.read_bytes()
                state.inputs.append(target)
            path = cache / "inputs.transport_network"
            try:
                self._load_pickled_transport_network(path)
            except FileNotFoundError:
                self._save_pickled_transport_network(None, [], path)

        def _load_pickled_transport_network(self, path: Path) -> bytes:
            state.loads.append(path)
            return path.read_bytes()

        def _save_pickled_transport_network(
            self, network: object, warnings: list[str], path: Path
        ) -> None:
            state.saves.append(path)
            path.write_bytes(b"network")

    r5py = ModuleType("r5py")
    r5py.TransportNetwork = TransportNetwork
    util = ModuleType("r5py.util")
    util.Config = lambda: SimpleNamespace(CACHE_DIR=cache)
    monkeypatch.setitem(sys.modules, "r5py", r5py)
    monkeypatch.setitem(sys.modules, "r5py.util", util)
    monkeypatch.setattr(reach, "use_java21", lambda: "fixture")
    monkeypatch.setattr(reach, "r5_jar_fingerprint", lambda: dest.sha256(jar))
    return state


def test_r5_serialized_network_cache_is_keyed_by_jar(
    tmp_path: Path, r5_network_stub: SimpleNamespace
) -> None:
    pbf = tmp_path / "region.osm.pbf"
    pbf.write_bytes(b"OSM extract")
    first = dest.sha256(r5_network_stub.jar)
    reach.R5Router(pbf, [])
    reach.R5Router(pbf, [])
    r5_network_stub.jar.write_bytes(b"second jar")
    second = dest.sha256(r5_network_stub.jar)
    reach.R5Router(pbf, [])

    assert len(r5_network_stub.saves) == 2
    a, b = r5_network_stub.saves
    assert first in a.parts and second in b.parts
    assert r5_network_stub.loads == [a, a, b]


def test_r5_working_copy_survives_interrupted_copy_without_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, r5_network_stub: SimpleNamespace
) -> None:
    pbf, feed = tmp_path / "region.osm.pbf", tmp_path / "feed.zip"
    pbf.write_bytes(b"OSM extract")
    feed.write_bytes(b"complete feed")
    copyfile = shutil.copyfile

    def deny_symlinks(*args, **kwargs) -> None:
        raise OSError("symlinks unavailable")

    def interrupt_feed_copy(source: Path, target: Path) -> None:
        if Path(source) == feed:
            Path(target).write_bytes(b"partial")
            raise InterruptedError("copy interrupted")
        copyfile(source, target)

    monkeypatch.setattr(Path, "symlink_to", deny_symlinks)
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copyfile", interrupt_feed_copy)
        with pytest.raises(InterruptedError, match="copy interrupted"):
            reach.R5Router(pbf, [feed])

    reach.R5Router(pbf, [feed])
    working_copies = r5_network_stub.inputs[-2:]
    assert [path.read_bytes() for path in working_copies] == [b"OSM extract", b"complete feed"]


def test_cache_only_routes_new_coordinates_and_recounts_existing_sites(tmp_path: Path) -> None:
    areas, ends, router = origins(), points(), Timetable()
    reach.route_batches(areas, ends, DAY, tmp_path, lambda: router)
    assert router.calls == ["A", "B", "E"]

    # An extra destination shares G's site, but counts as a separate job.
    updated = pd.concat([ends.iloc[::-1], ends.iloc[[2]].assign(dest_id="L", dest_type="jobs")])
    cached = reach.route_batches(areas, updated, DAY, tmp_path, pytest.fail)
    a_jobs = cached.set_index(["iris_code", "dest_type"]).loc[("A", "jobs"), reach.COUNT_COLS]
    assert a_jobs.tolist() == [1, 2, 3]

    moved = areas.assign(lon=areas.lon.where(areas.iris_code.ne("B"), 2.315))
    actual = reach.route_batches(moved, ends, DAY, tmp_path, lambda: router, chunk_size=2)
    assert router.calls == ["A", "B", "E", "B"]
    expected = reach.route_chunk(moved, ends, Timetable(), DAY)
    order = ["iris_code", "dest_type"]
    pd.testing.assert_frame_equal(
        actual.sort_values(order).reset_index(drop=True),
        expected.sort_values(order).reset_index(drop=True),
        check_exact=True,
    )


def test_regional_matrix_counts_are_independent_of_batch_size(tmp_path: Path) -> None:
    class PreparedTimetable(Timetable):
        preparations = 0

        def prepare_matrix(self, ends: pd.DataFrame, day: str) -> reach.MinuteMatrix:
            assert ends.dest_id.tolist() == points().dest_id.tolist() and day == DAY
            self.preparations += 1

            def matrix(starts: pd.DataFrame) -> np.ndarray:
                self.calls.extend(starts.iris_code)
                return np.array([self.minutes[code] for code in starts.iris_code], dtype=float)

            return matrix

        def matrix(self, starts: pd.DataFrame, ends: pd.DataFrame, day: str) -> pd.DataFrame:
            pytest.fail("prepared routing should reuse its linked destinations")

    def ordered(frame: pd.DataFrame) -> pd.DataFrame:
        return frame.sort_values(["iris_code", "dest_type"]).reset_index(drop=True)

    areas = origins().sample(frac=1, random_state=7)
    reference = reach.route_batches(
        areas, points(), DAY, tmp_path / "reference", Timetable, legacy_matrix=True
    )
    for size in (1, 2, len(areas)):
        router = PreparedTimetable()
        actual = reach.route_batches(
            areas,
            points(),
            DAY,
            tmp_path / str(size),
            lambda router=router: router,
            chunk_size=size,
        )
        pd.testing.assert_frame_equal(ordered(actual), ordered(reference), check_exact=True)
        assert router.preparations == 1
        assert router.calls == ["A", "B", "E"]


def test_shared_sites_expand_back_to_every_destination() -> None:
    ends = pd.DataFrame(
        {
            "dest_id": ["J", "G", "S", "H", "M"],
            "lon": [2.4, 2.3, 2.4, 2.3, 2.3],
            "lat": [48.8, 48.8, 48.8, 48.9, 48.8],
        }
    )
    sites, column = reach.unique_sites(ends)
    assert sites.dest_id.tolist() == ["J", "G", "H"]
    pd.testing.assert_frame_equal(
        sites.iloc[column][["lon", "lat"]].reset_index(drop=True), ends[["lon", "lat"]]
    )


def fake_r5_router(monkeypatch: pytest.MonkeyPatch, minutes: dict[float, int]) -> reach.R5Router:
    """R5Router with stubbed Java classes. Travel time depends only on destination longitude."""

    class Computer:
        def __init__(self, task: SimpleNamespace, network: object) -> None:
            self.sites = task.destinations.geometry

        def computeTravelTimes(self) -> SimpleNamespace:
            values = [[minutes[site.x] for site in self.sites]]
            return SimpleNamespace(travelTimes=SimpleNamespace(getValues=lambda: values))

    names = ("com", "com.conveyal", "com.conveyal.r5", "com.conveyal.r5.analyst")
    modules = [ModuleType(name) for name in names]
    modules[-1].TravelTimeComputer = Computer
    for parent, child in pairwise(modules):
        setattr(parent, child.__name__.rsplit(".", 1)[-1], child)
    for module in modules:
        monkeypatch.setitem(sys.modules, module.__name__, module)
    router = object.__new__(reach.R5Router)
    router.network = object()
    router.r5 = SimpleNamespace(
        RegionalTask=lambda network, **request: SimpleNamespace(**request),
        TransportMode=SimpleNamespace(TRANSIT="transit", WALK="walk"),
    )
    router.routable = lambda frame: pd.Series(True, index=frame.index)
    return router


def test_prepared_matrix_expands_shared_sites_before_counting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # K is alone at 30 minutes. J1, J2 and G share one site at 15 minutes.
    ends = pd.DataFrame(
        {
            "dest_id": ["K", "J1", "J2", "G"],
            "dest_type": ["jobs", "jobs", "jobs", "gp"],
            "lon": [2.4, 2.3, 2.3, 2.3],
            "lat": 48.8,
            "weight": [50, 50, 50, 1],
        }
    )
    router = fake_r5_router(monkeypatch, {2.3: 15, 2.4: 30})
    areas = origins().iloc[:1]
    prepared = router.prepare_matrix(ends, DAY)
    fast = reach.route_chunk(areas, ends, router, DAY, minute_matrix=prepared)
    counts = fast.set_index("dest_type")
    # One count per row, never per site or weight. A reversed index gives jobs t_15 == 3.
    assert counts.loc["jobs", reach.COUNT_COLS].tolist() == [2, 3, 3]
    assert counts.loc["gp", reach.COUNT_COLS].tolist() == [1, 1, 1]
    pd.testing.assert_frame_equal(fast, reach.route_chunk(areas, ends, router, DAY))


@pytest.mark.parametrize("prepared", [True, False])
def test_duplicate_destination_id_fails_on_both_paths(prepared: bool) -> None:
    ends = points().assign(dest_id=["J", "J", "G", "S", "H", "M"])
    areas = origins().iloc[:1]
    minute_matrix = (lambda starts: np.zeros((len(starts), len(ends)))) if prepared else None
    with pytest.raises(ValueError, match="duplicate R5 OD results"):
        reach.route_chunk(areas, ends, Timetable(), DAY, minute_matrix=minute_matrix)


def test_prepared_matrix_defaults_to_half_the_cpus(monkeypatch: pytest.MonkeyPatch) -> None:
    pools = []
    parallel = joblib.Parallel

    def spy(**options: object) -> joblib.Parallel:
        pools.append(options["n_jobs"])
        return parallel(**options)

    monkeypatch.setattr(joblib, "Parallel", spy)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    ends = points().assign(lon=2.3)
    router = fake_r5_router(monkeypatch, {2.3: 15})
    router.prepare_matrix(ends, DAY)(origins().iloc[:1])
    router.matrix(origins().iloc[:1], ends, DAY)
    assert pools == [4, 4]


def test_missing_od_pair_fails_before_checkpoint(tmp_path: Path) -> None:
    router = Timetable()
    matrix = router.matrix
    router.matrix = lambda *args: matrix(*args).iloc[1:]
    with pytest.raises(ValueError, match="Incomplete"):
        reach.route_batches(origins(), points(), DAY, tmp_path, lambda: router)
    fixed = Timetable()
    reach.route_batches(origins(), points(), DAY, tmp_path, lambda: fixed)
    assert fixed.calls == ["A", "B", "E"]


def test_missing_dated_regional_timetable_is_null(tmp_path: Path) -> None:
    result = reach.route_batches(origins(), points(), DAY, tmp_path, lambda: None, chunk_size=1)
    assert result[reach.COUNT_COLS].isna().all().all()
    assert result.loc[result.lsoa.ne("D"), "reason"].eq("no_active_regional_timetable").all()
    assert reach.summarise_coverage(result)["median_counts"]["gp"]["t_15"] is None


def projected(frame: pd.DataFrame, x: list[int]) -> pd.DataFrame:
    transform = Transformer.from_crs(2154, 4326, always_xy=True)
    frame["lon"], frame["lat"] = transform.transform(
        np.array(x) + 650_000, np.full(len(x), 6_860_000)
    )
    return frame


def test_two_step_ratios_cross_region_boundary() -> None:
    # Stop 1 sees A+B: 80/(100+300)=0.2. Stop 2 sees B: 60/300=0.2.
    areas = projected(
        pd.DataFrame(
            {"iris_code": list("ABC"), "region": ["r1", "r2", "r2"], "population": [100, 300, 40]}
        ),
        [0, 600, 3000],
    )
    supply = projected(pd.DataFrame({"departures": [80, 60]}), [300, 700])
    scores = reach.sfca_scores(areas, supply)
    np.testing.assert_allclose(scores.sfca_score, [0.2, 0.4, 0])
    np.testing.assert_allclose(scores.sfca_score_norm, [0.5, 1, 0])
    assert scores.attrs["sfca_scale"] == pytest.approx(0.4)
    areas.loc[0, "lon"] = np.nan
    assert reach.sfca_scores(areas, supply).sfca_reason.iloc[0] == "missing_or_invalid_origin"
    with pytest.raises(ValueError, match="No dated"):
        reach.sfca_scores(areas, supply.iloc[:0])


@pytest.mark.parametrize(
    "population, reason, neighbor_score",
    [
        (0.0, "zero_population", 0.8),
        (-1.0, "unknown_catchment_population", np.nan),
        (np.nan, "unknown_catchment_population", np.nan),
        (np.inf, "unknown_catchment_population", np.nan),
    ],
)
def test_two_step_scores_require_positive_population(
    population: float, reason: str, neighbor_score: float,
) -> None:
    areas = projected(pd.DataFrame({
        "iris_code": list("ABCD"), "region": "r", "population": [100, population, population, 50],
    }), [0, 600, 2000, 3000])
    supply = projected(pd.DataFrame({"departures": [80, 20]}), [300, 3000])
    scores = reach.sfca_scores(areas, supply).set_index("iris_code")

    assert scores.loc[["B", "C"], ["sfca_score", "sfca_score_norm"]].isna().all().all()
    assert scores.loc[["B", "C"], "sfca_reason"].eq(reason).all()
    np.testing.assert_allclose(scores.sfca_score.loc[["A", "D"]], [neighbor_score, 0.4])
    if population == 0:
        assert pd.isna(scores.at["A", "sfca_reason"])
        assert scores.at["A", "sfca_score_norm"] == 1.0
    else:
        assert scores.at["A", "sfca_reason"] == reason
        assert pd.isna(scores.at["A", "sfca_score_norm"])


def test_activity_zone_keeps_its_distinct_rank() -> None:
    # 50 one-person IRIS share a 100-departure stop: 100/50 = 2 each.
    # 50 more share a 50-departure stop 2 km away: 50/50 = 1 each.
    # A 1-resident activity zone sits alone at a 50-departure stop: 50/1 = 50.
    x = [0] * 50 + [2000] * 50 + [5000]
    areas = projected(
        pd.DataFrame(
            {"iris_code": [f"I{i:03}" for i in range(101)], "region": "r", "population": 1}
        ),
        x,
    )
    supply = projected(pd.DataFrame({"departures": [100, 50, 50]}), [0, 2000, 5000])
    scores = reach.sfca_scores(areas, supply)
    assert scores.sfca_score.tolist() == [2.0] * 50 + [1.0] * 50 + [50.0]
    assert scores.attrs["sfca_scale"] == pytest.approx(50.0)
    assert scores.sfca_score_norm.tolist() == [0.04] * 50 + [0.02] * 50 + [1.0]


def test_blank_and_repeated_trip_rows() -> None:
    frame = pd.DataFrame({"trip_id": ["t", "t", "", "u"], "route_id": ["r", "r", "", "r"]})
    assert reach._keyed(frame, "trip_id", "trips.txt").trip_id.tolist() == ["t", "u"]
    frame.loc[1, "route_id"] = "other"
    with pytest.raises(ValueError, match="conflicting duplicate trip_id"):
        reach._keyed(frame, "trip_id", "trips.txt")


def test_bpe_codes_ids_and_geography(tmp_path: Path) -> None:
    codes = ["D265", "D265", "D202", "D101", "B105", "C108", "C305", "B105"]
    path = tmp_path / "bpe.parquet"
    pd.DataFrame(
        {
            "AN": "2025",
            "TYPEQU": codes,
            "LATITUDE": [48.8] * 7 + [16.2],
            "LONGITUDE": [2.3] * 7 + [-61.5],
            "DCIRIS": "751010101",
            "NOMRS": "",
        }
    ).to_parquet(path)
    result = dest.bpe_points(path)
    assert {kind: len(frame) for kind, frame in result.items()} == {
        "gp": 2,
        "school": 1,
        "hospital": 1,
        "supermarket": 1,
    }
    assert pd.concat(result.values()).dest_id.is_unique
    dest.write_points(result, tmp_path / "france")
    assert (
        pd.read_parquet(tmp_path / "france/destinations_gp.parquet")
        .source.eq("INSEE BPE 2025")
        .all()
    )


def test_resumed_input_checks_range_and_preserves_raw_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "stock.parquet"
    prefix = tmp_path / "stock.parquet.part"
    prefix.write_bytes(b"abcd")
    staged = tmp_path / "assembled"

    def suffix(request: Request, timeout: int) -> BytesIO:
        assert request.get_header("Range") == "bytes=4-"
        stream = BytesIO(b"efg")
        stream.status = 206
        stream.headers = {"Content-Range": "bytes 4-6/7"}
        return stream

    monkeypatch.setattr(dest, "urlopen", suffix)
    dest._download("https://example.org/dated-stock", path, staged)
    assert staged.read_bytes() == b"abcdefg"
    assert prefix.read_bytes() == b"abcd"
    prefix.write_bytes(b"abc")

    def mismatched(request: Request, timeout: int) -> BytesIO:
        stream = BytesIO(b"efg")
        stream.status = 206
        stream.headers = {"Content-Range": "bytes 4-6/7"}
        return stream

    monkeypatch.setattr(dest, "urlopen", mismatched)
    with pytest.raises(ValueError, match="Unexpected range"):
        dest._download("https://example.org/dated-stock", path, staged)
    assert not path.exists()


def test_jobs_count_active_employer_sites_not_employees(tmp_path: Path) -> None:
    stock, geo = tmp_path / "stock.parquet", tmp_path / "geo.parquet"
    pd.DataFrame(
        {
            "siret": list("abcdefg"),
            "etatAdministratifEtablissement": list("AAFAAAA"),
            "caractereEmployeurEtablissement": list("OOONOOO"),
        }
    ).to_parquet(stock)
    pd.DataFrame(
        {
            "siret": list("abcdefg"),
            # Published x/y are in a per-row EPSG; only the WGS84 pair is read.
            "x": 650000,
            "y": 6860000,
            "x_longitude": [2.30, 2.40, 2.30, 2.30, -61.5, 3.0, 0],
            "y_latitude": [48.80, 48.90, 48.80, 48.80, 16.2, 42.0, 0],
            "plg_iris": ["0101"] * 5 + ["CSZ", "0101"],
            "plg_code_commune": ["75101"] * 4 + ["97101", "2A001", "75101"],
        }
    ).to_parquet(geo)
    frame = dest.job_points(stock, geo)
    assert frame[["dest_id", "weight"]].values.tolist() == [
        ["sirene-2A0010000", 1],
        ["sirene-751010101", 2],
    ]
    # Mean of active employers a (2.30, 48.80) and b (2.40, 48.90).
    assert frame[["lon", "lat"]].values.round(6).tolist() == [[3.0, 42.0], [2.35, 48.85]]


def tiny_gtfs(path: Path, **overrides: str) -> None:
    tables = {
        "routes": "route_id,route_type,route_short_name\nr,3,12\n",
        "trips": "route_id,service_id,trip_id\nr,w,t\nr,w,u\n",
        "agency": "agency_name,agency_url,agency_timezone\nTest,https://example.test,Europe/Paris\n",
        "stops": "stop_id,stop_name,stop_lat,stop_lon\na,A,48.8,2.3\nb,B,48.8,2.31\nc,C,45.5,4.2\n",
        "calendar_dates": "service_id,date,exception_type\nw,20260819,1\n",
        "stop_times": "trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,08:00:00,08:00:00,1\nt,b,08:15:00,08:15:00,2\n"
        "t,c,12:00:00,12:00:00,3\nu,c,13:00:00,13:00:00,1\n",
        # Only refers to a stop outside the test box.
        "transfers": "from_stop_id,to_stop_id,transfer_type\nc,c,0\n",
    }
    with ZipFile(path, "w") as feed:
        for name, csv in (tables | overrides).items():
            feed.writestr(name + ".txt", csv)


@pytest.mark.parametrize("missing", [" ", "unknown_agency"])
@pytest.mark.parametrize("first_id", ["a", "aequitas_unassigned"])
@pytest.mark.parametrize("keep_valid", [True, False])
def test_clip_repairs_routes_without_an_agency_in_multi_agency_feeds(
    tmp_path: Path, keep_valid: bool, first_id: str, missing: str
) -> None:
    source = tmp_path / "nap_gtfs" / "source.zip"
    source.parent.mkdir()
    tiny_gtfs(
        source,
        agency="agency_id,agency_name,agency_url,agency_timezone,agency_lang\n"
        f"{first_id},First,https://example.test,Europe/Paris,fr\n"
        "b,Second,https://example.test,Europe/Paris,en\n",
        routes=f"route_id,agency_id,route_type,route_short_name\nr,{first_id},3,12\ns,{missing},3,13\n",
        trips=f"route_id,service_id,trip_id\n{'r' if keep_valid else 's'},w,t\ns,w,u\n",
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,08:00:00,08:00:00,1\nt,b,08:15:00,08:15:00,2\n"
        "u,a,09:00:00,09:00:00,1\nu,b,09:15:00,09:15:00,2\n",
        frequencies="trip_id,start_time,end_time,headway_secs\nu,09:00:00,10:00:00,600\n",
        transfers="from_stop_id,to_stop_id,from_route_id,to_route_id,transfer_type\na,b,s,r,0\n",
    )
    bounds = (2, 48, 3, 49)
    schedule = {"weekday": DAY, "feeds": {source.name: {
        "bounds": bounds, "sha256": dest.sha256(source), "url": "https://feed.example/resource",
    }}}
    cache = tmp_path / "clips"
    (clipped,) = reach.regional_gtfs(tmp_path, cache, bounds, schedule)
    assert reach.regional_gtfs(tmp_path, cache, bounds, schedule) == [clipped]
    report = clipped.with_suffix(".excluded.json")
    assert json.loads(report.read_text(encoding="utf-8")) == {
        "reasons": [], "repairs": {"blank_agency_id": 1}
    }
    with ZipFile(clipped) as feed:
        agencies = pd.read_csv(feed.open("agency.txt")).set_index("agency_id")
        source_id = "aequitas_unassigned_source" if first_id == "aequitas_unassigned" else first_id
        assert agencies.index.tolist() == [source_id, "b", "aequitas_unassigned"]
        assert agencies.loc["aequitas_unassigned"].to_dict() == {
            "agency_name": "Unassigned (blank agency_id in source)",
            "agency_url": "https://feed.example/resource",
            "agency_timezone": "Europe/Paris",
            "agency_lang": "fr",
        }
        routes = pd.read_csv(feed.open("routes.txt")).set_index("route_id")
        expected_routes = {"r": source_id} if keep_valid else {}
        assert routes.agency_id.to_dict() == expected_routes | {"s": "aequitas_unassigned"}
        trips = pd.read_csv(feed.open("trips.txt")).set_index("trip_id")
        expected_trips = {"t": "r" if keep_valid else "s"}
        expected_trips.update({f"u__f{start}": "s" for start in range(32400, 36000, 600)})
        assert trips.route_id.to_dict() == expected_trips
        stop_times = pd.read_csv(feed.open("stop_times.txt"))
        assert stop_times.trip_id.value_counts().to_dict() == dict.fromkeys(expected_trips, 2)
        assert ("transfers.txt" in feed.namelist()) is keep_valid


def test_clip_expands_frequency_trips_on_the_service_clock(tmp_path: Path) -> None:
    source, clipped = tmp_path / "source.zip", tmp_path / "clipped.zip"
    tiny_gtfs(
        source,
        trips="route_id,service_id,trip_id,trip_headsign\nr,w,t,North\nr,w,u,South\n",
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,06:08:00,06:09:00,10\nu,a,09:00:00,09:00:00,1\n"
        "t,c,06:04:00,06:05:00,2\nt,b,06:17:00,06:18:00,20\n"
        "u,b,09:15:00,09:15:00,2\n",
        frequencies="trip_id,start_time,end_time,headway_secs,exact_times\n"
        "t,08:11:00,08:31:00,600,0\nt,24:00:00,24:15:00,420,1\n",
        transfers="from_stop_id,to_stop_id,from_trip_id,to_trip_id,transfer_type\n"
        "b,b,t,u,0\n",
    )

    assert reach.clip_gtfs(source, (2, 48, 3, 49), clipped, DAY)
    with ZipFile(clipped) as feed:
        trips = pd.read_csv(feed.open("trips.txt")).set_index("trip_id", verify_integrity=True)
        times = pd.read_csv(feed.open("stop_times.txt"))
        transfers = pd.read_csv(feed.open("transfers.txt"))
        assert "frequencies.txt" not in feed.namelist()
        assert set(pd.read_csv(feed.open("stops.txt")).stop_id) == {"a", "b", "c"}

    expected = {
        "t__f29460": ("08:11:00", "08:10:00", "08:14:00", "08:24:00"),
        "t__f30060": ("08:21:00", "08:20:00", "08:24:00", "08:34:00"),
        "t__f86400": ("24:00:00", "23:59:00", "24:03:00", "24:13:00"),
        "t__f86820": ("24:07:00", "24:06:00", "24:10:00", "24:20:00"),
        "t__f87240": ("24:14:00", "24:13:00", "24:17:00", "24:27:00"),
    }
    assert set(trips.index) == set(times.trip_id) == {"u", *expected}
    assert set(transfers.from_trip_id) == set(expected)
    assert transfers.to_trip_id.tolist() == ["u"] * 5
    assert trips.loc[list(expected)].values.tolist() == [["r", "w", "North"]] * 5
    assert len(times) == 17
    assert times.loc[times.trip_id.eq("u"), "departure_time"].tolist() == ["09:00:00", "09:15:00"]
    for trip_id, (departure, first_arrival, next_arrival, last_departure) in expected.items():
        trip_times = times.loc[times.trip_id.eq(trip_id)].sort_values("stop_sequence")
        assert trip_times.stop_id.tolist() == ["c", "a", "b"]
        assert trip_times.departure_time.iloc[[0, 2]].tolist() == [departure, last_departure]
        assert trip_times.arrival_time.iloc[:2].tolist() == [first_arrival, next_arrival]


def test_clip_frequency_dwell_at_midnight_excludes_only_negative_instance(tmp_path: Path) -> None:
    source, clipped = tmp_path / "source.zip", tmp_path / "clipped.zip"
    tiny_gtfs(
        source,
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,b,00:11:00,00:12:00,2\nt,a,00:00:00,00:01:00,1\n",
        frequencies="trip_id,start_time,end_time,headway_secs\nt,00:00:00,00:02:00,60\n",
    )

    assert reach.clip_gtfs(source, (2, 48, 3, 49), clipped, DAY)
    with ZipFile(clipped) as feed:
        assert pd.read_csv(feed.open("trips.txt")).trip_id.tolist() == ["t__f60"]
        times = pd.read_csv(feed.open("stop_times.txt")).sort_values("stop_sequence")
    assert times.trip_id.tolist() == ["t__f60", "t__f60"]
    assert times.arrival_time.tolist() == ["00:00:00", "00:11:00"]
    assert times.departure_time.tolist() == ["00:01:00", "00:12:00"]


@pytest.mark.parametrize("headway", ["0", "-60", "", None])
def test_clip_invalid_frequency_headway_never_becomes_scheduled(
    tmp_path: Path, headway: str | None
) -> None:
    source, clipped = tmp_path / "source.zip", tmp_path / "clipped.zip"
    frequencies = "trip_id,start_time,end_time\nt,08:00:00,08:30:00\n"
    if headway is not None:
        frequencies = (
            f"trip_id,start_time,end_time,headway_secs\nt,08:00:00,08:30:00,{headway}\n"
        )
    tiny_gtfs(
        source,
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,08:00:00,08:00:00,1\nt,b,08:15:00,08:15:00,2\n"
        "u,a,09:00:00,09:00:00,1\nu,b,09:15:00,09:15:00,2\n",
        frequencies=frequencies,
    )

    assert reach.clip_gtfs(source, (2, 48, 3, 49), clipped, DAY)
    with ZipFile(clipped) as feed:
        assert pd.read_csv(feed.open("trips.txt")).trip_id.tolist() == ["u"]
        assert pd.read_csv(feed.open("stop_times.txt")).trip_id.tolist() == ["u", "u"]


def test_clip_frequency_ids_avoid_all_source_trip_ids(tmp_path: Path) -> None:
    source, clipped = tmp_path / "source.zip", tmp_path / "clipped.zip"
    tiny_gtfs(
        source,
        trips="route_id,service_id,trip_id\nr,w,t\nr,w,t__f86400\nr,w,t__f86400_1\n",
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,08:00:00,08:00:00,1\nt,b,08:15:00,08:15:00,2\n"
        "t__f86400,a,09:00:00,09:00:00,1\nt__f86400,b,09:15:00,09:15:00,2\n"
        "t__f86400_1,c,10:00:00,10:00:00,1\n",
        frequencies="trip_id,start_time,end_time,headway_secs\nt,24:00:00,24:10:00,600\n",
    )

    for target in (clipped, tmp_path / "repeat.zip"):
        assert reach.clip_gtfs(source, (2, 48, 3, 49), target, DAY)
        with ZipFile(target) as feed:
            assert set(pd.read_csv(feed.open("trips.txt")).trip_id) == {"t__f86400", "t__f86400_2"}
            times = pd.read_csv(feed.open("stop_times.txt"))
        first_departures = times.loc[times.stop_sequence.eq(1)].set_index("trip_id").departure_time
        assert first_departures.to_dict() == {
            "t__f86400": "09:00:00",
            "t__f86400_2": "24:00:00",
        }


def test_clip_clears_block_id_only_for_expanded_frequency_trips(tmp_path: Path) -> None:
    source, clipped = tmp_path / "source.zip", tmp_path / "clipped.zip"
    tiny_gtfs(
        source,
        trips="route_id,service_id,trip_id,block_id\nr,w,t,shared\nr,w,u,shared\n",
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,08:00:00,08:00:00,1\nt,b,08:15:00,08:15:00,2\n"
        "u,a,09:00:00,09:00:00,1\nu,b,09:15:00,09:15:00,2\n",
        frequencies="trip_id,start_time,end_time,headway_secs\nt,08:00:00,08:20:00,600\n",
    )

    assert reach.clip_gtfs(source, (2, 48, 3, 49), clipped, DAY)
    with ZipFile(clipped) as feed:
        trips = pd.read_csv(feed.open("trips.txt"), keep_default_na=False).set_index("trip_id")
    assert trips.block_id.to_dict() == {"t__f28800": "", "t__f29400": "", "u": "shared"}


@pytest.mark.parametrize("keep_valid", [True, False])
def test_regional_clip_reports_frequency_exclusions(tmp_path: Path, keep_valid: bool) -> None:
    source = tmp_path / "nap_gtfs" / "source.zip"
    source.parent.mkdir()
    tiny_gtfs(
        source,
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,00:00:00,00:01:00,1\nt,b,00:11:00,00:12:00,2\n",
        frequencies="trip_id,start_time,end_time,headway_secs\n"
        "t,00:01:00,00:02:00,0\n"
        + ("t,00:00:00,00:02:00,60\n" if keep_valid else "t,00:00:00,00:01:00,60\n"),
    )
    bounds = (2, 48, 3, 49)
    schedule = {
        "weekday": DAY, "feeds": {source.name: {"bounds": bounds, "sha256": dest.sha256(source)}}
    }
    cache = tmp_path / "clips"
    for _ in range(2):
        clips = reach.regional_gtfs(tmp_path, cache, bounds, schedule)
        assert len(clips) == int(keep_valid)
        (report,) = cache.glob("*.excluded.json")
        assert json.loads(report.read_text(encoding="utf-8")) == {
            "reasons": [
                "Frequency trip t at 00:01:00: invalid headway_secs '0'",
                "Frequency trip t__f0: negative shifted stop time",
            ]
        }


def test_regional_clip_rebuilds_pre_re_review_cache(tmp_path: Path) -> None:
    source = tmp_path / "nap_gtfs" / "source.zip"
    source.parent.mkdir()
    tiny_gtfs(
        source, frequencies="trip_id,start_time,end_time,headway_secs\nt,08:11:00,08:21:00,600\n"
    )
    bounds = (2, 48, 3, 49)
    digest = dest.sha256(source)
    schedule = {"weekday": DAY, "feeds": {source.name: {"bounds": bounds, "sha256": digest}}}
    cache = tmp_path / "clips"
    cache.mkdir()
    old_key = hashlib.sha256(json.dumps([digest, DAY, bounds, 5]).encode()).hexdigest()
    old_clip = cache / f"fr3-{source.stem}-{old_key}.zip"
    shutil.copyfile(source, old_clip)

    (clipped,) = reach.regional_gtfs(tmp_path, cache, bounds, schedule)
    assert clipped != old_clip
    assert reach.regional_gtfs(tmp_path, cache, bounds, schedule) == [clipped]
    with ZipFile(clipped) as feed:
        assert "frequencies.txt" not in feed.namelist()
        assert pd.read_csv(feed.open("trips.txt")).trip_id.tolist() == ["t__f29460"]


def test_regional_clip_reports_last_quarantined_regional_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _repair_fixture(
        tmp_path,
        trips="route_id,service_id,trip_id\nr,w,t\nr,other,t\nr,w,u\n",
    )
    areas = origins()
    write_iris_inputs(tmp_path, areas, monkeypatch)
    schedule = reach.prepare_supply(tmp_path, tmp_path)
    assert "bounds" in schedule["feeds"][source.name]

    cache = tmp_path / "clips"
    assert reach.regional_gtfs(tmp_path, cache, (4, 45, 5, 46), schedule) == []
    regional_bounds = (2, 45, 5, 49)
    assert reach.regional_gtfs(tmp_path, cache, regional_bounds, schedule) == []
    (report,) = cache.glob("*.excluded.json")
    reasons = ["No regional trips remain after quarantining conflicting trip IDs: t"]
    assert json.loads(report.read_text())["reasons"] == reasons

    (tmp_path / "france-latest.osm.pbf").write_bytes(b"fixture")
    for kind, frame in points().groupby("dest_type"):
        frame.to_parquet(tmp_path / f"destinations_{kind}.parquet")
    monkeypatch.setattr(reach, "routing_bounds", lambda *args: regional_bounds)
    monkeypatch.setattr(reach, "r5_jar_fingerprint", lambda: "fixture-jar")
    monkeypatch.setattr(reach, "extract_osm", lambda *args, **kwargs: None)
    reach.run_reach(tmp_path, tmp_path, areas, "ile-de-france")
    (regional_report,) = (tmp_path / "fr3_cache").glob("*/ile-de-france/gtfs_excluded.json")
    assert json.loads(regional_report.read_text()) == {source.name: reasons}


def test_real_calendar_and_gtfs_clip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "nap_gtfs").mkdir()
    source = tmp_path / "nap_gtfs/1.zip"
    tiny_gtfs(source)
    (tmp_path / "nap_gtfs_catalog.json").write_text('[{"resource_id":1,"url":"fixture"}]')
    day, records = reach._calendar_index(tmp_path)
    assert day == DAY and "reason" not in records["1.zip"]
    clipped = tmp_path / "subset.zip"
    assert reach.clip_gtfs(source, (2, 48, 3, 49), clipped)
    with ZipFile(clipped) as feed:
        # R5 rejects present-but-empty tables, so an emptied transfers.txt is dropped.
        assert "transfers.txt" not in feed.namelist()
        assert "calendar_dates.txt" in feed.namelist()
        times = pd.read_csv(feed.open("stop_times.txt"))
        assert times.stop_id.tolist() == ["a", "b"]
        assert times.departure_time.tolist() == ["08:00:00", "08:15:00"]
    areas = origins()
    write_iris_inputs(tmp_path, areas, monkeypatch)
    snap = reach.prepare_supply(tmp_path, tmp_path)
    assert snap["weekday"] == DAY
    assert snap["feeds"]["1.zip"]["bounds"] == [2.3, 45.5, 4.2, 48.8]
    scores = pd.read_parquet(tmp_path / "iris_2sfca.parquet")
    assert scores.loc[3, "sfca_reason"] == "missing_or_invalid_origin"


@pytest.mark.parametrize("stale_bus_table", [False, True])
def test_supply_scores_use_pinned_origins_and_rp2023_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_bus_table: bool,
) -> None:
    feed = tmp_path / "nap_gtfs/1.zip"
    make_feed(feed, trips=2)
    old = pd.DataFrame({
        "iris_code": ["341721403", "341721404"],
        "region": "corse", "lat": 42.2, "lon": [9.15, 9.1],
        "population": [100, 100],
    })
    iris_table = tmp_path / "iris_table.parquet"
    old.to_parquet(iris_table)
    if stale_bus_table:
        old.assign(population=200).to_parquet(tmp_path / demographics.BUS_SERVICE_FILE)
    old.to_parquet(tmp_path / "iris_centroids_vertex_mean.parquet")
    new = old.assign(lon=[9.1, 9.2], origin_shift_m=0.0, origin_method="fixture")
    points = new[["iris_code", "lat", "lon"]].assign(origin_rank=0, weight=1.0)
    census = tmp_path / "fr1_population_2023_melodi.zip"
    totals = new[["iris_code"]].rename(columns={"iris_code": "GEO"}).assign(
        GEO_OBJECT="IRIS", TIME_PERIOD=2023, OBS_VALUE=[1_000, 50],
        **demographics.POPULATION_FILTERS,
    )
    counts = pd.concat([totals, totals.assign(AGE="Y_GE65"), totals.assign(IMMI="1")])
    with ZipFile(census, "w") as archive:
        archive.writestr("population_data.csv", counts.to_csv(index=False, sep=";"))
    write_pinned_grid(tmp_path, old.iris_code)
    monkeypatch.setattr(demographics, "IGN_IRIS_FEATURES", 2)
    monkeypatch.setattr(demographics, "POPULATION_REFERENCE_2023", 1_050)
    monkeypatch.setattr(demographics, "read_filosofi_population_grid", lambda *_: None)
    monkeypatch.setattr(demographics, "weighted_iris_origin_pieces", lambda *_: (new, points))
    demographics.write_processed_origins(tmp_path, tmp_path)
    warehouse, _ = demographics.build_iris_table(
        new.drop(columns="population"),
        {"population": demographics.read_rp2023_census(tmp_path, "population")},
    )
    selection = select_nap_feeds(feed.parent)

    schedule = reach.prepare_supply(tmp_path, tmp_path, selection=selection)
    assert schedule == reach.prepare_supply(
        tmp_path, tmp_path, selection=selection, cached_only=True,
    )
    assert schedule["origins_sha256"] == dest.sha256(iris_table)
    assert schedule["origin_geometry_sha256"] == reach._origin_geometry_sha(
        reach.load_origin_points(tmp_path, new)
    )
    assert pd.read_parquet(iris_table).population.tolist() == [100, 100]
    scores = pd.read_parquet(tmp_path / "iris_2sfca.parquet")
    assert scores.sfca_score.tolist() == pytest.approx([2 / 1_000, 0.0])
    assert schedule["demand_sha256"] == scores.attrs["demand_sha256"]
    reach.verify_sfca_snapshot(scores, warehouse, selection)
    with pytest.raises(ValueError, match="Stale France 2SFCA snapshot"):
        reach.verify_sfca_snapshot(scores, new, selection)


def test_clip_drops_exact_repeated_rows(tmp_path: Path) -> None:
    source = tmp_path / "1.zip"
    tiny_gtfs(source)
    with ZipFile(source) as feed, ZipFile(tmp_path / "2.zip", "w") as repeated:
        for name in feed.namelist():
            body = feed.read(name).decode()
            if name == "calendar_dates.txt":
                body += "w,20260819,1\n"
            repeated.writestr(name, body)
    assert reach.clip_gtfs(tmp_path / "2.zip", (2, 48, 3, 49), tmp_path / "cut.zip", DAY)
    with ZipFile(tmp_path / "cut.zip") as cut:
        assert pd.read_csv(cut.open("calendar_dates.txt")).shape[0] == 1


def test_clip_rehashes_feed_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_router: FakeRouter
) -> None:
    feed = tmp_path / "nap_gtfs/feed.zip"
    make_feed(feed, trips=1)
    checked = {}
    first = reach.regional_feed_keys_for_clip(feed, checked)
    make_feed(feed, trips=2)
    assert reach.regional_feed_keys_for_clip(feed, checked) == first
    assert reach.regional_feed_keys_for_clip(feed, {}) != first

    bounds = (9.0, 42.0, 9.3, 42.4)
    schedule = {"weekday": DAY, "feeds": {feed.name: {"bounds": bounds, "sha256": first[1]}}}
    with pytest.raises(ValueError, match="Changed GTFS feed.zip"):
        reach.regional_gtfs(tmp_path, tmp_path / "clips", bounds, schedule, {})

    schedule["feeds"][feed.name]["sha256"] = dest.sha256(feed)
    clip_gtfs = reach.clip_gtfs

    def replace_during_clip(
        source: Path, box: reach.Bounds, target: Path, day: str, *,
        excluded: list[str], repairs: dict[str, int], catalog_entry: dict,
    ) -> bool:
        result = clip_gtfs(
            source, box, target, day, excluded=excluded, repairs=repairs,
            catalog_entry=catalog_entry,
        )
        assert result
        make_feed(source, trips=3)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(reach, "clip_gtfs", replace_during_clip)
        with pytest.raises(ValueError, match="Changed GTFS feed.zip"):
            reach.regional_gtfs(tmp_path, tmp_path / "clips", bounds, schedule, {})
    assert not list((tmp_path / "clips").glob("*.zip"))

    cut_osm = reach.extract_osm

    def replace_after_planning(pbf: Path, jobs: dict, scratch: Path, **kwargs: object) -> None:
        cut_osm(pbf, jobs, scratch, **kwargs)
        make_feed(pbf.parent / "nap_gtfs/1.zip", trips=3)

    monkeypatch.setattr(reach, "extract_osm", replace_after_planning)
    with pytest.raises(ValueError, match="Changed GTFS 1.zip"):
        run_small_reach(tmp_path / "reach", fake_router)
    assert not fake_router.calls


def test_r5check_sidecar_keyed_by_versions(tmp_path: Path) -> None:
    verdicts = {"a.zip": "ok"}
    sidecar = reach.write_r5check(tmp_path, verdicts, "1.0", "fr3-r5-v3", r5_jar_sha256="first")
    assert reach.read_r5check(sidecar, "1.0", "fr3-r5-v3", r5_jar_sha256="first") == verdicts
    assert reach.read_r5check(sidecar, "1.1", "fr3-r5-v3", r5_jar_sha256="first") is None
    assert reach.read_r5check(sidecar, "1.0", "fr3-r5-v4", r5_jar_sha256="first") is None
    assert reach.read_r5check(sidecar, "1.0", "fr3-r5-v3", r5_jar_sha256="second") is None


def test_json_roundtrip_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_text = Path.write_text

    def windows_write_text(path: Path, data: str, encoding: str | None = None) -> int:
        return write_text(path, data, encoding=encoding or "cp1252")

    monkeypatch.setattr(Path, "write_text", windows_write_text)
    path = tmp_path / "x.json"
    dest.atomic_json({"msg": "évité → ✓"}, path)
    assert json.loads(path.read_text(encoding="utf-8"))["msg"] == "évité → ✓"


def test_screen_excludes_feeds_r5_cannot_load_and_caches(tmp_path: Path) -> None:
    good, bad = tmp_path / "good.zip", tmp_path / "bad.zip"
    good.write_bytes(b"g")
    bad.write_bytes(b"b")
    errors = {good: [], bad: ["DuplicateKeyError: horaire évité → ✓"]}
    bad.with_name(bad.name + ".r5check.json").write_text(
        '{"errors": ["legacy verdict"]}', encoding="utf-8"
    )
    identity = {"r5_version": "1.0", "r5_jar_sha256": "first"}
    kept, excluded = reach.screen_gtfs([good, bad], errors.__getitem__, **identity)
    assert kept == [good]
    assert excluded == {"bad.zip": errors[bad]}
    # Cached verdicts: the JVM check is not repeated.
    assert reach.screen_gtfs([good, bad], pytest.fail, **identity) == (kept, excluded)
    assert reach.screen_gtfs(
        [good, bad], lambda path: [], r5_version="1.0", r5_jar_sha256="second"
    ) == ([good, bad], {})


def test_flex_windows_excluded_from_fixed_service_date(tmp_path: Path) -> None:
    folder = tmp_path / "nap_gtfs"
    folder.mkdir()
    tiny_gtfs(folder / "1.zip")
    with ZipFile(folder / "1.zip") as fixed, ZipFile(folder / "2.zip", "w") as flex:
        for name in fixed.namelist():
            if name == "stop_times.txt":
                flex.writestr(
                    name, "trip_id,location_id,start_pickup_drop_off_window\nt,zone,08:00:00\n"
                )
            else:
                flex.writestr(name, fixed.read(name))
    (tmp_path / "nap_gtfs_catalog.json").write_text('[{"resource_id":1},{"resource_id":2}]')
    day, feeds = reach._calendar_index(tmp_path)
    assert day == DAY
    assert feeds["2.zip"]["reason"] == "no_fixed_stop_departure_timetable"


def test_feed_with_a_missing_calendar_column_is_excluded(tmp_path: Path) -> None:
    folder = tmp_path / "nap_gtfs"
    folder.mkdir()
    tiny_gtfs(folder / "1.zip")
    with ZipFile(folder / "1.zip") as good, ZipFile(folder / "2.zip", "w") as bad:
        for name in good.namelist():
            bad.writestr(name, good.read(name))
        # A padded header, as one published feed has: the end_date column is not found.
        bad.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
            "start_date,end_date   \nw,0,0,1,0,0,0,0,20260801,20260831\n",
        )
    (tmp_path / "nap_gtfs_catalog.json").write_text('[{"resource_id":1},{"resource_id":2}]')
    day, feeds = reach._calendar_index(tmp_path)
    assert day == DAY
    assert feeds["2.zip"]["reason"].startswith("invalid_gtfs")


def test_regional_osm_cut_keeps_complete_walk_ways(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    osmium = pytest.importorskip("osmium")
    source = tmp_path / "fr.osm.pbf"
    nodes = {
        1: (2.30, 48.80),
        2: (2.40, 48.80),
        3: (3.50, 48.80),
        4: (5.00, 45.00),
        5: (5.10, 45.00),
        6: (2.31, 48.81),
        7: (2.32, 48.81),
    }
    ways = {
        10: ([1, 2, 3], {"highway": "footway"}),  # crosses the box edge: all nodes kept
        11: ([4, 5], {"highway": "primary"}),  # outside the box
        12: ([6, 7], {"building": "yes"}),
    }  # not part of the walk network
    with osmium.SimpleWriter(str(source)) as writer:
        for node_id, (lon, lat) in nodes.items():
            writer.add_node(osmium.osm.mutable.Node(id=node_id, location=(lon, lat), version=1))
        for way_id, (refs, tags) in ways.items():
            writer.add_way(osmium.osm.mutable.Way(id=way_id, nodes=refs, tags=tags, version=1))
    target = tmp_path / "idf/network/region.osm.pbf"
    reach.extract_osm(
        source, {"ile-de-france": ((2.0, 48.5, 3.0, 49.0), target)}, tmp_path / "scratch"
    )
    kept = {"n": set(), "w": set()}
    for obj in osmium.FileProcessor(str(target)):
        kept[obj.type_str()].add(obj.id)
    assert kept == {"n": {1, 2, 3}, "w": {10}}
    before = target.stat().st_mtime_ns
    reach.extract_osm(
        source, {"ile-de-france": ((2.0, 48.5, 3.0, 49.0), target)}, tmp_path / "scratch"
    )
    assert target.stat().st_mtime_ns == before

    digest = dest.sha256(source)
    changed_target = tmp_path / "idf/network/changed.osm.pbf"
    monkeypatch.setattr(reach, "sha256", lambda path: "changed")
    with pytest.raises(ValueError, match="OSM PBF changed"):
        reach.extract_osm(
            source,
            {"ile-de-france": ((2.0, 48.5, 3.0, 49.0), changed_target)},
            tmp_path / "scratch",
            expected_pbf_sha256=digest,
        )
    assert not changed_target.exists()


@pytest.mark.parametrize(
    "tags, kept",
    [
        ({"highway": "footway"}, True),
        ({"highway": "trunk"}, True),
        ({"highway": "trunk", "motorroad": "no"}, True),
        ({"highway": "trunk", "motorroad": "yes"}, False),
        ({"highway": "primary", "motorroad": "yes", "foot": "no"}, False),
        ({"highway": "trunk", "motorroad": "yes", "foot": "yes"}, True),
        ({"highway": "motorway"}, False),
        ({"highway": "motorway_link"}, False),
        ({"highway": "motorway", "foot": "designated"}, True),
        ({"highway": "motorway_link", "foot": "permissive"}, True),
        ({"public_transport": "platform"}, True),
        ({"highway": "footway", "access": "private"}, False),
        ({"highway": "service", "access": "no"}, False),
        ({"highway": "residential", "foot": "no"}, False),
        ({"highway": "footway", "access": "private", "foot": "yes"}, True),
        ({"highway": "service", "access": "no", "foot": "designated"}, True),
        ({"highway": "path", "access": "private", "foot": "permissive"}, True),
        ({"highway": "service", "access": "private", "foot": "private"}, False),
        ({"highway": "service", "access": "destination"}, True),
        ({"highway": "residential", "access": "yes"}, True),
    ],
)
def test_walk_cut_bars_motor_only_ways(tags: dict[str, str], kept: bool) -> None:
    assert reach.walkable_way(tags) is kept


def test_regional_osm_cut_drops_motor_only_ways(tmp_path: Path) -> None:
    osmium = pytest.importorskip("osmium")
    source = tmp_path / "fr.osm.pbf"
    with osmium.SimpleWriter(str(source)) as writer:
        for node_id in range(1, 7):
            location = (2.30 + node_id / 100, 48.80)
            writer.add_node(osmium.osm.mutable.Node(id=node_id, location=location, version=1))
        for way_id, refs, tags in (
            (10, [1, 2], {"highway": "residential"}),
            (11, [3, 4], {"highway": "trunk", "motorroad": "yes"}),
            (12, [5, 6], {"highway": "motorway"}),
        ):
            writer.add_way(osmium.osm.mutable.Way(id=way_id, nodes=refs, tags=tags, version=1))
    target = tmp_path / "region.osm.pbf"
    reach.extract_osm(
        source, {"ile-de-france": ((2.0, 48.5, 3.0, 49.0), target)}, tmp_path / "scratch"
    )
    kept = {"n": set(), "w": set()}
    for obj in osmium.FileProcessor(str(target)):
        kept[obj.type_str()].add(obj.id)
    assert kept == {"n": {1, 2}, "w": {10}}


def test_run_reach_end_to_end_nulls_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    (raw / "nap_gtfs").mkdir(parents=True)
    processed.mkdir()
    tiny_gtfs(
        raw / "nap_gtfs/1.zip",
        agency="agency_id,agency_name,agency_url,agency_timezone\n"
        "a,First,https://example.test,Europe/Paris\n"
        "b,Second,https://example.test,Europe/Paris\n",
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,08:00:00,08:00:00,1\nt,b,08:15:00,08:15:00,2\n"
        "u,a,09:00:00,09:00:00,1\nu,b,09:15:00,09:15:00,2\n",
        frequencies="trip_id,start_time,end_time,headway_secs\nu,09:00:00,09:30:00,0\n",
    )
    (raw / "nap_gtfs_catalog.json").write_text('[{"resource_id":1,"url":"fixture"}]')
    (raw / "france-latest.osm.pbf").write_bytes(b"placeholder")
    areas = origins()
    write_iris_inputs(processed, areas, monkeypatch)
    reach.prepare_supply(raw, processed)
    for kind, frame in points().groupby("dest_type"):
        frame.to_parquet(processed / f"destinations_{kind}.parquet")
    cuts = []
    monkeypatch.setattr(reach, "r5_jar_fingerprint", lambda: "fixture-jar")
    monkeypatch.setattr(
        reach, "extract_osm", lambda pbf, jobs, scratch, **kwargs: cuts.append(sorted(jobs))
    )
    monkeypatch.setattr(reach, "screen_gtfs", lambda paths, **kwargs: (paths, {}))
    monkeypatch.setattr(reach, "R5Router", lambda extract, gtfs: Timetable())
    reach.run_reach(raw, processed, areas, "ile-de-france", chunk_size=2)
    (report,) = (processed / "fr3_cache" / "origin-minutes-v1").rglob("gtfs_excluded.json")
    assert json.loads(report.read_text(encoding="utf-8")) == {
        "1.zip": ["Frequency trip u at 09:00:00: invalid headway_secs '0'"],
        "repairs": {"1.zip": {"blank_agency_id": 1}},
    }
    out = pd.read_parquet(processed / "reach/ile-de-france/reach_france.parquet")
    out = out.set_index(["iris_code", "dest_type"])
    assert cuts == [["ile-de-france"]]
    assert out.loc[("A", "jobs"), reach.COUNT_COLS].tolist() == [1, 2, 2]
    assert out.loc[("B", "school"), reach.COUNT_COLS].tolist() == [0, 1, 1]
    assert out.loc[("C", "gp"), reach.COUNT_COLS].isna().all()
    assert out.loc[("C", "gp"), "reason"] == "no_walk_link_to_network"
    # 2SFCA does not depend on routing: C keeps its score, D (no coordinates) has none.
    assert out.loc[("C", "gp"), "sfca_reason"] is None or pd.isna(
        out.loc[("C", "gp"), "sfca_reason"]
    )
    assert out.loc[("D", "gp"), "sfca_reason"] == "missing_or_invalid_origin"
    # Second run reads every checkpoint: no OSM cut and no router.
    monkeypatch.setattr(reach, "R5Router", lambda *args: pytest.fail("router rebuilt"))
    reach.run_reach(raw, processed, areas, "ile-de-france", chunk_size=2)
    assert cuts == [["ile-de-france"]]
    # National assembly also reads checkpoints only and writes England's reach contract.
    reach.run_reach(raw, processed, areas, chunk_size=2)
    national = pd.read_parquet(processed / "reach_france.parquet")
    assert len(national) == 25 and cuts == [["ile-de-france"]]
    shared = pd.read_parquet(tmp_path / "france/access_times.parquet")
    assert sorted(shared.dest_type.unique()) == ["gp", "jobs", "school"]
    assert shared.columns.tolist()[:6] == ["lsoa", "dest_type", "t_15", "t_30", "t_45", "region"]
    a_jobs = shared.set_index(["lsoa", "dest_type"]).loc[("A", "jobs"), reach.COUNT_COLS]
    assert a_jobs.tolist() == [1, 2, 2]
    # A genuine change in the coordinate set needs a new point linkage.
    gp = processed / "destinations_gp.parquet"
    pd.read_parquet(gp).assign(lon=2.3055).to_parquet(gp)
    refreshed = Timetable()
    monkeypatch.setattr(reach, "R5Router", lambda *args: refreshed)
    reach.run_reach(raw, processed, areas, "ile-de-france", chunk_size=2)
    assert refreshed.calls == ["A#0", "B#0", "E#0"]


def test_missing_inputs_never_publish_counts(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="france-latest.osm.pbf"):
        reach.run_reach(tmp_path, tmp_path, origins(), "ile-de-france")
    assert not list(tmp_path.rglob("*.parquet"))


@pytest.fixture
def regional_reach(tmp_path: Path) -> dict[str, Path]:
    paths = {}
    for index, slug in enumerate(sorted(reach.REGION_NAME_BY_SLUG)):
        iris = f"{index:09d}"
        frame = pd.DataFrame(
            {
                "iris_code": iris,
                "lsoa": iris,
                "dest_type": ["jobs", "gp", "supermarket"],
                "region": slug,
                "reason": pd.Series([None, "no_walk_link_to_network", None], dtype="string"),
                "reference_date": DAY,
                **{col: pd.Series([0, None, 1], dtype="Float64") for col in reach.COUNT_COLS},
            }
        )
        frame.attrs["input_fingerprint"] = "shared-routing-inputs"
        path = tmp_path / "processed/france/reach" / slug / "reach_france.parquet"
        dest.atomic_parquet(frame, path)
        paths[slug] = path
    return paths




@pytest.mark.parametrize(
    ("change", "error", "message"),
    [
        ("missing", FileNotFoundError, "Missing.*bretagne"),
        ("duplicate", ValueError, "iris_code.*two regions"),
        ("columns", ValueError, "columns"),
        ("dtype", ValueError, "dtypes"),
        ("date", ValueError, "reference_date"),
        ("missing_date", ValueError, "reference_date"),
        ("missing_fingerprint", ValueError, "input_fingerprint"),
    ],
)
def test_assemble_rejects_invalid_region_before_publication(
    tmp_path: Path, regional_reach: dict[str, Path], change: str, error: type, message: str
) -> None:
    processed = tmp_path / "processed/france"
    path = regional_reach["bretagne"]
    frame = pd.read_parquet(path)
    if change == "missing":
        path.unlink()
    else:
        if change == "duplicate":
            frame["iris_code"] = pd.read_parquet(regional_reach["corse"]).iris_code.iloc[0]
        elif change == "columns":
            frame = frame.drop(columns="reason")
        elif change == "dtype":
            frame["t_15"] = frame["t_15"].astype("Int64")
        elif change == "date":
            frame["reference_date"] = "2026-08-20"
        elif change == "missing_date":
            frame.loc[0, "reference_date"] = None
        elif change == "missing_fingerprint":
            frame.attrs.clear()
        dest.atomic_parquet(frame, path)
    with pytest.raises(error, match=message):
        reach.assemble_reach(processed)
    assert not (processed / "reach_france.parquet").exists()
    assert not (processed / "access_times.parquet").exists()




@pytest.mark.skipif(os.getenv("AEQUITAS_TEST_R5") != "1", reason="requires a local R5 jar and JDK")
@pytest.mark.parametrize("frequency", [False, True], ids=["scheduled", "frequency"])
def test_live_r5_transit_beats_walk_and_preserves_unlinked_origin(
    tmp_path: Path, frequency: bool
) -> None:
    """6 km walk, or a bus at 08:11 arriving at 08:30. Median trip falls in (15, 30]."""
    import osmium

    source = tmp_path / "fr3-test-grid.osm.pbf"
    columns, rows = 41, 5
    with osmium.SimpleWriter(str(source)) as writer:
        for y in range(rows):
            for x in range(columns):
                writer.add_node(
                    osmium.osm.mutable.Node(
                        id=1 + y * columns + x,
                        location=(2.30 + 0.002 * x, 48.80 + 0.001 * y),
                        version=1,
                    )
                )
        grid = [[1 + y * columns + x for x in range(columns)] for y in range(rows)]
        for way_id, nodes in enumerate([*grid, *zip(*grid, strict=True)], start=1):
            writer.add_way(
                osmium.osm.mutable.Way(
                    id=way_id,
                    nodes=list(nodes),
                    tags={"highway": "residential"},
                    version=1,
                )
            )
    feed = tmp_path / "fr3-test-bus.zip"
    with ZipFile(feed, "w") as out:
        out.writestr(
            "agency.txt",
            "agency_id,agency_name,agency_timezone,agency_url\n"
            "a,First,Europe/Paris,https://example.org\n"
            "b,Second,Europe/Paris,https://example.org\n",
        )
        out.writestr("routes.txt", "route_id,agency_id,route_short_name,route_type\n12,,12,3\n")
        out.writestr("trips.txt", "route_id,service_id,trip_id\n12,w,t\n")
        out.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20260819,1\n")
        out.writestr(
            "stops.txt", "stop_id,stop_name,stop_lat,stop_lon\na,A,48.802,2.30\nb,B,48.802,2.38\n"
        )
        out.writestr(
            "stop_times.txt",
            "trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
            "t,a,08:11:00,08:11:00,1\nt,b,08:30:00,08:30:00,2\n",
        )
        if frequency:
            out.writestr(
                "frequencies.txt",
                "trip_id,start_time,end_time,headway_secs,exact_times\n"
                "t,08:11:00,09:11:00,600,0\n",
            )
    areas = pd.DataFrame(
        {
            "iris_code": ["A", "island"],
            "lon": [2.30, 2.60],
            "lat": 48.802,
            "region": "fixture",
        },
        index=[4, 7],
    )
    ends = pd.DataFrame({"dest_id": ["G"], "lon": [2.38], "lat": [48.802], "dest_type": "gp"})
    clipped = tmp_path / "fr3-test-repaired.zip"
    assert reach.clip_gtfs(feed, (2, 48, 3, 49), clipped, DAY)
    with ZipFile(clipped) as repaired:
        assert "frequencies.txt" not in repaired.namelist()
        routes = pd.read_csv(repaired.open("routes.txt"))
        assert routes.agency_id.tolist() == ["aequitas_unassigned"]
    router = reach.R5Router(source, [clipped])
    if frequency:
        located = areas.iloc[:1]
        first = router.matrix(located, ends, DAY)
        second = router.matrix(located, ends, DAY)
        pd.testing.assert_frame_equal(first, second, check_exact=True)
    result = reach.route_chunk(areas, ends, router, DAY)
    gp = result.loc[result.dest_type.eq("gp")].set_index("iris_code")
    assert gp.loc["A", reach.COUNT_COLS].tolist() == [0, 1, 1]
    assert gp.loc["island", reach.COUNT_COLS].isna().all()
    assert gp.loc["island", "reason"] == "no_walk_link_to_network"


def _repair_fixture(tmp_path: Path, **tables: str) -> Path:
    folder = tmp_path / "nap_gtfs"
    folder.mkdir()
    path = folder / "1.zip"
    tiny_gtfs(path, **tables)
    (tmp_path / "nap_gtfs_catalog.json").write_text('[{"resource_id":1,"url":"fixture"}]')
    return path


def _repair_clip(source: Path, day: str = DAY) -> ZipFile:
    target = source.parent.parent / "clip.zip"
    assert reach.clip_gtfs(source, (2, 48, 3, 49), target, day)
    return ZipFile(target)


def test_ingestion_fills_required_agency_timezone_from_unique_peer(tmp_path: Path) -> None:
    url, timezone = "https://example.test", "Europe/Paris"
    source = _repair_fixture(
        tmp_path,
        agency="agency_id,agency_name,agency_url,agency_timezone\n"
        f"a,First,{url},{timezone}\nb,Second,{url}, \n",
        routes="route_id,agency_id,route_type,route_short_name\nr,b,3,12\n",
    )

    with _repair_clip(source) as clip:
        agency = pd.read_csv(clip.open("agency.txt")).set_index("agency_id")
        assert agency.loc["b", "agency_timezone"] == agency.loc["a", "agency_timezone"]
    _, records = reach._calendar_index(tmp_path)
    assert records[source.name]["repairs"]["fill_agency_timezone"] == {"agency.txt": 1}


@pytest.mark.parametrize("has_url_column", [True, False])
@pytest.mark.parametrize("has_page", [True, False])
def test_missing_agency_url_uses_own_catalogue_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_url_column: bool, has_page: bool,
) -> None:
    if has_url_column:
        agency = (
            "agency_id,agency_name,agency_timezone,agency_url\n"
            "a,First,Europe/Paris, \n"
            "b,Second,Europe/Paris,https://operator.example\n"
        )
    else:
        agency = "agency_name,agency_timezone\nFirst,Europe/Paris\n"
    source = _repair_fixture(tmp_path, agency=agency)
    page = "https://transport.data.gouv.fr/resources/1"
    resource = "https://transport.data.gouv.fr/resources/1/download"
    expected = page if has_page else resource
    field = "page_url" if has_page else "url"
    catalogue = tmp_path / "nap_gtfs_catalog.json"
    catalogue.write_text(json.dumps([
        {"resource_id": 2, "page_url": "https://transport.data.gouv.fr/resources/2"},
        {"resource_id": 1, "url": resource, **({"page_url": page} if has_page else {})},
    ]))
    areas = origins()
    write_iris_inputs(tmp_path, areas, monkeypatch)

    schedule = reach.prepare_supply(tmp_path, tmp_path)
    persisted = json.loads((tmp_path / "fr3_cache/schedule.json").read_text())
    expected_audit = {
        "agency.txt": 1, "source": f"nap_gtfs_catalog.json:{field}", "value": expected,
    }
    with _repair_clip(source) as clip:
        assert pd.read_csv(clip.open("agency.txt")).agency_url.iat[0] == expected
    assert persisted["feeds"][source.name]["repairs"]["fill_agency_url"] == expected_audit

    catalogue.write_text("[]")
    (clipped,) = reach.regional_gtfs(tmp_path, tmp_path / "clips", (2, 48, 3, 49), schedule)
    with ZipFile(clipped) as clip:
        urls = pd.read_csv(clip.open("agency.txt")).set_index("agency_name").agency_url
        assert urls["First"] == expected
        if has_url_column:
            assert urls["Second"] == "https://operator.example"


def test_bare_agency_hostname_gets_https_and_preserves_other_urls(tmp_path: Path) -> None:
    source = _repair_fixture(
        tmp_path,
        agency="agency_id,agency_name,agency_url,agency_timezone\n"
        "a,First,www.caprovenceverte.fr,Europe/Paris\n"
        "b,Second,http://operator.example,Europe/Paris\n"
        "c,Third,ftp://operator.example,Europe/Paris\n"
        "d,Fourth,not a URL,Europe/Paris\n",
        routes="route_id,agency_id,route_type,route_short_name\nr,a,3,12\n",
    )
    with _repair_clip(source) as clip:
        assert pd.read_csv(clip.open("agency.txt")).agency_url.tolist() == [
            "https://www.caprovenceverte.fr", "http://operator.example",
            "ftp://operator.example", "not a URL",
        ]
    _, records = reach._calendar_index(tmp_path)
    assert records[source.name]["repairs"]["prefix_agency_url_https"] == {
        "agency.txt": 1,
        "source": "agency.txt:agency_url",
        "values": [["www.caprovenceverte.fr", "https://www.caprovenceverte.fr"]],
    }


def test_ingestion_normalizes_whitespace_in_optional_metadata(tmp_path: Path) -> None:
    source = _repair_fixture(
        tmp_path,
        agency="agency_name,agency_url,agency_timezone,agency_fare_url\n"
        "Test,https://example.test,Europe/Paris,   \n",
    )

    with _repair_clip(source) as clip:
        row = pd.read_csv(clip.open("agency.txt"), keep_default_na=False).iloc[0]
        assert row.agency_fare_url == ""
    _, records = reach._calendar_index(tmp_path)
    assert records[source.name]["repairs"]["blank_optional_metadata"] == {"agency.txt": 1}


def test_ingestion_removes_surplus_empty_agency_fields_without_shifting_columns(
    tmp_path: Path,
) -> None:
    source = _repair_fixture(
        tmp_path,
        agency="agency_id,agency_name,agency_url,agency_timezone,agency_fare_url\n"
        "operator,Test,https://example.test,Europe/Paris,,\n",
        routes="route_id,agency_id,route_type,route_short_name\nr,operator,3,12\n",
    )

    with _repair_clip(source) as clip:
        agency = pd.read_csv(clip.open("agency.txt")).iloc[0]
        assert (agency.agency_id, agency.agency_url) == ("operator", "https://example.test")
    _, records = reach._calendar_index(tmp_path)
    assert records[source.name]["repairs"]["surplus_empty_fields"] == {"agency.txt": 1}


@pytest.mark.parametrize("table", ["calendar", "calendar_dates"])
def test_ingestion_coalesces_identical_calendar_rows(tmp_path: Path, table: str) -> None:
    tables = {
        "calendar": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nw,0,0,1,0,0,0,0,20260819,20260819\n",
        "calendar_dates": "service_id,date,exception_type\nw,20260819,1\n",
    }
    header, row = tables[table].splitlines()
    source = _repair_fixture(tmp_path, **{table: f"{header}\n{row}\n{row}\n"})

    day, records = reach._calendar_index(tmp_path)
    assert day == DAY
    assert records[source.name]["repairs"]["identical_calendar_rows"] == {f"{table}.txt": 1}
    with _repair_clip(source) as clip:
        assert len(pd.read_csv(clip.open(f"{table}.txt"))) == 1


def test_ingestion_quarantines_only_the_conflicting_exception_date(tmp_path: Path) -> None:
    source = _repair_fixture(
        tmp_path,
        calendar="service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nw,0,0,1,1,0,0,0,20260819,20260820\n",
        calendar_dates="service_id,date,exception_type\nw,20260819,1\nw,20260819,2\n",
    )

    day, records = reach._calendar_index(tmp_path)
    assert day == "2026-08-20"
    audit = records[source.name]["repairs"]["conflicting_calendar_dates"]
    assert audit == {"calendar_dates.txt": 2, "keys": [["w", "20260819"]]}
    assert not reach.clip_gtfs(source, (2, 48, 3, 49), tmp_path / "ambiguous.zip", DAY)
    with _repair_clip(source, day) as clip:
        assert pd.read_csv(clip.open("trips.txt")).trip_id.tolist() == ["t"]


def test_ingestion_quarantines_unusable_nonboarding_stations(tmp_path: Path) -> None:
    source = _repair_fixture(
        tmp_path,
        stops="stop_id,stop_name,stop_lat,stop_lon,location_type,parent_station\n"
        "a,A,48.8,2.3,0,p\nb,B,48.8,2.31,0,q\nc,C,45.5,4.2,0,\n"
        "p,P,,,1,\nq,Q,48.8,-357.69,1,\n",
    )

    _, records = reach._calendar_index(tmp_path)
    assert records[source.name]["repairs"]["unusable_nonboarding_stations"] == {
        "stops.txt": 2, "parent_station": 2,
    }
    with _repair_clip(source) as clip:
        stops = pd.read_csv(clip.open("stops.txt"), keep_default_na=False)
        assert stops.stop_id.tolist() == ["a", "b"]
        assert stops.parent_station.tolist() == ["", ""]


def test_pirajoux_shape_keeps_unambiguous_trips_in_supply_and_clip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _repair_fixture(
        tmp_path,
        trips="route_id,service_id,trip_id,trip_headsign\n"
        "r,w,67561,Gomet\nr,w,67561,Alternate label\nr,w,61254,Lotissement\n"
        "r,w,61151,First\nr,other,61151,Second\n",
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "67561,a,08:07:00,08:07:00,1\n67561,b,08:10:00,08:10:00,2\n"
        "61254,b,08:02:00,08:02:00,1\n61254,a,08:04:00,08:04:00,2\n"
        "61151,a,08:00:00,08:00:00,1\n61151,b,08:01:00,08:01:00,2\n",
        frequencies="trip_id,start_time,end_time,headway_secs\n61151,08:00:00,08:30:00,600\n",
    )
    areas = origins()
    write_iris_inputs(tmp_path, areas, monkeypatch)

    result = reach.prepare_supply(tmp_path, tmp_path)
    assert result["weekday"] == DAY
    record = result["feeds"][source.name]
    events = pd.read_parquet(tmp_path / record["events"])
    assert sorted(events.dep_min.tolist()) == [482, 484, 487, 490]
    persisted = json.loads((tmp_path / "fr3_cache/schedule.json").read_text())
    assert persisted["feeds"][source.name]["repairs"]["conflicting_trip_id"] == {
        "trips.txt": 2, "stop_times.txt": 2, "frequencies.txt": 1, "trip_ids": ["61151"],
    }
    assert persisted["feeds"][source.name]["repairs"]["trip_metadata_duplicates"] == {
        "trips.txt": 1, "trip_ids": ["67561"],
    }
    with _repair_clip(source) as clip:
        assert pd.read_csv(clip.open("trips.txt")).trip_id.tolist() == [67561, 61254]
        assert "frequencies.txt" not in clip.namelist()
        times = pd.read_csv(clip.open("stop_times.txt")).set_index(["trip_id", "stop_id"])
        assert times.loc[(67561, "a"), "departure_time"] == "08:07:00"
        assert times.loc[(67561, "b"), "departure_time"] == "08:10:00"


def test_ingestion_keeps_explicit_additions_for_conflicting_base_calendar(tmp_path: Path) -> None:
    source = _repair_fixture(
        tmp_path,
        calendar="service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nw,0,0,1,0,0,0,0,20260819,20260820\n"
        "w,0,0,0,1,0,0,0,20260819,20260820\n",
        calendar_dates="service_id,date,exception_type\nw,20260820,1\n",
    )

    day, records = reach._calendar_index(tmp_path)
    assert day == "2026-08-20"
    assert records[source.name]["repairs"]["conflicting_calendar"] == {
        "calendar.txt": 2, "service_ids": ["w"], "keys": [["w", "20260819"], ["w", "20260820"]],
    }
    with _repair_clip(source, day) as clip:
        assert "calendar.txt" not in clip.namelist()
        assert pd.read_csv(clip.open("trips.txt")).trip_id.tolist() == ["t"]


def test_ingestion_audits_identical_trip_rows_without_dropping_the_trip(tmp_path: Path) -> None:
    source = _repair_fixture(
        tmp_path,
        trips="route_id,service_id,trip_id\nr,w,t\nr,w,t\nr,w,u\n",
    )

    _, records = reach._calendar_index(tmp_path)
    assert records[source.name]["repairs"]["identical_trip_rows"] == {"trips.txt": 1}
    with _repair_clip(source) as clip:
        assert pd.read_csv(clip.open("trips.txt")).trip_id.tolist() == ["t"]


def test_ingestion_quarantines_an_out_of_range_base_calendar_row(tmp_path: Path) -> None:
    source = _repair_fixture(
        tmp_path,
        trips="route_id,service_id,trip_id\nr,w,t\nr,bad,u\n",
        calendar="service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nw,0,0,1,0,0,0,0,20260819,20260819\n"
        "bad,0,0,1,0,0,0,0,20260819,52020430\n",
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,08:00:00,08:00:00,1\nt,b,08:15:00,08:15:00,2\n"
        "u,a,09:00:00,09:00:00,1\nu,b,09:15:00,09:15:00,2\n",
    )

    day, records = reach._calendar_index(tmp_path)
    assert day == DAY
    with _repair_clip(source) as clip:
        assert pd.read_csv(clip.open("trips.txt")).trip_id.tolist() == ["t"]
    assert records[source.name]["repairs"]["invalid_base_calendar_dates"] == {
        "calendar.txt": 1, "service_ids": ["bad"],
    }
