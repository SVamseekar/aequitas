"""Reference-day GTFS Flex coverage and scheduled departures."""

from pathlib import Path
from zipfile import ZipFile

import pandas as pd
import pytest

from aequitas.france import process, reach
from aequitas.france.feed_selection import select_nap_feeds

DAY = "2026-12-02"
WINDOW_COLUMNS = "start_pickup_drop_off_window,end_pickup_drop_off_window,pickup_type\n"


def _feed(path: Path, stop_times: str, **tables: str) -> Path:
    files = {
        "stops.txt": (
            "stop_id,stop_lat,stop_lon,location_type\n"
            "A,48,2,0\nB,48.01,2,0\nC,48.02,2,0\nD,48.03,2,0\nE,48.04,2,0\nunplaced,,,1\n"
        ),
        "routes.txt": "route_id,route_type\nR,3\n",
        "agency.txt": "agency_name,agency_url,agency_timezone\nTest,https://example.org,Europe/Paris\n",
        "trips.txt": "route_id,trip_id,service_id\nR,active,today\nR,inactive,later\n",
        "calendar_dates.txt": (
            "service_id,date,exception_type\ntoday,20261202,1\nlater,20261209,1\n"
        ),
        "stop_times.txt": stop_times,
        **tables,
    }
    with ZipFile(path, "w") as feed:
        for name, contents in files.items():
            feed.writestr(name, contents)
    return path


@pytest.fixture
def mixed_feed(tmp_path: Path) -> Path:
    return _feed(
        tmp_path / "1.zip",
        "trip_id,stop_sequence,stop_id,departure_time," + WINDOW_COLUMNS
        + "active,1,A,18:50:00,,,\n"
        "active,2,B,,19:00:00,19:30:00,2\n"
        "active,3,C,,,,\n"
        "active,4,E,19:20:00,,,\n"
        "inactive,1,D,19:00:00,,,\n"
        "inactive,2,E,,19:00:00,19:30:00,2\n",
    )


def test_fixed_flex_window_adds_coverage_without_a_departure(mixed_feed: Path) -> None:
    stops, service, _ = process.harvest_one_gtfs(
        mixed_feed, "1", mode="bus", national_dates={"weekday": DAY},
    )
    assert service.set_index("stop_id")["weekday"].to_dict() == {"1:A": 1, "1:C": 1, "1:E": 1}
    assert int(service["evening"].sum()) == 2
    assert set(stops["stop_id"]) == {"1:A", "1:B", "1:C", "1:E"}


def test_all_mode_flex_coverage_uses_overridden_weekday_bus_trips(tmp_path: Path) -> None:
    feed = _feed(
        tmp_path / "1.zip",
        "trip_id,stop_sequence,stop_id,departure_time," + WINDOW_COLUMNS
        + "active,1,A,08:00:00,,,\nactive,2,B,,08:00:00,10:00:00,2\n"
        "inactive,1,D,19:00:00,,,\ninactive,2,C,,19:00:00,20:00:00,2\n"
        "rail,1,E,08:00:00,,,\n",
        **{
            "routes.txt": "route_id,route_type\nR,3\nT,0\n",
            "trips.txt": (
                "route_id,trip_id,service_id\nR,active,today\nR,inactive,later\nT,rail,today\n"
            ),
        },
    )
    bus_stops, bus_service, _ = process.harvest_one_gtfs(
        feed, "1", mode="bus", national_dates={"weekday": "2026-12-09"},
    )
    all_stops, all_service, _ = process.harvest_one_gtfs(
        feed, "1", mode="all", national_dates={"weekday": DAY}, weekday_bus_ids={"inactive"},
    )
    assert bus_stops.set_index("stop_id")["weekday_covered"].to_dict() == {"1:C": True, "1:D": True}
    assert bus_service.set_index("stop_id")[["weekday", "evening"]].to_dict("index") == {
        "1:D": {"weekday": 1, "evening": 1},
    }
    assert all_service.set_index("stop_id")[["weekday", "evening"]].to_dict("index") == {
        "1:D": {"weekday": 1, "evening": 1}, "1:E": {"weekday": 1, "evening": 0},
    }
    assert all_stops.set_index("stop_id")["weekday_covered"].to_dict() == {
        "1:C": True, "1:D": True, "1:E": True,
    }


