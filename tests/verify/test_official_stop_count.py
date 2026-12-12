"""France B national_stop_count: PAN export rows vs warehouse, per NAP resource."""

import json
import zipfile
from pathlib import Path

import duckdb
import pytest

from aequitas.verify.france.pan_stops import (
    StopExpectation,
    active_services,
    classify,
    feed_days,
    fingerprints,
    fold_keys,
    kept_trips,
    measure,
    measure_feed,
    read_export,
    read_feed,
    reference_day,
    selected_feeds,
)
from aequitas.verify.official_checks import Reference, _observations, check_official, references

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "data/raw/france/verify/pan_stops/SOURCE.json"
DAY = "20261202"  # a Wednesday, as in the FEED_100 calendar

EXPORT_HEADER = "resource_id,stop_id,stop_name,stop_lat,stop_lon,location_type\n"
EXPORT_ROWS = (
    "100,A,a,48.8,2.3,0\n"
    "100,B,b,48.8,2.3,\n"  # blank location_type is a boarding stop
    "100,C,c,48.8,2.3,0\n"
    "100,D,d,10.0,2.3,0\n"  # outside the bbox by the export's own coordinates
    "100,P,p,48.8,2.3,1\n"  # station, not a boarding stop
    "100, ,blank,48.8,2.3,0\n"  # whitespace stop_id is not a stop
    "200,X,x,48.8,2.3,0\n"
    "200,Y,y,48.8,2.3,0\n"
)


def _zip(path: Path, tables: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in tables.items():
            zf.writestr(name, body)
    return path


FEED_100 = {
    # D sits inside the bbox in stops.txt: the export's coordinates must win.
    "stops.txt": "stop_id,stop_lat,stop_lon,location_type\n"
    "A,48.8,2.3,0\nB,48.8,2.3,\nC,48.8,2.3,0\nD,48.8,2.3,0\nP,48.8,2.3,1\n",
    "routes.txt": "route_id,route_type\nBUS,3\nTRAM,0\nEXT,704\n",
    "trips.txt": "route_id,service_id,trip_id\n"
    "BUS,WED,T1\nBUS,SUN,T2\nTRAM,WED,T3\nEXT,ADDED,T4\nBUS,REMOVED,T5\n",
    "stop_times.txt": "trip_id,stop_id,stop_sequence\n"
    "T1,A,1\nT1,D,2\nT2,B,1\nT3,C,1\nT4,B,1\nT5,C,1\n",
    "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
    "start_date,end_date\n"
    "WED,0,0,1,0,0,0,0,20260101,20261231\n"
    "SUN,0,0,0,0,0,0,1,20260101,20261231\n"
    "REMOVED,0,0,1,0,0,0,0,20260101,20261231\n",
    "calendar_dates.txt": "service_id,date,exception_type\nADDED,20261202,1\nREMOVED,20261202,2\n",
}


@pytest.fixture
def export_csv(tmp_path: Path) -> Path:
    path = tmp_path / "export.csv"
    path.write_text(EXPORT_HEADER + EXPORT_ROWS, encoding="utf-8")
    return path


def test_read_export_keeps_boarding_ids_with_export_coordinates(export_csv: Path) -> None:
    export = read_export(export_csv)
    assert set(export) == {"100", "200"}
    assert set(export["100"]) == {"A", "B", "C", "D"}
    assert export["100"]["D"] == (10.0, 2.3)


def test_measure_feed_counts_export_ids_by_bus_service(export_csv: Path, tmp_path: Path) -> None:
    feed = _zip(tmp_path / "100.zip", FEED_100)
    with zipfile.ZipFile(feed) as zf:
        got = measure_feed(zf, read_export(export_csv)["100"], DAY)
    # export: A, B, C in the bbox (D is out by the export's lat). Any bus trip: A (T1),
    # B (T2, T4), C (T5; T3 is a tram). On 2026-12-02: T1 (A), T4 (B, added date);
    # T5 is removed that day and T2 runs on Sundays.
    assert got == StopExpectation(export=3, bus_any_service=3, reference_date=2)


def test_measure_feed_rejects_feed_whose_ids_differ_from_export(
    export_csv: Path, tmp_path: Path
) -> None:
    tables = dict(FEED_100, **{"stops.txt": "stop_id,stop_lat,stop_lon\nA,48.8,2.3\n"})
    with zipfile.ZipFile(_zip(tmp_path / "100.zip", tables)) as zf:
        assert measure_feed(zf, read_export(export_csv)["100"], DAY) is None


def test_measure_scopes_to_identical_feeds_with_reference_day_service(
    export_csv: Path, tmp_path: Path
) -> None:
    _zip(tmp_path / "100.zip", FEED_100)
    other = dict(FEED_100, **{"stops.txt": "stop_id,stop_lat,stop_lon\nX,48.8,2.3\n"})
    _zip(tmp_path / "200.zip", other)  # ID set differs from the export: out of scope
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"feeds": [
            {"resource_id": 100, "path": "100.zip"},
            {"resource_id": 200, "path": "200.zip"},
            {"resource_id": 300, "path": "missing.zip"},
        ]}),
        encoding="utf-8",
    )
    got = measure(export_csv, manifest, tmp_path, DAY)
    assert got.scope == {100: StopExpectation(export=3, bus_any_service=3, reference_date=2)}
    assert (got.export_resources, got.in_both, got.identical_id_sets) == (2, 2, 1)
    assert (got.reference_day, got.selected_feeds) == (DAY, 2)


