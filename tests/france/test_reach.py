"""FR-3 known network, catchment arithmetic and interrupted writes."""

import os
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
from pyproj import Transformer

from aequitas.france import destinations as dest
from aequitas.france import reach

DAY = "2026-08-19"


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
            "lon": 2.3,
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
                for dest_id, time in zip(ends.dest_id, self.minutes[code.split("#", 1)[0]], strict=True)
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
    (saved,) = tmp_path.glob("*.parquet")
    frame = pd.read_parquet(saved)
    reach._validate_chunk(frame, ["A"], DAY)
    before = saved.read_bytes()
    router.matrix = original
    result = reach.route_batches(origins(), points(), DAY, tmp_path, lambda: router, chunk_size=1)
    assert router.calls == ["A", "B", "E"]
    assert saved.read_bytes() == before
    cached = reach.route_batches(origins(), points(), DAY, tmp_path, pytest.fail, chunk_size=1)
    pd.testing.assert_frame_equal(cached, result)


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
    router = fake_r5_router(monkeypatch, {2.3: 15})
    router.prepare_matrix(points(), DAY)(origins().iloc[:1])
    router.matrix(origins().iloc[:1], points(), DAY)
    assert pools == [4, 4]


def test_missing_od_pair_fails_before_checkpoint(tmp_path: Path) -> None:
    router = Timetable()
    matrix = router.matrix
    router.matrix = lambda *args: matrix(*args).iloc[1:]
    with pytest.raises(ValueError, match="Incomplete"):
        reach.route_batches(origins(), points(), DAY, tmp_path, lambda: router)
    assert not list(tmp_path.glob("*.parquet"))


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


def test_two_step_ratios_cross_region_boundary_and_missing_demand() -> None:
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
    areas.loc[1, "population"] = np.nan
    scores = reach.sfca_scores(areas, supply)
    assert scores.sfca_score.isna().tolist() == [True, True, False]
    assert scores.sfca_reason.iloc[:2].eq("unknown_catchment_population").all()
    areas.loc[0, "lon"] = np.nan
    assert reach.sfca_scores(areas, supply).sfca_reason.iloc[0] == "missing_or_invalid_origin"
    with pytest.raises(ValueError, match="No dated"):
        reach.sfca_scores(areas, supply.iloc[:0])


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


def tiny_gtfs(path: Path) -> None:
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
        for name, csv in tables.items():
            feed.writestr(name + ".txt", csv)


def test_real_calendar_and_gtfs_clip(tmp_path: Path) -> None:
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
    areas.to_parquet(tmp_path / "iris_table.parquet")
    snap = reach.prepare_supply(tmp_path, tmp_path, areas)
    assert snap["weekday"] == DAY
    assert snap["feeds"]["1.zip"]["bounds"] == [2.3, 45.5, 4.2, 48.8]
    scores = pd.read_parquet(tmp_path / "iris_2sfca.parquet")
    assert scores.loc[3, "sfca_reason"] == "missing_or_invalid_origin"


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


def test_screen_excludes_feeds_r5_cannot_load_and_caches(tmp_path: Path) -> None:
    good, bad = tmp_path / "good.zip", tmp_path / "bad.zip"
    good.write_bytes(b"g")
    bad.write_bytes(b"b")
    errors = {good: [], bad: ["DuplicateKeyError: calendar_dates line 62"]}
    kept, excluded = reach.screen_gtfs([good, bad], errors.__getitem__)
    assert kept == [good]
    assert excluded == {"bad.zip": errors[bad]}
    # Cached verdicts: the JVM check is not repeated.
    assert reach.screen_gtfs([good, bad], pytest.fail) == (kept, excluded)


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


def test_regional_osm_cut_keeps_complete_walk_ways(tmp_path: Path) -> None:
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
    tiny_gtfs(raw / "nap_gtfs/1.zip")
    (raw / "nap_gtfs_catalog.json").write_text('[{"resource_id":1,"url":"fixture"}]')
    (raw / "france-latest.osm.pbf").write_bytes(b"placeholder")
    areas = origins()
    areas.to_parquet(processed / "iris_table.parquet")
    reach.prepare_supply(raw, processed, areas)
    for kind, frame in points().groupby("dest_type"):
        frame.to_parquet(processed / f"destinations_{kind}.parquet")
    cuts = []
    monkeypatch.setattr(reach, "extract_osm", lambda pbf, jobs, scratch: cuts.append(sorted(jobs)))
    monkeypatch.setattr(reach, "regional_gtfs", lambda *args: [raw / "nap_gtfs/1.zip"])
    monkeypatch.setattr(reach, "screen_gtfs", lambda paths: (paths, {}))
    monkeypatch.setattr(reach, "R5Router", lambda extract, gtfs: Timetable())
    reach.run_reach(raw, processed, areas, "ile-de-france", chunk_size=2)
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


def test_missing_inputs_never_publish_counts(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="france-latest.osm.pbf"):
        reach.run_reach(tmp_path, tmp_path, origins(), "ile-de-france")
    assert not list(tmp_path.rglob("*.parquet"))


@pytest.mark.skipif(os.getenv("AEQUITAS_TEST_R5") != "1", reason="requires a local R5 jar and JDK")
def test_live_r5_transit_beats_walk_and_preserves_unlinked_origin(tmp_path: Path) -> None:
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
            "agency_name,agency_timezone,agency_url\nTest,Europe/Paris,https://example.org\n",
        )
        out.writestr("routes.txt", "route_id,route_short_name,route_type\n12,12,3\n")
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
    result = reach.route_chunk(areas, ends, reach.R5Router(source, [feed]), DAY)
    gp = result.loc[result.dest_type.eq("gp")].set_index("iris_code")
    assert gp.loc["A", reach.COUNT_COLS].tolist() == [0, 1, 1]
    assert gp.loc["island", reach.COUNT_COLS].isna().all()
    assert gp.loc["island", "reason"] == "no_walk_link_to_network"
