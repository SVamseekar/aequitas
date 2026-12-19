"""Synthetic GTFS tests for Netherlands WP-2: route geometry, topology, first/last service."""

from __future__ import annotations

from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import box

from aequitas.netherlands.network import (
    filter_routes,
    load_ovapi_network,
    operator_concentration,
    write_network_tables,
)
from aequitas.netherlands.process import (
    build_nl_areas,
    join_stops_to_buurt,
    load_buurt_polygons,
    load_ovapi_stop_times,
    load_ovapi_stops,
)

# One degree of latitude on a 6371 km sphere.
KM_PER_DEG_LAT = 111.19493

STOPS = {
    "A": (52.005, 5.005),  # gemeente GM1, urban, utrecht
    "B": (52.006, 5.006),  # gemeente GM1
    "C": (52.005, 5.105),  # gemeente GM2, rural, gelderland
    "X": (52.005, 5.205),  # Buitenland polygon: no gemeente
}


def _feed(path: Path, *, shapes: bool = True, shape_dist: bool = False, weekday: bool = True) -> Path:
    shape_rows = {
        True: (
            "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon,shape_dist_traveled\n"
            "short,0,52.00,5.00,0\nshort,1,52.01,5.00,2500\n"
            "long,0,52.00,5.00,0\nlong,1,52.04,5.00,8000\n"
        ),
        False: (
            "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon\n"
            "short,0,52.00,5.00\nshort,1,52.01,5.00\n"
            "long,1,52.02,5.00\nlong,0,52.00,5.00\nlong,2,52.04,5.00\n"
            "dot,0,52.00,5.00\n"
        ),
    }[shape_dist]
    dates = "service_id,date,exception_type\nsu,20260111,1\n"
    if weekday:
        dates += "wd,20260106,1\n"
    files = {
        "agency.txt": "agency_id,agency_name\nAG1,Alpha\nAG2,Beta\n",
        "routes.txt": (
            "route_id,agency_id,route_short_name,route_long_name,route_type\n"
            "cross,AG1,1,Cross,3\nlocal,AG1,2,Local,3\nbare,AG2,3,Bare,3\n"
            "abroad,AG2,4,Abroad,3\nrail,AG2,IC,Rail,2\n"
        ),
        "trips.txt": (
            "route_id,service_id,trip_id,shape_id\n"
            "cross,wd,c1,short\ncross,wd,c2,long\ncross,su,c3,long\n"
            "local,wd,l1,short\nbare,wd,b1,\nabroad,wd,x1,dot\nrail,wd,r1,long\n"
        ),
        "stop_times.txt": (
            "trip_id,stop_sequence,stop_id,departure_time\n"
            "c1,1,A,06:15:00\nc1,2,C,06:45:00\n"
            "c2,1,A,23:30:00\nc2,2,C,24:10:00\n"
            "c3,1,A,03:00:00\nc3,2,C,03:30:00\n"
            "l1,1,A,09:00:00\nl1,2,B,09:05:00\n"
            "b1,1,C,10:00:00\n"
            "x1,1,X,11:00:00\n"
            "r1,1,B,01:00:00\n"
        ),
        "stops.txt": "stop_id,stop_lat,stop_lon\n"
        + "".join(f"{sid},{lat},{lon}\n" for sid, (lat, lon) in STOPS.items()),
        "calendar_dates.txt": dates,
    }
    if shapes:
        files["shapes.txt"] = shape_rows
    with ZipFile(path, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return path


def _buurten() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "buurtcode": ["BU00010001", "BU00020001", "BU09989999"],
            "gemeentecode": ["GM0001", "GM0002", "GM0998"],
            "water": ["NEE", "NEE", "B"],
            "stedelijkheid_adressen_per_km2": [1, 5, -99997],
        },
        geometry=[box(5.0, 52.0, 5.01, 52.01), box(5.1, 52.0, 5.11, 52.01), box(5.2, 52.0, 5.21, 52.01)],
        crs="EPSG:4326",
    )