@pytest.mark.parametrize(
    ("warehouse", "expected"),
    [
        (5, None),
        (0, "missing"),
        (3, "same date and de-duplication rule"),
        (7, "date rule differs"),
        (9, "not served by bus"),
        (11, "more IDs than the export"),
    ],
)
def test_classify_names_which_rule_differs(warehouse: int, expected: str | None) -> None:
    exp = StopExpectation(export=10, bus_any_service=8, reference_date=5)
    got = classify(42, exp, warehouse)
    if expected is None:
        assert got is None
    else:
        assert got is not None and got.startswith("42 ") and expected in got


def test_classify_names_owner_rule_before_deduplication() -> None:
    # 83789 case: 8 + 106 folded = 114, and 114 <= 8 + 133 would also match de-duplication.
    exp = StopExpectation(
        export=255, bus_any_service=250, reference_date=8, deduplicated=133, folded=106
    )
    got = classify(83789, exp, 114)
    assert got is not None and "stop owner rule differs" in got and "106" in got
    assert "de-duplication differs" not in got
    # A warehouse value that is not ref + folded keeps the de-duplication reading.
    other = classify(83789, exp, 120)
    assert other is not None and "de-duplication differs" in other


def _stop_ref(by_resource: dict[int, dict[str, int]], value: int) -> Reference:
    return Reference.model_validate({
        "metric": "national_stop_count",
        "value": value,
        "tolerance": 0,
        "source_url": "https://transport.data.gouv.fr/resources/81333",
        "publication": "PAN stop export",
        "year": 2026,
        "local_evidence": "fixture",
        "by_resource": by_resource,
    })


@pytest.fixture
def db() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE nap_stops_by_mode (stop_id VARCHAR, stop_lat DOUBLE, stop_lon DOUBLE,"
        " stop_name VARCHAR, mode VARCHAR)"
    )
    con.executemany(
        "INSERT INTO nap_stops_by_mode VALUES (?, ?, ?, '', ?)",
        [
            ("100:A", 48.8, 2.3, "bus"),
            ("100:B", 48.8, 2.3, "bus"),
            ("100:B", 48.8, 2.3, "bus"),  # duplicate row, one ID
            ("100:C", 48.8, 2.3, "all"),  # not bus
            ("100:Z", 10.0, 2.3, "bus"),  # outside the bbox: same rule as the export side
            ("200:FR:X:1", 48.8, 2.3, "bus"),  # feed stop_id containing colons
            ("300:A", 48.8, 2.3, "bus"),  # resource outside the scope
            ("1000:A", 48.8, 2.3, "bus"),  # prefix must match the whole resource id
        ],
    )
    return con


