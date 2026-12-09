"""FR-06b: the two production rules behind the PAN stop-export gaps (verify B national_stop_count).

1. One national weekday is elected by active-feed count. A feed that runs on the harvest
   Wednesday but ends before the elected weekday is excluded (PAN 82704, 83627).
2. Cross-feed stops at the same point with the same name are one stop, owned by the
   sorted-first feed prefix. A local feed's IDs fold into an aggregate's (PAN 82373 into 82321)
   without changing the stop count or its service.
"""

import json
from pathlib import Path
from zipfile import ZipFile

import pandas as pd

from aequitas.france import process as pr
from aequitas.france.feed_selection import select_nap_feeds

WEEK = "1,1,1,1,1,0,0"


def _feed(path: Path, agency: str, lat: float, start: str, end: str) -> None:
    with ZipFile(path, "w") as zf:
        zf.writestr("agency.txt", f"agency_id,agency_name,agency_url,agency_timezone\na,{agency},"
                    "https://example.test,Europe/Paris\n")
        zf.writestr("routes.txt", "route_id,agency_id,route_short_name,route_type\nr,a,1,3\n")
        zf.writestr("trips.txt", "route_id,service_id,trip_id\nr,s,t\n")
        zf.writestr("stops.txt", f"stop_id,stop_name,stop_lat,stop_lon\nA,A,{lat},2.0\n"
                    f"B,B,{lat + 0.01},2.0\n")
        zf.writestr("stop_times.txt", "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
                    "t,A,1,08:00:00,08:00:00\nt,B,2,08:10:00,08:10:00\n")
        zf.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            f"s,{WEEK},{start},{end}\n",
        )


def test_feed_running_on_harvest_day_but_not_elected_weekday_is_excluded(tmp_path: Path) -> None:
    folder = tmp_path / "nap_gtfs"
    folder.mkdir()
    _feed(folder / "82704.zip", "Saint-Quentin", 48.0, "20261130", "20261203")
    _feed(folder / "1.zip", "One", 48.5, "20261207", "20261231")
    _feed(folder / "2.zip", "Two", 49.0, "20261207", "20261231")
    (tmp_path / "nap_gtfs_catalog.json").write_text(json.dumps([
        {"resource_id": rid, "is_available": True} for rid in (82704, 1, 2)
    ]))

    selection = select_nap_feeds(folder)

    # Two active feeds on the next Tuesday beat the harvest Wednesday's one (warehouse: 2026-12-08).
    assert selection.weekday == "2026-12-08"
    assert [p.name for p in selection.paths] == ["1.zip", "2.zip"]
    row = selection.records["82704.zip"]
    assert row["reason"] == "inactive_on_shared_reference_weekday"
    assert row["reference_day_departures"] == 0


def test_cross_feed_stop_folds_into_sorted_first_prefix_without_losing_stops() -> None:
    stops = pd.DataFrame({
        "stop_id": ["82373:A", "82373:L", "82321:X"],
        "stop_lat": [44.85, 44.86, 44.85],
        "stop_lon": [0.48, 0.49, 0.48],
        "stop_name": ["Gare", "Local", "GARE"],
        "weekday_covered": [True, True, True],
    })
    svc = pd.DataFrame({
        "stop_id": ["82373:A", "82373:L", "82321:X"],
        "weekday": [4, 2, 1], "evening": [0, 0, 0], "sunday": [0, 0, 0],
        "weekday_fallback": [0, 0, 0],
    })

    kept, service, report = pr.collapse_cross_feed_stops(stops, svc)

    assert sorted(kept["stop_id"]) == ["82321:X", "82373:L"]
    assert report == {"stops_before": 3, "stops_after": 2}
    weekday = service.set_index("stop_id")["weekday"].to_dict()
    assert weekday == {"82321:X": 5, "82373:L": 2}
    assert sum(weekday.values()) == svc["weekday"].sum()
