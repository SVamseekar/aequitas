"""France verifier carpool rule (docs/plan/research/20261210-fr-carpool.md), tiny GTFS fixtures."""

from datetime import date
from pathlib import Path
from zipfile import ZipFile

import duckdb
import pytest

from aequitas.verify.france import a7, carpool, pan_stops, routes
from aequitas.verify.france.area import _extract_archive

STOPS = (
    "stop_id,stop_lat,stop_lon\n"
    "bus_a,48.0,2.0\nbus_b,48.01,2.0\ncar_a,48.02,2.0\ncar_b,48.03,2.0\n"
)
TRIPS = "trip_id,route_id,service_id\nt_bus,bus,w\nt_car,car,w\n"
TIMES = (
    "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
    "t_bus,bus_a,1,08:00:00,08:00:00\nt_bus,bus_b,2,08:05:00,08:05:00\n"
    "t_car,car_a,1,08:00:00,08:00:00\nt_car,car_b,2,08:05:00,08:05:00\n"
)
CALENDAR = (
    "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
    "w,1,1,1,1,1,0,0,20261101,20261231\n"
)


def _feed(path: Path, routes_txt: str, agency_txt: str | None) -> Path:
    with ZipFile(path, "w") as z:
        z.writestr("routes.txt", routes_txt)
        if agency_txt is not None:
            z.writestr("agency.txt", agency_txt)
        z.writestr("stops.txt", STOPS)
        z.writestr("trips.txt", TRIPS)
        z.writestr("stop_times.txt", TIMES)
        z.writestr("calendar.txt", CALENDAR)
    return path


# Reims ECOV-style: route_desc evidence, ordinary agency name.
DESC_ROUTES = (
    "route_id,agency_id,route_short_name,route_long_name,route_desc,route_type\n"
    "bus,A,1,Centre - Gare,,3\n"
    "car,A,ECOV:36,Grand Reims Nord,LIGNE DE COVOITURAGE sans réservation,3\n"
)
TWO_AGENCIES = "agency_id,agency_name,agency_url,agency_timezone\nA,Bus Ville,u,Europe/Paris\n"
# Grenoble 81617-style: agency_name evidence, single agency, routes without agency_id.
AGENCY_ROUTES = (
    "route_id,route_short_name,route_long_name,route_type\n"
    "bus,GRES,Gresivaudan - Grenoble,3\n"
    "car,VOIR,Pays Voironnais - Grenoble,3\n"
)


def test_route_desc_matches_singular_and_plural_case_insensitive() -> None:
    routes_rows = [
        {"route_id": "a", "route_desc": "Ligne de covoiturage sans réservation"},
        {"route_id": "b", "route_desc": "Les LIGNES DE COVOITURAGE du réseau"},
        {"route_id": "c", "route_desc": "Ligne express"},
        {"route_id": "d", "route_desc": None},
    ]
    agencies = [{"agency_id": "x", "agency_name": "Réseau Bus"}]
    assert carpool.carpool_route_ids(routes_rows, agencies) == {"a", "b"}


def test_agency_name_matches_by_id_and_as_single_agency() -> None:
    agencies = [
        {"agency_id": "ECOV", "agency_name": "Grand Reims Mobilités Covoit"},
        {"agency_id": "BUS", "agency_name": "Citura"},
    ]
    routes_rows = [
        {"route_id": "r1", "agency_id": "ECOV"},
        {"route_id": "r2", "agency_id": "BUS"},
        {"route_id": "r3", "agency_id": ""},  # two agencies, none named: no evidence
    ]
    assert carpool.carpool_route_ids(routes_rows, agencies) == {"r1"}
    single = [{"agency_id": "", "agency_name": "Mobilités M - Covoit Lignes +"}]
    assert carpool.carpool_route_ids([{"route_id": "17"}], single) == {"17"}
    assert carpool.carpool_route_ids([{"route_id": "77"}], [{"agency_name": "Covoit'ici"}]) == {
        "77"
    }