def test_counts_distinct_bus_ids_per_scoped_resource(db: duckdb.DuckDBPyConnection) -> None:
    ref = _stop_ref(
        {100: {"export": 2, "bus_any_service": 2, "reference_date": 2},
         200: {"export": 1, "bus_any_service": 1, "reference_date": 1}},
        3,
    )
    [(key, value, detail)] = _observations(db, "france", ref)
    assert (key, value, detail) == ("national_stop_count[2 resources]", 3, None)


def test_fail_names_each_resource_and_rule(
    db: duckdb.DuckDBPyConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = _stop_ref(
        {100: {"export": 4, "bus_any_service": 3, "reference_date": 1},
         200: {"export": 1, "bus_any_service": 1, "reference_date": 1},
         400: {"export": 5, "bus_any_service": 5, "reference_date": 5}},
        7,
    )
    monkeypatch.setattr("aequitas.verify.official_checks.references", lambda _c: [ref])
    [check], _ = check_official(db, "france")
    assert check.status == "FAIL" and check.actual == 3 and check.expected == 7
    assert check.detail is not None
    assert "100 " in check.detail and "date rule differs" in check.detail
    assert "400 " in check.detail and "missing" in check.detail
    assert "200 " not in check.detail


def test_value_must_equal_sum_of_reference_date_counts() -> None:
    with pytest.raises(ValueError, match="sum"):
        _stop_ref({100: {"export": 2, "bus_any_service": 2, "reference_date": 2}}, 3)


def test_france_requires_scoped_resources(db: duckdb.DuckDBPyConnection) -> None:
    ref = Reference.model_validate({
        "metric": "national_stop_count", "value": 1, "tolerance": 0,
        "source_url": "https://transport.data.gouv.fr/resources/81333",
        "publication": "x", "year": 2026, "local_evidence": "x",
    })
    with pytest.raises(ValueError, match="by_resource"):
        _observations(db, "france", ref)


def test_empty_resource_map_is_rejected() -> None:
    with pytest.raises(ValueError):
        _stop_ref({}, 0)


@pytest.mark.requires_data
def test_yaml_scope_matches_source_record() -> None:
    ref = next(r for r in references("france") if r.metric == "national_stop_count")
    record = json.loads(SOURCE.read_text(encoding="utf-8"))["measurement"]
    assert ref.by_resource is not None
    assert {str(k): v.model_dump() for k, v in ref.by_resource.items()} == record["by_resource"]
    assert ref.value == record["expected_total"]


def test_reference_day_comes_from_refresh_log(tmp_path: Path) -> None:
    log = tmp_path / "log.json"
    log.write_text(json.dumps({"reference_day": "2026-12-08"}), encoding="utf-8")
    assert reference_day(log) == "20261208"
    log.write_text(json.dumps({"reference_day": "2026-12-12"}), encoding="utf-8")
    with pytest.raises(ValueError, match="not a weekday"):
        reference_day(log)


def test_active_services_use_the_day_s_own_weekday(tmp_path: Path) -> None:
    with zipfile.ZipFile(_zip(tmp_path / "f.zip", FEED_100)) as zf:
        assert active_services(zf, "20261202") == {"WED", "ADDED"}
        assert active_services(zf, "20261206") == {"SUN"}


def test_kept_trips_follow_spec_rank_and_counts() -> None:
    fp = (3, 48.8, 2.3, 48.9, 2.4, 480)
    other = (3, 48.8, 2.3, 48.9, 2.4, 481)
    feeds = {
        "20": {"a": fp, "b": fp, "c": None},  # 3 active trips
        "10": {"x": fp, "y": other, "z": other},  # 3 active trips, lower id: ranked first
        "30": {"p": fp},  # 1 active trip: ranked first of all
    }
    kept = kept_trips(feeds, {"20": 3, "10": 3, "30": 1, "40": 9})
    assert kept["30"] == {"p"}
    assert kept["10"] == {"y", "z"}  # fp: 1 - max earlier 1 = 0 kept
    assert kept["20"] == {"a", "c"}  # fp: 2 - max earlier 1 = 1 kept, lowest trip_id first
    assert "40" not in kept  # no fingerprints: matches nothing


def test_measure_feed_splits_deduplicated_stops(export_csv: Path, tmp_path: Path) -> None:
    feed = _zip(tmp_path / "100.zip", FEED_100)
    with zipfile.ZipFile(feed) as zf:
        got = measure_feed(zf, read_export(export_csv)["100"], DAY, {"weekday": frozenset({"T4"})})
    # T1 (stop A) was matched to an earlier feed; B stays through T4.
    assert got == StopExpectation(export=3, bus_any_service=3, reference_date=1, deduplicated=1)


def test_selected_feeds_drop_orphans_and_modified_copy(tmp_path: Path) -> None:
    for name in ("1", "2", "84306"):
        (tmp_path / f"{name}.zip").write_bytes(b"")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"feeds": [
        {"resource_id": 1, "path": "1.zip", "status": "present"},
        {"resource_id": 2, "path": "2.zip", "status": "orphan"},
        {"resource_id": 84306, "path": "84306.zip", "status": "present"},
        {"resource_id": 3, "path": "3.zip", "status": "present"},
    ]}), encoding="utf-8")
    assert selected_feeds(manifest, tmp_path) == {"1": tmp_path / "1.zip"}


