"""England Sunday: observed no service = 0 (true desert); unavailable day type = NULL (explicit)."""

from pathlib import Path

import pandas as pd

from aequitas.processing.service_quality import _aggregate_to_lsoa, _stream_stop_times

from .test_gtfs_calendar import write_feed
from .test_null_reference_dates import _feed


def test_date_exists_unserved_lsoa_is_zero_trips_and_desert(tmp_path: Path) -> None:
    headways = _stream_stop_times(_feed(tmp_path / "su.zip", sunday=True), chunk_size=10)
    stops = pd.DataFrame({"stop_id": ["A", "B"], "lsoa_code": ["L1", "L2"]})
    lsoas = pd.DataFrame({"LSOA21CD": ["L1", "L2", "L3"]})  # L3: no stop at all
    out = _aggregate_to_lsoa(headways, stops, lsoas).set_index("lsoa_code")
    assert out["total_sunday_departures"].to_dict() == {"L1": 1, "L2": 0, "L3": 0}  # 0, not NaN
    assert out["sunday_desert"].astype(bool).to_dict() == {"L1": False, "L2": True, "L3": True}
    assert out["sunday_desert"].notna().all()


def test_sunday_observed_even_when_weekday_unavailable(tmp_path: Path) -> None:
    feed = write_feed(tmp_path / "sunday_only.zip", {
        "calendar_dates": "service_id,date,exception_type\nsu,20260111,1\n",
        "trips": "route_id,service_id,trip_id\nr,su,t3\n",
        "stop_times": "trip_id,stop_id,departure_time\nt3,A,10:00:00\n",
    })
    headways = _stream_stop_times(feed, chunk_size=10)
    out = _aggregate_to_lsoa(
        headways, pd.DataFrame({"stop_id": ["A"], "lsoa_code": ["L1"]}),
        pd.DataFrame({"LSOA21CD": ["L1", "L2"]}),
    ).set_index("lsoa_code")
    # Sunday has a date: L1 has a departure (not a desert), L2 observed none (desert).
    assert out["sunday_desert"].astype(bool).to_dict() == {"L1": False, "L2": True}
    assert out["no_service"].isna().all()  # the weekday itself stays unknown


def test_unavailable_sunday_stays_null(tmp_path: Path) -> None:
    headways = _stream_stop_times(_feed(tmp_path / "wk.zip", sunday=False), chunk_size=10)
    out = _aggregate_to_lsoa(
        headways, pd.DataFrame({"stop_id": ["A", "B"], "lsoa_code": ["L1", "L2"]}),
        pd.DataFrame({"LSOA21CD": ["L1", "L2", "L3"]}),
    )
    assert out["total_sunday_departures"].isna().all() and out["sunday_desert"].isna().all()


def test_untimed_only_sunday_rows_not_counted_and_flag_desert(tmp_path: Path) -> None:
    feed = write_feed(tmp_path / "untimed.zip", {
        "calendar_dates": "service_id,date,exception_type\nsu,20260111,1\n",
        "trips": "route_id,service_id,trip_id\nr,su,t1\nr,su,t2\n",
        "stop_times": (
            "trip_id,stop_id,departure_time\n"
            "t1,A,\n"            # only untimed rows: cannot be placed
            "t1,B,\n"
            "t2,C,10:00:00\n"    # untimed D lies between timed C and E
            "t2,D,\n"
            "t2,E,10:20:00\n"
        ),
    })
    headways = _stream_stop_times(feed, chunk_size=100)
    by_stop = headways.set_index("stop_id")
    assert "A" not in by_stop.index and "B" not in by_stop.index
    assert by_stop.loc["D", "n_trips"] == 1  # interpolated to 10:10
    assert by_stop.loc["D", "first_dep"] == 10 * 60 + 10
    out = _aggregate_to_lsoa(
        headways,
        pd.DataFrame({"stop_id": ["A", "B", "D"], "lsoa_code": ["L1", "L1", "L2"]}),
        pd.DataFrame({"LSOA21CD": ["L1", "L2"]}),
    ).set_index("lsoa_code")
    assert out["sunday_desert"].astype(bool).to_dict() == {"L1": True, "L2": False}