def test_fixed_flex_window_is_absent_from_supply_events(mixed_feed: Path, tmp_path: Path) -> None:
    events = tmp_path / "events.parquet"
    reach._events(mixed_feed, DAY, events)
    departures = pd.read_parquet(events).set_index("dep_min")["departures"]
    assert departures.to_dict() == {1130: 1, 1150: 1, 1160: 1}


def test_flex_window_is_absent_from_routing_clip(mixed_feed: Path, tmp_path: Path) -> None:
    target = tmp_path / "routing.zip"
    assert reach.clip_gtfs(mixed_feed, (1.9, 47.9, 2.1, 48.1), target, DAY)
    with ZipFile(target) as feed, feed.open("stop_times.txt") as times:
        assert pd.read_csv(times)["stop_id"].tolist() == ["A", "C", "E"]


def test_sunday_stops_supply_departures_without_weekday_coverage(tmp_path: Path) -> None:
    feed = _feed(
        tmp_path / "1.zip",
        "trip_id,stop_sequence,stop_id,departure_time," + WINDOW_COLUMNS
        + "active,1,A,08:00:00,,,\ninactive,1,B,08:00:00,,,\n"
        "inactive,2,C,,08:00:00,10:00:00,2\n",
        **{
            "calendar_dates.txt": (
                "service_id,date,exception_type\ntoday,20261202,1\nlater,20261206,1\n"
            ),
        },
    )
    stops, service, _ = process.harvest_one_gtfs(
        feed, "1", mode="bus", national_dates={"weekday": DAY, "sunday": "2026-12-06"},
    )
    areas = pd.DataFrame({"lat": [48, 48.01, 48.02], "lon": [2, 2, 2]})
    assert process.join_iris_stops(areas, stops)["within_400m"].tolist() == [True, False, False]
    assert process.attach_service_flags(areas, service, stops)["sunday_trips"].tolist() == [0, 1, 0]


@pytest.mark.parametrize("include_fixed_columns", [False, True])
def test_location_group_only_feed_reaches_coverage(
    tmp_path: Path, include_fixed_columns: bool,
) -> None:
    fixed_header = "stop_id,departure_time," if include_fixed_columns else ""
    fixed_row = ",," if include_fixed_columns else ""
    feed = _feed(
        tmp_path / "1.zip",
        f"trip_id,stop_sequence,location_group_id,{fixed_header}" + WINDOW_COLUMNS
        + f"active,1,g,{fixed_row}08:00:00,10:00:00,2\n"
        f"active,2,dropoff,{fixed_row}08:00:00,10:00:00,1\n"
        f"inactive,1,old,{fixed_row}08:00:00,10:00:00,2\n",
        **{
            "location_groups.txt": "location_group_id\ng\ndropoff\nold\n",
            "location_group_stops.txt": "location_group_id,stop_id\ng,A\ng,B\ndropoff,C\nold,D\n",
        },
    )
    selection = select_nap_feeds(tmp_path)
    assert selection.paths == (feed,)
    assert selection.weekday == DAY
    assert selection.records[feed.name]["reference_day_departures"] == 0
    stops, service, _ = process.merge_nap_feeds(tmp_path, mode="bus", selection=selection)
    assert service.empty
    assert service.attrs[process.REFERENCE_DATES][feed.name]["weekday"] == DAY
    areas = pd.DataFrame({"lat": [48, 48.01, 48.02, 48.03, 48.04], "lon": [2] * 5})
    coverage = process.join_iris_stops(areas, stops)["within_400m"]
    assert coverage.tolist() == [True, True, False, False, False]
    assert not reach.clip_gtfs(feed, (1.9, 47.9, 2.1, 48.1), tmp_path / "routing.zip", DAY)


def test_unplaced_stops_do_not_contribute_coverage(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "1.zip", "trip_id,stop_sequence,stop_id,departure_time\nactive,1,A,\n")
    stops, service, _ = process.harvest_one_gtfs(
        feed, "1", mode="bus", national_dates={"weekday": DAY},
    )
    assert service.empty
    assert stops.empty
