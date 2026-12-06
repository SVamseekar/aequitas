"""Unit tests for TfL integration in processing/route_geometry.py (synthetic, no data required)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import box

from aequitas.core.config import PipelineConfig
from aequitas.ingestion import tfl_routes as tfl
from aequitas.processing.route_geometry import compute_route_geometries, merge_tfl_route_lengths


def test_merge_tfl_route_lengths_scopes_to_london_bus_and_keeps_unmatched_null():
    routes = pd.DataFrame(
        {
            "route_id": ["LON_MATCH", "LON_UNMATCHED", "LON_NO_TRACE", "LON_COACH", "LON_BODS", "NW_SAME_NUM"],
            "route_short_name": ["b14", "999Z", "X99", "1", "25", "1"],
            "route_type": [3, 3, 3, 200, 3, 3],
            "primary_region": ["London", "London", "London", "London", "London", "North West"],
            "length_km": [float("nan"), float("nan"), float("nan"), float("nan"), 18.5, float("nan")],
            "mean_length_km": [float("nan")] * 5 + [float("nan")],
            "min_length_km": [float("nan")] * 5 + [float("nan")],
            "n_shapes": [0, 0, 0, 0, 2, 0],
        }
    )
    tfl_df = pd.DataFrame(
        {
            "tfl_line_id": ["b14", "1", "x99"],
            "tfl_line_name": ["B14", "1", "X99"],
            "route_short_name_norm": ["B14", "1", "X99"],
            "length_km": [14.2, 9.8, float("nan")],
            "mean_length_km": [13.9, 9.5, float("nan")],
            "min_length_km": [13.6, 9.2, float("nan")],
            "n_shapes": [2, 2, 0],
        }
    )

    merged, stats = merge_tfl_route_lengths(routes, tfl_df)
    by_id = merged.set_index("route_id")

    # London bus route matched case-insensitively
    assert by_id.loc["LON_MATCH", "length_km"] == pytest.approx(14.2)
    assert by_id.loc["LON_MATCH", "mean_length_km"] == pytest.approx(13.9)
    assert by_id.loc["LON_MATCH", "n_shapes"] == 2
    assert bool(by_id.loc["LON_MATCH", "has_geometry"]) is True

    # Unmatched London bus route stays null (NaN), NEVER 0 or national median
    assert pd.isna(by_id.loc["LON_UNMATCHED", "length_km"])
    assert bool(by_id.loc["LON_UNMATCHED", "has_geometry"]) is False

    # London route whose TfL entry has no trace stays null (NaN)
    assert pd.isna(by_id.loc["LON_NO_TRACE", "length_km"])
    assert bool(by_id.loc["LON_NO_TRACE", "has_geometry"]) is False

    # London non-bus (coach route_type=200) is NOT matched to TfL bus route "1"
    assert pd.isna(by_id.loc["LON_COACH", "length_km"])
    assert bool(by_id.loc["LON_COACH", "has_geometry"]) is False

    # Existing BODS geometry in London is preserved
    assert by_id.loc["LON_BODS", "length_km"] == pytest.approx(18.5)
    assert bool(by_id.loc["LON_BODS", "has_geometry"]) is True

    # Non-London route with same short name "1" is NOT matched to TfL route "1"
    assert pd.isna(by_id.loc["NW_SAME_NUM", "length_km"])
    assert bool(by_id.loc["NW_SAME_NUM", "has_geometry"]) is False

    assert stats["london_total"] == 5
    assert stats["london_bus_total"] == 4
    assert stats["london_tfl_matched"] == 1
    assert stats["london_with_geometry"] == 2
    assert stats["match_rate"] == pytest.approx(2 / 5)


@pytest.mark.parametrize("london_stop_id", ["ST_LON", "NA"])
def test_compute_route_geometries_end_to_end_synthetic(tmp_path: Path, london_stop_id: str) -> None:
    raw_dir = tmp_path / "raw"
    bods_dir = raw_dir / "bods"
    boundaries_dir = raw_dir / "boundaries"
    tfl_dir = raw_dir / "tfl"
    (tfl_dir / "sequences").mkdir(parents=True)
    bods_dir.mkdir(parents=True)
    boundaries_dir.mkdir(parents=True)

    # Synthetic LSOA GeoJSON: one London borough ("Camden 001A") and one non-London ("Manchester 001A")
    lsoas = gpd.GeoDataFrame(
        {
            "LSOA21CD": ["E01000001", "E01005001"],
            "LSOA21NM": ["Camden 001A", "Manchester 001A"],
            "geometry": [
                box(-0.2, 51.5, -0.05, 51.6),
                box(-2.3, 53.4, -2.2, 53.5),
            ],
        },
        crs="EPSG:4326",
    )
    lsoas.to_file(boundaries_dir / "lsoa_2021_england_buc.geojson", driver="GeoJSON")

    # Synthetic BODS GTFS zip:
    # - London route "1" (no shape -> matched from TfL)
    # - London route "999" (no shape, no TfL -> NaN)
    # - Manchester route "1" (no shape -> must stay NaN, NOT TfL and NOT 0.0)
    # - Manchester route "2" (1-point 0.0-length shape -> must become NaN, NOT 0.0)
    # - Manchester routes "10", "11", "12" (real shapes -> preserved; used to check c1/c5/c7)
    zip_path = bods_dir / "bods_gtfs_all.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "agency.txt",
            "agency_id,agency_name\nNA,Go Ahead London\nOP_MAN,Stagecoach Manchester\n",
        )
        zf.writestr(
            "routes.txt",
            "route_id,agency_id,route_short_name,route_long_name,route_type\n"
            "NA,NA,1,Route 1,3\n"
            "R_LON_MISS,NA,999,Missing,3\n"
            "R_MAN_1,OP_MAN,1,Manchester 1,3\n"
            "R_MAN_ZERO,OP_MAN,2,Manchester Zero,3\n"
            "R_MAN_10,OP_MAN,10,Manchester 10,3\n"
            "R_MAN_11,OP_MAN,11,Manchester 11,3\n"
            "R_MAN_12,OP_MAN,12,Manchester 12,3\n",
        )
        zf.writestr(
            "trips.txt",
            "route_id,service_id,trip_id,shape_id\n"
            "NA,S1,T_LON_1,\n"
            "R_LON_MISS,S1,T_LON_MISS,\n"
            "R_MAN_1,S1,T_MAN_1,\n"
            "R_MAN_ZERO,S1,T_MAN_ZERO,SH_ZERO\n"
            "R_MAN_10,S1,T_MAN_10,SH_10\n"
            "R_MAN_11,S1,T_MAN_11,SH_11\n"
            "R_MAN_12,S1,T_MAN_12,SH_12\n",
        )
        zf.writestr(
            "stops.txt",
            "stop_id,stop_lat,stop_lon\n"
            f"{london_stop_id},51.55,-0.12\n"
            "ST_MAN1,53.45,-2.25\n"
            "ST_MAN2,53.46,-2.24\n"
            "ST_MAN3,53.47,-2.23\n",
        )
        zf.writestr(
            "stop_times.txt",
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
            f"T_LON_1,08:00:00,08:00:00,{london_stop_id},1\n"
            f"T_LON_MISS,08:10:00,08:10:00,{london_stop_id},1\n"
            "T_MAN_1,08:20:00,08:20:00,ST_MAN1,1\n"
            "T_MAN_ZERO,08:25:00,08:25:00,ST_MAN1,1\n"
            "T_MAN_10,08:30:00,08:30:00,ST_MAN1,1\n"
            "T_MAN_11,08:35:00,08:35:00,ST_MAN1,1\n"
            "T_MAN_11,08:38:00,08:38:00,ST_MAN2,2\n"
            "T_MAN_12,08:40:00,08:40:00,ST_MAN1,1\n"
            "T_MAN_12,08:43:00,08:43:00,ST_MAN2,2\n"
            "T_MAN_12,08:46:00,08:46:00,ST_MAN3,3\n",
        )
        zf.writestr(
            "shapes.txt",
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
            "SH_ZERO,53.45,-2.25,1\n"
            "SH_10,53.45,-2.25,1\n"
            "SH_10,53.45,-2.23,2\n"
            "SH_11,53.45,-2.25,1\n"
            "SH_11,53.45,-2.21,2\n"
            "SH_12,53.45,-2.25,1\n"
            "SH_12,53.45,-2.17,2\n",
        )

    # Synthetic TfL cache for line "1"
    (tfl_dir / "bus_routes.json").write_text(json.dumps([{"id": "1", "name": "1"}]), encoding="utf-8")
    ls = json.dumps([[[-0.1278, 51.5074], [-0.0878, 51.5074]]])
    (tfl_dir / "sequences" / "1_outbound.json").write_text(
        json.dumps({"lineStrings": [ls]}), encoding="utf-8"
    )
    expected_km = tfl.line_string_length_km(ls)

    cfg = PipelineConfig(
        project_root=tmp_path,
        raw_dir=raw_dir,
        audit_dir=tmp_path / "audit",
        processed_dir=tmp_path / "processed",
    )
    full_df = compute_route_geometries(cfg)
    result = full_df.set_index("route_id")

    assert result.loc["NA", "primary_region"] == "London"
    assert result.loc["NA", "agency_id"] == "NA"
    assert result.loc["NA", "agency_name"] == "Go Ahead London"
    assert result.loc["NA", "length_km"] == pytest.approx(expected_km, rel=1e-9)
    assert bool(result.loc["NA", "has_geometry"]) is True

    # Unmatched London route stays null (NaN), never 0.0
    assert result.loc["R_LON_MISS", "primary_region"] == "London"
    assert pd.isna(result.loc["R_LON_MISS", "length_km"])
    assert bool(result.loc["R_LON_MISS", "has_geometry"]) is False

    # Non-London route with same short name "1" or 0-length shape stays null (NaN), never 0.0
    assert pd.isna(result.loc["R_MAN_1", "length_km"])
    assert bool(result.loc["R_MAN_1", "has_geometry"]) is False
    assert pd.isna(result.loc["R_MAN_ZERO", "length_km"])
    assert pd.isna(result.loc["R_MAN_ZERO", "mean_length_km"])
    assert bool(result.loc["R_MAN_ZERO", "has_geometry"]) is False

    # Non-London routes with real shapes keep exact lengths and drive c1/c5/c7 without 0.0 contamination
    real_lengths = result.loc[["R_MAN_10", "R_MAN_11", "R_MAN_12"], "length_km"]
    assert (real_lengths > 0).all()

    from aequitas.warehouse.precompute import _build_network_topology
    from aequitas.warehouse.stats_builders.correlation import build_correlation_stats
    from aequitas.warehouse.stats_builders.misc import build_misc_stats

    non_lon = full_df[full_df["primary_region"] != "London"]
    c1 = build_misc_stats(
        "c1_route_length", "all", "all", "all",
        pd.DataFrame(), None, None, non_lon, None, None,
    )
    assert c1["mean"] == pytest.approx(real_lengths.mean())
    assert c1["median"] == pytest.approx(real_lengths.median())

    c5 = build_correlation_stats("c5_length_vs_frequency", non_lon)
    assert c5["n"] == 3

    c7 = _build_network_topology(non_lon, "all", "all")
    assert c7["mean_length"] == pytest.approx(real_lengths.mean())
    assert c7["median_length"] == pytest.approx(real_lengths.median())
