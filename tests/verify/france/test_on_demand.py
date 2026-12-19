"""On demand (TAD) routes leave the France frequency ranking and are listed (FR-10t)."""

from collections.abc import Iterator
from pathlib import Path
from zipfile import ZipFile

import duckdb
import pytest
from test_routes import _observe, _raw_inputs, _read

from aequitas.verify.france import routes
from aequitas.verify.second import SecondEvidence

B4 = "b4_route_frequency"
HEADER = (
    "trip_id,stop_id,stop_sequence,departure_time,pickup_type,drop_off_type,"
    "pickup_booking_rule_id,start_pickup_drop_off_window\n"
)
# route: (stops, one tuple per trip of per-call (pickup, drop_off, booking rule, window))
PHONE = ("2", "", "", "")
PLAIN = ("", "", "", "")
ROUTES = {
    "s": ("u", [(PLAIN, PLAIN)] * 2),
    "t": ("u", [(PHONE, PHONE)] * 5),
    "b": ("u", [(("", "", "rule", ""), PLAIN)]),
    "f": ("u", [(PLAIN, ("", "", "", "07:00:00"))]),
    "d": ("u", [(("", "2", "", ""), ("", "2", "", ""))]),
    "p": ("u", [(PHONE, PLAIN)]),  # one phone call only: scheduled
    "h": ("u", [(PHONE, PHONE), (PLAIN, PLAIN)]),  # one scheduled weekday trip
    "k": ("u", [(("3", "3", "", ""), ("3", "3", "", ""))]),  # ask the driver
    "w": ("r", [(PHONE, PHONE)]),  # also has a scheduled Sunday trip
    "o": ("r", [(PHONE, PHONE)]),
}
LISTED = ["b", "d", "f", "o", "t", "w"]


def _write_feed(path: Path, routes_used: dict) -> None:
    trips, calls = [], []
    minute = 0
    for route_id, (place, route_trips) in routes_used.items():
        for number, trip_calls in enumerate(route_trips):
            trip_id = f"{route_id}{number}"
            trips.append(f"{trip_id},{route_id},w")
            minute += 7
            for sequence, (pickup, drop_off, rule, window) in enumerate(trip_calls, start=1):
                time = f"{6 + (minute + sequence) // 60:02}:{(minute + sequence) % 60:02}:00"
                calls.append(
                    f"{trip_id},{place}{sequence},{sequence},{time},"
                    f"{pickup},{drop_off},{rule},{window}"
                )
    if "w" in routes_used:
        trips.append("sun,w,s")
        calls += ["sun,r1,1,09:00:00,,,,", "sun,r2,2,09:10:00,,,,"]
    with ZipFile(path, "w") as archive:
        for member, contents in {
            "agency": "agency_id,agency_name\na,Alpha",
            "routes": "route_id,route_type,agency_id,route_short_name\n"
            + "\n".join(f"{r},3,a,{r.upper()}" for r in routes_used),
            "trips": "trip_id,route_id,service_id\n" + "\n".join(trips),
            "stops": "stop_id,stop_lat,stop_lon\nu1,42,9\nu2,42,9.01\nr1,42,9.05\nr2,42,9.07",
            "stop_times": HEADER + "\n".join(calls),
            "calendar_dates": "service_id,date,exception_type\nw,20261208,1\ns,20261213,1",
        }.items():
            archive.writestr(f"{member}.txt", contents + "\n")


def _prepare(root: Path, routes_used: dict) -> Iterator[duckdb.DuckDBPyConnection]:
    raw = _raw_inputs(root)
    _write_feed(raw / "nap_gtfs/fixture.zip", routes_used)
    with duckdb.connect() as db:
        routes.prepare(db, root, SecondEvidence())
        yield db


@pytest.fixture
def prepared(tmp_path: Path) -> Iterator[duckdb.DuckDBPyConnection]:
    yield from _prepare(tmp_path, ROUTES)


def test_on_demand_routes_leave_the_frequency_ranking(prepared: duckdb.DuckDBPyConnection) -> None:
    ranked = _read(prepared, B4, "top_routes") + _read(prepared, B4, "bottom_routes")

    assert sorted(row["route_short_name"] for row in ranked) == ["H", "K", "P", "S"]
    assert _read(prepared, B4, "n_routes") == 4
    assert {row["route_short_name"]: row["n_trips_per_day"] for row in ranked}["H"] == 2


def test_on_demand_routes_are_listed_with_a_reason(prepared: duckdb.DuckDBPyConnection) -> None:
    assert _read(prepared, B4, "on_demand_routes") == [
        {"route_id": f"fixture:{r}", "route_short_name": r.upper(), "reason": "on_demand_service"}
        for r in LISTED
    ]
    rural = _read(prepared, B4, "on_demand_routes", urban_rural="rural")
    assert [row["route_id"] for row in rural] == ["fixture:o", "fixture:w"]
    # A scope with only on demand routes ranks nothing and says why.
    observed = _observe(prepared, B4, "n_routes", urban_rural="rural")
    assert observed.value is None and observed.reason
    assert _observe(prepared, B4, "top_routes", urban_rural="rural").value is None
    assert _observe(prepared, B4, "bottom_routes", urban_rural="rural").value is None


def test_on_demand_routes_stay_in_other_route_sections(
    prepared: duckdb.DuckDBPyConnection,
) -> None:
    assert _read(prepared, "c2_stops_per_route", "n_observed") == len(ROUTES)


def test_scope_without_on_demand_routes_lists_none(tmp_path: Path) -> None:
    for db in _prepare(tmp_path, {"s": ROUTES["s"]}):
        assert _read(db, B4, "on_demand_routes") == []
        assert _read(db, B4, "n_routes") == 1
