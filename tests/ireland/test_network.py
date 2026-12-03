"""IE-2 route geometry, scheduled reference service and county scope."""

import csv
from io import StringIO
from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import box

from aequitas.core.gtfs_calendar import REFERENCE_DATES
from aequitas.ireland.constants import COUNTY_NAME_BY_SLUG
from aequitas.ireland.network import load_tfi_network
from aequitas.ireland.process import load_tfi_stop_times_sample


def _csv(rows: list[tuple]) -> str:
    body = StringIO()
    csv.writer(body).writerows(rows)
    return body.getvalue()


@pytest.fixture
def geographies(tmp_path: Path) -> None:
    slugs = ["dublin", "meath", *sorted(COUNTY_NAME_BY_SLUG.keys() - {"dublin", "meath"})]
    gpd.GeoDataFrame(
        {"COUNTY_SLUG": slugs},
        geometry=[
            box(-6.35, 53.2, -6.0, 53.5), box(-6.75, 53.2, -6.35, 53.5),
            *(box(-9.9 + i * .1, 52, -9.85 + i * .1, 52.05) for i in range(24)),
        ],
        crs=4326,
    ).to_file(tmp_path / "counties_2019.geojson")
    gpd.GeoDataFrame(
        {"SA_GUID_2022": ["A", "B"], "SA_NUTS1": ["IE0", "IE0"]},
        geometry=[box(-6.35, 53.2, -6.0, 53.5), box(-6.75, 53.2, -6.35, 53.5)],
        crs=4326,
    ).to_file(tmp_path / "sa_2022.geojson")
    (tmp_path / "saps_2022.csv").write_text("GUID,UR_Category\nA,1\nB,6\n")


@pytest.fixture
def files() -> dict[str, str]:
    trips = [
        ("01", "regular", "001", "01"),
        ("01", "regular", "request", "01"),
        ("01", "removed", "removed", "01"),
        ("01", "holiday", "holiday", "01"),
        ("02", "added", "freq", ""),
        ("02", "other", "other", ""),
        ("03", "regular", "short", "degenerate"),
        ("04", "sunday", "sunday", ""),
        ("05", "regular", "cross-border", "border"),
        ("06", "regular", "booked", "01"),
        ("07", "regular", "phone", "01"),
        ("08", "regular", "foreign", "border"),
        ("09", "regular", "partial-phone", "absent"),
    ]
    times = [
        ("001", "001", 1, "08:00:00", "", "", ""),
        ("001", "002", 2, "08:30:00", "", "", ""),
        ("request", "001", 1, "24:05:00", "3", "", ""),
        ("request", "001", 2, "24:15:00", "3", "", ""),
        ("removed", "001", 1, "04:00:00", "", "", ""),
        ("holiday", "001", 1, "04:00:00", "", "", ""),
        ("freq", "002", 1, "05:00:00", "", "", ""),
        ("freq", "002", 2, "05:10:00", "", "", ""),
        ("other", "002", 1, "03:00:00", "", "", ""),
        ("short", "001", 1, "09:00:00", "", "", ""),
        ("sunday", "002", 1, "10:00:00", "", "", ""),
        ("cross-border", "NI", 1, "06:00:00", "", "", ""),
        ("cross-border", "001", 2, "07:00:00", "", "", ""),
        ("booked", "001", 1, "03:00:00", "", "", "book-first"),
        ("foreign", "NI", 1, "02:00:00", "", "", ""),
    ]
    # Exactly 90% phone booking excludes one trip. An isolated phone stop does not.
    times.extend(("phone", "001", i, "03:00:00", "", "2" if i < 10 else "", "")
                 for i in range(1, 11))
    times.extend(("partial-phone", "002", i, "13:00:00", "2" if i == 1 else "", "", "")
                 for i in range(1, 3))
    return {
        "agency": "agency_id,agency_name\n001,Operator A\n002,Operator B\n",
        "routes": _csv([
            ("route_id", "agency_id", "route_short_name"),
            *((f"{i:02}", "001" if i % 2 else "002", f"R{i}") for i in range(1, 10)),
        ]),
        "stops": "stop_id,stop_lat,stop_lon\n001,53.4,-6.2\n002,53.4,-6.6\nNI,53.6,-6.2\n",
        "trips": _csv([("route_id", "service_id", "trip_id", "shape_id"), *trips]),
        "calendar": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "regular,0,1,0,0,0,0,0,20260106,20260106\n"
            "removed,0,1,0,0,0,0,0,20260106,20260106\n"
        ),
        "calendar_dates": (
            "service_id,date,exception_type\n"
            "removed,20260106,2\nadded,20260106,1\nother,20260107,1\n"
            "holiday,20260101,1\nsunday,20260111,1\n"
        ),
        "frequencies": "trip_id,start_time,end_time,headway_secs\nfreq,10:00:00,11:00:00,1200\n",
        "stop_times": _csv([
            ("trip_id", "stop_id", "stop_sequence", "departure_time",
             "pickup_type", "drop_off_type", "pickup_booking_rule_id"),
            *times,
        ]),
        "shapes": (
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
            "01,53.4,-6.2,1\nborder,53.4,-6.2,2\n01,53.4,-6.6,3\n"
            "01,53.45,-6.4,2\nborder,53.6,-6.2,1\n"
            "degenerate,53.4,-6.2,1\ndegenerate,53.4,-6.2,2\n"
        ),
    }


