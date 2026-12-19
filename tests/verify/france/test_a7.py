"""France A7 raw GTFS retention and independent pricing."""

from datetime import date
from math import radians
from pathlib import Path
from zipfile import ZipFile

import duckdb
import numpy as np
import pandas as pd
import pytest
from pyproj import Transformer

from aequitas.verify.compare import SectionObservation, compare_section
from aequitas.verify.france import a7, a7_geometry, null_reasons, policy
from aequitas.verify.france.a7_geometry import PROJECT, Shape, _legs, trace_km
from aequitas.verify.france.area import _gtfs
from aequitas.verify.second import SecondEvidence


def _feeds(folder: Path) -> None:
    folder.mkdir(parents=True)
    routes = "route_id,route_type,agency_id,route_short_name,route_desc\n"
    stops = "stop_id,stop_lat,stop_lon\na,48.000,2\nb,48.001,2\nc,48.006,2\nd,48.014,2\n"
    calls = (
        "trip_id,stop_id,stop_sequence,arrival_time,departure_time,pickup_type,shape_dist_traveled\n"
        "way,a,1,08:00:00,08:00:00,0,0\nway,b,2,08:01:00,08:01:00,1,1\n"
        "way,c,3,08:02:00,08:02:00,0,6\nway,d,4,08:04:00,08:04:00,0,14\n"
    )
    calendar = "service_id,date,exception_type\nw,20261208,1\n"
    with ZipFile(folder / "84101.zip", "w") as feed:
        feed.writestr(
            "routes.txt",
            routes + "FR_NAOLIB:Line:4,3,FR_NAOLIB:Operator:1,4,\n"
            "ordinary,3,FR_NAOLIB:Operator:1,10,\n",
        )
        feed.writestr("stops.txt", stops + "missing,,\n")
        feed.writestr(
            "trips.txt",
            "trip_id,route_id,service_id,shape_id\nway,FR_NAOLIB:Line:4,w,s\nmissing,ordinary,w,\n",
        )
        feed.writestr(
            "stop_times.txt",
            calls + "missing,a,1,09:00:00,09:00:00,0,\nmissing,missing,2,09:02:00,09:02:00,0,\n",
        )
        feed.writestr(
            "frequencies.txt",
            "trip_id,start_time,end_time,headway_secs\nway,08:00:00,08:20:00,600\n",
        )
        feed.writestr(
            "shapes.txt",
            "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon,"
            "shape_dist_traveled\ns,1,48.000,2,0\ns,2,48.014,2,14\n",
        )
        feed.writestr("calendar_dates.txt", calendar)
    with ZipFile(folder / "copy.zip", "w") as feed:
        # Three trips make this publisher follow the two-trip feed in the ownership order.
        feed.writestr("routes.txt", routes + "other,3,,,BHNS\n")
        feed.writestr(
            "trips.txt", "trip_id,route_id,service_id\nway,other,w\nx,other,w\ny,other,w\n"
        )
        feed.writestr("stops.txt", stops)
        feed.writestr(
            "stop_times.txt", calls + "x,a,1,10:00:00,10:00:00,0,\ny,a,1,11:00:00,11:00:00,0,\n"
        )
        feed.writestr("calendar_dates.txt", calendar)


