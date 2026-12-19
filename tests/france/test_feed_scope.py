"""FR-06b: the two production rules behind the PAN stop-export gaps (verify B national_stop_count).

1. One national weekday is elected by active-feed count. A feed that runs on the harvest
   Wednesday but ends before the elected weekday is excluded (PAN 82704, 83627).
   FR-06c: once harvested, such a feed counts on its last weekday date, flagged as a fallback.
2. Cross-feed stops at the same point with the same name are one stop, owned by the
   narrower feed (fewest stops; FR-06c). A local feed keeps its IDs (PAN 82373 against
   82321) without changing the stop count, location or service.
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


def test_cross_feed_stop_folds_into_narrower_feed_without_losing_stops() -> None:
    # 82321 (NA Mobilités aggregate) publishes more stops than 82373 (TUB Bergerac); the
    # shared Gare stop goes to the local feed even though 82321 sorts first.
    stops = pd.DataFrame({
        "stop_id": ["82373:A", "82373:L", "82321:X", "82321:Y", "82321:Z"],
        "stop_lat": [44.85, 44.86, 44.85, 45.0, 45.1],
        "stop_lon": [0.48, 0.49, 0.48, 0.5, 0.6],
        "stop_name": ["Gare", "Local", " Gare ", "Y", "Z"],
        "weekday_covered": [True, True, True, True, True],
    })
    svc = pd.DataFrame({
        "stop_id": stops["stop_id"],
        "weekday": [4, 2, 1, 3, 3], "evening": [0, 0, 0, 0, 0], "sunday": [0, 0, 0, 0, 0],
        "weekday_fallback": [0, 0, 0, 0, 0],
    })

    kept, service, report = pr.collapse_cross_feed_stops(stops, svc)

    assert sorted(kept["stop_id"]) == ["82321:Y", "82321:Z", "82373:A", "82373:L"]
    assert report == {"stops_before": 5, "stops_after": 4}
    gare = kept.set_index("stop_id").loc["82373:A"]
    assert (gare["stop_lat"], gare["stop_lon"]) == (44.85, 0.48)
    weekday = service.set_index("stop_id")["weekday"].to_dict()
    assert weekday == {"82373:A": 5, "82373:L": 2, "82321:Y": 3, "82321:Z": 3}
    assert sum(weekday.values()) == svc["weekday"].sum()


def test_cross_feed_stop_fold_keeps_case_and_accents_in_the_name_key() -> None:
    stops = pd.DataFrame({
        "stop_id": ["1:A", "2:A", "3:A"], "stop_lat": [48.0] * 3, "stop_lon": [2.0] * 3,
        "stop_name": ["Gare", "GARE", "Garé"],
    })
    svc = pd.DataFrame({"stop_id": stops["stop_id"], "weekday": [1, 1, 1]})

    kept, _, _ = pr.collapse_cross_feed_stops(stops, svc)

    assert sorted(kept["stop_id"]) == ["1:A", "2:A", "3:A"]


def test_cross_feed_stop_owner_ranks_by_stops_served_before_trip_dedup() -> None:
    # 83789 kept few stops after trip de-dup but served more before it than 83291:
    # 83291 serves fewer stops in the reference week, so it keeps the shared ID.
    stops = pd.DataFrame({
        "stop_id": ["83789:A", "83291:A", "83291:B", "83291:C"],
        "stop_lat": [43.8] * 4, "stop_lon": [5.7, 5.7, 5.8, 5.9],
        "stop_name": ["Centre", "Centre", "B", "C"],
    })
    svc = pd.DataFrame({"stop_id": stops["stop_id"], "weekday": [1, 1, 1, 1]})

    kept, _, _ = pr.collapse_cross_feed_stops(
        stops, svc, feed_sizes={"83789": 245, "83291": 238},
    )
    assert "83291:A" in set(kept["stop_id"]) and "83789:A" not in set(kept["stop_id"])

    kept_post, _, _ = pr.collapse_cross_feed_stops(stops, svc)
    assert "83789:A" in set(kept_post["stop_id"])


def test_cross_feed_stop_fold_ties_on_stop_count_go_to_sorted_first_prefix() -> None:
    stops = pd.DataFrame({
        "stop_id": ["2:A", "1:A"], "stop_lat": [48.0, 48.0], "stop_lon": [2.0, 2.0],
        "stop_name": ["Gare", "Gare"],
    })
    svc = pd.DataFrame({"stop_id": ["2:A", "1:A"], "weekday": [1, 1]})

    kept, service, _ = pr.collapse_cross_feed_stops(stops, svc)

    assert kept["stop_id"].tolist() == ["1:A"]
    assert service.set_index("stop_id")["weekday"].to_dict() == {"1:A": 2}


NATIONAL = {"weekday": "2026-12-08", "saturday": "2026-12-05", "sunday": "2026-12-06"}


def test_feed_expired_before_elected_weekday_falls_back_to_its_last_weekday(tmp_path: Path) -> None:
    # PAN 82704 Saint-Quentin: calendar.txt ends Thursday 2026-12-03, the elected weekday is 12-08.
    zp = tmp_path / "82704.zip"
    _feed(zp, "Saint-Quentin", 48.0, "20261130", "20261203")

    stops, svc, meta = pr.harvest_one_gtfs(zp, "82704", mode="bus", national_dates=NATIONAL)

    assert sorted(stops["stop_id"]) == ["82704:A", "82704:B"]
    assert int(svc["weekday"].sum()) == 2  # one trip, two stops: never zero service
    assert int(svc["weekday_fallback"].sum()) == 2
    assert meta[pr.FALLBACK_FEEDS] == {"82704.zip": {"weekday": {
        "feed_date": "2026-12-03", "national_date": "2026-12-08",
        "reason": pr.EXPIRED_WEEKDAY_REASON,
    }}}


def test_feed_still_running_after_elected_weekday_gets_no_fallback(tmp_path: Path) -> None:
    # Runs again after 12-08 but not on it: a real zero for that day, not a fallback.
    zp = tmp_path / "5.zip"
    _feed(zp, "Five", 48.0, "20261209", "20261231")

    _stops, svc, meta = pr.harvest_one_gtfs(zp, "5", mode="bus", national_dates=NATIONAL)

    assert int(svc["weekday"].sum()) == 0
    assert meta[pr.FALLBACK_FEEDS] == {}
    reason = meta[pr.REFERENCE_DATE_REASONS]["5.zip"]["weekday"]
    assert reason == "no_service_on_shared_reference_weekday"


def _two_trip_feed(path: Path, u_weekdays_only: bool = False) -> None:
    """Trip t calls A, B; trip u calls B, C. Both run every day unless u is weekdays only."""
    with ZipFile(path, "w") as zf:
        zf.writestr("routes.txt", "route_id,route_short_name,route_type\nr,1,3\n")
        u_service = "w" if u_weekdays_only else "s"
        zf.writestr("trips.txt", f"route_id,service_id,trip_id\nr,s,t\nr,{u_service},u\n")
        zf.writestr("stops.txt", "stop_id,stop_name,stop_lat,stop_lon\nA,A,48.0,2.0\n"
                    "B,B,48.01,2.0\nC,C,48.02,2.0\n")
        zf.writestr("stop_times.txt", "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
                    "t,A,1,08:00:00,08:00:00\nt,B,2,08:10:00,08:10:00\n"
                    "u,B,1,09:00:00,09:00:00\nu,C,2,09:10:00,09:10:00\n")
        zf.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "s,1,1,1,1,1,1,1,20261201,20261231\nw,1,1,1,1,1,0,0,20261201,20261231\n",
        )


def test_served_stop_rank_counts_trips_removed_by_dedup(tmp_path: Path) -> None:
    zp = tmp_path / "7.zip"
    _two_trip_feed(zp)
    dup = {day: {"u"} for day in ("weekday", "saturday", "sunday")}

    stops, svc, meta = pr.harvest_one_gtfs(
        zp, "7", mode="bus", national_dates=NATIONAL, duplicates=dup,
    )

    assert meta[pr.SERVED_STOPS] == 3  # A, B, C: u is a duplicate but ran that week
    assert sorted(stops["stop_id"]) == ["7:A", "7:B"]  # C has no kept service
    assert sorted(svc["stop_id"]) == ["7:A", "7:B"]
    assert svc.set_index("stop_id")["weekday"].to_dict() == {"7:A": 1, "7:B": 1}


def test_served_stop_rank_without_dedup_matches_kept_stops(tmp_path: Path) -> None:
    zp = tmp_path / "8.zip"
    _two_trip_feed(zp)

    _stops, svc, meta = pr.harvest_one_gtfs(zp, "8", mode="bus", national_dates=NATIONAL)

    assert meta[pr.SERVED_STOPS] == 3
    assert svc.set_index("stop_id")["weekday"].to_dict() == {"8:A": 1, "8:B": 2, "8:C": 1}


def test_all_mode_served_rank_uses_bus_trips_before_dedup(tmp_path: Path) -> None:
    # The bus weekday override keeps only t; u ran on the bus weekday but was a duplicate.
    zp = tmp_path / "9.zip"
    _two_trip_feed(zp, u_weekdays_only=True)

    _stops, svc, meta = pr.harvest_one_gtfs(
        zp, "9", mode="all", national_dates=NATIONAL,
        weekday_bus_ids={"t"}, weekday_bus_served_ids={"t", "u"},
    )
    _, _, kept_only = pr.harvest_one_gtfs(
        zp, "9", mode="all", national_dates=NATIONAL, weekday_bus_ids={"t"},
    )

    assert meta[pr.SERVED_STOPS] == 3
    assert kept_only[pr.SERVED_STOPS] == 2  # the post-de-dup rank the ruling rejects
    assert svc.set_index("stop_id")["weekday"].to_dict() == {"9:A": 1, "9:B": 1}