def _write_feed(path: Path, files: dict[str, str]) -> Path:
    with ZipFile(path, "w") as zf:
        for member, data in files.items():
            zf.writestr(f"nested/{member}.txt", data)
    return path


@pytest.mark.usefixtures("geographies")
def test_reference_weekday_scope_booking_and_b4(tmp_path: Path, files: dict[str, str]) -> None:
    path = _write_feed(tmp_path / "tfi.zip", files)
    net = load_tfi_network(path)
    freq = net["route_frequency"].set_index("route_id")
    service = load_tfi_stop_times_sample(path).set_index("stop_id")
    assert freq.attrs[REFERENCE_DATES] == service.attrs[REFERENCE_DATES] == {
        path.name: {"weekday": "2026-01-06", "saturday": None, "sunday": "2026-01-11"},
    }
    assert freq["n_trips_per_day"].to_dict() == {"01": 2, "02": 3, "03": 1, "04": 0,
                                               "05": 1, "09": 1}
    assert freq["first_service_min"].dropna().to_dict() == {
        "01": 480, "02": 600, "03": 540, "05": 420, "09": 780,
    }
    assert freq["last_service_min"].dropna().to_dict() == {
        "01": 1455, "02": 650, "03": 540, "05": 420, "09": 780,
    }
    assert [route["route_id"] for route in net["top_routes"]] == ["02", "01", "03", "05", "09"]
    assert net["bottom_routes"] == []
    assert service[["weekday", "evening", "sunday"]].to_dict("index") == {
        "001": {"weekday": 5, "evening": 2, "sunday": 0},
        "002": {"weekday": 9, "evening": 0, "sunday": 1},
    }


@pytest.mark.usefixtures("geographies")
def test_route_geometry_density_and_county_hhi(tmp_path: Path, files: dict[str, str]) -> None:
    net = load_tfi_network(_write_feed(tmp_path / "tfi.zip", files))
    routes = net["route_geometries"].set_index("route_id")
    assert net["n_routes"] == 6
    assert routes["length_km"].dropna().to_dict() == {
        "01": pytest.approx(28.75, abs=.15), "05": pytest.approx(11.12, abs=.03),
    }
    assert routes.loc["01", "agency_id"] == "001"
    assert routes.loc["01", "agency_name"] == "Operator A"
    assert routes.loc["01", "stop_count"] == 2
    assert routes.loc["01", "cross_county"]
    assert routes.loc["01", "urban_rural_classification"] == "mixed"
    assert routes.loc["02", "urban_rural_classification"] == "rural"
    assert routes.loc["04", "urban_rural_classification"] == "rural"
    assert not routes.loc["03", "has_geometry"]
    assert net["n_cross_la"] == 1
    assert net["pct_cross_la"] == pytest.approx(100 / 6)
    assert net["densest_county"] in {"dublin", "meath"}
    counts = net["county_route_counts"].set_index("region")["route_count"]
    assert counts[["dublin", "meath", "cork"]].to_dict() == {"dublin": 3, "meath": 4, "cork": 0}
    assert net["sa_route_counts"].set_index("sa_code")["route_count"].to_dict() == {"a": 3, "b": 4}
    assert net["county_hhi"]["dublin"]["hhi"] == 10_000
    assert net["county_hhi"]["meath"]["hhi"] == 5_000
    assert net["county_hhi"]["cork"]["hhi"] is None
    assert net["stop_count_distribution"]["median"] == 1
    assert net["stop_count_histogram"]["n"] == len(routes)


def test_missing_geometry_and_weekday_are_nullable(tmp_path: Path, files: dict[str, str]) -> None:
    files.pop("calendar")
    files.pop("shapes")
    files["calendar_dates"] = "service_id,date,exception_type\nsunday,20260111,1\n"
    path = _write_feed(tmp_path / "tfi.zip", files)
    net = load_tfi_network(path)
    assert net["route_length_km"] is None
    assert net["pct_cross_la"] is None and net["county_hhi"] is None
    assert net["route_geometries"]["length_km"].isna().all()
    assert net["route_geometries"]["urban_rural_classification"].isna().all()
    assert net["route_frequency"]["n_trips_per_day"].isna().all()
    assert net["top_routes"] == net["bottom_routes"] == []
    assert pd.isna(load_tfi_stop_times_sample(path).loc[0, "weekday"])


def test_single_route_keeps_unavailable_distribution_stats_null(
    tmp_path: Path, files: dict[str, str],
) -> None:
    files["routes"] = "route_id,agency_id,route_short_name\n01,001,R1\n"
    net = load_tfi_network(_write_feed(tmp_path / "tfi.zip", files))
    assert net["n_routes"] == net["stop_count_histogram"]["n"] == 1
    distribution = net["stop_count_distribution"]
    assert distribution["median"] == 2
    assert distribution["std"] is None and distribution["cv"] is None


@pytest.mark.usefixtures("geographies")
def test_rankings_do_not_repeat_routes(tmp_path: Path, files: dict[str, str]) -> None:
    files["trips"] = files["trips"].replace("04,sunday,sunday", "04,regular,sunday")
    net = load_tfi_network(_write_feed(tmp_path / "tfi.zip", files))
    assert [r["route_id"] for r in net["top_routes"]] == ["02", "01", "03", "04", "05"]
    assert [r["route_id"] for r in net["bottom_routes"]] == ["09"]
