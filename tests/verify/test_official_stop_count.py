"""France B national_stop_count: PAN export rows vs warehouse, per NAP resource."""

import json
import zipfile
from pathlib import Path

import duckdb
import pytest

from aequitas.verify.france.pan_stops import (
    StopExpectation,
    classify,
    measure,
    measure_feed,
    read_export,
)
from aequitas.verify.official_checks import Reference, _observations, check_official, references

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "data/raw/france/verify/pan_stops/SOURCE.json"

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
        got = measure_feed(zf, read_export(export_csv)["100"])
    # export: A, B, C in the bbox (D is out by the export's lat). Any bus trip: A (T1),
    # B (T2, T4), C (T5; T3 is a tram). On 2026-12-02: T1 (A), T4 (B, added date);
    # T5 is removed that day and T2 runs on Sundays.
    assert got == StopExpectation(export=3, bus_any_service=3, reference_date=2)


def test_measure_feed_rejects_feed_whose_ids_differ_from_export(
    export_csv: Path, tmp_path: Path
) -> None:
    tables = dict(FEED_100, **{"stops.txt": "stop_id,stop_lat,stop_lon\nA,48.8,2.3\n"})
    with zipfile.ZipFile(_zip(tmp_path / "100.zip", tables)) as zf:
        assert measure_feed(zf, read_export(export_csv)["100"]) is None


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
    got = measure(export_csv, manifest, tmp_path)
    assert got.scope == {100: StopExpectation(export=3, bus_any_service=3, reference_date=2)}
    assert (got.export_resources, got.in_both, got.identical_id_sets) == (2, 2, 1)


@pytest.mark.parametrize(
    ("warehouse", "expected"),
    [
        (5, None),
        (0, "missing"),
        (3, "same date rule"),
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