def test_a7_allocates_and_prices_raw_tcsp_and_retains_missing_distance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(a7, "TRIP_BATCH_CALLS", 2)
    raw = tmp_path / "data/raw/france"
    _feeds(raw / "nap_gtfs")
    p = policy._parameters(policy.PARAMETERS)
    path = tmp_path / "warehouse.duckdb"
    duckdb.connect(str(path)).close()
    with duckdb.connect(str(path), read_only=True, config={"threads": 2}) as db:
        evidence = SecondEvidence()
        _gtfs(db, tmp_path, raw, evidence)
        assert not any("(stop times)" in note for note in evidence.notes), evidence.notes
        assert db.sql("""
            SELECT mode, feed, route_id, weekday_runs FROM a7_patterns ORDER BY mode, route_id
        """).fetchall() == [
            ("all", "84101.zip", "FR_NAOLIB:Line:4", 2),
            ("all", "84101.zip", "ordinary", 1),
            ("bus", "84101.zip", "FR_NAOLIB:Line:4", 2),
            ("bus", "84101.zip", "ordinary", 1),
        ]
        db.execute("CREATE TEMP TABLE origin (iris_code VARCHAR, x DOUBLE, y DOUBLE)")
        for iris, lat in (("a", 48.000), ("c", 48.006), ("d", 48.014)):
            db.execute("INSERT INTO origin VALUES (?, ?, ?)", [iris, *PROJECT.transform(2, lat)])
        db.execute("""
            CREATE TEMP TABLE area_origin_cells AS
            SELECT *, floor(x / 400)::INTEGER + dx AS col, floor(y / 400)::INTEGER + dy AS row
            FROM origin, range(-1, 2) u(dx), range(-1, 2) v(dy)
        """)
        scoped = pd.DataFrame(
            {
                "iris_code": ["a", "c", "d"],
                "mode": "bus",
                "region": "bretagne",
                "population": [7, 6, 2],
                "trips_per_capita": 0.0,
            }
        )
        with a7.pattern_source(db):
            result = policy._a7(scoped, 1.0, p)
            full = policy._a7(scoped.iloc[[1]], 1.0, p)
            unclassified = policy._a7(
                scoped.iloc[[1]], 1.0, {**p, "opex_network_classification": {}}
            )
            unlisted = policy._a7(
                scoped.iloc[[1]],
                1.0,
                {**p, "opex_network_classification": {}, "bhns_census": {"routes": {}}},
            )
            satisfied = policy._a7(scoped.assign(trips_per_capita=1.0), 1.0, p)
        assert db.sql("""
            SELECT iris_code, boardable_stops
            FROM a7_pattern_calls JOIN a7_pattern_km USING (mode, pattern)
            WHERE mode = 'bus' AND route_id = 'FR_NAOLIB:Line:4'
            ORDER BY iris_code
        """).fetchall() == [("a", 1), ("c", 1)]
        km = 6 * 6371 * radians(0.014)
        cpi = p["indices"][2022] / p["indices"][2015]
        assert result["covered_additional_vehicle_km"] == pytest.approx(km)
        assert result["costs_by_mode"]["bhns"]["covered_vehicle_km"] == pytest.approx(km)
        assert result["costs_by_mode"]["bhns"]["covered_opex_low_eur"] == pytest.approx(
            km * 4.5 * cpi
        )
        missing = result["costs_by_mode"]["bus"]
        assert missing["traced_vehicle_km"] is None and missing["covered_opex_low_eur"] is None
        assert "GTFS route length" in missing["unavailable"]["traced_vehicle_km"]
        # Without the reviewed Naolib list, the Cerema census still makes Busway 4 a BHNS.
        assert "unclassified bus" not in unclassified["costs_by_mode"]
        assert unclassified["costs_by_mode"]["bhns"]["covered_vehicle_km"] == pytest.approx(km)
        # Outside the reviewed list and the census, a bus has no Cerema rate: null with reason.
        bus = unlisted["costs_by_mode"]["unclassified bus"]
        assert bus["traced_vehicle_km"] == pytest.approx(km)
        assert bus["covered_vehicle_km"] is None and bus["covered_opex_low_eur"] is None
        rate_reason = (
            "No Cerema operating-cost rate for unclassified bus (france.yaml:177,227)."
        )
        assert bus["unavailable"]["covered_opex_low_eur"] == rate_reason
        assert unlisted["covered_opex_low_eur"] is None
        assert rate_reason in unlisted["unavailable"]["covered_opex_low_eur"]
        assert result["covered_opex_low_eur"] == pytest.approx(km * 4.5 * cpi)
        assert result["covered_opex_high_eur"] == pytest.approx(km * 6 * cpi)
        assert result["additional_vehicle_km"] is None and result["opex_low_eur"] is None
        reason = result["unavailable"]["opex_low_eur"]
        assert "1 required patterns lack complete shape or stop-sequence km" in reason
        assert "1 IRIS with positive gaps have no boardable onward" in reason
        assert full["opex_low_eur"] == pytest.approx(km * 4.5 * cpi)
        assert satisfied["additional_vehicle_km"] == satisfied["covered_additional_vehicle_km"] == 0
        assert db.sql("""
            SELECT untraced_runs FROM a7_pattern_km WHERE mode = 'bus' AND route_id = 'ordinary'
        """).fetchone() == (1,)
        assert not result["unverified"]
        metric = next(
            m
            for m in policy.SECTION_METRICS
            if m.section_id == policy.A7 and m.json_path == "$.covered_opex_low_eur"
        )
        expected = SectionObservation(result["covered_opex_low_eur"])
        assert compare_section("a", metric, expected, expected).status == "PASS"
        close = SectionObservation(expected.value + metric.tolerance / 2)
        different = SectionObservation(expected.value + metric.tolerance * 2)
        assert compare_section("a", metric, close, expected).status == "PASS"
        assert compare_section("a", metric, different, expected).status == "FAIL"
        warehouse_null = SectionObservation(None, reason="No covered cost in stored screen.")
        assert compare_section("a", metric, warehouse_null, expected).status == "FAIL"


