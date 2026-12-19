"""Edge cases of the read-once GTFS tables."""

import os
from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import pandas as pd
from shapely.geometry import box

from aequitas.core.config import PipelineConfig
from aequitas.core.gtfs_calendar import stop_visit_store
from aequitas.core.gtfs_tables import feed_tables
from aequitas.ingestion.bods import load_bods_trips
from aequitas.processing import route_geometry
from aequitas.processing.service_quality import _stream_stop_times


def make_zip(path: Path, **members: str) -> Path:
    with ZipFile(path, "w") as zf:
        for name, content in members.items():
            zf.writestr(f"{name}.txt", content)
    return path


def test_short_row_is_padded_with_nulls(tmp_path: Path) -> None:
    feed = make_zip(
        tmp_path / "f.zip", stop_times="trip_id,stop_id,departure_time\nT,S\nU,V,08:00:00\n",
    )
    with ZipFile(feed) as zf, feed_tables(zf) as store:
        store.stop_times(zf, "stop_times.txt")
        rows = store.db.execute(
            "SELECT trip_id, stop_id, sec FROM stop_times ORDER BY row_id"
        ).fetchall()
    assert rows == [("T", "S", None), ("U", "V", 28800)]


def test_blank_line_is_still_skipped(tmp_path: Path) -> None:
    feed = make_zip(tmp_path / "f.zip", trips="trip_id,service_id\na,s\n\nb,s\n\n")
    with ZipFile(feed) as zf, feed_tables(zf) as store:
        assert store.text_table(zf, "trips.txt").fetchall() == [("a", "s"), ("b", "s")]


def test_leading_zero_trip_id_survives_geometry_join(tmp_path: Path) -> None:
    (tmp_path / "bods").mkdir()
    feed = make_zip(
        tmp_path / "bods" / "bods_gtfs_all.zip",
        routes="route_id,agency_id,route_short_name,route_long_name,route_type\n1,a,x,y,3\n",
        # The blank ids used to turn the numeric columns into floats.
        trips="route_id,service_id,trip_id,shape_id\n1,s,01,007\n1,s,,\n",
        shapes=(
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
            "007,51.5,-0.1,1\n007,51.6,-0.1,2\n"
        ),
        stop_times=(
            "trip_id,stop_id,stop_sequence,departure_time\n01,A,1,08:00:00\n01,B,2,08:10:00\n"
        ),
        stops="stop_id,stop_lat,stop_lon\nA,51.5,-0.1\nB,51.6,-0.1\n",
    )
    trips = load_bods_trips(feed)
    assert trips["trip_id"].iloc[0] == "01"
    assert trips["shape_id"].iloc[0] == "007"

    boundaries = gpd.GeoDataFrame(
        {"LSOA21CD": ["E1"], "LSOA21NM": ["Town 001A"]},
        geometry=[box(-1, 51, 1, 52)], crs="EPSG:4326",
    )
    (tmp_path / "boundaries").mkdir()
    boundaries.to_file(
        tmp_path / "boundaries" / "lsoa_2021_england_buc.geojson", driver="GeoJSON",
    )
    result = route_geometry.compute_route_geometries(PipelineConfig(raw_dir=tmp_path)).iloc[0]
    assert result["stop_count"] == 2
    assert result["length_km"] > 10


def test_bad_coordinate_only_nulls_its_own_point(tmp_path: Path) -> None:
    feed = make_zip(
        tmp_path / "f.zip",
        shapes=(
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
            "bad,abc,-0.1,1\nbad,51.6,-0.1,2\n"
            "good,51.5,-0.1,1\ngood,51.6,-0.1,2\n"
        ),
    )
    lengths = route_geometry._compute_shape_lengths(feed).set_index("shape_id")["length_km"]
    # A length through an unknown point is unknown; other shapes are unaffected.
    assert pd.isna(lengths["bad"])
    assert 11 < lengths["good"] < 11.2


def test_blank_clock_on_unselected_trip_keeps_fast_path(tmp_path: Path) -> None:
    feed = make_zip(
        tmp_path / "f.zip",
        stop_times="trip_id,stop_id,stop_sequence,departure_time\na,A,1,08:00:00\nb,B,1,\n",
    )
    with ZipFile(feed) as zf, stop_visit_store(
        zf, "stop_times.txt", pd.Index(["a"]), {}, [], chunk_size=10,
    ) as con:
        sql = con.execute(
            "SELECT sql FROM duckdb_views() WHERE view_name = 'stop_visits'"
        ).fetchone()[0]
        assert "bounded" not in sql
        assert con.execute("SELECT * FROM stop_visits").fetchall() == [("a", "A", 480)]


def test_stream_stop_times_twice_on_one_connection(tmp_path: Path) -> None:
    feed = make_zip(
        tmp_path / "f.zip",
        calendar_dates="service_id,date,exception_type\nwk,20260106,1\n",
        trips="route_id,service_id,trip_id\nr,wk,t\n",
        stop_times="trip_id,stop_id,stop_sequence,departure_time\nt,A,1,08:00:00\n",
    )
    with feed_tables(feed):
        first = _stream_stop_times(feed)
        second = _stream_stop_times(feed)
    pd.testing.assert_frame_equal(first, second)


def test_replaced_zip_is_read_again(tmp_path: Path) -> None:
    feed = make_zip(tmp_path / "f.zip", trips="trip_id\nold\n")
    with feed_tables(feed) as outer:
        with ZipFile(feed) as zf, feed_tables(zf) as store:
            assert store is outer
            assert store.text_table(zf, "trips.txt").fetchall() == [("old",)]
        stamp = feed.stat().st_mtime_ns
        make_zip(feed, trips="trip_id\nnew\n")
        os.utime(feed, ns=(stamp + 1_000_000_000, stamp + 1_000_000_000))
        with ZipFile(feed) as zf, feed_tables(zf) as store:
            assert store is not outer
            assert store.text_table(zf, "trips.txt").fetchall() == [("new",)]


def test_missing_archive_still_opens_a_scope(tmp_path: Path) -> None:
    with feed_tables(tmp_path / "absent.zip") as store:
        assert not store.loaded