def _areas() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "buurt_code": ["BU00010001", "BU00020001", "BU00030001"],
            "gm_code": ["GM0001", "GM0002", "GM0003"],
            "region": ["utrecht", "gelderland", "zeeland"],
            "stedelijkheid": [1, 5, 3],
            "lat": [52.005, 52.005, 51.5],
            "lon": [5.005, 5.105, 3.8],
            "population": [1000.0, 500.0, 200.0],
        }
    )


@pytest.fixture
def polygons(tmp_path: Path) -> gpd.GeoDataFrame:
    gpkg = tmp_path / "wijkenbuurten.gpkg"
    _buurten().to_crs(28992).to_file(gpkg, layer="buurten", driver="GPKG")
    archive = tmp_path / "WijkBuurtkaart_test.zip"
    with ZipFile(archive, "w") as zf:
        zf.write(gpkg, arcname="WijkBuurtkaart_test/wijkenbuurten.gpkg")
    return load_buurt_polygons(archive)


def _routes(net: dict) -> pd.DataFrame:
    return net["route_geometries"].set_index("route_id")


def test_shape_length_is_haversine_of_longest_variant(tmp_path: Path) -> None:
    net = load_ovapi_network(_feed(tmp_path / "gtfs-nl.zip"), mode="bus")
    routes = _routes(net)
    assert routes.loc["cross", "length_km"] == pytest.approx(0.04 * KM_PER_DEG_LAT, rel=1e-4)
    assert routes.loc["cross", "min_length_km"] == pytest.approx(0.01 * KM_PER_DEG_LAT, rel=1e-4)
    assert routes.loc["cross", "n_shapes"] == 2
    assert routes.loc["local", "length_km"] == pytest.approx(0.01 * KM_PER_DEG_LAT, rel=1e-4)
    assert "rail" not in routes.index


def test_published_shape_distance_wins_over_haversine(tmp_path: Path) -> None:
    net = load_ovapi_network(_feed(tmp_path / "gtfs-nl.zip", shape_dist=True), mode="bus")
    routes = _routes(net)
    assert routes.loc["cross", "length_km"] == pytest.approx(8.0)
    assert routes.loc["local", "length_km"] == pytest.approx(2.5)


def test_route_without_usable_shape_has_null_length(tmp_path: Path) -> None:
    net = load_ovapi_network(_feed(tmp_path / "gtfs-nl.zip"), mode="bus")
    routes = _routes(net)
    # "bare" has no shape_id; "abroad" has a one-point shape. Neither is zero km.
    for route in ("bare", "abroad"):
        assert pd.isna(routes.loc[route, "length_km"])
        assert not routes.loc[route, "has_geometry"]
    assert len(net["route_length_km"]) == 2
    assert net["median_length_km"] == pytest.approx(0.025 * KM_PER_DEG_LAT, rel=1e-4)


def test_feed_without_shapes_keeps_every_length_null(tmp_path: Path) -> None:
    net = load_ovapi_network(_feed(tmp_path / "gtfs-nl.zip", shapes=False), mode="bus")
    routes = _routes(net)
    assert routes["length_km"].isna().all()
    assert net["route_length_km"] is None
    assert net["mean_length_km"] is None
    assert net["median_length_km"] is None
    assert routes.loc["cross", "stop_count"] == 2


