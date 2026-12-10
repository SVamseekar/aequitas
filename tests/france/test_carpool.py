"""FR-07b: carpool (covoiturage) GTFS routes never count as bus or public transport.

Evidence and the national list: docs/plan/research/20261210-fr-carpool.md.
"""

import json
from pathlib import Path
from zipfile import ZipFile

import duckdb
import pandas as pd

from aequitas.france import process as pr
from aequitas.france.constants import (
    ALL_PT_ROUTE_TYPES,
    BUS_ROUTE_TYPES,
    CARPOOL_REASON,
    CARPOOL_ROUTE_TYPE,
)
from aequitas.france.feed_selection import CARPOOL_ONLY_REASON, select_nap_feeds
from aequitas.france.gtfs_repair import Audit, ScheduleFeed, carpool_routes
from aequitas.france.network import _scan_feed
from aequitas.france.warehouse import build_france_warehouse

WEEKDAY = "2026-12-08"
CALENDAR = (
    "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
    "s,1,1,1,1,1,0,0,20261201,20261231\n"
)
STOPS = (
    "stop_id,stop_name,stop_lat,stop_lon\n"
    "A,Gare,48.80,2.30\nB,Mairie,48.81,2.31\nC,Parking covoit,48.90,2.40\nD,Centre,48.91,2.41\n"
)
# Grand Reims shape: one regional feed, a bus agency plus an Ecov carpool agency (PAN 83634).
MIXED_AGENCY = (
    "agency_id,agency_name,agency_url,agency_timezone\n"
    "BUS,Citura,https://example.test,Europe/Paris\n"
    "ECOV,Grand Reims Mobilités Covoit,https://example.test,Europe/Paris\n"
)
MIXED_ROUTES = (
    "route_id,agency_id,route_short_name,route_long_name,route_desc,route_type\n"
    "bus1,BUS,1,Gare - Mairie,,3\n"
    "ECOV:36,ECOV,Grand Reims Nord,Grand Reims Nord,"
    "Ligne de covoiturage sans réservation.,3\n"
)
MIXED_TRIPS = "route_id,service_id,trip_id\nbus1,s,b1\nECOV:36,s,c1\n"
MIXED_TIMES = (
    "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
    "b1,A,1,08:00:00,08:00:00\nb1,B,2,08:10:00,08:10:00\n"
    "c1,C,1,06:00:00,06:00:00\nc1,D,2,06:20:00,06:20:00\n"
)
# Grenoble shape: carpool-only feed, route_type 3, no route_desc, 15-minute frequencies (PAN 81617).
GRENOBLE_AGENCY = (
    "agency_id,agency_name,agency_url,agency_timezone\n"
    "MCO,Mobilités M - Covoit Lignes +,https://www.mobilites-m.fr/,Europe/Paris\n"
)
GRENOBLE_ROUTES = (
    "agency_id,route_id,route_short_name,route_long_name,route_type\n"
    "MCO,18,GRES,Gresivaudan - Grenoble,3\n"
)
GRENOBLE_FREQUENCIES = (
    "trip_id,start_time,end_time,headway_secs,exact_times\nc1,06:00:00,21:00:00,900,0\n"
)


def _zip(path: Path, **tables: str) -> Path:
    with ZipFile(path, "w") as zf:
        for name, rows in tables.items():
            zf.writestr(f"{name}.txt", rows)
    return path


def _mixed(path: Path) -> Path:
    return _zip(
        path, agency=MIXED_AGENCY, routes=MIXED_ROUTES, trips=MIXED_TRIPS, stops=STOPS,
        stop_times=MIXED_TIMES, calendar=CALENDAR,
    )


def _grenoble(path: Path) -> Path:
    return _zip(
        path, agency=GRENOBLE_AGENCY, routes=GRENOBLE_ROUTES,
        trips="route_id,service_id,trip_id\n18,s,c1\n", stops=STOPS,
        stop_times="trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
        "c1,C,1,06:00:00,06:00:00\nc1,D,2,06:20:00,06:20:00\n",
        calendar=CALENDAR, frequencies=GRENOBLE_FREQUENCIES,
    )


def test_carpool_route_type_is_outside_every_france_mode() -> None:
    assert CARPOOL_ROUTE_TYPE not in ALL_PT_ROUTE_TYPES
    assert CARPOOL_ROUTE_TYPE not in BUS_ROUTE_TYPES


