"""Regression coverage for France's conservative GTFS repairs."""

from pathlib import Path
from zipfile import ZipFile

import pandas as pd

from aequitas.core.gtfs_calendar import eligible_trip_counts
from aequitas.france.gtfs_repair import Audit, ScheduleFeed


def _feed(tmp_path: Path, **tables: str) -> ScheduleFeed:
    path = tmp_path / "source.zip"
    defaults = {
        "trips": "route_id,service_id,trip_id\nr,w,t\n",
        "stops": "stop_id,stop_name,stop_lat,stop_lon\na,A,48.8,2.3\nb,B,48.8,2.31\n",
        "stop_times": "trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,08:00:00,08:00:00,1\nt,b,08:15:00,08:15:00,2\n",
    }
    with ZipFile(path, "w") as archive:
        for name, rows in (defaults | tables).items():
            archive.writestr(f"{name}.txt", rows)
    return ScheduleFeed(path)


def test_repair_keeps_trip_metadata_duplicates_and_quarantines_stop_time_conflicts(
    tmp_path: Path,
) -> None:
    audit: Audit = {}
    with _feed(
        tmp_path,
        trips="route_id,service_id,trip_id,trip_headsign,trip_short_name,shape_id\n"
        "r,w,t,First,12,s1\nr,w,t,Second,13,s2\n"
        "r,w,bad,First,12,s1\nr,w,bad,Second,13,s1\nr,w,other,Other,14,s1\n",
        stop_times="trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
        "t,a,08:00:00,08:00:00,1\nt,b,08:15:00,08:15:00,2\n"
        "bad,a,09:00:00,09:00:00,1\nbad,a,09:05:00,09:05:00,1\n"
        "other,a,10:00:00,10:00:00,1\n",
    ) as feed:
        original_times = feed.table("stop_times.txt")
        feed.repair(audit)
        trips = feed.table("trips.txt")
        assert trips[["trip_id", "trip_headsign"]].values.tolist() == [
            ["t", "First"], ["other", "Other"],
        ]
        times = feed.table("stop_times.txt")
        retained_times = times.loc[times.trip_id.isin(trips.trip_id)]
        pd.testing.assert_frame_equal(retained_times, original_times.loc[retained_times.index])
        assert feed.quarantined_trips == {"bad"}
    assert audit["trip_metadata_duplicates"] == {"trips.txt": 1, "trip_ids": ["t"]}
    assert audit["conflicting_trip_id"]["stop_times.txt"] == 2


def test_repair_keeps_agreed_base_dates_and_duplicate_additions(tmp_path: Path) -> None:
    audit: Audit = {}
    with _feed(
        tmp_path,
        calendar="service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nw,0,0,1,1,1,0,0,20260819,20260826\n"
        "w,0,0,1,0,1,0,0,20260819,20260825\n",
        calendar_dates="service_id,date,exception_type,note\n"
        "w,20260822,1,First\nw,20260822,1,Second\n",
    ) as feed:
        feed.repair(audit)
        counts = eligible_trip_counts(feed, feed.table("trips.txt"), country="france")
        assert counts.index.strftime("%Y%m%d").tolist() == ["20260819", "20260821", "20260822"]
        dates = feed.table("calendar_dates.txt")
        assert dates[["date", "exception_type"]].values.tolist() == [["20260822", "1"]]
    assert audit["conflicting_calendar"]["keys"] == [["w", "20260820"], ["w", "20260826"]]


def test_repair_trims_nonempty_surplus_agency_field(tmp_path: Path) -> None:
    audit: Audit = {}
    with _feed(
        tmp_path,
        agency="agency_id,agency_name,agency_url,agency_timezone\n"
        "a,First,https://first.example,Europe/Paris\n"
        "b,Second,https://second.example,Europe/Paris,surplus\n",
    ) as feed:
        feed.repair(audit)
        agency = feed.table("agency.txt").set_index("agency_id")
        assert agency.agency_url.tolist() == ["https://first.example", "https://second.example"]
        assert agency.agency_timezone.tolist() == ["Europe/Paris", "Europe/Paris"]
    assert audit["surplus_agency_fields"] == {"agency.txt": 1}


def test_repair_uses_only_own_hostname_without_a_catalogue_resource(tmp_path: Path) -> None:
    audit: Audit = {}
    with _feed(
        tmp_path,
        agency="agency_id,agency_name,agency_url,agency_timezone\n"
        "a,First,first.example,Europe/Paris\nb,Second,,Europe/Paris\n",
    ) as feed:
        feed.repair(audit)
        assert feed.table("agency.txt").agency_url.tolist() == ["https://first.example", ""]
    assert "fill_agency_url" not in audit


def test_repair_audits_padding_short_agency_row(tmp_path: Path) -> None:
    audit: Audit = {}
    with _feed(
        tmp_path,
        agency="agency_name,agency_url,agency_timezone,agency_phone\n"
        "First,https://first.example,Europe/Paris\n",
    ) as feed:
        feed.repair(audit)
        assert feed.table("agency.txt").agency_phone.tolist() == [""]
    assert audit["short_agency_rows"] == {"agency.txt": 1}
