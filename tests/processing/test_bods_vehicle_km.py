from zipfile import ZipFile

import pandas as pd
import pytest

from aequitas.processing.bods_vehicle_km import annual_service_days, build_vehicle_km


def _feed(path):
    data = {
        "feed_info": "feed_start_date\n20261224\n",
        "calendar": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "regular,1,1,1,1,1,1,1,20261224,20261226\n"
        ),
        "calendar_dates": "service_id,date,exception_type\nregular,20261225,2\nregular,20261227,1\n",
        "routes": "route_id,route_short_name,route_type\nr,1,3\n",
        "trips": "trip_id,route_id,service_id,shape_id\nknown,r,regular,A\nmissing,r,regular,\n",
        "shapes": (
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
            "A,51.1,0,2\nA,51,0,0\nA,51.2,0,1\n"
        ),
        "stop_times": (
            "trip_id,stop_id,stop_sequence,departure_time\nknown,a,1,18:10:00\n"
            "known,b,2,18:50:00\nknown,outside,3,19:30:00\nmissing,c,1,19:15:00\n"
        ),
    }
    with ZipFile(path, "w") as archive:
        for name, content in data.items():
            archive.writestr(name + ".txt", content)


def test_annual_calendar_respects_holiday_exceptions(tmp_path):
    path = tmp_path / "feed.zip"
    _feed(path)
    with ZipFile(path) as archive:
        days = annual_service_days(archive, pd.Timestamp("2026-12-24"))
    assert days["regular"] == 3  # Christmas removed, Boxing Day scheduled, Sunday added.


def test_allocates_shape_once_and_keeps_missing_and_outside_distinct(tmp_path):
    path = tmp_path / "feed.zip"
    _feed(path)
    stops = pd.DataFrame({"stop_id": ["a", "b", "c"], "lsoa_cd": ["x", "y", "z"]})
    areas = pd.DataFrame({"lsoa_cd": ["x", "y", "z", "unused"], "region": "North East"})
    result, metadata = build_vehicle_km(path, stops, areas, pd.DataFrame(), reference_date="2026-12-24")
    result = result.set_index("lsoa_cd")
    assert result.loc["x", "snapshot_calendar_vehicle_km"] == pytest.approx(33.3585, rel=0.0001)
    # The representative week has service on Thursday, Saturday and Sunday.
    # Their respective weights in the 365-day estimate are 53, 52 and 52.
    assert result.loc["x", "annual_vehicle_km"] == pytest.approx(33.3585 * 157 / 3, rel=0.0001)
    assert result.loc["y", "annual_vehicle_km"] == result.loc["x", "annual_vehicle_km"]
    assert result.loc["x", "evening_annual_vehicle_km"] == 0
    assert result.loc["y", "evening_annual_vehicle_km"] == result.loc["y", "annual_vehicle_km"]
    assert pd.isna(result.loc["z", "annual_vehicle_km"])
    assert result.loc["unused", "annual_vehicle_km"] == 0
    assert metadata["unallocated_vehicle_km"] == pytest.approx(result.loc["x", "annual_vehicle_km"])
    assert metadata["snapshot_calendar_trip_departures"] == 6
    assert metadata["scheduled_trip_departures"] == 314
    assert metadata["representative_week_start"] == "2026-12-21"
    assert "Representative-week estimate" in metadata["annualisation"]


def test_frequency_template_anchors_on_first_timed_sequence_and_expands_visits(tmp_path):
    base = tmp_path / "base.zip"
    path = tmp_path / "frequency.zip"
    _feed(base)
    with ZipFile(base) as original, ZipFile(path, "w") as archive:
        for name in original.namelist():
            archive.writestr(name, original.read(name))
        archive.writestr(
            "frequencies.txt",
            "trip_id,start_time,end_time,headway_secs\nknown,18:10:00,18:50:00,1200\n",
        )
    stops = pd.DataFrame({"stop_id": ["a", "b", "outside", "c"], "lsoa_cd": "x"})
    areas = pd.DataFrame({"lsoa_cd": ["x"], "region": "North East"})
    result, metadata = build_vehicle_km(path, stops, areas, pd.DataFrame(), reference_date="2026-12-24")
    annual = 200.151 * 157 / 3
    assert result.at[0, "annual_vehicle_km"] == pytest.approx(annual, rel=.0001)
    assert result.at[0, "evening_annual_vehicle_km"] == pytest.approx(annual * 5 / 6, rel=.0001)
    assert result.at[0, "evening_median_headway_min"] == 20
    assert metadata["unallocated_vehicle_km"] == pytest.approx(0)


def test_stop_sequence_fallback_flags_distance_and_keeps_incomplete_trips_null(tmp_path):
    base = tmp_path / "base.zip"
    path = tmp_path / "stops.zip"
    _feed(base)
    with ZipFile(base) as original, ZipFile(path, "w") as archive:
        for name in original.namelist():
            if name not in {"trips.txt", "stop_times.txt"}:
                archive.writestr(name, original.read(name))
        archive.writestr(
            "trips.txt", "trip_id,route_id,service_id,shape_id\nmissing,r,regular,\nbroken,r,regular,Z\n",
        )
        archive.writestr(
            "stops.txt", "stop_id,stop_lat,stop_lon\na,51,0\nb,51.1,0\noutside,51.2,0\nc,51.3,0\n",
        )
        archive.writestr(
            "stop_times.txt", "trip_id,stop_id,stop_sequence,departure_time\n"
            "missing,b,20,18:50:00\nmissing,a,10,18:10:00\nmissing,outside,30,19:30:00\n"
            "broken,c,10,18:50:00\nbroken,unknown,20,19:30:00\n",
        )
    stops = pd.DataFrame({"stop_id": ["a", "b", "c"], "lsoa_cd": ["x", "y", "z"]})
    areas = pd.DataFrame({"lsoa_cd": ["x", "y", "z"], "region": "North West"})
    result, audit = build_vehicle_km(path, stops, areas, pd.DataFrame(), reference_date="2026-12-24")
    result = result.set_index("lsoa_cd")
    assert result.at["x", "stop_to_stop_vehicle_km"] == pytest.approx(22.239 * 157 / 3, rel=0.0001)
    assert result.at["y", "annual_vehicle_km"] == result.at["y", "stop_to_stop_vehicle_km"]
    assert pd.isna(result.at["z", "annual_vehicle_km"])
    assert audit["stop_to_stop_scheduled_trip_departures"] == 157
    assert audit["unlocated_or_outside_vehicle_km"] == pytest.approx(22.239 * 157 / 3, rel=0.0001)