def test_cross_gemeente_provincie_and_urban_rural(tmp_path: Path, polygons: gpd.GeoDataFrame) -> None:
    net = load_ovapi_network(
        _feed(tmp_path / "gtfs-nl.zip"), mode="bus", buurten=polygons, areas=_areas(),
    )
    routes = _routes(net)
    assert routes.loc["cross", "cross_gemeente"] and routes.loc["cross", "n_gemeenten"] == 2
    assert routes.loc["cross", "urban_rural_classification"] == "mixed"
    assert not routes.loc["local", "cross_gemeente"]
    assert routes.loc["local", "urban_rural_classification"] == "urban"
    assert routes.loc["local", "primary_region"] == "utrecht"
    assert routes.loc["bare", "urban_rural_classification"] == "rural"
    assert routes.loc["bare", "primary_region"] == "gelderland"
    # Only a Buitenland stop: no gemeente, so the flag is unknown rather than False.
    for col in ("cross_gemeente", "n_gemeenten", "primary_region", "urban_rural_classification"):
        assert pd.isna(routes.loc["abroad", col]), col
    assert net["n_cross_gemeente"] == 1
    assert net["pct_cross_gemeente"] == pytest.approx(100 / 3)

    buurt_counts = net["buurt_route_counts"].set_index("buurt_code")["route_count"].to_dict()
    assert buurt_counts == {"BU00010001": 2, "BU00020001": 2}
    prov = net["provincie_route_counts"].set_index("region")["route_count"].to_dict()
    assert prov == {"utrecht": 2, "gelderland": 2}


def test_without_polygons_topology_is_null(tmp_path: Path) -> None:
    net = load_ovapi_network(_feed(tmp_path / "gtfs-nl.zip"), mode="bus")
    routes = _routes(net)
    assert routes["cross_gemeente"].isna().all()
    assert routes["primary_region"].isna().all()
    assert net["n_cross_gemeente"] is None
    assert net["pct_cross_gemeente"] is None
    assert net["buurt_route_counts"] is None


def test_stop_join_leaves_unmatched_stops_null(polygons: gpd.GeoDataFrame) -> None:
    stops = pd.DataFrame(
        {"stop_id": list(STOPS), "stop_lat": [v[0] for v in STOPS.values()],
         "stop_lon": [v[1] for v in STOPS.values()]}
    )
    joined = join_stops_to_buurt(stops, polygons, _areas()).set_index("stop_id")
    assert joined.loc["A", "buurt_code"] == "BU00010001"
    assert joined.loc["C", "gm_code"] == "GM0002"
    assert joined.loc["C", "urban_rural"] == "rural"
    assert joined.loc["X"].isna().all()


def test_route_frequency_and_first_last_service(tmp_path: Path) -> None:
    net = load_ovapi_network(_feed(tmp_path / "gtfs-nl.zip"), mode="bus")
    freq = net["route_frequency"].set_index("route_id")
    assert freq.loc["cross", "n_trips_per_day"] == 2  # the Sunday trip is not a weekday trip
    assert freq.loc["cross", "first_service_min"] == 6 * 60 + 15
    assert freq.loc["cross", "last_service_min"] == 24 * 60 + 10
    assert freq.loc["local", "route_short_name"] == "2"
    assert freq.loc["local", "agency_name"] == "Alpha"
    assert net["route_frequency"].attrs["gtfs_reference_dates"]["gtfs-nl.zip"]["weekday"] == "2026-01-06"


def test_no_weekday_date_nulls_route_frequency(tmp_path: Path) -> None:
    net = load_ovapi_network(_feed(tmp_path / "gtfs-nl.zip", weekday=False), mode="bus")
    freq = net["route_frequency"]
    assert len(freq) == 4
    for col in ("n_trips_per_day", "first_service_min", "last_service_min"):
        assert freq[col].isna().all(), col