def test_fingerprints_follow_spec_cells_and_skip_unmatched(tmp_path: Path) -> None:
    tables = {
        "stops.txt": "stop_id,stop_lat,stop_lon\nA,48.80001,2.30001\nB,48.9,2.4\n"
        "C,48.80004,2.30004\n",
        "routes.txt": "route_id,route_type\nR,3\n",
        "trips.txt": "route_id,service_id,trip_id\nR,S,T1\nR,S,T2\nR,S,T3\nR,S,T4\n",
        "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nS,1,1,1,1,1,0,0,20260101,20261231\n",
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
        "T1,08:00:00,08:00:30,A,1\nT1,08:10:00,08:10:00,B,2\n"
        "T2,,,A,1\nT2,08:10:00,08:10:00,B,2\n"  # no first time: never matched
        "T3,08:00:00,08:00:00,A,1\nT3,08:01:00,08:01:00,C,2\n"  # same cell at both ends
        "T4,25:05:00,25:05:00,B,2\nT4,25:00:00,25:00:00,A,1\n",  # ordered by sequence
    }
    with zipfile.ZipFile(_zip(tmp_path / "f.zip", tables)) as zf:
        got = fingerprints(zf, read_feed(zf, DAY))
    assert got == {
        # (route_type, origin cell, destination cell, first minute, last minute, stop count)
        "T1": (3, 48.8, 2.3, 48.9, 2.4, 480, 490, 2),
        "T2": None,
        "T3": None,
        "T4": (3, 48.8, 2.3, 48.9, 2.4, 1500, 1505, 2),
    }


def test_fingerprint_cells_drop_float_noise_and_negative_zero(tmp_path: Path) -> None:
    tables = {
        "stops.txt": "stop_id,stop_lat,stop_lon\nA,48.0,5.7785000434\nB,48.9,-0.0001\n",
        "routes.txt": "route_id,route_type\nR,3\n",
        "trips.txt": "route_id,service_id,trip_id\nR,S,T1\n",
        "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nS,1,1,1,1,1,0,0,20260101,20261231\n",
        "stop_times.txt": "trip_id,departure_time,stop_id,stop_sequence\n"
        "T1,08:00:00,A,1\nT1,08:10:00,B,2\n",
    }
    with zipfile.ZipFile(_zip(tmp_path / "f.zip", tables)) as zf:
        got = fingerprints(zf, read_feed(zf, DAY))["T1"]
    assert got == (3, 48.0, 5.778, 48.9, 0.0, 480, 490, 2)
    assert str(got[4]) == "0.0"  # not -0.0