def test_carpool_rule_uses_route_desc_and_agency_not_stop_names() -> None:
    routes = pd.DataFrame({
        "route_id": ["bus1", "ECOV:36", "blabla", "nantes"],
        "agency_id": ["BUS", "ECOV", "BBC", "BUS"],
        "route_long_name": [
            "Gare - Mairie", "Grand Reims Nord",
            # BlaBlaCar Bus is a coach; "Carpooling Stop" is only a stop name (PAN 52605).
            "Paris - Bercy-Seine Bus Station > Agen - Carpooling Stop", "Remouillé - Nantes",
        ],
        "route_desc": ["", "", "", "Ligne de covoiturage sans réservation."],
        "route_type": ["3", "3", "3", "1550"],
    })
    agency = pd.DataFrame({
        "agency_id": ["BUS", "ECOV", "BBC"],
        "agency_name": ["Citura", "Grand Reims Mobilités Covoit", "BlaBlaCar Bus"],
    })

    evidence = carpool_routes(routes, agency)

    assert evidence.to_dict() == {1: "agency_name", 3: "route_desc"}


def test_carpool_rule_single_agency_without_agency_id() -> None:
    routes = pd.DataFrame({"route_id": ["18"], "route_type": ["3"]})
    agency = pd.DataFrame({"agency_name": ["Mobilités M - Covoit Lignes +"]})

    assert carpool_routes(routes, agency).to_dict() == {0: "agency_name"}
    assert carpool_routes(routes, pd.DataFrame()).empty


def test_carpool_repair_reclassifies_routes_and_records_reason(tmp_path: Path) -> None:
    audit: Audit = {}
    with ScheduleFeed(_mixed(tmp_path / "83634.zip")) as feed:
        feed.repair(audit)
        routes = feed.table("routes.txt").set_index("route_id")["route_type"]
        with feed.open(feed.members["routes.txt"]) as fh:
            reread = pd.read_csv(fh, dtype=str, keep_default_na=False)

    assert routes.to_dict() == {"bus1": "3", "ECOV:36": str(CARPOOL_ROUTE_TYPE)}
    assert reread.set_index("route_id")["route_type"].to_dict() == routes.to_dict()
    assert audit["carpool_routes"] == {
        "routes.txt": 1, "reason": CARPOOL_REASON, "routes": [["ECOV:36", "3", "route_desc"]],
    }


def test_carpool_repair_leaves_other_feeds_untouched(tmp_path: Path) -> None:
    audit: Audit = {}
    path = _zip(
        tmp_path / "bus.zip", agency=MIXED_AGENCY.splitlines()[0] + "\nBUS,Citura,https://x.test,Europe/Paris\n",
        routes="route_id,agency_id,route_type\nbus1,BUS,3\n",
        trips="route_id,service_id,trip_id\nbus1,s,b1\n", stops=STOPS,
        stop_times=MIXED_TIMES.splitlines()[0] + "\nb1,A,1,08:00:00,08:00:00\n", calendar=CALENDAR,
    )
    with ScheduleFeed(path) as feed:
        feed.repair(audit)
        assert feed.members["routes.txt"] not in feed._repaired
    assert "carpool_routes" not in audit


def test_carpool_trips_leave_bus_and_all_mode_route_scan(tmp_path: Path) -> None:
    dates = {"weekday": WEEKDAY, "saturday": None, "sunday": None}
    mixed = _mixed(tmp_path / "83634.zip")
    grenoble = _grenoble(tmp_path / "81617.zip")
    for mode in ("bus", "all"):
        out = _scan_feed(mixed, dates, False, mode, repair=True)
        assert set(out["routes"]["route_id"]) == {"bus1"}
        assert set(out["trips"].reset_index()["trip_id"]) == {"b1"}
        # 06:00-21:00 every 15 min is 60 departures/day before FR-07b; now none.
        assert _scan_feed(grenoble, dates, False, mode, repair=True)["routes"].empty


def test_carpool_stops_and_service_leave_harvest(tmp_path: Path) -> None:
    dates = {"weekday": WEEKDAY, "saturday": None, "sunday": None}
    mixed = _mixed(tmp_path / "83634.zip")
    for mode in ("bus", "all"):
        stops, svc, meta = pr.harvest_one_gtfs(
            mixed, "83634", mode=mode, national_dates=dates, repair=True,
        )
        assert set(stops["stop_id"]) == {"83634:A", "83634:B"}
        assert set(svc["stop_id"]) == {"83634:A", "83634:B"}
        assert int(svc["weekday"].sum()) == 2
        assert meta["n_routes"] == 1


def test_carpool_routes_leave_weekend_reference_counts(tmp_path: Path) -> None:
    counts = pr._nap_reference_counts(_mixed(tmp_path / "83634.zip"), "bus")
    assert int(counts.loc[pd.Timestamp(WEEKDAY)]) == 1
    assert pr._nap_reference_counts(_grenoble(tmp_path / "81617.zip"), "all").empty


