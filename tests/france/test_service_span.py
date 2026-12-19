"""France IRIS first/last weekday departure and Saturday trips (England b2 span, b3 Saturday)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pandas as pd

from aequitas.france import process as pr

NATIONAL = {"weekday": "2026-12-02", "saturday": "2026-12-05", "sunday": "2026-12-06"}
CAL_HEAD = (
    "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
)


def _feed(
    path: Path,
    stops: dict[str, tuple[float, float]],
    trips: list[tuple[str, str, list[str]]],
    calendar: str | None,
) -> Path:
    """``trips`` = (trip_id, service_id, departure per stop in order).

    ``calendar`` is calendar.txt rows, or None for an undated feed.
    """
    ids = list(stops)
    files = {
        "stops.txt": "stop_id,stop_lat,stop_lon\n"
        + "".join(f"{s},{la},{lo}\n" for s, (la, lo) in stops.items()),
        "routes.txt": "route_id,route_type\nR,3\n",
        "trips.txt": "trip_id,route_id,service_id\n"
        + "".join(f"{t},R,{sv}\n" for t, sv, _ in trips),
        "stop_times.txt": "trip_id,stop_sequence,stop_id,departure_time\n"
        + "".join(
            f"{t},{q},{s},{h}\n"
            for t, _, times in trips
            for q, (s, h) in enumerate(zip(ids, times, strict=True), 1)
        ),
    }
    if calendar is not None:
        files["calendar.txt"] = CAL_HEAD + calendar
        files["calendar_dates.txt"] = "service_id,date,exception_type\n"
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return path


WEEK = "WK,1,1,1,1,1,0,0,20261101,20261231\n"
SAT = "SA,0,0,0,0,0,1,0,20261101,20261231\n"
SUN = "SU,0,0,0,0,0,0,1,20261101,20261231\n"
STOPS = {"S1": (48.80, 2.30), "S2": (48.81, 2.31)}
TRIPS = [
    ("w1", "WK", ["06:10:00", "06:30:00"]),
    ("w2", "WK", ["21:45:00", "25:05:00"]),  # past midnight stays > 1440, as GTFS publishes it
    ("s1", "SA", ["09:00:00", "09:20:00"]),
    ("s2", "SA", ["10:00:00", "10:20:00"]),
    ("s3", "SA", ["11:00:00", "11:20:00"]),
    ("u1", "SU", ["12:00:00", "12:20:00"]),
]
AREAS = pd.DataFrame(
    {
        "iris_code": ["a", "b", "far"],
        "com": ["1", "1", "2"],
        "lat": [48.80, 48.81, 47.00],
        "lon": [2.30, 2.31, 1.00],
        "population": [10.0, 10.0, 10.0],
    }
)


def test_stop_service_has_saturday_and_weekday_span(tmp_path: Path) -> None:
    z = _feed(tmp_path / "100.zip", STOPS, TRIPS, WEEK + SAT + SUN)
    _, svc, _ = pr.harvest_one_gtfs(z, "100", mode="bus", national_dates=NATIONAL)
    by = svc.set_index("stop_id")
    assert by.loc["100:S1", "saturday"] == 3 and by.loc["100:S1", "sunday"] == 1
    assert (
        by.loc["100:S1", "first_dep_min"] == 6 * 60 + 10
        and by.loc["100:S1", "last_dep_min"] == 21 * 60 + 45
    )
    assert by.loc["100:S2", "last_dep_min"] == 25 * 60 + 5


def test_iris_columns_from_stops_within_400m(tmp_path: Path) -> None:
    gtfs = tmp_path / "gtfs"
    gtfs.mkdir()
    _feed(gtfs / "100.zip", STOPS, TRIPS, WEEK + SAT + SUN)
    stops, svc, _ = pr.merge_nap_feeds(gtfs, mode="bus", dedup=False)
    out = pr.attach_service_flags(AREAS, svc, stops).set_index("iris_code")
    assert out.loc["a", "saturday_trips"] == 3 and out.loc["a", "sunday_trips"] == 1
    assert out.loc["a", "first_departure_min"] == 370 and out.loc["a", "last_departure_min"] == 1305
    assert out.loc["b", "last_departure_min"] == 1505
    # No stop within 400 m: zero trips, but no departure time exists, so NULL, never 0.
    assert out.loc["far", "saturday_trips"] == 0
    assert pd.isna(out.loc["far", "first_departure_min"]) and pd.isna(
        out.loc["far", "last_departure_min"]
    )
    assert (
        str(out["first_departure_min"].dtype) == "Int64"
        and str(out["saturday_trips"].dtype) == "Int64"
    )


def test_dated_feed_without_saturday_is_real_zero(tmp_path: Path) -> None:
    gtfs = tmp_path / "gtfs"
    gtfs.mkdir()
    _feed(gtfs / "100.zip", STOPS, [t for t in TRIPS if t[1] != "SA"], WEEK + SUN)
    # Feed 300 runs on weekdays too (selection admits only feeds with service on the elected
    # weekday) and gives the merge a Saturday date; feed 100 is dated and runs nothing then.
    far = {"S9": (45.0, 4.0), "S8": (45.01, 4.01)}
    far_trips = [("y", "WK", ["07:00:00", "07:10:00"]), ("x", "SA", ["08:00:00", "08:10:00"])]
    _feed(gtfs / "300.zip", far, far_trips, WEEK + SAT)
    stops, svc, _ = pr.merge_nap_feeds(gtfs, mode="bus", dedup=False)
    assert svc.attrs[pr.REFERENCE_DATES]["300.zip"]["saturday"] is not None
    out = pr.attach_service_flags(AREAS, svc, stops).set_index("iris_code")
    assert out.loc["a", "saturday_trips"] == 0


def test_no_saturday_date_anywhere_is_null(tmp_path: Path) -> None:
    gtfs = tmp_path / "gtfs"
    gtfs.mkdir()
    _feed(gtfs / "100.zip", STOPS, [t for t in TRIPS if t[1] != "SA"], WEEK + SUN)
    stops, svc, _ = pr.merge_nap_feeds(gtfs, mode="bus", dedup=False)
    out = pr.attach_service_flags(AREAS, svc, stops).set_index("iris_code")
    assert out["saturday_trips"].isna().all()
    assert out.loc["a", "first_departure_min"] == 370


def test_no_weekday_date_anywhere_nulls_span() -> None:
    # Feed selection never admits a feed without weekday service, so build the stop table directly.
    stops = pd.DataFrame({"stop_id": ["100:S1"], "stop_lat": [48.80], "stop_lon": [2.30]})
    svc = pd.DataFrame(
        {
            "stop_id": ["100:S1"],
            "weekday": [0],
            "evening": [0],
            "sunday": [1],
            "weekday_fallback": [0],
            "saturday": [3],
            "first_dep_min": [pd.NA],
            "last_dep_min": [pd.NA],
        }
    )
    svc.attrs[pr.REFERENCE_DATES] = {
        "100.zip": {"weekday": None, "saturday": "2026-12-05", "sunday": "2026-12-06"},
    }
    out = pr.attach_service_flags(AREAS, svc, stops).set_index("iris_code")
    assert out["first_departure_min"].isna().all() and out["last_departure_min"].isna().all()
    assert out.loc["a", "saturday_trips"] == 3


def test_undated_feed_stop_service_is_null(tmp_path: Path) -> None:
    z = _feed(tmp_path / "200.zip", STOPS, TRIPS, None)
    _, svc, meta = pr.harvest_one_gtfs(z, "200", mode="bus", national_dates=NATIONAL)
    assert meta["undated"] is True
    assert svc[["saturday", "first_dep_min", "last_dep_min"]].isna().all().all()


def test_cross_feed_copy_takes_earliest_and_latest() -> None:
    stops = pd.DataFrame(
        {
            "stop_id": ["1:A", "2:A", "2:B"],
            "stop_lat": [48.8, 48.8, 48.9],
            "stop_lon": [2.3, 2.3, 2.4],
            "stop_name": ["Gare", "Gare", "Autre"],
        }
    )
    svc = pd.DataFrame(
        {
            "stop_id": ["1:A", "2:A", "2:B"],
            "weekday": [2, 3, 1],
            "evening": [0, 1, 0],
            "sunday": [0, 0, 0],
            "weekday_fallback": [0, 0, 0],
            "saturday": [1, 2, 0],
            "first_dep_min": [400, 350, 500],
            "last_dep_min": [1200, 1300, 900],
        }
    ).astype(
        {
            c: "Int64"
            for c in (
                "weekday",
                "evening",
                "sunday",
                "weekday_fallback",
                "saturday",
                "first_dep_min",
                "last_dep_min",
            )
        }
    )
    _, out, _ = pr.collapse_cross_feed_stops(stops, svc)
    row = out.set_index("stop_id").loc["1:A"]
    assert row["weekday"] == 5 and row["saturday"] == 3
    assert row["first_dep_min"] == 350 and row["last_dep_min"] == 1300