def test_blablacar_bus_stop_and_route_names_are_not_evidence(tmp_path: Path) -> None:
    feed = _feed(
        tmp_path / "52605.zip",
        "route_id,agency_id,route_short_name,route_long_name,route_desc,route_type\n"
        "bb,BBC,,Paris - Agen - Carpooling Stop,Covoiturage Stop service,3\n",
        "agency_id,agency_name,agency_url,agency_timezone\n"
        "BBC,BlaBlaCar Bus,u,Europe/Paris\n",
    )
    with ZipFile(feed) as z:
        assert carpool.carpool_routes_in_archive(z) == frozenset()
    rows = [{"route_id": "x", "route_short_name": "Covoiturage", "route_long_name": "covoit"}]
    assert carpool.carpool_route_ids(rows, [{"agency_id": "", "agency_name": "Bus"}]) == set()


SINGLE_COVOIT = "agency_name,agency_url,agency_timezone\nMobilités M - Covoit Lignes +,u,E\n"


@pytest.mark.parametrize(
    ("routes_txt", "agency_txt", "expected"),
    [(DESC_ROUTES, TWO_AGENCIES, {"car"}), (AGENCY_ROUTES, SINGLE_COVOIT, {"bus", "car"})],
)
def test_archive_rule_on_feed_shapes(
    tmp_path: Path, routes_txt: str, agency_txt: str, expected: set[str],
) -> None:
    with ZipFile(_feed(tmp_path / "f.zip", routes_txt, agency_txt)) as z:
        assert carpool.carpool_routes_in_archive(z) == expected


def test_pan_stops_drops_carpool_stops(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "83634.zip", DESC_ROUTES, TWO_AGENCIES)
    export = {s: (48.0, 2.0) for s in ("bus_a", "bus_b", "car_a", "car_b")}
    with ZipFile(feed) as z:
        got = pan_stops.measure_feed(z, export, "20261208")
    assert got is not None
    assert (got.export, got.bus_any_service, got.reference_date) == (4, 2, 2)


def test_area_feed_routes_null_carpool_route_type(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "83634.zip", DESC_ROUTES, TWO_AGENCIES)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    db = duckdb.connect()
    _extract_archive(db, feed, scratch, calendar_only=True)
    got = dict(db.sql("SELECT route_id, route_type FROM feed_routes").fetchall())
    assert got == {"bus": "3", "car": None}


def test_route_members_null_carpool_route_type(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "81617.zip", AGENCY_ROUTES, SINGLE_COVOIT)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    db = duckdb.connect()
    routes._feed_members(db, feed, scratch)
    got = db.sql("SELECT route_id, route_type FROM route_raw_routes ORDER BY 1").fetchall()
    assert got == [("bus", None), ("car", None)]


def test_a7_bus_km_drops_carpool_trips(tmp_path: Path) -> None:
    window = (date(2026, 12, 7), date(2026, 12, 7))
    with_car = _feed(tmp_path / "with.zip", DESC_ROUTES, TWO_AGENCIES)
    bus_only = _feed(
        tmp_path / "bus.zip", DESC_ROUTES.replace("LIGNE DE COVOITURAGE", "Ligne"), TWO_AGENCIES,
    )
    km_carpool, _ = a7._feed_bus_km(with_car, window)
    km_bus, _ = a7._feed_bus_km(bus_only, window)
    assert km_bus > km_carpool > 0
    # Same 0.01 degree leg each; Lambert-93 scale differs slightly by latitude.
    assert km_carpool == pytest.approx(km_bus / 2, rel=1e-4)


def test_rule_uses_word_boundaries_as_the_spec() -> None:
    routes_rows = [{"route_id": "a", "route_desc": "Lignes de covoiturages partagés"}]
    assert carpool.carpool_route_ids(routes_rows, [{"agency_name": "Réseau Bus"}]) == set()
    assert carpool.carpool_route_ids([{"route_id": "e"}], [{"agency_name": "Ecovoit Bus"}]) == set()