def test_shape_trims_projects_reverse_and_checks_scheduled_speed() -> None:
    shape = Shape.from_rows([48.0, 48.01, 48.02], [2.0] * 3, [1, 2, 3], [0, 1, 2])
    assert shape is not None
    calls = np.array([[48.017, 2.0], [48.003, 2.0]])
    direct = _legs(calls)
    trace = shape.trace(calls, np.array([np.nan, np.nan]), direct)
    assert trace is not None
    assert trace_km(trace, np.array([0, 180]), np.array([0, 180]), direct, 3) == pytest.approx(
        direct.sum(), abs=0.0001
    )
    assert trace_km(trace, np.array([0, 10]), np.array([0, 10]), direct, 3) is None
    assert shape.trace(calls, np.array([1.7, 1.7]), direct) is None


@pytest.mark.parametrize(
    ("legs", "arrivals", "departures", "expected"),
    [
        pytest.param([2.4], [0, 0], [0, 0], 2.4, id="zero-gap-kept"),
        pytest.param([2.6], [0, 0], [0, 0], None, id="zero-gap-rejected"),
        pytest.param([2.5], [0, 0], [0, 0], 2.5, id="at-ceiling-kept"),
        pytest.param([2.4], [0, 0], [1, 1], 2.4, id="negative-gap"),
        pytest.param([4.0], [0, 60], [0, 60], 4.0, id="minute-aligned"),
        pytest.param([4.0], [1, 61], [1, 61], None, id="delta-alone-not-minute-aligned"),
        pytest.param([4.0], [0, np.nan], [0, np.nan], 4.0, id="missing-arrival"),
        pytest.param([2.2] * 5, [0] * 6, [0] * 6, None, id="far-zero-gap"),
        pytest.param([2.0] * 5, [0] * 6, [0] * 6, 10.0, id="exactly-ten-km"),
        pytest.param(
            [3.0] * 4, [0, 60, 120, 180, 240], [0, 60, 120, 180, 240], 12.0,
            id="far-minute-aligned",
        ),
        pytest.param(
            [1.0] + [2.2] * 5, [0, 600, 600, 600, 600, 600, 600],
            [0, 600, 600, 600, 600, 600, 600], None, id="fast-subspan",
        ),
        pytest.param(
            [2.2] * 5, [0, 0, 0, 0, 0, np.nan], [0] * 6, 11.0, id="far-missing-arrival",
        ),
    ],
)
def test_shape_speed_uses_scheduled_leg_and_span_endpoints(
    legs: list[float], arrivals: list[float], departures: list[float], expected: float | None
) -> None:
    direct = np.asarray(legs)
    trace = (direct, np.zeros(len(legs), dtype=bool), False, False)
    km = trace_km(trace, np.asarray(arrivals), np.asarray(departures), direct, 3)
    assert km == (None if expected is None else pytest.approx(expected))


def test_shape_uses_latest_predecessor_for_last_bit_tie(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(a7_geometry, "PROJECT", Transformer.from_crs(2154, 2154, always_xy=True))
    # The second pass is one representable step farther from the first stop.
    farther = np.nextafter(1.0, np.inf)
    points = np.array([
        [-200, 1], [200, 1], [200, 200], [-200, 200],
        [-200, farther], [200, farther], [200, -200],
    ])
    km = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1) / 1000)]
    shape = Shape(points, km, np.full(len(points), np.nan), km)
    calls = np.array([[0.0, 0.0], [-180.0, 200.0]])
    direct = np.linalg.norm(np.diff(calls, axis=0), axis=1) / 1000

    trace = shape.trace(calls, np.full(len(calls), np.nan), direct)

    assert trace is not None
    assert trace_km(trace, np.array([0, 60]), np.array([0, 60]), direct, 3) == pytest.approx(0.381)