FALLBACK_FEED = {
    "stops.txt": "stop_id,stop_lat,stop_lon,location_type\n"
    "A,48.8,2.3,0\nB,48.8,2.3,0\nC,48.8,2.3,0\n",
    "routes.txt": "route_id,route_type\nBUS,3\n",
    "trips.txt": "route_id,service_id,trip_id\n"
    "BUS,WED,w1\nBUS,XMAS,x1\nBUS,XMAS,x2\nBUS,XMAS,x3\nBUS,JAN,j1\nBUS,JAN,j2\nBUS,SAT,s1\n",
    "stop_times.txt": "trip_id,stop_id,stop_sequence\n"
    "w1,A,1\nx1,B,1\nx2,B,1\nx3,B,1\nj1,C,1\nj2,C,1\ns1,B,1\n",
    "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
    "start_date,end_date\nWED,0,0,1,0,0,0,0,20261101,20271231\n"
    "SAT,0,0,0,0,0,1,0,20261101,20261130\n",
    # 2027-08-15 is a Sunday public holiday (busiest, skipped); 3 and 10 Jan tie: earliest wins.
    "calendar_dates.txt": "service_id,date,exception_type\n"
    "XMAS,20270815,1\nJAN,20270103,1\nJAN,20270110,1\n",
}


def test_feed_days_fall_back_to_the_feed_s_busiest_non_holiday_day(tmp_path: Path) -> None:
    with zipfile.ZipFile(_zip(tmp_path / "f.zip", FALLBACK_FEED)) as zf:
        # National Saturday 2026-11-28 runs SAT, so it is kept; Sunday 2026-11-29 does not.
        assert feed_days(zf, DAY) == {
            "weekday": DAY, "saturday": "20261128", "sunday": "20270103",
        }


def test_feed_days_omit_a_day_type_with_no_bus_service(tmp_path: Path) -> None:
    tables = dict(FALLBACK_FEED, **{"calendar_dates.txt": "service_id,date,exception_type\n"})
    with zipfile.ZipFile(_zip(tmp_path / "f.zip", tables)) as zf:
        assert "sunday" not in feed_days(zf, DAY)


def test_measure_feed_deduplicates_each_day_type(tmp_path: Path) -> None:
    export = {sid: (48.8, 2.3) for sid in "ABC"}
    with zipfile.ZipFile(_zip(tmp_path / "f.zip", FALLBACK_FEED)) as zf:
        everything = measure_feed(zf, export, DAY)
        # s1 (stop B, Saturday only) matched to an earlier feed that Saturday.
        saturday = measure_feed(zf, export, DAY, {"saturday": frozenset()})
    assert everything == StopExpectation(export=3, bus_any_service=3, reference_date=3)
    assert saturday == StopExpectation(
        export=3, bus_any_service=3, reference_date=2, deduplicated=1,
    )


def test_fold_keys_need_a_name_and_round_to_one_metre(tmp_path: Path) -> None:
    tables = {"stops.txt": "stop_id,stop_name,stop_lat,stop_lon,location_type\n"
              "A, Gare ,48.8000001,2.3,0\nB,,48.8,2.3,0\nP,Gare,48.8,2.3,1\n"}
    with zipfile.ZipFile(_zip(tmp_path / "f.zip", tables)) as zf:
        assert fold_keys(zf) == {"A": (48.8, 2.3, "Gare")}


def test_measure_feed_moves_folded_stops_out_of_the_count(tmp_path: Path) -> None:
    export = {sid: (48.8, 2.3) for sid in "ABC"}
    with zipfile.ZipFile(_zip(tmp_path / "f.zip", FALLBACK_FEED)) as zf:
        got = measure_feed(zf, export, DAY, folded=frozenset({"A"}))
    assert got == StopExpectation(
        export=3, bus_any_service=3, reference_date=2, deduplicated=0, folded=1,
    )