def _flex_feed(path: Path) -> Path:
    """Scheduled, hail-and-ride and request-stop trips, plus booking-rule and all-phone trips."""
    files = {
        "agency.txt": "agency_id,agency_name\nAG1,Alpha\n",
        "routes.txt": (
            "route_id,agency_id,route_short_name,route_long_name,route_type,continuous_pickup\n"
            "fixed,AG1,1,Fixed,3,\nhail,AG1,2,Hail and ride,3,0\n"
            "booked,AG1,Flex,U-flex Booked,3,\nphone,AG1,Flex,U-flex Phone,3,\n"
            "request,AG1,3,Request stops,3,\npartly,AG1,4,Some phone stops,3,\n"
        ),
        "trips.txt": (
            "route_id,service_id,trip_id,shape_id\n"
            "fixed,wd,t1,\nhail,wd,h1,\nbooked,wd,k1,\nphone,wd,p1,\n"
            "request,wd,q1,\npartly,wd,m1,\n"
        ),
        "stop_times.txt": (
            "trip_id,stop_sequence,stop_id,departure_time,pickup_type,drop_off_type,"
            "pickup_booking_rule_id\n"
            "t1,1,A,08:00:00,0,0,\nt1,2,B,08:10:00,,,\n"
            "h1,1,A,09:00:00,0,0,\n"
            "k1,1,A,05:00:00,0,0,rule1\nk1,2,B,05:10:00,0,0,\n"
            "p1,1,A,23:00:00,2,1,\np1,2,B,23:10:00,1,2,\n"
            "q1,1,C,10:00:00,0,0,\nq1,2,X,10:10:00,3,3,\n"
            "m1,1,C,11:00:00,0,0,\nm1,2,X,11:10:00,2,2,\n"
        ),
        "booking_rules.txt": "booking_rule_id,booking_type\nrule1,1\n",
        "stops.txt": "stop_id,stop_lat,stop_lon\n"
        + "".join(f"{sid},{lat},{lon}\n" for sid, (lat, lon) in STOPS.items()),
        "calendar_dates.txt": "service_id,date,exception_type\nwd,20260106,1\n",
    }
    with ZipFile(path, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return path


def test_on_demand_trips_are_not_departures(tmp_path: Path) -> None:
    net = load_ovapi_network(_flex_feed(tmp_path / "gtfs-nl.zip"), mode="bus")
    freq = net["route_frequency"].set_index("route_id")
    assert freq["n_trips_per_day"].dropna().to_dict() == {"fixed": 1, "hail": 1, "request": 1, "partly": 1}
    # The routes themselves stay on the network.
    assert set(_routes(net).index) == {"fixed", "hail", "booked", "phone", "request", "partly"}
    assert _routes(net).loc["booked", "stop_count"] == 2


def test_on_demand_trips_are_not_stop_visits(tmp_path: Path) -> None:
    feed = _flex_feed(tmp_path / "gtfs-nl.zip")
    service = load_ovapi_stop_times(feed, mode="bus").set_index("stop_id")
    # C and X are served only by the request-stop and partly-phone trips.
    assert service["weekday"].to_dict() == {"A": 2, "B": 1, "C": 2, "X": 2}
    assert service.loc["A", "first_dep"] == 8 * 60
    assert service.loc["A", "last_dep"] == 9 * 60
    assert service["evening"].sum() == 0


def test_ovapi_preserves_literal_na_stop_and_route_ids(tmp_path: Path) -> None:
    feed = tmp_path / "gtfs-nl.zip"
    with ZipFile(feed, "w") as zf:
        zf.writestr("routes.txt", "route_id,route_type\nNA,3\nrail,2\n")
        zf.writestr("trips.txt", "route_id,service_id,trip_id\nNA,wd,bus\nrail,wd,train\n")
        zf.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nNA,52,5\n001,52.01,5\nrail,52.02,5\n")
        zf.writestr(
            "stop_times.txt",
            "trip_id,stop_sequence,stop_id,departure_time\n"
            "bus,1,NA,08:00:00\nbus,2,001,08:10:00\ntrain,1,rail,08:00:00\n",
        )
        zf.writestr("calendar_dates.txt", "service_id,date,exception_type\nwd,20260106,1\n")
    assert set(load_ovapi_stops(feed, mode="bus")["stop_id"]) == {"NA", "001"}
    service = load_ovapi_stop_times(feed, mode="bus").set_index("stop_id")
    assert service["weekday"].to_dict() == {"NA": 1, "001": 1}


def test_stop_service_cache_with_old_gtfs_parser_is_rebuilt(tmp_path: Path) -> None:
    from aequitas.core.gtfs_calendar import write_cached_counts

    feed = _flex_feed(tmp_path / "gtfs-nl.zip")
    fresh = load_ovapi_stop_times(feed, mode="bus")
    stale = fresh.drop(columns=["stop_service_v3"]).assign(weekday=99, on_demand_excluded_v2=True)
    write_cached_counts(stale, tmp_path / "stop_service_bus.parquet", feed, {})
    assert load_ovapi_stop_times(feed, mode="bus")["weekday"].max() == 2


@pytest.mark.parametrize("weekday", [True, False])
def test_reference_weekday_is_stored_with_route_frequency(tmp_path: Path, weekday: bool) -> None:
    net = load_ovapi_network(_feed(tmp_path / "gtfs-nl.zip", weekday=weekday), mode="bus")
    paths = write_network_tables(net, tmp_path / "processed")
    stored = pd.read_parquet(paths["route_frequency"])["reference_weekday"]
    if weekday:
        assert stored.eq("2026-01-06").all()
    else:
        assert stored.isna().all()


def test_buurt_first_and_last_service_minutes(tmp_path: Path) -> None:
    feed = _feed(tmp_path / "gtfs-nl.zip")
    service = load_ovapi_stop_times(feed, mode="bus")
    stops = pd.DataFrame(
        {"stop_id": list(STOPS), "stop_lat": [v[0] for v in STOPS.values()],
         "stop_lon": [v[1] for v in STOPS.values()]}
    )
    built = build_nl_areas(areas=_areas(), stops=stops, stop_times=service).set_index("buurt_code")
    assert built.loc["BU00010001", "first_service_min"] == 6 * 60 + 15
    assert built.loc["BU00010001", "last_service_min"] == 23 * 60 + 30
    assert built.loc["BU00020001", "last_service_min"] == 24 * 60 + 10
    # No stop within 400 m: no first or last service, not minute zero.
    assert pd.isna(built.loc["BU00030001", "first_service_min"])
    assert pd.isna(built.loc["BU00030001", "last_service_min"])


def test_stop_service_cache_without_span_columns_is_rebuilt(tmp_path: Path) -> None:
    from aequitas.core.gtfs_calendar import write_cached_counts

    feed = _feed(tmp_path / "gtfs-nl.zip")
    fresh = load_ovapi_stop_times(feed, mode="bus")
    stale = fresh.drop(columns=["first_dep", "last_dep"])
    write_cached_counts(stale, tmp_path / "stop_service_bus.parquet", feed, {})
    assert {"first_dep", "last_dep"} <= set(load_ovapi_stop_times(feed, mode="bus").columns)


def test_regional_operator_concentration(tmp_path: Path, polygons: gpd.GeoDataFrame) -> None:
    net = load_ovapi_network(
        _feed(tmp_path / "gtfs-nl.zip"), mode="bus", buurten=polygons, areas=_areas(),
    )
    assert net["hhi"] == pytest.approx(5000.0)
    urban = operator_concentration(filter_routes(net["route_geometries"], urban_rural="urban"))
    assert urban["hhi"] == pytest.approx(10_000.0)
    assert urban["agencies"][0]["name"] == "Alpha"
    gelderland = operator_concentration(filter_routes(net["route_geometries"], region="gelderland"))
    # "bare" is all gelderland; "cross" ties one stop each and resolves alphabetically.
    assert gelderland["n_routes"] == 2
    nothing = operator_concentration(filter_routes(net["route_geometries"], region="drenthe"))
    assert nothing["hhi"] is None
    assert nothing["n_routes"] == 0


def test_write_network_tables(tmp_path: Path, polygons: gpd.GeoDataFrame) -> None:
    net = load_ovapi_network(
        _feed(tmp_path / "gtfs-nl.zip"), mode="bus", buurten=polygons, areas=_areas(),
    )
    paths = write_network_tables(net, tmp_path / "processed")
    assert paths["route_geometries"].name == "route_geometries_bus.parquet"
    back = pd.read_parquet(paths["route_geometries"]).set_index("route_id")
    assert pd.isna(back.loc["bare", "length_km"])
    assert pd.isna(back.loc["abroad", "cross_gemeente"])
    assert {"route_frequency", "stop_buurt", "buurt_route_counts", "provincie_route_counts"} <= set(paths)