def test_shape_detour_needs_consistent_anchors_and_a_scheduled_interval() -> None:
    points = np.array(
        [
            [48.0000, 2.000],
            [48.0000, 2.004],
            [48.0040, 2.004],
            [48.0040, 2.000],
            [48.0016, 2.000],
        ]
    )
    shape = Shape.from_rows(points[:, 0], points[:, 1], list(range(5)), list(range(5)))
    assert shape is not None
    calls = points[[0, -1]]
    direct = _legs(calls)
    trace = shape.trace(calls, np.array([0.0, 4.0]), direct)
    assert trace is not None
    assert trace_km(trace, np.array([0, 300]), np.array([0, 300]), direct, 3) == pytest.approx(
        _legs(points).sum()
    )
    assert trace_km(trace, np.array([0, np.nan]), np.array([0, np.nan]), direct, 3) is None
    calls[-1, 0] = 48.0011
    direct = _legs(calls)
    trace = shape.trace(calls, np.array([0.0, 4.0]), direct)
    assert trace is not None
    assert trace_km(trace, np.array([0, 300]), np.array([0, 300]), direct, 3) is None


def test_census_proves_bhns_but_not_standard_bus_or_network_type() -> None:
    # The census match is incomplete (bhns_unmatched.csv), so a bus outside it is
    # not proven standard; and no cited source decides an unlisted operator's network.
    p = {"opex_network_classification": {}, "bhns_census": {"routes": {"81678": ["line:172"]}}}
    assert a7._cost_class("81678.zip", "line:172", 3, "tisseo", "L8", None, p) == (
        "bhns", "with_tcsp"
    )
    assert a7._cost_class("81678.zip", "line:1", 3, "tisseo", "1", None, p) == (
        "unclassified bus", "unknown"
    )
    assert a7._cost_class("81678.zip", "x", 3, "rural", "9", "Bus standard", p) == (
        "bus", "unknown"
    )


# --------------------------------------------------------------------------- UTPF raw GTFS km

YEAR_2023 = (date(2023, 1, 1), date(2023, 12, 31))
CALENDAR = "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date"
TIMES = "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
TWO_TRIPS = (
    TIMES + "T1,08:00:00,08:00:00,S1,1\nT1,08:15:00,08:15:00,S2,2\n"
    "T2,08:00:00,08:00:00,S1,1\nT2,08:15:00,08:15:00,S2,2\n"
)


def _bus_feed(path: Path, **members: str) -> Path:
    """One bus route, one two-stop trip, every Monday of 2023. ``members`` replace files;
    an empty string drops the file."""
    files = {
        "routes.txt": "route_id,route_type\nR1,3\n",
        "stops.txt": "stop_id,stop_lat,stop_lon\nS1,49.0,2.0\nS2,49.0,2.1\n",
        "trips.txt": "route_id,service_id,trip_id\nR1,MON,T1\n",
        "stop_times.txt": TIMES + "T1,08:00:00,08:00:00,S1,1\nT1,08:15:00,08:15:00,S2,2\n",
        "calendar.txt": CALENDAR + "\nMON,1,0,0,0,0,0,0,20230101,20231231\n",
    } | members
    with ZipFile(path, "w") as z:
        for name, text in files.items():
            if text:
                z.writestr(name, text)
    return path


def test_baseline_bus_feed_is_traced(tmp_path: Path) -> None:
    km, reason = a7.annual_scheduled_bus_km([_bus_feed(tmp_path / "f.zip")], YEAR_2023)
    assert reason is None and km is not None and km > 0


@pytest.mark.parametrize(
    ("calendar", "trips"),
    [
        pytest.param(
            # Main timetable ends in June; a school bus line is declared for all of 2023.
            "MON,1,0,0,0,0,0,0,20230101,20230630\nSCH,0,0,1,0,0,0,0,20230101,20231231\n",
            "route_id,service_id,trip_id\nR1,MON,T1\nR1,SCH,T2\n",
            id="one-service-ends-early",
        ),
        pytest.param(
            # A service with no active weekday and no added date covers nothing.
            "MON,1,0,0,0,0,0,0,20230101,20230630\nIDLE,0,0,0,0,0,0,0,20230101,20231231\n",
            "route_id,service_id,trip_id\nR1,MON,T1\nR1,IDLE,T2\n",
            id="no-weekday-service-covers-nothing",
        ),
        pytest.param(
            # Same, as a second calendar row of the one service.
            "MON,1,0,0,0,0,0,0,20230101,20230630\nMON,0,0,0,0,0,0,0,20230701,20231231\n",
            "route_id,service_id,trip_id\nR1,MON,T1\n",
            id="no-weekday-row-covers-nothing",
        ),
    ],
)
def test_coverage_is_judged_per_bus_service(tmp_path: Path, calendar: str, trips: str) -> None:
    feed = _bus_feed(
        tmp_path / "f.zip",
        **{"calendar.txt": CALENDAR + "\n" + calendar, "trips.txt": trips,
           "stop_times.txt": TWO_TRIPS},
    )
    assert a7.annual_scheduled_bus_km([feed], YEAR_2023) == (
        None, null_reasons.UTPF_GTFS_WINDOW
    )


