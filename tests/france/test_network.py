"""France route network: lengths, trips/day, classes, cross-AOM, HHI, dedup, null rules."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely import box

from aequitas.france import network as nw
from aequitas.france import process as pr
from aequitas.france.policy import population_weighted_median_tpc
from aequitas.france.schemes import _a7_gap
from aequitas.france.sections import _chart_sources, _route_sections
from aequitas.processing.route_geometry import _haversine_km
from aequitas.warehouse.chart_dispatch import build_chart_data

NATIONAL = {"weekday": "2026-12-02", "saturday": "2026-12-05", "sunday": "2026-12-06"}
STOPS = {  # id: (lat, lon)
    "S1": (48.800, 2.300), "S2": (48.810, 2.310), "S3": (48.900, 2.400),
    "S4": (47.000, 1.000), "S5": (47.010, 1.010),
}


def km(a: str, b: str) -> float:
    (la, lo), (lb, ob) = STOPS[a], STOPS[b]
    return float(_haversine_km(np.array([la]), np.array([lo]), np.array([lb]), np.array([ob]))[0])


def write_feed(
    path: Path, *, routes: list[tuple], trips: list[tuple], stop_times: list[tuple],
    agencies: list[tuple] | None = None, shapes: list[tuple] | None = None,
    frequencies: list[tuple] | None = None, weekday_only: bool = True,
    stops: dict[str, tuple[float, float]] = STOPS,
    weekend_trips: set[str] | None = None, named_stops: bool = False,
) -> Path:
    """routes: (route_id, route_type, short, agency_id); trips: (trip_id, route_id, shape_id|'');
    stop_times: (trip_id, seq, stop_id, 'HH:MM:SS')."""
    agencies = agencies if agencies is not None else [("A1", "Alpha Bus")]
    files = {
        "agency.txt": "agency_id,agency_name\n" + "".join(f"{i},{n}\n" for i, n in agencies),
        "stops.txt": "stop_id,stop_lat,stop_lon\n" + "".join(f"{s},{la},{lo}\n" for s, (la, lo) in stops.items()),
        "routes.txt": "route_id,route_type,route_short_name,agency_id\n"
        + "".join(f"{r},{t},{s},{a}\n" for r, t, s, a in routes),
        "trips.txt": "trip_id,route_id,service_id,shape_id\n" + "".join(f"{t},{r},SV,{sh}\n" for t, r, sh in trips),
        "stop_times.txt": "trip_id,stop_sequence,stop_id,departure_time,arrival_time\n"
        + "".join(f"{t},{q},{s},{h},{h}\n" for t, q, s, h in stop_times),
        "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
        f"SV,1,1,1,1,1,{0 if weekday_only else 1},{0 if weekday_only else 1},20261101,20261231\n",
        "calendar_dates.txt": "service_id,date,exception_type\n",
    }
    if shapes:
        files["shapes.txt"] = "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n" + "".join(
            f"{s},{la},{lo},{q}\n" for s, q, la, lo in shapes)
    if frequencies:
        files["frequencies.txt"] = "trip_id,start_time,end_time,headway_secs\n" + "".join(
            f"{t},{a},{b},{h}\n" for t, a, b, h in frequencies)
    if weekend_trips:
        files["trips.txt"] = "trip_id,route_id,service_id,shape_id\n" + "".join(
            f"{t},{r},{'WE' if t in weekend_trips else 'SV'},{sh}\n" for t, r, sh in trips
        )
        files["calendar.txt"] += "WE,0,0,0,0,0,1,1,20261101,20261231\n"
    if named_stops:
        files["stops.txt"] = "stop_id,stop_lat,stop_lon,stop_name\n" + "".join(
            f"{s},{la},{lo},{s}\n" for s, (la, lo) in stops.items()
        )
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return path


def scan(path: Path) -> dict:
    out = nw.scan_feed(path, NATIONAL, None)
    assert out["status"] == "ok", out
    return out


def _polygons(centres: pd.DataFrame) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        centres[["com", "region"]].assign(iris_code=centres["com"] + "0000"),
        geometry=box(centres["lon"] - 0.015, centres["lat"] - 0.015,
                     centres["lon"] + 0.015, centres["lat"] + 0.015),
        crs=4326,
    )


def geography() -> nw.FrGeography:
    cents = pd.DataFrame({
        "com": ["11111", "22222", "33333"],
        "lat": [48.800, 48.900, 47.000], "lon": [2.300, 2.400, 1.000],
        "region": ["ile-de-france", "ile-de-france", "centre-val-de-loire"],
    })
    density = pd.DataFrame({"com": ["11111", "22222", "33333"], "density_level": [1.0, 2.0, 6.0]})
    aom = pd.DataFrame({"com": ["11111", "22222", "33333"], "aom_id": ["AOM1", "AOM2", "AOM3"],
                        "aom_name": ["Un", "Deux", "Trois"]})
    return nw.FrGeography.from_tables(_polygons(cents), density, aom)


@pytest.fixture
def feed_a(tmp_path: Path) -> Path:
    return write_feed(
        tmp_path / "100.zip",
        routes=[("R1", 3, "1", "A1"), ("R2", 3, "2", "A1"), ("R3", 3, "3", "A1"), ("R4", 3, "4", "A1"),
                ("RT", 2, "T", "A1")],
        trips=[("t1", "R1", ""), ("t1b", "R1", ""), ("t2", "R2", "SH2"), ("t3", "R3", ""), ("t4", "R4", ""),
               ("tt", "RT", "")],
        stop_times=[
            ("t1", 1, "S1", "08:00:00"), ("t1", 2, "S2", "08:10:00"),
            ("t1b", 1, "S1", "09:00:00"), ("t1b", 2, "S2", "09:10:00"),
            ("t2", 1, "S1", "08:00:00"), ("t2", 2, "S3", "08:30:00"),
            ("t3", 1, "S1", "07:00:00"), ("t3", 2, "S4", "08:30:00"),
            ("t4", 1, "S4", "10:00:00"), ("t4", 2, "S5", "10:20:00"),
            ("tt", 1, "S1", "06:00:00"), ("tt", 2, "S3", "06:20:00"),
        ],
        shapes=[("SH2", 1, 48.800, 2.300), ("SH2", 2, 48.850, 2.350), ("SH2", 3, 48.900, 2.400)],
    )


def test_length_from_shapes_with_stop_sequence_fallback(feed_a: Path):
    tables = nw.build_route_tables({"100": scan(feed_a)}, geography(), mode="all")
    rg = tables.route_geometries.set_index("route_id")
    shape_len = float(
        _haversine_km(np.array([48.8, 48.85]), np.array([2.3, 2.35]), np.array([48.85, 48.9]), np.array([2.35, 2.4])).sum()
    )
    assert rg.loc["100:R2", "length_source"] == "shapes"
    assert rg.loc["100:R2", "length_km"] == pytest.approx(shape_len, rel=1e-6)
    # no shape: ordered stops
    assert rg.loc["100:R1", "length_source"] == "stop_sequence"
    assert rg.loc["100:R1", "length_km"] == pytest.approx(km("S1", "S2"), rel=1e-6)
    assert rg.loc["100:R3", "length_km"] == pytest.approx(km("S1", "S4"), rel=1e-6)


def test_corrupt_shape_is_rejected_for_stop_sequence_length(tmp_path: Path):
    path = write_feed(
        tmp_path / "150.zip", routes=[("R", 3, "1", "A1")], trips=[("t", "R", "BAD")],
        stop_times=[("t", 1, "S1", "08:00:00"), ("t", 2, "S2", "08:10:00")],
        shapes=[("BAD", 1, 48.8, 2.3), ("BAD", 2, 40.0, 20.0), ("BAD", 3, 48.81, 2.31)],  # detours to Greece
    )
    scanned = scan(path)
    assert scanned["trips"]["shape_rejection_reason"].item() == "shape_too_fast_for_schedule"
    rg = nw.build_route_tables({"150": scanned}, geography(), mode="bus").route_geometries
    assert rg["length_source"].iloc[0] == "stop_sequence"
    assert rg["length_km"].iloc[0] == pytest.approx(km("S1", "S2"), rel=1e-6)
    assert rg["n_shape_trips_rejected"].iloc[0] == 1


def test_shape_speed_check_applies_below_detour_ratio(tmp_path: Path) -> None:
    start, end = (48.8, 2.3000), (48.8, 2.3136)
    midpoint, spur = (48.8, 2.3068), (48.8081, 2.3068)
    points = [start, midpoint, spur, midpoint, end]
    path = write_feed(
        tmp_path / "150.zip", stops={"A": start, "B": end},
        routes=[("R", 3, "1", "A1")], trips=[("t", "R", "SPUR")],
        stop_times=[("t", 1, "A", "08:00:00"), ("t", 2, "B", "08:00:30")],
        shapes=[("SPUR", i, *point) for i, point in enumerate(points)],
    )
    scanned = scan(path)
    trip = scanned["trips"].iloc[0]
    # The 2.797 km shape is 2.81× the stop gap, yet requires 336 km/h.
    assert trip["shape_rejection_reason"] == "shape_too_fast_for_schedule"
    route = nw.build_route_tables({"150": scanned}, None).route_geometries.iloc[0]
    assert route["length_source"] == "stop_sequence"
    assert route["length_km"] == pytest.approx(0.996104, abs=1e-6)


def _speed_reason(legs: list[float], departs: list[float], arrives: list[float]) -> str | None:
    """Bus (150 km/h) speed check on a straight shape whose legs equal the stop gaps."""
    legs_km = np.array(legs)
    positions = np.r_[0.0, np.cumsum(legs_km)]
    return nw._shape_leg_rejection(
        positions, legs_km, np.array(departs, dtype=float), np.array(arrives, dtype=float),
        150, np.array([]), np.zeros(len(positions), dtype=bool),
    )


@pytest.mark.parametrize(("leg_km", "reason"), [
    (2.49, None), (2.5, None), (2.51, "shape_too_fast_for_schedule"),
])
def test_zero_second_leg_counts_as_one_minute(leg_km: float, reason: str | None) -> None:
    # Same clock minute: MobilityData reads the gap as 60 s, so 150 km/h allows 2.5 km.
    assert _speed_reason([leg_km], [28_800], [28_800]) == reason
    # A non-positive gap also gets the 60 s floor, even off the minute.
    assert _speed_reason([leg_km], [28_830], [28_815]) == reason


def test_minute_aligned_times_gain_sixty_seconds() -> None:
    # 08:00:00 to 08:01:00 can be 60-120 s before rounding: 120 s allows 5 km at 150 km/h.
    assert _speed_reason([4.99], [28_800], [28_860]) is None
    assert _speed_reason([5.01], [28_800], [28_860]) == "shape_too_fast_for_schedule"
    # Times with seconds are exact: the same 60 s gap allows only 2.5 km.
    assert _speed_reason([4.99], [28_830], [28_890]) == "shape_too_fast_for_schedule"
    assert _speed_reason([2.49], [28_830], [28_890]) is None


def test_far_span_over_ten_km_uses_whole_run_time() -> None:
    # Five 2.4 km legs each pass the 60 s floor, but the 12 km run takes 0 s (60 s floor).
    same_minute = [28_800] * 5
    assert _speed_reason([2.4] * 5, same_minute, same_minute) == "shape_too_fast_for_schedule"
    # Four legs (9.6 km) stay below the 10 km far threshold, so only the leg test applies.
    assert _speed_reason([2.4] * 4, same_minute[:4], same_minute[:4]) is None
    # 12 km from 08:00:00 departure to 08:04:00 arrival: 300 s allows 12.5 km.
    departs = [28_800, 28_800, 28_860, 28_860, 28_920]
    arrives = [28_800, 28_860, 28_860, 28_920, 29_040]
    assert _speed_reason([2.4] * 5, departs, arrives) is None
    # Same run arriving 08:03:00: 240 s allows 10 km, below the 12 km shape.
    arrives[-1] = 28_980
    assert _speed_reason([2.4] * 5, departs, arrives) == "shape_too_fast_for_schedule"


def test_missing_times_skip_the_speed_test() -> None:
    nan = float("nan")
    assert _speed_reason([30.0], [nan], [28_800]) is None
    assert _speed_reason([2.4] * 5, [28_800, nan, nan, nan, nan], [nan] * 5) is None


def test_same_minute_shape_leg_keeps_measured_length(tmp_path: Path) -> None:
    path = write_feed(
        tmp_path / "160.zip", routes=[("R", 3, "1", "A1")], trips=[("t", "R", "SH")],
        stop_times=[("t", 1, "S1", "08:00:00"), ("t", 2, "S2", "08:00:00")],
        shapes=[("SH", 1, *STOPS["S1"]), ("SH", 2, *STOPS["S2"])],
    )
    trip = scan(path)["trips"].iloc[0]
    assert pd.isna(trip["shape_rejection_reason"])
    assert trip["shape_km"] == pytest.approx(km("S1", "S2"), rel=1e-6)


@pytest.mark.parametrize("detour", [False, True])
def test_shape_detour_check_applies_to_each_leg_of_a_closed_trip(
    tmp_path: Path, detour: bool,
) -> None:
    start, first, second = (48.8, 2.3), (48.8, 2.302), (48.8, 2.32)
    spur = (48.803, 2.301)
    points = [start, spur, first, second, start] if detour else [start, first, second, start]
    path = write_feed(
        tmp_path / "150.zip", stops={"A": start, "B": first, "C": second},
        routes=[("R", 3, "1", "A1")], trips=[("t", "R", "LOOP")],
        stop_times=[
            ("t", 1, "A", "08:00:00"), ("t", 2, "B", "08:01:00"),
            ("t", 3, "C", "08:02:00"), ("t", 4, "A", "08:03:00"),
        ],
        shapes=[("LOOP", i, *point) for i, point in enumerate(points)],
    )
    trip = scan(path)["trips"].iloc[0]
    if detour:
        assert trip["shape_rejection_reason"] == "shape_excessive_stop_detour"
    else:
        assert pd.isna(trip["shape_rejection_reason"])
        assert trip["shape_km"] == pytest.approx(trip["seq_length_km"])


@pytest.mark.parametrize("offset", [0.00001, 0.001])
def test_short_turnaround_shape_requires_both_endpoints_near_stops(
    tmp_path: Path, offset: float,
) -> None:
    stops = {"A": (48.8, 2.3), "B": (48.8, 2.30008)}
    points = np.array([
        (48.8 + offset, 2.3), (48.80075, 2.3), (48.80075, 2.30008), (48.8, 2.30008),
    ])
    path = write_feed(
        tmp_path / "150.zip", stops=stops, routes=[("R", 3, "1", "A1")],
        trips=[("t", "R", "LOOP")],
        stop_times=[("t", 1, "A", "08:00:00"), ("t", 2, "B", "08:02:00")],
        shapes=[("LOOP", i, lat, lon) for i, (lat, lon) in enumerate(points, start=1)],
    )
    scanned = nw.scan_feed(path, NATIONAL, tmp_path / "cache", "bus")
    assert scanned["status"] == "ok"
    tables = nw.build_route_tables({"150": scanned}, geography(), mode="bus")
    route = tables.route_geometries.iloc[0]
    stop_gap = _haversine_km(*np.array([stops["A"]]).T, *np.array([stops["B"]]).T)[0]
    loop_length = _haversine_km(*points[:-1].T, *points[1:].T).sum()
    assert loop_length > nw.SHAPE_MAX_RATIO * stop_gap
    if offset == 0.00001:
        assert route["length_source"] == "shapes"
        assert route["length_km"] == route["weekday_length_km"] == pytest.approx(loop_length)
        assert route["n_shape_trips_rejected"] == 0
    else:
        assert route["length_source"] == "stop_sequence"
        assert route["length_km"] == pytest.approx(stop_gap)
        assert route["n_shape_trips_rejected"] == 1


@pytest.fixture
def raw_shape_feed(tmp_path: Path) -> Callable[..., Path]:
    extracts = json.loads((Path(__file__).parent / "fixtures/shape_alignment.json").read_text())

    def write(
        feed: str, *, reverse: bool = False, spur: str | None = None,
    ) -> Path:
        tables = extracts[feed].copy()
        if spur:
            header, *records = tables["shapes"]
            vertex = records[9]
            excursion = [*vertex[:2], float(vertex[2]) + 0.01, *vertex[3:]]
            tip = [excursion]
            if spur == "triangular":
                tip.append([*excursion[:3], float(excursion[3]) + 0.00001, *excursion[4:]])
            records = [*records[:10], *tip, vertex, *records[10:]]
            points = np.array([row[2:4] for row in records], dtype=float)
            distances = np.r_[0.0, np.cumsum(_haversine_km(*points[:-1].T, *points[1:].T))]
            tables["shapes"] = [
                header,
                *[
                    [row[0], seq, *row[2:4], distance if spur == "anchored" else ""]
                    for seq, (row, distance) in enumerate(zip(records, distances, strict=True))
                ],
            ]
            if spur == "anchored":
                header, first, last = tables["stop_times"]
                tables["stop_times"] = [
                    header, [*first[:3], "", "", 0], [*last[:3], "", "", distances[-1]],
                ]
        path = write_feed(tmp_path / f"{feed}.zip", routes=[], trips=[], stop_times=[])
        with zipfile.ZipFile(path) as source:
            calendar = source.read("calendar.txt")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("calendar.txt", calendar)
            for table, rows in tables.items():
                header, *records = rows
                if table == "trips":
                    header = [*header, "service_id"]
                    records = [[*row, "SV"] for row in records]
                if table == "shapes" and reverse:
                    records = [[row[0], seq, *row[2:]] for seq, row in enumerate(reversed(records))]
                stream = io.StringIO()
                csv.writer(stream).writerows([header, *records])
                archive.writestr(f"{table}.txt", stream.getvalue())
        return path

    return write


@pytest.mark.parametrize("spur", ["scheduled", "anchored", "triangular"])
def test_parking_loop_with_inserted_spur_uses_stop_sequence(
    raw_shape_feed: Callable[..., Path], spur: str,
) -> None:
    # An out-and-back at raw vertex ten inflated the 171 m loop to 2.395 km.
    scanned = scan(raw_shape_feed("39597", spur=spur))
    trip = scanned["trips"].iloc[0]
    assert trip["shape_rejection_reason"] == "shape_excessive_stop_detour"
    route = nw.build_route_tables({"39597": scanned}, None).route_geometries.iloc[0]
    assert route["length_source"] == "stop_sequence"
    assert route["length_km"] == pytest.approx(0.00577485, abs=1e-8)


@pytest.mark.parametrize(("feed", "lengths", "published_end"), [
    ("39597", [0.17081065585542823], [np.nan]),
    ("84240", [10.160985], [10.215]),
    # The published stop distances end before the complete polylines do.
    ("84247", [10.091122, 10.755729], [10111, 10776]),
])
def test_raw_shape_alignments(
    raw_shape_feed: Callable[..., Path], feed: str, lengths: list[float],
    published_end: list[float],
) -> None:
    # NAP stop_times.txt: CTA-132 rows 4256–4258; Modane–Valfréjus rows 3765–3766 and 8915–8916.
    path = raw_shape_feed(feed)
    with zipfile.ZipFile(path) as archive, archive.open("stop_times.txt") as stream:
        calls = pd.read_csv(stream)
    distances = calls.groupby("trip_id", sort=False).tail(1)["shape_dist_traveled"]
    np.testing.assert_array_equal(distances.to_numpy(), published_end)
    scanned = scan(path)
    trips = scanned["trips"]
    np.testing.assert_allclose(trips["shape_km"], lengths, atol=1e-6, rtol=0)
    assert trips["shape_rejection_reason"].isna().all()
    route = nw.build_route_tables({feed: scanned}, None).route_geometries.iloc[0]
    assert route["length_source"] == "shapes"
    assert route["length_km"] == pytest.approx(max(lengths), abs=1e-6)


def test_raw_winding_leg_requires_both_published_anchors(
    raw_shape_feed: Callable[..., Path],
) -> None:
    # 83762.zip trip row 539 and stop_times rows 10617–10618. Its later
    # visit to stop 1452 projects 26.37 m before the published 654 m anchor.
    scanned = scan(raw_shape_feed("83762"))
    trip = scanned["trips"].set_index("trip_id").loc["310-4731437057"]
    assert trip["shape_rejection_reason"] == "shape_excessive_stop_detour"
    assert pd.isna(trip["shape_km"])
    route = nw.build_route_tables({"83762": scanned}, None).route_geometries.iloc[0]
    assert route["route_id"] == "83762:282"
    assert route["length_source"] == "stop_sequence"
    assert route["length_km"] == pytest.approx(trip["seq_length_km"])


def test_unanchored_shape_can_be_traversed_in_reverse(raw_shape_feed: Callable[..., Path]) -> None:
    scanned = scan(raw_shape_feed("39597", reverse=True))
    assert scanned["trips"]["shape_km"].item() == pytest.approx(0.17081065585542823)


def test_decreasing_published_shape_distances_fail(raw_shape_feed: Callable[..., Path]) -> None:
    scanned = scan(raw_shape_feed("84240", reverse=True))
    trip = scanned["trips"].iloc[0]
    assert trip["shape_rejection_reason"] == "invalid_shape_distance"
    assert pd.isna(trip["shape_km"])


@pytest.mark.parametrize(("feed", "length", "reason"), [
    ("79847", 0.023214, None),
    ("80921", 0.015256, "invalid_shape_geometry"),
])
def test_raw_short_route_fallback(
    raw_shape_feed: Callable[..., Path], feed: str, length: float, reason: str | None,
) -> None:
    # 79847 PEGAZ has no linked shape (an orphan HLP shape is present).
    # 80921 Soir Saint-Rémy links to two identical shape vertices.
    scanned = scan(raw_shape_feed(feed))
    trip = scanned["trips"].iloc[0]
    assert pd.isna(trip["shape_km"])
    if reason is None:
        assert not trip["shape_rejected"]
        assert pd.isna(trip["shape_rejection_reason"])
    else:
        assert trip["shape_rejected"]
        assert trip["shape_rejection_reason"] == reason
    route = nw.build_route_tables({feed: scanned}, None).route_geometries.iloc[0]
    assert route["length_source"] == "stop_sequence"
    assert route["length_km"] == pytest.approx(length, abs=0.000001)


def test_shape_rejects_calls_that_are_out_of_order_in_both_directions(tmp_path: Path) -> None:
    path = write_feed(
        tmp_path / "150.zip", stops={"A": (48.8, 2.30), "B": (48.8, 2.31), "C": (48.8, 2.32)},
        routes=[("R", 3, "1", "A1")], trips=[("t", "R", "S")],
        stop_times=[
            ("t", 1, "A", "08:00:00"), ("t", 2, "C", "08:10:00"), ("t", 3, "B", "08:20:00"),
        ],
        shapes=[("S", i, 48.8, lon) for i, lon in enumerate((2.30, 2.31, 2.32))],
    )
    assert scan(path)["trips"]["shape_rejection_reason"].item() == "stops_match_shape_out_of_order"


def test_shape_visit_ties_do_not_depend_on_last_bit_rounding() -> None:
    # Feed 84251 trip 1000637-1005743 passes its second-last stop twice on a terminal
    # loop. arm64 computed the two squared offsets 2 ULP apart and x86-64 did not, so
    # the Mac and Kaggle builds chose different visits and different detour verdicts.
    tied = 6.565990958862031

    def path(first: float, second: float) -> np.ndarray:
        matches = [
            (np.array([15.6]), np.array([0.0])),
            (np.array([17.06, 17.82]), np.array([first, second])),
            (np.array([18.14]), np.array([0.0])),
        ]
        return nw._ordered_projections(matches, 1)[1]

    exact = path(tied, tied)
    assert exact[1] == 17.82  # the last tied predecessor (gotchas.md, GTFS route length)
    above, below = np.nextafter(tied, np.inf), np.nextafter(tied, -np.inf)
    for first, second in ((tied, above), (above, tied), (below, tied), (tied, 6.565990958862035)):
        np.testing.assert_array_equal(path(first, second), exact)


def test_shape_length_uses_projected_termini_and_excludes_unused_tails(tmp_path: Path) -> None:
    path = write_feed(
        tmp_path / "150.zip", routes=[("R", 3, "1", "A1")], trips=[("t", "R", "S")],
        stop_times=[("t", 1, "S1", "08:00:00"), ("t", 2, "S2", "08:10:00")],
        shapes=[("S", i, lat, lon) for i, (lat, lon) in enumerate([
            (48.7, 2.2), STOPS["S1"], STOPS["S2"], (48.9, 2.4),
        ])],
    )
    assert scan(path)["trips"]["shape_km"].item() == pytest.approx(km("S1", "S2"))


def test_bus_weekday_route_metrics_exclude_weekend_geometry(tmp_path: Path) -> None:
    path = write_feed(
        tmp_path / "100.zip", routes=[("R", 3, "1", "A1")],
        trips=[("weekday", "R", ""), ("weekend", "R", "")],
        stop_times=[
            ("weekday", 1, "S1", "08:00:00"), ("weekday", 2, "S2", "08:02:00"),
            ("weekend", 1, "S1", "08:00:00"), ("weekend", 2, "S4", "09:00:00"),
            ("weekend", 3, "S5", "10:00:00"),
        ],
        weekend_trips={"weekend"},
    )
    cache = tmp_path / "cache"
    nw.scan_feed(path, NATIONAL, cache, "bus")
    scanned = nw.scan_feed(path, NATIONAL, cache, "bus")
    assert scanned["cached"]
    tables = nw.build_route_tables({"100": scanned}, geography(), mode="bus")
    route = tables.route_geometries.iloc[0]
    assert route["length_km"] > route["weekday_length_km"] == pytest.approx(km("S1", "S2"))
    assert route["stop_count"] == 4
    assert route["weekday_stop_count"] == 2
    assert bool(route["cross_aom"])
    assert not bool(route["weekday_cross_aom"])


def test_placeholder_coordinates_do_not_create_huge_routes(tmp_path: Path):
    stops = {"S1": STOPS["S1"], "Z": (0.0, 0.0), "S2": STOPS["S2"]}
    path = write_feed(
        tmp_path / "160.zip", stops=stops, routes=[("R", 3, "1", "A1")], trips=[("t", "R", "")],
        stop_times=[("t", 1, "S1", "08:00:00"), ("t", 2, "Z", "08:05:00"), ("t", 3, "S2", "08:10:00")],
    )
    rg = nw.build_route_tables({"160": scan(path)}, geography(), mode="bus").route_geometries
    assert rg["length_km"].iloc[0] < 5000 and rg["stop_count"].iloc[0] == 3


def test_stops_per_route_and_trips_per_day(feed_a: Path):
    tables = nw.build_route_tables({"100": scan(feed_a)}, geography(), mode="all")
    rg = tables.route_geometries.set_index("route_id")
    assert rg.loc["100:R1", "stop_count"] == 2  # S1,S2 over two trips: unique stops
    assert rg.loc["100:R1", "n_trips_per_day"] == 2  # t1 + t1b on the reference Wednesday
    assert rg.loc["100:R2", "n_trips_per_day"] == 1
    # No feed has a Sunday reference date: Sunday departures are unknown (NULL), never 0.
    assert pd.isna(rg.loc["100:R1", "n_trips_sunday"])
    assert tables.extras["trips_per_day_sunday"] is None
    assert tables.extras["trips_per_day_national"] == int(rg["n_trips_per_day"].sum())
    freq = tables.route_trip_frequency.set_index("route_id")
    assert freq.loc["100:R1", "n_trips_per_day"] == 2
    assert list(freq.columns) == ["n_trips_per_day", "route_short_name", "agency_name", "primary_region"]


def test_bus_mode_excludes_rail(feed_a: Path):
    scans = {"100": scan(feed_a)}
    allm = nw.build_route_tables(scans, geography(), mode="all").route_geometries
    bus = nw.build_route_tables(scans, geography(), mode="bus").route_geometries
    assert "100:RT" in set(allm["route_id"]) and "100:RT" not in set(bus["route_id"])


def test_urban_rural_mixed_and_cross_aom(feed_a: Path):
    tables = nw.build_route_tables({"100": scan(feed_a)}, geography(), mode="bus")
    cls = tables.route_urban_rural.set_index("route_id")["urban_rural_classification"].to_dict()
    assert cls["100:R1"] == "urban"  # both stops level 1
    assert cls["100:R2"] == "urban"  # level 1 + level 2
    assert cls["100:R3"] == "mixed"  # one urban, one rural: neither share > 80 %
    assert cls["100:R4"] == "rural"
    rg = tables.route_geometries.set_index("route_id")
    assert rg.loc["100:R1", "n_aoms"] == 1 and not rg.loc["100:R1", "cross_aom"]
    assert rg.loc["100:R2", "n_aoms"] == 2 and rg.loc["100:R2", "cross_aom"]
    assert rg.loc["100:R3", "cross_aom"] and not rg.loc["100:R4", "cross_aom"]
    assert (rg["cross_la"] == rg["cross_aom"]).all()  # alias England's builders read
    ex = tables.extras
    assert ex["n_cross_aom"] == 2 and ex["pct_cross_aom"] == 50.0
    assert ex["urban_rural_routes"]["urban"] == 2 and ex["urban_rural_routes"]["mixed"] == 1


def test_stop_geography_uses_containment_for_density_and_crossings(tmp_path: Path) -> None:
    centroids = pd.DataFrame({
        "com": ["38517", "38185"], "lat": [45.30, 45.30], "lon": [5.45, 5.51],
        "region": ["auvergne-rhone-alpes"] * 2,
    })
    polygons = gpd.GeoDataFrame(
        centroids[["com", "region"]].assign(iris_code=["385170000", "381850000"]),
        geometry=[box(5.44, 45.29, 5.508, 45.31), box(5.508, 45.29, 5.53, 45.31)],
        crs=4326,
    )
    density = pd.DataFrame({"com": centroids["com"], "density_level": [3, 5]})
    aom = pd.DataFrame({"com": centroids["com"], "aom_id": ["253800825", "200053767"],
                        "aom_name": ["First", "Second"]})
    geo = nw.FrGeography.from_tables(polygons, density, aom)
    placed = geo.assign(np.array([45.30, 45.30, np.nan]), np.array([5.505, 5.535, 5.50]))
    assert placed.loc[0, ["com", "density_level", "aom_id"]].tolist() == ["38517", 3, "253800825"]
    for index in (1, 2):
        for field in ("com", "region", "density_level", "aom_id", "aom_name"):
            assert pd.isna(placed.at[index, field]) and placed.at[index, "unavailable"][field]

    feed = write_feed(
        tmp_path / "81617.zip", stops={"157": (45.30, 5.505), "158": (45.30, 5.45)},
        routes=[("17", 3, "17", "A1")], trips=[("t", "17", "")],
        stop_times=[("t", 1, "157", "08:00:00"), ("t", 2, "158", "08:10:00")],
    )
    route = nw.build_route_tables({"81617": scan(feed)}, geo, mode="bus").route_geometries.iloc[0]
    assert route["urban_rural_classification"] == "urban"
    assert route["n_aoms"] == 1 and not route["cross_aom"]


def test_stop_on_shared_polygon_edge_uses_lowest_iris_code() -> None:
    lat, lon = np.array([48.8]), np.array([2.3])
    x, y = pr._l93_xy(lat, lon)[0]
    polygons = gpd.GeoDataFrame(
        {"iris_code": ["222220000", "111110000"], "com": ["22222", "11111"],
         "region": ["ile-de-france"] * 2},
        geometry=[box(x, y - 100, x + 100, y + 100), box(x - 100, y - 100, x, y + 100)],
        crs=2154,
    )
    placed = nw.FrGeography.from_tables(polygons).assign(lat, lon).iloc[0]
    assert placed["com"] == "11111"
    assert pd.isna(placed["density_level"]) and placed["unavailable"]["density_level"]
    assert pd.isna(placed["aom_id"]) and placed["unavailable"]["aom_id"]


def test_no_geography_leaves_classes_null_not_rural(feed_a: Path):
    tables = nw.build_route_tables({"100": scan(feed_a)}, None, mode="bus")
    assert tables.route_urban_rural.empty
    assert tables.route_geometries["cross_aom"].isna().all()
    assert tables.extras["pct_cross_aom"] is None


def test_route_with_no_stop_in_france_is_out_of_scope(tmp_path: Path):
    far = {"X1": (52.0, 13.0), "X2": (52.01, 13.01), "S1": STOPS["S1"], "S2": STOPS["S2"]}
    path = write_feed(
        tmp_path / "200.zip", stops=far, routes=[("R", 3, "9", "A1"), ("Q", 3, "8", "A1")],
        trips=[("t", "R", ""), ("u", "Q", "")],
        stop_times=[("t", 1, "X1", "08:00:00"), ("t", 2, "X2", "08:10:00"),
                    ("u", 1, "X1", "09:00:00"), ("u", 2, "S1", "09:30:00")],
    )
    tables = nw.build_route_tables({"200": scan(path)}, geography(), mode="bus")
    assert tables.route_geometries["route_id"].tolist() == ["200:Q"]  # Berlin-only route dropped, cross-border kept
    assert tables.extras["out_of_scope"] == {"routes": 1, "weekday_trips": 1}
    assert tables.extras["trips_per_day_national"] == 1


def test_stops_in_commune_without_density_leave_route_unclassified_not_rural(tmp_path: Path):
    cents = pd.DataFrame({"com": ["44444"], "lat": [45.0], "lon": [3.0], "region": ["occitanie"]})
    density = pd.DataFrame({"com": ["99999"], "density_level": [1.0]})
    geo = nw.FrGeography.from_tables(_polygons(cents), density)
    path = write_feed(
        tmp_path / "210.zip", stops={"A": (45.0, 3.0), "B": (45.01, 3.01)}, routes=[("R", 3, "9", "A1")],
        trips=[("t", "R", "")], stop_times=[("t", 1, "A", "08:00:00"), ("t", 2, "B", "08:10:00")],
    )
    tables = nw.build_route_tables({"210": scan(path)}, geo, mode="bus")
    assert tables.route_urban_rural.empty
    assert tables.route_geometries["urban_rural_classification"].isna().all()
    assert tables.extras["urban_rural_routes"]["n_unclassified"] == 1
    assert tables.route_geometries["cross_aom"].isna().all()  # no AOM table: null, not False


def test_route_without_geometry_has_null_length_not_zero(tmp_path: Path):
    path = write_feed(
        tmp_path / "300.zip", stops={"Z": (48.8, 2.3)}, routes=[("R", 3, "1", "A1")], trips=[("t", "R", "")],
        stop_times=[("t", 1, "Z", "08:00:00")],  # one stop: no leg to measure
    )
    rg = nw.build_route_tables({"300": scan(path)}, geography(), mode="bus").route_geometries
    assert rg["length_km"].isna().all() and not rg["has_geometry"].any()
    assert rg["length_source"].isna().all()


def test_feed_with_headerless_calendar_dates_is_still_read(tmp_path: Path):
    path = write_feed(
        tmp_path / "450.zip", routes=[("R", 3, "1", "A1")], trips=[("t", "R", "")],
        stop_times=[("t", 1, "S1", "08:00:00"), ("t", 2, "S2", "08:10:00")],
    )
    broken = tmp_path / "451.zip"
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(broken, "w") as dst:
        for name in src.namelist():
            dst.writestr(name, "" if name == "calendar_dates.txt" else src.read(name))  # published empty
    out = scan(broken)
    assert out["meta"]["calendar_tables_ignored"] == ["calendar_dates.txt"]
    rg = nw.build_route_tables({"451": out}, geography(), mode="bus").route_geometries
    assert rg["n_trips_per_day"].iloc[0] == 1  # calendar.txt alone still defines service

    no_end = tmp_path / "452.zip"
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(no_end, "w") as dst:
        for name in src.namelist():
            text = src.read(name).decode()
            if name == "calendar.txt":
                text = "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date\n" \
                       "SV,1,1,1,1,1,0,0,20261101\n"
            if name == "calendar_dates.txt":
                text = "service_id,date,exception_type\nSV,20261202,1\n"
            dst.writestr(name, text)
    out2 = scan(no_end)
    assert out2["meta"]["calendar_tables_ignored"] == ["calendar.txt"]
    rg2 = nw.build_route_tables({"452": out2}, geography(), mode="bus").route_geometries
    assert rg2["n_trips_per_day"].iloc[0] == 1  # the dated addition on the reference Wednesday


def test_flex_feed_without_stop_ids_is_skipped_with_reason(tmp_path: Path):
    path = write_feed(
        tmp_path / "460.zip", routes=[("R", 3, "1", "A1")], trips=[("t", "R", "")],
        stop_times=[("t", 1, "S1", "08:00:00")],
    )
    flex = tmp_path / "461.zip"
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(flex, "w") as dst:
        for name in src.namelist():
            body = "trip_id,stop_sequence,location_id\nt,1,zone1\n" if name == "stop_times.txt" else src.read(name)
            dst.writestr(name, body)
    out = nw.scan_feed(flex, NATIONAL, None)
    assert out["status"] == "no-fixed-stops"
    tables = nw.build_route_tables({"461": out}, geography(), mode="bus")
    assert tables.route_geometries.empty and tables.extras["n_routes"] == 0


@pytest.mark.parametrize("blank_id", ["", " \t", "\u00a0\u2003"])
def test_flex_location_with_blank_stop_id_is_excluded_from_c2(
    tmp_path: Path, blank_id: str,
) -> None:
    path = write_feed(
        tmp_path / "462.zip", routes=[("R", 3, "1", "A1")], trips=[("t", "R", "")],
        stop_times=[("t", 1, "S1", "08:00:00"), ("t", 3, "S2", "08:10:00")],
    )
    flex = tmp_path / "463.zip"
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(flex, "w") as dst:
        for name in src.namelist():
            body = src.read(name)
            if name == "stop_times.txt":
                body = (
                    "trip_id,stop_sequence,stop_id,departure_time,arrival_time,location_id\n"
                    f"t,1,S1,08:00:00,08:00:00,\nt,2,{blank_id},,,zone1\nt,3,S2,08:10:00,08:10:00,\n"
                ).encode()
            dst.writestr(name, body)

    tables = nw.build_route_tables({"463": scan(flex)}, geography(), mode="bus")
    assert tables.route_geometries["stop_count"].tolist() == [2]
    assert nw.section_stats(tables)["c2_stops_per_route"]["mean"] == 2


def test_frequency_templates_count_departures(tmp_path: Path):
    path = write_feed(
        tmp_path / "400.zip", routes=[("R", 3, "F", "A1")], trips=[("tf", "R", "")],
        stop_times=[("tf", 1, "S1", "06:00:00"), ("tf", 2, "S2", "06:10:00")],
        frequencies=[("tf", "06:00:00", "08:00:00", 600)],  # 12 departures
    )
    rg = nw.build_route_tables({"400": scan(path)}, geography(), mode="bus").route_geometries
    assert rg["n_trips_per_day"].iloc[0] == 12


def test_agency_id_omitted_with_single_agency(tmp_path: Path):
    path = write_feed(
        tmp_path / "500.zip", routes=[("R", 3, "1", "")], trips=[("t", "R", "")], agencies=[("", "Solo Mobilité")],
        stop_times=[("t", 1, "S1", "08:00:00"), ("t", 2, "S2", "08:10:00")],
    )
    rg = nw.build_route_tables({"500": scan(path)}, geography(), mode="bus").route_geometries
    assert rg["agency_name"].iloc[0] == "Solo Mobilité"


def test_hhi_regional_and_national(tmp_path: Path):
    stops = {"S1": STOPS["S1"], "S2": STOPS["S2"], "S4": STOPS["S4"], "S5": STOPS["S5"]}
    a = write_feed(
        tmp_path / "601.zip", stops=stops, agencies=[("A1", "Alpha")],
        routes=[("R1", 3, "1", "A1"), ("R2", 3, "2", "A1"), ("R3", 3, "3", "A1")],
        trips=[("t1", "R1", ""), ("t2", "R2", ""), ("t3", "R3", "")],
        stop_times=[("t1", 1, "S1", "08:00:00"), ("t1", 2, "S2", "08:10:00"),
                    ("t2", 1, "S1", "09:00:00"), ("t2", 2, "S2", "09:10:00"),
                    ("t3", 1, "S1", "10:00:00"), ("t3", 2, "S2", "10:10:00")],
    )
    b = write_feed(  # same operator name in another feed + one more operator, in another region
        tmp_path / "602.zip", stops=stops, agencies=[("B1", "ALPHA"), ("B2", "Béta Cars")],
        routes=[("Q1", 3, "q1", "B1"), ("Q2", 3, "q2", "B2"), ("Q3", 3, "q3", "B1")],
        trips=[("u1", "Q1", ""), ("u2", "Q2", ""), ("u3", "Q3", "")],
        stop_times=[("u1", 1, "S4", "08:00:00"), ("u1", 2, "S5", "08:10:00"),
                    ("u2", 1, "S4", "11:00:00"), ("u2", 2, "S5", "11:10:00"),
                    ("u3", 1, "S4", "12:00:00"), ("u3", 2, "S5", "12:10:00")],
    )
    tables = nw.build_route_tables({"601": scan(a), "602": scan(b)}, geography(), mode="bus")
    ex = tables.extras
    # Alpha: 5 of 6 routes (matched across feeds on normalised name), Béta: 1 of 6
    assert ex["n_agencies"] == 2 and ex["n_routes"] == 6
    assert ex["hhi"] == pytest.approx(10_000 * 26 / 36, abs=1e-10, rel=0)
    by = {r["region"]: r for r in ex["hhi_by_region"]}
    assert by["Île-de-France"]["hhi"] == 10_000.0 and by["Île-de-France"]["n_operators"] == 1
    regional_hhi = pytest.approx(10_000 * 5 / 9, abs=1e-10, rel=0)
    assert by["Centre-Val de Loire"]["hhi"] == regional_hhi

    routes = tables.route_geometries
    areas = pd.DataFrame({"region": ["ile-de-france", "centre-val-de-loire"], "area_km2": [10, 20]})
    sources = _chart_sources(pd.DataFrame(), routes, tables.route_urban_rural)
    for region, name in (("all", "France"), ("centre-val-de-loire", "Centre-Val de Loire")):
        shared_chart = partial(
            build_chart_data, region=region, region_name=name, urban_rural="all",
            filtered=pd.DataFrame(), region_df=pd.DataFrame(), sources=sources,
            lsoa_cds=pd.Series(dtype=str),
        )
        section = _route_sections(tables, routes, areas, region, "all", shared_chart)[
            "bsa2_operator_concentration"
        ]
        markers = {row["label"]: row["value"] for row in section["chart_data"]["markers"]}
        assert markers["Centre-Val de Loire"] == regional_hhi


def test_dedup_counts_overlapping_feed_once(tmp_path: Path):
    stops = {"S1": STOPS["S1"], "S2": STOPS["S2"]}
    st = [("t1", 1, "S1", "08:00:00"), ("t1", 2, "S2", "08:10:00"),
          ("t2", 1, "S1", "09:00:00"), ("t2", 2, "S2", "09:10:00")]
    local = write_feed(tmp_path / "701.zip", stops=stops, routes=[("L", 3, "L", "A1")],
                       trips=[("t1", "L", ""), ("t2", "L", "")], stop_times=st)
    # regional aggregate re-publishes both trips under other ids/stop ids and adds one new trip
    agg_st = [("a1", 1, "S1", "08:00:00"), ("a1", 2, "S2", "08:10:00"),
              ("a2", 1, "S1", "09:00:00"), ("a2", 2, "S2", "09:10:00"),
              ("a3", 1, "S1", "17:00:00"), ("a3", 2, "S2", "17:10:00")]
    aggregate = write_feed(
        tmp_path / "702.zip", stops=stops, agencies=[("G", "Région")], routes=[("G1", 3, "G", "G")],
        trips=[("a1", "G1", ""), ("a2", "G1", ""), ("a3", "G1", "")], stop_times=agg_st,
    )
    # a copy of the aggregate with different priority ordering must not change the outcome
    scans = {"701": scan(local), "702": scan(aggregate)}
    tables = nw.build_route_tables(scans, geography(), mode="bus")
    ex = tables.extras
    assert ex["dedup"]["weekday"]["trips_before"] == 5
    assert ex["dedup"]["weekday"]["trips_after"] == 3
    assert ex["dedup"]["weekday"]["duplicate_trips_removed"] == 2
    assert ex["trips_per_day_national"] == 3
    rg = tables.route_geometries.set_index("route_id")
    assert rg.loc["701:L", "n_trips_per_day"] == 2  # narrower feed keeps its trips and operator
    assert rg.loc["702:G1", "n_trips_per_day"] == 1  # aggregate keeps only the extra trip
    assert ex["agencies"][0]["n_routes"] == 1


def test_dedup_fully_duplicated_route_disappears_and_is_deterministic(tmp_path: Path):
    stops = {"S1": STOPS["S1"], "S2": STOPS["S2"]}
    st = [("t1", 1, "S1", "08:00:00"), ("t1", 2, "S2", "08:10:00")]
    a = write_feed(tmp_path / "801.zip", stops=stops, routes=[("L", 3, "L", "A1")], trips=[("t1", "L", "")], stop_times=st)
    b = write_feed(tmp_path / "802.zip", stops=stops, routes=[("M", 3, "M", "A1")], trips=[("t1", "M", "")], stop_times=st)
    results = []
    for order in (("801", "802"), ("802", "801")):
        scans = {k: scan(tmp_path / f"{k}.zip") for k in order}
        results.append(nw.build_route_tables(scans, geography(), mode="bus").route_geometries["route_id"].tolist())
    assert results[0] == results[1]  # same survivor whatever the input order
    assert len(results[0]) == 1  # one of two identical single-trip routes remains


def test_within_feed_double_departure_is_not_deduplicated():
    trips = pd.DataFrame({
        "feed": ["a", "a"], "trip_id": ["t1", "t2"], "route_type": [3, 3],
        "first_lat": [48.0, 48.0], "first_lon": [2.0, 2.0], "last_lat": [48.1, 48.1], "last_lon": [2.1, 2.1],
        "first_dep_min": [480.0, 480.0], "weight": [1, 1],
        "weekday": [True, True], "saturday": [False, False], "sunday": [False, False],
    })
    out, report = pr.deduplicate_trips(trips)
    assert not out["dup_weekday"].any() and report["weekday"]["trips_after"] == 2


def test_multiplicity_keeps_largest_single_feed_count():
    base = {"route_type": 3, "first_lat": 48.0, "first_lon": 2.0, "last_lat": 48.1, "last_lon": 2.1,
            "first_dep_min": 480.0, "weight": 1, "weekday": True, "saturday": False, "sunday": False}
    rows = [{**base, "feed": "small", "trip_id": f"s{i}"} for i in range(2)]
    rows += [{**base, "feed": "big", "trip_id": f"b{i}"} for i in range(3)] + [
        {**base, "feed": "big", "trip_id": f"x{i}", "first_dep_min": 600.0} for i in range(2)]
    out, report = pr.deduplicate_trips(pd.DataFrame(rows))
    # 'small' (fewer trips) keeps 2; 'big' keeps 3 - 2 = 1 of the 480-minute trips + its two 600 trips
    assert report["weekday"]["trips_after"] == 3 + 2
    assert out.loc[out["feed"] == "small", "dup_weekday"].sum() == 0
    assert out.loc[(out["feed"] == "big") & out["trip_id"].str.startswith("b"), "dup_weekday"].sum() == 2


def test_trips_without_keys_are_never_matched():
    base = {"route_type": 3, "first_lat": np.nan, "first_lon": 2.0, "last_lat": 48.1, "last_lon": 2.1,
            "first_dep_min": 480.0, "weight": 1, "weekday": True, "saturday": False, "sunday": False}
    out, report = pr.deduplicate_trips(pd.DataFrame([{**base, "feed": "a", "trip_id": "1"},
                                                     {**base, "feed": "b", "trip_id": "2"}]))
    assert not out["dup_weekday"].any() and report["unmatchable_trips"] == 2


def test_section_stats_use_england_builders(feed_a: Path):
    tables = nw.build_route_tables({"100": scan(feed_a)}, geography(), mode="bus")
    stats = nw.section_stats(tables)
    b4 = stats["b4_route_frequency"]
    assert b4["top_routes"][0]["route_short_name"] == "1" and b4["top_routes"][0]["n_trips_per_day"] == 2
    assert set(b4["top_routes"][0]) == {"route_short_name", "agency_name", "n_trips_per_day", "primary_region"}
    assert stats["c1_route_length"]["unit"] == "km" and stats["c2_stops_per_route"]["unit"] == "stops"
    c4 = stats["c4_urban_rural_routes"]
    assert c4["n_urban"] == 2 and c4["n_cross_aom"] == 2 and "n_cross_la" not in c4
    assert stats["c7_network_topology"]["n_cross_aom"] == 2
    assert stats["c3_operator_hhi"]["hhi"] == 10_000.0
    assert stats["bsa2_operator_concentration"]["by_region"]
    assert "area_km2_pending" in stats["a1_route_density"]
    dens = nw.section_stats(tables, area_km2_by_region={"Île-de-France": 12000.0, "Centre-Val de Loire": 39000.0})
    assert dens["a1_route_density"]["regions"][0]["routes_per_km2"] > 0
    assert set(stats["c5_length_vs_frequency"]) >= {"r"} or stats["c5_length_vs_frequency"] == {}


@pytest.mark.parametrize(
    ("section", "field", "count_field"),
    [
        ("c1_route_length", "std", "n_observed"),
        ("c2_stops_per_route", "cv", "n_observed"),
        ("c5_length_vs_frequency", "r", "n"),
    ],
)
def test_single_route_keeps_observed_count_and_explains_undefined_stat(
    feed_a: Path, section: str, field: str, count_field: str
) -> None:
    tables = nw.build_route_tables({"100": scan(feed_a)}, geography(), mode="bus")
    route = tables.route_geometries.head(1)
    areas = pd.DataFrame({"region": ["ile-de-france"], "area_km2": [10.0]})
    stats = _route_sections(tables, route, areas, "all", "all", lambda *_: {})[section]["stats"]
    assert stats[field] is None
    assert stats["unavailable"][field]
    assert stats[count_field] == 1


def test_route_sections_preserve_empty_regions_and_zero_observed_counts(feed_a: Path) -> None:
    tables = nw.build_route_tables({"100": scan(feed_a)}, geography(), mode="bus")
    routes = tables.route_geometries.assign(length_km=float("nan"), stop_count=float("nan"))
    areas = pd.DataFrame({"region": ["ile-de-france"], "area_km2": [float("nan")]})
    sections = _route_sections(tables, routes, areas, "all", "all", lambda *_: {})
    density = sections["a1_route_density"]["stats"]
    assert density["regions"] == []
    assert density["national_routes_per_km2"] is None
    assert "regions" not in density["unavailable"]
    for section in ("c1_route_length", "c2_stops_per_route"):
        stats = sections[section]["stats"]
        assert stats["n_observed"] == 0
        assert stats["mean"] is None
        assert "n_observed" not in stats["unavailable"]


def test_top_and_bottom_routes_do_not_overlap(tmp_path: Path):
    routes = [(f"R{i}", 3, str(i), "A1") for i in range(14)]
    trips, stt = [], []
    for i in range(14):
        for j in range(i + 1):  # route i has i+1 trips
            tid = f"t{i}_{j}"
            trips.append((tid, f"R{i}", ""))
            stt += [(tid, 1, "S1", f"{6 + j % 10:02d}:{j:02d}:00"), (tid, 2, "S2", f"{6 + j % 10:02d}:{j + 5:02d}:00")]
    path = write_feed(tmp_path / "900.zip", routes=routes, trips=trips, stop_times=stt)
    ex = nw.build_route_tables({"900": scan(path)}, geography(), mode="bus").extras
    top = {r["route_short_name"] for r in ex["top_routes"]}
    bottom = {r["route_short_name"] for r in ex["bottom_routes"]}
    assert not top & bottom and len(top) == len(bottom) == 5
    assert ex["top_routes"][0]["n_trips_per_day"] == 14 and ex["bottom_routes"][0]["n_trips_per_day"] == 1


def test_scan_cache_roundtrip(feed_a: Path, tmp_path: Path):
    cache = tmp_path / "cache"
    first = nw.scan_feed(feed_a, NATIONAL, cache)
    second = nw.scan_feed(feed_a, NATIONAL, cache)
    assert second.get("cached") and first["status"] == second["status"] == "ok"
    pd.testing.assert_frame_equal(
        first["trips"].sort_values("trip_id").reset_index(drop=True),
        second["trips"].sort_values("trip_id").reset_index(drop=True),
        check_dtype=False,
    )


def test_read_ods_sheet_and_commune_aom(tmp_path: Path):
    ns = ('xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
          'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
          'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"')

    def row(*cells, repeat=None):
        r = f' table:number-rows-repeated="{repeat}"' if repeat else ""
        body = "".join(f"<table:table-cell office:value-type=\"string\"><text:p>{c}</text:p></table:table-cell>" for c in cells)
        return f"<table:table-row{r}>{body}</table:table-row>"

    content = (
        f'<office:document-content {ns}><office:body><office:spreadsheet>'
        '<table:table table:name="Other">' + row("x", "y") + "</table:table>"
        f'<table:table table:name="{nw.AOM_SHEET}">'
        + row("Nom membre", "N° INSEE", "N° SIRENAOM", "Nom de l’AOM")
        + row("Aast", "64001", "200053759", "Nouvelle-Aquitaine")
        + row("Paris 1er", "1001", "200054781", "Île-de-France Mobilités")
        + row("", "", "", "", repeat=1000)
        + "</table:table></office:spreadsheet></office:body></office:document-content>"
    )
    ods = tmp_path / "aom.ods"
    with zipfile.ZipFile(ods, "w") as zf:
        zf.writestr("content.xml", content)
    aom = nw.load_commune_aom(ods, tmp_path / "cache")
    assert aom.set_index("com")["aom_id"].to_dict() == {"64001": "200053759", "01001": "200054781"}
    assert nw.load_commune_aom(ods, tmp_path / "cache").equals(aom)  # served from cache


def test_arrondissement_density_and_aom_use_parent():
    cents = pd.DataFrame({"com": ["75101", "13201"], "lat": [48.86, 43.30], "lon": [2.34, 5.38],
                          "region": ["ile-de-france", "provence-alpes-cote-dazur"]})
    dens = pd.DataFrame({"com": ["75056", "13055"], "density_level": [1.0, 1.0]})
    aom = pd.DataFrame({"com": ["75056"], "aom_id": ["IDFM"], "aom_name": ["IDFM"]})
    geo = nw.FrGeography.from_tables(_polygons(cents), dens, aom)
    got = geo.assign(np.array([48.86, 43.30]), np.array([2.34, 5.38]))
    assert got["density_level"].tolist() == [1.0, 1.0]
    assert got["aom_id"].iloc[0] == "IDFM" and pd.isna(got["aom_id"].iloc[1])


# --------------------------------------------------------------------------- process.py: F-EDI / null rules


def _areas() -> pd.DataFrame:
    return pd.DataFrame({
        "iris_code": [f"7510{i}0101" for i in range(1, 4)] + ["010010000"],
        "com": ["75101", "75102", "75103", "01001"],
        "lat": [48.86, 48.87, 48.88, 46.0], "lon": [2.34, 2.35, 2.36, 5.0],
        "population": [1000.0, 0.0, np.nan, 500.0],
        "density_level": [np.nan, np.nan, np.nan, 6.0],
        "fedi_score": [1.0, 2.0, 3.0, 4.0],
    })


def test_build_fr_areas_does_not_alias_fedi_as_imd_hp_ses():
    stops = pd.DataFrame({"stop_id": ["x"], "stop_lat": [48.86], "stop_lon": [2.34]})
    out = pr.build_fr_areas(areas=_areas(), stops=stops)
    for col in ("imd_decile", "imd_score", "hp_decile", "hp_relative", "ses_decile", "ses_score", "lsoa_code", "sa_code"):
        assert col not in out.columns
    assert {"fedi_score", "fedi_decile"} <= set(out.columns)


def test_sfca_is_null_without_2sfca_and_never_binary():
    stops = pd.DataFrame({"stop_id": ["x"], "stop_lat": [48.86], "stop_lon": [2.34]})
    out = pr.build_fr_areas(areas=_areas(), stops=stops)
    assert out["sfca_score_norm"].isna().all() and out["within_400m"].dtype == bool
    sfca = pd.DataFrame({"iris_code": ["010010000"], "sfca_score_norm": [0.37]})
    out2 = pr.build_fr_areas(areas=_areas(), stops=stops, sfca=sfca)
    assert out2.set_index("iris_code").loc["010010000", "sfca_score_norm"] == pytest.approx(0.37)
    assert out2["sfca_score_norm"].isna().sum() == 3


@pytest.mark.parametrize("population", [0.0, -1.0, np.nan, np.inf])
def test_per_capita_null_when_population_is_unavailable(population: float) -> None:
    stops = pd.DataFrame({"stop_id": ["x"], "stop_lat": [48.86], "stop_lon": [2.34]})
    areas = _areas()
    areas.loc[areas.com.eq("75101"), "population"] = population
    out = pr.build_fr_areas(areas=areas, stops=stops).set_index("com")
    assert out.loc["75101", "stop_count"] == 1
    assert out.loc["75101", ["trips_per_capita", "stops_per_1k"]].isna().all()
    assert out.loc["01001", ["trips_per_capita", "stops_per_1k"]].eq(0.0).all()


def test_urban_rural_null_when_density_unknown_and_arrondissement_parent():
    stops = pd.DataFrame({"stop_id": ["x"], "stop_lat": [48.86], "stop_lon": [2.34]})
    dens = pd.DataFrame({"com": ["75056"], "density_level": [1.0]})
    without = pr.build_fr_areas(areas=_areas(), stops=stops).set_index("com")
    assert without.loc["75101", "urban_rural"] is None or pd.isna(without.loc["75101", "urban_rural"])
    assert without.loc["01001", "urban_rural"] == "rural"
    with_parent = pr.build_fr_areas(areas=_areas(), stops=stops, density=dens).set_index("com")
    assert with_parent.loc["75101", "urban_rural"] == "urban" and with_parent.loc["75103", "density_level"] == 1.0


def test_apply_warehouse_aliases_is_explicit_and_marked():
    stops = pd.DataFrame({"stop_id": ["x"], "stop_lat": [48.86], "stop_lon": [2.34]})
    base = pr.build_fr_areas(areas=_areas(), stops=stops)
    view = pr.apply_warehouse_aliases(base)
    assert (view["imd_score"].fillna(-1) == view["fedi_score"].fillna(-1)).all()
    assert view.attrs["fedi_aliases"]["imd_decile"] == "fedi_decile"
    assert "imd_score" not in base.columns  # source frame untouched


def test_select_feed_zips_uses_manifest_and_checks_local_orphans(tmp_path: Path) -> None:
    folder = tmp_path / "france" / "nap_gtfs"
    folder.mkdir(parents=True)
    for n in (1, 2, 3):
        write_feed(
            folder / f"{n}.zip", routes=[("R", 3, str(n), "A1")],
            trips=[("T", "R", "")], stop_times=[("T", 1, "S1", "08:00:00")],
        )
    (folder / "4.zip").write_bytes(b"x")
    assert [p.name for p in pr.select_feed_zips(folder)] == ["1.zip", "2.zip", "3.zip"]
    (tmp_path / "france" / pr.MANIFEST_NAME).write_text(
        '{"feeds":[{"status":"present","path":"a/1.zip"},{"status":"recovered","path":"a/2.zip"},'
        '{"status":"orphan","path":"a/3.zip"},{"status":"orphan","path":"a/4.zip"}]}')
    assert [p.name for p in pr.select_feed_zips(folder)] == ["1.zip", "2.zip", "3.zip"]


def test_copied_loop_does_not_double_supply_or_network(tmp_path: Path) -> None:
    feeds = tmp_path / "nap_gtfs"
    feeds.mkdir()
    source = write_feed(
        feeds / "1.zip", routes=[("R", 3, "1", "A1")], trips=[("T", "R", "")],
        stop_times=[("T", 1, "S1", "08:00:00"), ("T", 2, "S2", "08:10:00"),
                    ("T", 3, "S1", "08:20:00")],
    )
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(feeds / "2.zip", "w") as copy:
        for member in reversed(original.namelist()):
            copy.writestr(member, original.read(member))
    (tmp_path / "nap_gtfs_catalog.json").write_text('[{"resource_id":1},{"resource_id":2}]')

    _, service, extras = pr.merge_nap_feeds(feeds, mode="bus")
    assert service["weekday"].sum() == 3
    network = nw.build_network(feeds, mode="bus")
    assert network.route_geometries["n_trips_per_day"].tolist() == [1]
    assert network.extras[pr.NATIONAL_REFERENCE_DATES] == extras[pr.NATIONAL_REFERENCE_DATES]


def test_harvest_one_gtfs_skips_duplicate_trips(feed_a: Path):
    stops, svc, meta = pr.harvest_one_gtfs(feed_a, "100", mode="bus", national_dates=NATIONAL)
    full = int(svc["weekday"].sum())
    stops2, svc2, meta2 = pr.harvest_one_gtfs(
        feed_a, "100", mode="bus", national_dates=NATIONAL, duplicates={"weekday": {"t1", "t1b"}},
    )
    assert full - int(svc2["weekday"].sum()) == 4  # two trips x two stops
    assert meta2["duplicate_weekday_trips"] == 2


def test_literal_gtfs_ids_restore_only_the_affected_bus_a7_gap(tmp_path: Path) -> None:
    areas = pd.DataFrame({
        "iris_code": ["600090000", "750560000", "450000000"],
        "lat": [48.8, 48.9, 47.0], "lon": [2.3, 2.4, 1.0],
        "population": [100, 300, 100], "density_level": [2, 1, 3],
    })
    stops = {"NA": STOPS["S1"], "003": STOPS["S3"], "004": STOPS["S4"]}

    def run(route_id: str | None) -> tuple[pd.DataFrame, float]:
        trips = [(f"p{i}", "pivot", "") for i in range(6)] + [("other", "control", "")]
        times = [(f"p{i}", 1, "003", "08:00:00") for i in range(6)] + [
            ("other", 1, "004", "08:00:00"),
        ]
        routes = [("pivot", 3, "P", "NA"), ("control", 3, "C", "NA")]
        if route_id is not None:
            routes.append((route_id, 3, "N", "NA"))
            trips.append(("NA", route_id, ""))
            times.append(("NA", 1, "NA", "20:03:00"))
        path = write_feed(
            tmp_path / f"{route_id}.zip", routes=routes, trips=trips, stop_times=times,
            stops=stops, agencies=[("NA", "Test Bus")],
        )
        points, service, meta = pr.harvest_one_gtfs(
            path, "81074", mode="bus", national_dates=NATIONAL,
        )
        assert meta["agencies"][0]["agency_id"] == "81074:NA"
        counts = pr._nap_reference_counts(path, "bus")
        assert counts.loc[pd.Timestamp(NATIONAL["weekday"])] == len(trips)
        iris = pr.build_fr_areas(areas=areas, stops=points, stop_times=service)
        target = population_weighted_median_tpc(iris)
        assert target == pytest.approx(0.02)
        gap = _a7_gap(iris, target, 2026)["weekday_departure_gap"]
        return iris, gap

    ordinary, ordinary_gap = run("R")
    literal, literal_gap = run("NA")
    omitted, omitted_gap = run(None)
    pd.testing.assert_frame_equal(literal, ordinary)
    assert literal["weekday_trips"].tolist() == [1, 6, 1]
    assert literal["evening_trips"].tolist() == [1, 0, 0]
    assert literal["within_400m"].tolist() == [True, True, True]
    assert omitted["weekday_trips"].tolist() == [0, 6, 1]
    assert literal_gap == ordinary_gap == pytest.approx(2.0)
    assert omitted_gap == pytest.approx(3.0)


def test_flex_group_boards_at_member_stops_without_inventing_departures(tmp_path: Path) -> None:
    path = tmp_path / "flex.zip"
    with zipfile.ZipFile(path, "w") as feed:
        feed.writestr("agency.txt", "agency_id,agency_name\nA,Test Bus\n")
        feed.writestr("routes.txt", "route_id,route_type,agency_id\nF,3,A\n")
        feed.writestr("trips.txt", "trip_id,route_id,service_id\nT,F,NA\n")
        feed.writestr("calendar_dates.txt", "service_id,date,exception_type\nNA,20261202,1\n")
        feed.writestr(
            "stops.txt", "stop_id,stop_name,stop_lat,stop_lon\n"
            "001,St-Aldric,48.01,0.21\nNULL,Market,48.02,0.22\nU,Unserved,48.03,0.23\n"
            "D,Terminus,48.04,0.24\n",
        )
        feed.writestr("location_groups.txt", "location_group_id\nNA\nunused\n")
        feed.writestr(
            "location_group_stops.txt",
            "location_group_id,stop_id\nNA,001\nNA,NULL\nunused,U\n",
        )
        feed.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,location_group_id,departure_time,arrival_time,"
            "start_pickup_drop_off_window,end_pickup_drop_off_window,pickup_type,drop_off_type\n"
            "T,1,,NA,,,19:00:00,21:00:00,2,1\n"
            "T,2,D,,21:10:00,21:10:00,,,1,0\n"
            "T,3,U,,,,,,,\n",
        )
    points, service, _ = pr.harvest_one_gtfs(path, "flex", mode="bus", national_dates=NATIONAL)
    assert set(points["stop_id"]) == {"flex:001", "flex:NULL", "flex:D"}
    assert service.set_index("stop_id")["weekday"].to_dict() == {"flex:D": 1}
    iris = pd.DataFrame({"lat": [48.01, 48.02, 48.03], "lon": [0.21, 0.22, 0.23]})
    assert pr.join_iris_stops(iris, points)["within_400m"].tolist() == [True, True, False]


def test_primary_region_uses_placed_stop_count_then_lowest_insee_code(tmp_path: Path) -> None:
    path = write_feed(
        tmp_path / "11681.zip", agencies=[("FL", "FlixBus")],
        stops={
            "Paris": (48.8566, 2.3522), "Chamonix": (45.9237, 6.8694), "Passy": (45.9241, 6.6864),
        },
        routes=[("479", 3, "479", "FL"), ("480", 3, "480", "FL")],
        trips=[("out", "479", ""), ("back", "479", ""), ("majority", "480", "")],
        stop_times=[
            ("out", 1, "Chamonix", "08:00:00"), ("out", 2, "Paris", "15:00:00"),
            ("back", 1, "Paris", "10:00:00"), ("back", 2, "Chamonix", "17:00:00"),
            ("majority", 1, "Paris", "07:00:00"), ("majority", 2, "Passy", "14:00:00"),
            ("majority", 3, "Chamonix", "14:30:00"),
        ],
    )
    centres = pd.DataFrame({
        "com": ["75056", "74056", "74208"], "lat": [48.8566, 45.9237, 45.9241],
        "lon": [2.3522, 6.8694, 6.6864],
        "region": ["ile-de-france", "auvergne-rhone-alpes", "auvergne-rhone-alpes"],
    })
    geography = nw.FrGeography.from_tables(_polygons(centres), None, None)
    scanned = scan(path)
    for route_stops in (scanned["route_stops"], scanned["route_stops"].iloc[::-1]):
        reordered_scan = {**scanned, "route_stops": route_stops}
        tables = nw.build_route_tables({"11681": reordered_scan}, geography)
        regions = tables.route_geometries.set_index("route_id")["primary_region_slug"]
        assert regions.to_dict() == {
            "11681:479": "ile-de-france", "11681:480": "auvergne-rhone-alpes",
        }


# --------------------------------------------------------------------------- FR-2 follow-ups


def _mini_feed(path: Path, *, dates: dict[str, list[str]], routes: dict[str, str], trips: list[tuple]) -> Path:
    """dates: service_id -> YYYYMMDD adds; routes: route_id -> route_type; trips: (trip_id, route_id, service_id)."""
    files = {
        "stops.txt": "stop_id,stop_lat,stop_lon\nA,48.80,2.30\nB,48.81,2.31\n",
        "routes.txt": "route_id,route_type\n" + "".join(f"{r},{t}\n" for r, t in routes.items()),
        "trips.txt": "route_id,service_id,trip_id\n" + "".join(f"{r},{s},{t}\n" for t, r, s in trips),
        "stop_times.txt": "trip_id,stop_sequence,stop_id,departure_time\n"
        + "".join(f"{t},{q},{s},08:00:00\n" for t, _, _ in trips for q, s in ((1, "A"), (2, "B"))),
        "calendar_dates.txt": "service_id,date,exception_type\n"
        + "".join(f"{s},{d},1\n" for s, ds in dates.items() for d in ds),
    }
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return path


@pytest.fixture
def rail_blocks_bus(tmp_path: Path) -> Path:
    """1 rail trip on Fri 8 Jan 2027 and 10 bus trips on Thu 7 Jan: bus activity must not follow rail."""
    return _mini_feed(
        tmp_path / "7.zip", dates={"rail": ["20270108"], "bus": ["20270107"]},
        routes={"RR": "2", "BB": "3"},
        trips=[("r1", "RR", "rail")] + [(f"b{i}", "BB", "bus") for i in range(10)],
    )


def test_bus_does_not_fall_back_to_its_own_weekday(rail_blocks_bus: Path) -> None:
    bus = pr._nap_reference_counts(rail_blocks_bus, "bus")
    both = pr._nap_reference_counts(rail_blocks_bus, "all")
    assert [d.date().isoformat() for d in bus.index] == ["2027-01-07"]
    assert {d.date().isoformat() for d in both.index} == {"2027-01-07", "2027-01-08"}
    # Bus operates on Thursday only. A Friday observation has zero bus departures.
    nat = {"weekday": "2027-01-08", "saturday": None, "sunday": None}
    _, svc, meta = pr.harvest_one_gtfs(rail_blocks_bus, "7", mode="bus", national_dates=nat)
    assert int(svc["weekday"].sum()) == 0
    assert meta[pr.REFERENCE_DATES]["7.zip"]["weekday"] == "2027-01-08"
    assert meta[pr.FALLBACK_FEEDS] == {}
    assert int(svc["weekday_fallback"].sum()) == 0


def test_fallback_feed_share_per_iris_and_null_unavailable_day_types():
    stops = pd.DataFrame({"stop_id": ["f:a", "g:a"], "stop_lat": [48.86, 48.86], "stop_lon": [2.34, 2.34]})
    svc = pd.DataFrame({
        "stop_id": ["f:a", "g:a"], "weekday": [6, 4], "evening": [0, 0], "sunday": [0, 0],
        "weekday_fallback": [0, 4],
    })
    svc.attrs[pr.REFERENCE_DATES] = {
        "f.zip": {"weekday": "2027-01-06", "saturday": None, "sunday": None},
        "g.zip": {"weekday": "2027-01-07", "saturday": None, "sunday": None},
    }
    areas = _areas().iloc[[0, 3]].reset_index(drop=True)
    out = pr.attach_service_flags(areas, svc, stops)
    assert out.loc[0, "weekday_trips"] == 10
    assert out.loc[0, "fallback_feed_share"] == pytest.approx(0.4)
    assert np.isnan(out.loc[1, "fallback_feed_share"])  # no service within 400 m: no share
    # no feed has a Sunday date: NULL, not 0 and not "desert"
    assert out["sunday_trips"].isna().all() and out["sunday_desert"].isna().all()
    assert out["weekday_trips"].notna().all()


def _trip(feed: str, dep: int, *, last_lat: float = 48.9) -> dict:
    return {
        "feed": feed, "trip_id": "1", "route_type": 3, "first_lat": 48.8, "first_lon": 2.3,
        "last_lat": last_lat, "last_lon": 2.4, "first_dep_min": dep, "weight": 1,
        "weekday": True, "saturday": False, "sunday": False,
    }


def test_fallback_feed_is_not_deduplicated_against_the_national_date():
    trips = pd.DataFrame([_trip("a", 480), _trip("b", 480)])
    _, rep = pr.deduplicate_trips(trips)
    assert rep["weekday"]["trips_before"] == 2 and rep["weekday"]["trips_after"] == 1
    _, rep = pr.deduplicate_trips(trips, off_date={"weekday": {"b"}})
    assert rep["weekday"]["trips_after"] == 2  # b runs on another date: a different day, not a copy


def test_scan_counts_expired_feed_on_its_last_weekday(tmp_path: Path) -> None:
    # Calendar ends Thursday 2026-12-03 (PAN 82704), before the national weekday 2026-12-08.
    zp = _mini_feed(
        tmp_path / "82704.zip", dates={"WD": ["20261201", "20261203"]}, routes={"bus": "3"},
        trips=[("t", "bus", "WD")],
    )
    national = {**NATIONAL, "weekday": "2026-12-08"}
    out = nw.scan_feed(zp, national, None, mode="bus")
    assert out["status"] == "ok"
    assert out["trips"]["weekday"].tolist() == [True]
    assert out["meta"][pr.REFERENCE_DATES]["82704.zip"]["weekday"] == "2026-12-03"
    reason = out["meta"][pr.REFERENCE_DATE_REASONS]["82704.zip"]["weekday"]
    assert reason == pr.EXPIRED_WEEKDAY_REASON
    assert pr.off_date_feeds(out["meta"][pr.REFERENCE_DATES], national)["weekday"] == {"82704"}


def test_trip_with_one_cell_origin_and_destination_is_never_matched():
    trips = pd.DataFrame([_trip("a", 480, last_lat=48.8), _trip("b", 480, last_lat=48.8)])
    trips["last_lon"] = 2.3
    _, rep = pr.deduplicate_trips(trips)
    assert rep["weekday"]["duplicate_trips_removed"] == 0 and rep["unmatchable_trips"] == 2


def test_undated_feed_keeps_routes_with_null_trips(tmp_path: Path):
    zp = tmp_path / "9.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("routes.txt", "route_id,route_type\nR,3\n")
        zf.writestr("trips.txt", "route_id,trip_id\nR,t\n")  # no service_id, no calendar
        zf.writestr("stop_times.txt", "trip_id,stop_id\nt,A\nt,B\nt,C\n")
    out = nw.scan_feed(zp, NATIONAL, None, mode="bus")
    assert out["status"] == "ok"
    tables = nw.build_route_tables({"9": out}, None, mode="bus")
    rg = tables.route_geometries
    assert rg["stop_count"].tolist() == [3] and rg["n_trips_per_day"].isna().all()
    assert tables.extras["trips_per_day_national"] is None and tables.extras["n_routes_undated"] == 1
    assert tables.route_trip_frequency.empty  # unknown departures are not ranked as zero


def test_all_mode_keeps_bus_duplicate_winner_and_weekday_catchments() -> None:
    from aequitas.france.process import attach_service_flags, deduplicate_trips

    # The narrower coach feed has the stop inside both catchments. Adding its
    # rail trips used to make the regional bus feed win the same fingerprint.
    trips = pd.DataFrame([
        {"feed": "83582", "trip_id": "coach", "route_type": 3},
        {"feed": "81026", "trip_id": "regional", "route_type": 3},
        {"feed": "81026", "trip_id": "other", "route_type": 3},
        {"feed": "83582", "trip_id": "rail-1", "route_type": 2},
        {"feed": "83582", "trip_id": "rail-2", "route_type": 2},
    ]).assign(
        first_lat=44.38, first_lon=2.82, last_lat=44.39, last_lon=2.78,
        first_dep_min=[480, 480, 490, 480, 490],
        weekday=True, saturday=False, sunday=False, weight=1,
    )
    stops = pd.DataFrame({
        "stop_id": ["coach", "regional", "other", "rail-1", "rail-2"],
        "stop_lat": [44.38, 44.39, 44.39, 44.40, 44.40],
        "stop_lon": [2.82] * 5,
    })
    areas = pd.DataFrame({
        "iris_code": ["120260000", "121200000"], "lat": [44.38, 44.381], "lon": [2.82, 2.82],
    })
    counts = {}
    for mode, scope in (("bus", trips[trips.route_type.eq(3)]), ("all", trips)):
        kept, _ = deduplicate_trips(scope)
        service = kept.loc[~kept.dup_weekday, ["trip_id"]].rename(columns={"trip_id": "stop_id"})
        service = service.assign(weekday=1, evening=0, sunday=0)
        measured = attach_service_flags(areas, service, stops).set_index("iris_code")
        counts[mode] = measured["weekday_trips"]
    assert counts["bus"].tolist() == [1, 1]
    assert counts["all"].ge(counts["bus"]).all()


def test_weekday_bus_duplicate_winner_uses_all_scanned_bus_trips() -> None:
    trips = pd.DataFrame({
        "feed": ["a", "b", "b", "a", "a", "a"],
        "trip_id": ["a-bus", "b-bus", "b-other", "a-weekend-1", "a-weekend-2", "a-rail"],
        "route_type": [3, 3, 700, 3, 3, 2],
        "first_dep_min": [480, 480, 490, 480, 490, 480],
        "weekday": [True, True, True, False, False, True],
    }).assign(
        first_lat=48.0, first_lon=2.0, last_lat=48.01, last_lon=2.01,
        saturday=lambda frame: ~frame.weekday, sunday=False, weight=1,
    )
    for scope in (trips.iloc[:5], trips, trips.iloc[::-1]):
        flagged, _ = pr.deduplicate_trips(scope)
        assert flagged.loc[flagged.dup_weekday, "trip_id"].tolist() == ["a-bus"]


def test_gtfs_weekday_bus_replay_matches_all_mode_bus_slice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aequitas.france.feed_selection import FeedSelection

    local = write_feed(
        tmp_path / "local.zip", routes=[("bus", 3, "B", "A1"), ("train", 2, "T", "A1")],
        trips=[("same", "bus", ""), ("w1", "bus", ""), ("w2", "bus", ""), ("rail", "train", "")],
        stop_times=[
            (trip, seq, stop, time)
            for trip in ("same", "w1", "w2", "rail")
            for seq, stop, time in [(1, "A", "08:00:00"), (2, "B", "08:10:00")]
        ],
        stops={"A": (48.003598, 2.0), "B": (48.02, 2.0)},
        weekend_trips={"w1", "w2"}, named_stops=True,
    )
    aggregate = write_feed(
        tmp_path / "aggregate.zip", routes=[("bus", 3, "B", "A1")],
        trips=[("same", "bus", ""), ("extra", "bus", "")],
        stop_times=[
            ("same", 1, "A", "08:00:00"), ("same", 2, "B", "08:10:00"),
            ("extra", 1, "C", "09:00:00"), ("extra", 2, "B", "09:10:00"),
        ],
        stops={"A": (48.003602, 2.0), "B": (48.02, 2.0), "C": (48.04, 2.0)},
        named_stops=True,
    )
    selection = FeedSelection((aggregate, local), weekday=NATIONAL["weekday"])
    cache = tmp_path / "cache"
    monkeypatch.setattr(
        pr, "_l93_xy", lambda lat, lon: np.column_stack((lon, (lat - 48) * 400 / 0.0036)),
    )
    areas = pd.DataFrame({
        "iris_code": ["inside", "coincident"], "lat": [48.0, 48.02], "lon": [2.0, 2.0],
    })
    bus_stops, bus_service, _ = pr.merge_nap_feeds(
        tmp_path, mode="bus", selection=selection, cache_dir=cache,
    )
    all_stops, all_service, all_metadata = pr.merge_nap_feeds(
        tmp_path, mode="all", selection=selection, cache_dir=cache,
    )
    all_dates = all_metadata[pr.NATIONAL_REFERENCE_DATES]
    all_dups, _ = pr.feed_duplicates(
        tmp_path, mode="all", selection=selection, cache_dir=cache, national=all_dates,
    )
    assert all_dups["local"]["weekday"] == {"same"}
    bus_slice = [
        pr.harvest_one_gtfs(path, path.stem, mode="bus", national_dates=all_dates,
                            duplicates=all_dups.get(path.stem), repair=True)
        for path in selection.paths
    ]
    slice_stops = pd.concat([stops for stops, _, _ in bus_slice], ignore_index=True)
    slice_service = pd.concat([service for _, service, _ in bus_slice], ignore_index=True)
    slice_stops, slice_service, _ = pr.collapse_cross_feed_stops(slice_stops, slice_service)
    pd.testing.assert_frame_equal(
        bus_stops.set_index("stop_id").sort_index(), slice_stops.set_index("stop_id").sort_index(),
    )
    fields = ["weekday", "evening"]
    pd.testing.assert_frame_equal(
        bus_service.set_index("stop_id")[fields].sort_index(),
        slice_service.set_index("stop_id")[fields].sort_index(),
    )
    bus = pr.attach_service_flags(areas, bus_service, bus_stops)
    all_modes = pr.attach_service_flags(areas, all_service, all_stops)
    # The narrower local feed (2 bus stops against 3) owns the shared points (FR-06c), so A sits
    # at local's coordinate, 399.6 m from "inside", and the aggregate's copy of "same" counts there.
    assert bus.weekday_trips.tolist() == [1, 2]
    assert all_modes.weekday_trips.tolist() == [2, 3]
    assert sorted(bus_stops["stop_id"]) == sorted(all_stops["stop_id"]) == [
        "aggregate:C", "local:A", "local:B",
    ]
    pr.verify_weekday_bus_subset({"bus": bus, "all": all_modes})


@pytest.mark.parametrize("missing_mixed_trip", [None, "coach", "copy", "entire-scan"])
def test_overlapping_coach_feeds_keep_both_weekday_catchments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_mixed_trip: str | None,
) -> None:
    from aequitas.france.feed_selection import FeedSelection

    termini = {"start": (44.31, 2.93), "end": (44.35, 2.57)}
    coach = write_feed(
        tmp_path / "83582.zip",
        routes=[("P129", 3, "P129", "A1"), ("rail", 2, "rail", "A1")],
        trips=[("coach", "P129", ""), ("rail-1", "rail", ""), ("rail-2", "rail", "")],
        stops={**termini, "NA": (44.393806, 2.776709), "NULL": (44.382444, 2.821614)},
        stop_times=[
            ("coach", 1, "start", "08:00:00"), ("coach", 2, "NA", "08:20:00"),
            ("coach", 3, "NULL", "08:25:00"), ("coach", 4, "end", "09:00:00"),
            ("rail-1", 1, "start", "07:00:00"), ("rail-1", 2, "end", "08:00:00"),
            ("rail-2", 1, "start", "09:00:00"), ("rail-2", 2, "end", "10:00:00"),
        ],
        frequencies=[("coach", "08:00:00", "08:30:00", 600)], weekday_only=False,
    )
    regional = write_feed(
        tmp_path / "81026.zip",
        routes=[("214", 3, "214", "A1"), ("weekend", 3, "W", "A1"), ("train", 2, "T", "A1")],
        trips=[
            ("copy", "214", ""), ("extra", "214", ""),
            ("mixed-only", "weekend", ""), ("local-train", "train", ""),
        ],
        stops={
            **termini,
            "1204156": (44.39419008, 2.77621859),
            "1201913": (44.38323543, 2.8203179),
            "weekend": (44.394930, 2.781280),
        },
        stop_times=[
            ("copy", 1, "start", "08:00:00"), ("copy", 2, "1204156", "08:20:00"),
            ("copy", 3, "1201913", "08:25:00"), ("copy", 4, "end", "09:00:00"),
            ("extra", 1, "start", "10:00:00"), ("extra", 2, "end", "11:00:00"),
            ("mixed-only", 1, "weekend", "11:00:00"), ("mixed-only", 2, "end", "12:00:00"),
            ("local-train", 1, "start", "12:00:00"), ("local-train", 2, "end", "13:00:00"),
        ],
        weekend_trips={"mixed-only"},
    )
    selection = FeedSelection((regional, coach), weekday=NATIONAL["weekday"])
    areas = pd.DataFrame({
        "iris_code": ["120260000", "121200000"],
        "lat": [44.394930, 44.379761], "lon": [2.781280, 2.823497],
    })
    scan_network = nw.scan_network
    modes: list[str] = []

    def scan_with_different_weekdays(
        zips: tuple[Path, ...], dates: Mapping[str, str | None], cache_dir: Path | None,
        *, workers: int, mode: str, repaired_feeds: frozenset[str],
    ) -> dict:
        modes.append(mode)
        scans = scan_network(
            zips, dates, cache_dir, workers=workers, mode=mode, repaired_feeds=repaired_feeds,
        )
        if mode == "all":
            if missing_mixed_trip == "entire-scan":
                return {}
            for record in scans.values():
                trips = record["trips"]
                # The mixed scan alone marks the weekend trip as a weekday trip.
                trips.loc[trips["trip_id"].eq("mixed-only"), "weekday"] = True
                record["trips"] = trips.loc[trips["trip_id"].ne(missing_mixed_trip)]
        return scans

    monkeypatch.setattr(nw, "scan_network", scan_with_different_weekdays)
    supply_trip_flags = pr.supply_trip_flags

    def mixed_harvest_weekday(
        feed: zipfile.ZipFile, trips: pd.DataFrame, overrides: Mapping[str, str],
        dates: Mapping[str, str | None] | None,
    ) -> pd.DataFrame:
        flags = supply_trip_flags(feed, trips, overrides, dates)
        if trips["route_id"].eq("train").any():
            flags.loc["mixed-only", "weekday"] = True
        return flags

    monkeypatch.setattr(pr, "supply_trip_flags", mixed_harvest_weekday)

    bus_stops, bus_service, _ = pr.merge_nap_feeds(tmp_path, mode="bus", selection=selection)
    # The all-mode harvest must reuse its bus scan even without precomputed bus stops.
    modes.clear()
    all_stops, all_service, all_metadata = pr.merge_nap_feeds(
        tmp_path, mode="all", selection=selection,
    )
    assert sorted(modes) == ["all", "bus"]
    bus = pr.attach_service_flags(areas, bus_service, bus_stops)
    all_modes = pr.attach_service_flags(areas, all_service, all_stops)
    pd.testing.assert_series_equal(bus.weekday_trips, all_modes.weekday_trips)
    assert all_modes.weekday_trips.tolist() == [3, 3]
    assert all_modes.sunday_trips.tolist() == bus.sunday_trips.tolist() == [4, 3]
    assert {"83582:NA", "83582:NULL"} <= set(all_stops["stop_id"])
    assert not {"81026:1204156", "81026:1201913"} & set(all_stops["stop_id"])
    pr.verify_weekday_bus_subset({"bus": bus, "all": all_modes})

    geo = nw.FrGeography.from_tables(gpd.GeoDataFrame(
        {"iris_code": ["120260000"], "com": ["12026"], "region": ["occitanie"]},
        geometry=[box(2.5, 44.3, 3.0, 44.5)], crs=4326,
    ))
    expected = {"83582:P129": 3, "81026:214": 1}
    bus_tables = nw.build_network(tmp_path, mode="bus", selection=selection, geo=geo)
    bus_frequency = bus_tables.route_trip_frequency.set_index("route_id")
    assert bus_frequency["n_trips_per_day"].to_dict() == expected
    modes.clear()
    all_tables = nw.build_network(tmp_path, mode="all", selection=selection, geo=geo)
    assert sorted(modes) == ["all", "bus"]
    bus_routes = all_tables.route_geometries.query("route_type == 3").set_index("route_id")
    weekday_counts = bus_routes["n_trips_per_day"]
    assert weekday_counts[weekday_counts.gt(0)].to_dict() == expected
    all_frequency = all_tables.route_trip_frequency.set_index("route_id")
    pd.testing.assert_frame_equal(bus_frequency, all_frequency.loc[bus_frequency.index])
    all_routes = all_frequency["n_trips_per_day"]
    assert bus_routes.loc["83582:P129", "n_active_trips"] == 1
    assert "81026:weekend" not in all_routes
    if missing_mixed_trip != "entire-scan":
        assert all_routes["83582:rail"] == 2 and all_routes["81026:train"] == 1
        assert bus_routes.loc["81026:weekend", "n_trips_sunday"] == 1
        assert bus_routes.loc["81026:weekend", "n_trips_saturday"] == 1

    report = all_metadata["dedup"]["weekday"]
    assert report["trips_before"] == (5 if missing_mixed_trip == "entire-scan" else 8)
    assert report["trips_after"] == report["trips_before"] - 1
    assert report["duplicate_trips_removed"] == 1
    assert all_tables.extras["dedup"]["weekday"] == report


def test_empty_scans_return_empty_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aequitas.france.feed_selection import FeedSelection

    modes: list[str] = []

    def scan_empty(*args: object, mode: str, **kwargs: object) -> dict:
        modes.append(mode)
        return {"empty": {"status": "ok", "trips": pd.DataFrame()}}

    monkeypatch.setattr(nw, "scan_network", scan_empty)
    selection = FeedSelection((tmp_path / "empty.zip",), weekday=NATIONAL["weekday"])
    assert pr.feed_duplicates(tmp_path, mode="all", selection=selection) == ({}, {})
    assert nw.build_network(tmp_path, mode="all", selection=selection).route_trip_frequency.empty
    assert modes.count("all") == modes.count("bus") == 2


def test_all_mode_stop_fold_preserves_bus_catchment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aequitas.france.feed_selection import FeedSelection

    for feed, route_type, lat in (("a-rail", 2, 48.003602), ("b-bus", 3, 48.003598)):
        write_feed(
            tmp_path / f"{feed}.zip", routes=[("R", route_type, "R", "A1")],
            trips=[("t", "R", "")], stops={"A": (lat, 2.0), "B": (48.02, 2.0)},
            stop_times=[("t", 1, "A", "08:00:00"), ("t", 2, "B", "08:10:00")],
            named_stops=True,
        )
    selection = FeedSelection(tuple(sorted(tmp_path.glob("*.zip"))), weekday=NATIONAL["weekday"])
    monkeypatch.setattr(
        pr, "_l93_xy", lambda lat, lon: np.column_stack((lon, (lat - 48) * 400 / 0.0036)),
    )
    areas = pd.DataFrame({"iris_code": ["inside"], "lat": [48.0], "lon": [2.0]})
    stops, service, _ = pr.merge_nap_feeds(tmp_path, mode="all", selection=selection)
    assert stops["stop_id"].tolist() == ["b-bus:A", "b-bus:B"]
    assert pr.join_iris_stops(areas, stops)["stop_count"].tolist() == [1]
    assert pr.attach_service_flags(areas, service, stops)["weekday_trips"].tolist() == [2]


def test_all_mode_bus_priority_uses_bus_reference_weekend(tmp_path: Path) -> None:
    from aequitas.france.feed_selection import FeedSelection

    dates = {"WD": ["20261202"], "WE": ["20261205", "20261212"]}
    a = _mini_feed(
        tmp_path / "a.zip", dates={**dates, "busy": ["20261205"]}, routes={"bus": "3"},
        trips=[("shared", "bus", "WD"), ("weekend", "bus", "WE")]
        + [(f"extra-{i}", "bus", "busy") for i in range(2)],
    )
    b = _mini_feed(
        tmp_path / "b.zip", dates={**dates, "rail": ["20261212"]},
        routes={"bus": "3", "train": "2"},
        trips=[("shared", "bus", "WD"), ("weekend", "bus", "WE")]
        + [(f"train-{i}", "train", "rail") for i in range(4)],
    )
    selection = FeedSelection((a, b), weekday=NATIONAL["weekday"])
    for mode, saturday in (("bus", "2026-12-05"), ("all", "2026-12-12")):
        network = nw.build_network(tmp_path, mode=mode, selection=selection)
        assert network.extras[pr.NATIONAL_REFERENCE_DATES]["saturday"] == saturday
        routes = network.route_geometries.set_index("route_id")
        assert routes.loc["b:bus", "n_trips_per_day"] == 1
        assert routes.reindex(["a:bus"])["n_trips_per_day"].fillna(0).iloc[0] == 0


def test_topology_stats_retain_full_precision() -> None:
    routes = pd.DataFrame({
        "cross_aom": [True, False, False],
        "length_km": [1.012345, 2.123456, 3.234567],
        "primary_region": ["Île-de-France"] * 3,
    })
    stats = nw.topology_stats(routes)
    assert stats["pct_cross_aom"] == pytest.approx(100 / 3)
    assert stats["mean_length"] == pytest.approx(2.123456)
    assert stats["median_length"] == pytest.approx(2.123456)


def test_france_correlation_strength_uses_rounded_r() -> None:
    import math
    from aequitas.france.demographics import _correlation

    target_r = 0.29996
    a = np.array([-1.0, 0.0, 1.0, 0.0])
    b = np.array([0.0, -1.0, 0.0, 1.0])
    y = target_r * a + math.sqrt(1.0 - target_r * target_r) * b
    frame = pd.DataFrame({"iris_code": ["I1", "I2", "I3", "I4"], "x": a, "y": y})
    res = _correlation(frame, "iris_code", "x", "y", "X", "Y", "Title")
    assert res["stats"]["r"] == pytest.approx(target_r, abs=1e-12)
    assert res["stats"]["strength"] == "weak"


def test_france_section_strength_matches_three_decimal_narrative() -> None:
    from aequitas.france.sections import _correlation_sections

    target_r = 0.2996
    a = np.array([-1.0, 0.0, 1.0, 0.0])
    b = np.array([0.0, -1.0, 0.0, 1.0])
    frame = pd.DataFrame({
        "iris_code": ["I1", "I2", "I3", "I4"],
        "fedi_score": a,
        "stops_per_1k": 2 + target_r * a + np.sqrt(1 - target_r**2) * b,
    })
    section = _correlation_sections(frame, "all", "all", {})["d1_coverage_deprivation"]
    assert section["stats"]["r"] == pytest.approx(target_r)
    assert section["stats"]["strength"] == "weak"
    assert "r = 0.300" in section["narrative"]


def test_on_demand_trip_follows_the_nl_u_flex_rule() -> None:
    from aequitas.france import network as nw

    frame = pd.DataFrame({
        "trip_id": [
            "book", "book", "phone", "phone", "mixed", "mixed", "plain", "plain", "ask", "ask",
        ],
        "pickup_booking_rule_id": ["r1", "", "", "", "", "", "", "", "", ""],
        "pickup_type": ["", "", "2", "2", "2", "0", "0", "0", "3", "3"],
        "drop_off_type": ["", "", "2", "2", "0", "0", "0", "0", "3", "3"],
    })

    flagged = nw._on_demand_trips([nw._on_demand_partials(frame)])

    # A booking rule or all-phone rows mark a trip; one phone stop or ask-the-driver does not.
    assert flagged == {"book", "phone"}


def test_on_demand_routes_are_listed_per_scope_with_weekday_trips_only() -> None:
    from aequitas.france import network as nw

    rg = pd.DataFrame({
        "route_id": ["82093:1007", "82093:1006", "1:A", "82093:1104"],
        "route_short_name": ["TAD07", "TAD06", "A", "S"],
        "primary_region": ["Nouvelle-Aquitaine", "Bretagne", "Nouvelle-Aquitaine", None],
        "n_trips_per_day": [1450, 1166, 40, 3],
        "on_demand": [True, True, False, True],
    })
    rur = pd.DataFrame({
        "route_id": ["82093:1007", "82093:1006"], "urban_rural_classification": ["urban", "rural"],
    })

    national = nw._on_demand_records(rg, rur, "all", "France", "all")
    regional = nw._on_demand_records(rg, rur, "nouvelle-aquitaine", "Nouvelle-Aquitaine", "all")
    rural = nw._on_demand_records(rg, rur, "all", "France", "rural")

    assert [r["route_id"] for r in national] == ["82093:1006", "82093:1007"]
    assert national[0] == {
        "route_id": "82093:1006", "route_short_name": "TAD06", "reason": nw.ON_DEMAND_CODE,
    }
    assert [r["route_id"] for r in regional] == ["82093:1007"]
    assert [r["route_id"] for r in rural] == ["82093:1006"]


def test_scope_with_only_on_demand_routes_keeps_the_list() -> None:
    from aequitas.france import network as nw

    listed = [
        {"route_id": "82093:1007", "route_short_name": "TAD07", "reason": "on_demand_service"},
    ]

    assert nw.with_on_demand_routes({}, listed) == {
        "insufficient_data": True, "on_demand_routes": listed,
    }
    assert nw.with_on_demand_routes({}, []) == {"insufficient_data": True, "on_demand_routes": []}
    assert nw.with_on_demand_routes({"n_routes": 2}, [])["on_demand_routes"] == []


def test_route_with_deduplicated_scheduled_trips_is_not_on_demand(tmp_path: Path) -> None:
    """FR-10t: a scheduled trip removed as a cross-feed copy still keeps its route ranked."""
    import zipfile

    def feed(name: str) -> Path:
        path = write_feed(
            tmp_path / f"{name}.zip",
            routes=[("R1", 3, "1", "A1")],
            trips=[("o", "R1", ""), ("p", "R1", "")],
            stop_times=[
                ("o", 1, "S1", "08:00:00"), ("o", 2, "S2", "08:10:00"),
                ("p", 1, "S1", "1" + name[0] + ":00:00"), ("p", 2, "S2", "1" + name[0] + ":10:00"),
            ],
        )
        with zipfile.ZipFile(path) as z:
            files = {n: z.read(n).decode() for n in z.namelist()}
        rows = files["stop_times.txt"].splitlines()
        files["stop_times.txt"] = "\n".join(
            [rows[0] + ",pickup_type,drop_off_type"]
            + [row + (",2,2" if row.startswith("p,") else ",0,0") for row in rows[1:]]
        ) + "\n"
        with zipfile.ZipFile(path, "w") as z:
            for n, text in files.items():
                z.writestr(n, text)
        return path

    tables = nw.build_route_tables(
        {"100": scan(feed("100")), "200": scan(feed("200"))}, geography(), mode="bus",
    )
    rg = tables.route_geometries.set_index("route_id")

    assert sorted(rg["n_trips_per_day"]) == [1, 2]  # the copy of "o" counts once
    assert not rg["on_demand"].any()
    assert tables.route_trip_frequency["route_id"].nunique() == 2