def test_carpool_only_feed_is_excluded_with_reason_and_listed(tmp_path: Path) -> None:
    folder = tmp_path / "nap_gtfs"
    folder.mkdir()
    _grenoble(folder / "81617.zip")
    _mixed(folder / "83634.zip")
    (tmp_path / "nap_gtfs_catalog.json").write_text(json.dumps([
        {"resource_id": rid, "is_available": True} for rid in (81617, 83634)
    ]))

    selection = select_nap_feeds(folder)

    assert [p.name for p in selection.paths] == ["83634.zip"]
    assert selection.records["81617.zip"]["reason"] == CARPOOL_ONLY_REASON
    assert selection.records["83634.zip"]["reference_day_departures"] == 1
    table = pr.carpool_route_table(selection.records)
    columns = ["feed", "route_id", "published_route_type", "evidence_field"]
    assert table[columns].values.tolist() == [
        ["81617", "18", "3", "agency_name"], ["83634", "ECOV:36", "3", "route_desc"],
    ]
    assert table["feed_reason"].iloc[0] == CARPOOL_ONLY_REASON
    assert pd.isna(table["feed_reason"].iloc[1])
    assert table["mode"].eq("carpool").all()
    assert table["weekday_trips"].isna().all()
    assert table["weekday_trips_reason"].eq(pr.CARPOOL_TRIPS_REASON).all()
    assert table["reason"].eq(CARPOOL_REASON).all()


# FR-07d: the carpool audit table is saved to the France warehouse.
CARPOOL_SCHEMA = {
    "feed": "VARCHAR", "route_id": "VARCHAR", "published_route_type": "VARCHAR",
    "evidence_field": "VARCHAR", "mode": "VARCHAR", "reason": "VARCHAR",
    "feed_reason": "VARCHAR", "weekday_trips": "BIGINT", "weekday_trips_reason": "VARCHAR",
}
BUS_ONLY_ROUTES = "route_id,agency_id,route_short_name,route_long_name,route_type\nbus1,BUS,1,G,3\n"


def _carpool_table_in_warehouse(tmp_path: Path, table: pd.DataFrame) -> tuple[dict, list]:
    areas = pd.DataFrame({
        "iris_code": [f"{i:09d}" for i in range(20)], "region": "bretagne",
        "urban_rural": ["urban", "rural"] * 10, "population": 100, "lat": 48.0, "lon": -1.0,
        "name": "Test IRIS", "fedi_score": range(20),
        "fedi_decile": [i % 10 + 1 for i in range(20)],
        "trips_per_capita": [i / 10 for i in range(20)], "within_400m": True,
        "evening_isolated": False,
    })
    path = build_france_warehouse(
        {"bus": areas}, tmp_path / "fr.duckdb", extras_by_mode={"bus": {"carpool_routes": table}},
    )
    with duckdb.connect(str(path), read_only=True) as db:
        schema = dict(db.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = 'carpool_routes' ORDER BY ordinal_position"
        ).fetchall())
        rows = db.execute(
            "SELECT feed, route_id, published_route_type, evidence_field, mode, weekday_trips, "
            "weekday_trips_reason FROM carpool_routes ORDER BY feed, route_id"
        ).fetchall()
    return schema, rows


def test_carpool_routes_table_is_written_to_warehouse(tmp_path: Path) -> None:
    folder = tmp_path / "nap_gtfs"
    folder.mkdir()
    _grenoble(folder / "81617.zip")
    _mixed(folder / "83634.zip")
    table = pr.carpool_route_table(select_nap_feeds(folder).records)

    schema, rows = _carpool_table_in_warehouse(tmp_path, table)

    assert schema == CARPOOL_SCHEMA
    assert rows == [
        ("81617", "18", "3", "agency_name", "carpool", None, pr.CARPOOL_TRIPS_REASON),
        ("83634", "ECOV:36", "3", "route_desc", "carpool", None, pr.CARPOOL_TRIPS_REASON),
    ]


def test_carpool_routes_table_exists_empty_and_typed_without_carpool(tmp_path: Path) -> None:
    folder = tmp_path / "nap_gtfs"
    folder.mkdir()
    _zip(
        folder / "1.zip", agency=MIXED_AGENCY, routes=BUS_ONLY_ROUTES,
        trips="route_id,service_id,trip_id\nbus1,s,b1\n", stops=STOPS,
        stop_times=MIXED_TIMES, calendar=CALENDAR,
    )
    table = pr.carpool_route_table(select_nap_feeds(folder).records)
    assert table.empty

    schema, rows = _carpool_table_in_warehouse(tmp_path, table)

    assert schema == CARPOOL_SCHEMA
    assert rows == []