def test_service_covered_by_added_dates_counts(tmp_path: Path) -> None:
    feed = _bus_feed(
        tmp_path / "f.zip",
        **{
            "calendar.txt": "",
            "calendar_dates.txt": "service_id,date,exception_type\n"
            "MON,20230101,1\nMON,20230601,1\nMON,20231231,1\n",
        },
    )
    km, reason = a7.annual_scheduled_bus_km([feed], YEAR_2023)
    assert reason is None and km is not None and km > 0


@pytest.mark.parametrize("member", ["routes.txt", "trips.txt"])
def test_feed_without_routes_or_trips_is_null_not_dropped(tmp_path: Path, member: str) -> None:
    good = _bus_feed(tmp_path / "good.zip")
    broken = _bus_feed(tmp_path / "broken.zip", **{member: ""})
    assert a7.annual_scheduled_bus_km([good, broken], YEAR_2023) == (
        None, null_reasons.UTPF_GTFS_UNTRACED
    )


@pytest.mark.parametrize(
    "members",
    [
        pytest.param(
            {"stops.txt": "stop_id,stop_lat,stop_lon\nS1,49.0,2.0\nS2,,2.1\n"},
            id="blank-stop-lat",
        ),
        pytest.param(
            {
                "trips.txt": "route_id,service_id,trip_id,shape_id\nR1,MON,T1,SH\n",
                "shapes.txt": "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon\n"
                "SH,1,49.0,2.0\nSH,2,,2.1\n",
            },
            id="blank-shape-lat",
        ),
        pytest.param(
            {"frequencies.txt": "trip_id,start_time,end_time,headway_secs\nT1,,09:00:00,600\n"},
            id="blank-start-time",
        ),
        pytest.param(
            {
                "frequencies.txt": "trip_id,start_time,end_time,headway_secs\n"
                "T1,09:00:00,08:00:00,600\n"
            },
            id="reversed-frequency-window",
        ),
    ],
)
def test_blank_or_reversed_gtfs_values_are_null_not_crash(
    tmp_path: Path, members: dict[str, str]
) -> None:
    feed = _bus_feed(tmp_path / "f.zip", **members)
    assert a7.annual_scheduled_bus_km([feed], YEAR_2023) == (
        None, null_reasons.UTPF_GTFS_UNTRACED
    )


SHAPE_FILE = (
    "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon\nSH,1,49.0,2.0\nSH,2,49.0,2.1\n"
)
SHAPED_HEAD = "route_id,service_id,trip_id,shape_id\n"


def test_trip_without_stop_times_is_not_a_run(tmp_path: Path) -> None:
    # T2 has a valid shape but no stop_times row: no run, no km.
    alone = _bus_feed(
        tmp_path / "alone.zip",
        **{"trips.txt": SHAPED_HEAD + "R1,MON,T1,SH\n", "shapes.txt": SHAPE_FILE},
    )
    both = _bus_feed(
        tmp_path / "both.zip",
        **{"trips.txt": SHAPED_HEAD + "R1,MON,T1,SH\nR1,MON,T2,SH\n", "shapes.txt": SHAPE_FILE},
    )
    km_alone, reason_alone = a7.annual_scheduled_bus_km([alone], YEAR_2023)
    assert reason_alone is None and km_alone is not None and km_alone > 0
    assert a7.annual_scheduled_bus_km([both], YEAR_2023) == (km_alone, None)


def test_trip_without_stop_times_or_shape_does_not_null_the_feed(tmp_path: Path) -> None:
    feed = _bus_feed(
        tmp_path / "f.zip",
        **{"trips.txt": "route_id,service_id,trip_id\nR1,MON,T1\nR1,MON,T2\n"},
    )
    km, reason = a7.annual_scheduled_bus_km([feed], YEAR_2023)
    assert reason is None and km is not None and km > 0


def test_feed_without_stop_times_file_is_untraced(tmp_path: Path) -> None:
    feed = _bus_feed(tmp_path / "f.zip", **{"stop_times.txt": ""})
    assert a7.annual_scheduled_bus_km([feed], YEAR_2023) == (
        None, null_reasons.UTPF_GTFS_UNTRACED
    )
