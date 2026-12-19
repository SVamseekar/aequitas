from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import box

from aequitas.ireland.crime import attach_garda_crime, join_station_counts, read_cja11
from aequitas.ireland.demographics import attach_ed_income, build_ie1_indices, read_ed_income


def test_income_joins_official_ed_guid_and_keeps_suppression(tmp_path):
    path = tmp_path / "gpiia01.csv"
    pd.DataFrame(
        [
            ["GPIIA01C01", "2022", "north", "€", "80000"],
            ["GPIIA01C03", "2022", "north", "€", "65000"],
            ["GPIIA01C01", "2022", "east", "€", ""],
            ["GPIIA01C01", "2021", "north", "€", "99999"],
        ],
        columns=["STATISTIC", "TLIST(A1)", "C04167V04938", "UNIT", "VALUE"],
    ).to_csv(path, index=False)
    areas = pd.DataFrame({"ed_guid": ["North", "north", "east", None]})
    got = attach_ed_income(areas, read_ed_income(path))
    assert got["median_gross_income_eur"].iloc[:2].tolist() == [80_000, 80_000]
    assert got["median_gross_income_eur"].iloc[2:].isna().all()
    assert got["median_net_income_eur"].iloc[0] == 65_000


def test_cja11_preserves_zero_and_requires_all_offence_categories(tmp_path):
    path = tmp_path / "cja11.csv"
    rows = [
        [
            "CJA11C01",
            2022,
            code,
            f"{name}, Galway Division ({code})",
            f"{offence:02}",
            "Number",
            value,
        ]
        for code, name, value in [
            ("11111", "One", 0),
            ("22222", "Two", 1),
            ("33333", "Three", None),
        ]
        for offence in range(3, 17)
    ]
    pd.DataFrame(
        rows,
        columns=[
            "STATISTIC",
            "TLIST(A1)",
            "C03037V05454",
            "Garda Station",
            "C02480V03003",
            "UNIT",
            "VALUE",
        ],
    ).to_csv(path, index=False)
    counts = read_cja11(path)
    assert counts["incidents"].iloc[:2].tolist() == [0, 14]
    assert pd.isna(counts["incidents"].iloc[2])
    districts = pd.DataFrame(
        {
            "stn_code": ["1A", "2B", "3C"],
            "sub_dstric": ["One", "Two", "Other"],
            "sub_distri": ["Aon", "Do", "Three"],
            "division": ["Galway"] * 3,
        }
    )
    assert join_station_counts(districts, counts)["incidents"].iloc[:2].tolist() == [0, 14]


def test_garda_crime_conserves_counts_and_nulls_unknown_districts():
    areas = pd.DataFrame({"sa_code": ["A", "B", "C", "D"], "saps_population": [100, 400, 300, 100]})
    shapes = gpd.GeoDataFrame(
        {"sa_code": areas.sa_code},
        geometry=[box(0, 0, 1, 1), box(1, 0, 3, 1), box(3, 0, 4, 1), box(4, 0, 5, 1)],
        crs=2157,
    )
    districts = gpd.GeoDataFrame(
        {"incidents": [30, 100, None]},
        geometry=[box(0, 0, 2, 1), box(2, 0, 4, 1), box(4, 0, 5, 1)],
        crs=2157,
    )
    result = attach_garda_crime(areas, shapes, districts)
    assert result["crime_per_1k"].iloc[:3].tolist() == pytest.approx([100, 150, 200])
    assert result["allocated_incidents"].sum() == pytest.approx(130)
    assert pd.isna(result["crime_per_1k"].iloc[3])


def test_indices_keep_incomplete_components_null():
    areas = pd.DataFrame(
        {
            "pm25_ugm3": [6.5, 11.2, None],
            "no2_ugm3": [8.0, 24.0, 30.0],
            "no_central_heat_share": [0.1, 0.2, 0.3],
            "renter_share": [0.1, 0.2, None],
            "persons_per_room": [0.3, 1.1, 1.2],
            "nearest_stop_m": [10, 20, 30],
        }
    )
    ranked = build_ie1_indices(areas)
    for col in ["environment_score", "barriers_score"]:
        assert ranked.loc[0, col] < ranked.loc[1, col]
        assert pd.isna(ranked.loc[2, col])


def test_tfi_keeps_republic_stop_inside_legacy_northern_ireland_box(tmp_path: Path) -> None:
    from zipfile import ZipFile

    from aequitas.ireland.process import load_tfi_stops

    counties = tmp_path / "counties.geojson"
    # The two nearby stops lie inside the legacy NI rectangle. The county
    # boundary puts one on the Republic side and excludes the other.
    polygons = [box(-6.2, 54.02, -6.1, 54.05)] + [box(i, 0, i + 0.1, 1) for i in range(25)]
    gpd.GeoDataFrame(geometry=polygons, crs=4326).to_file(counties)
    feed = tmp_path / "tfi.zip"
    with ZipFile(feed, "w") as z:
        z.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nROI,54.034,-6.17\nNI,54.06,-6.17\n")
    assert load_tfi_stops(feed, county_boundaries=counties)["stop_id"].tolist() == ["ROI"]


def test_pobal_sa_uses_published_small_area_ids_and_ranks_known_scores(tmp_path: Path) -> None:
    from aequitas.ireland.demographics import attach_pobal_sa, read_pobal_sa

    path = tmp_path / "pobal_hp_2022_sa.csv"
    path.write_text(
        "small_area_id,pobal_hp_index_2022\n001001001,-10.2\n001001002,4.1\n001001003,\n",
        encoding="utf-8",
    )
    areas = pd.DataFrame({"sa_pub": ["001001002", "001001001", "001001003", "001001004"]})
    result = attach_pobal_sa(areas, read_pobal_sa(path))
    assert result["hp_relative"].iloc[:2].tolist() == [4.1, -10.2]
    assert result["hp_equity_decile"].iloc[:2].tolist() == [10, 1]
    assert result["hp_decile"].iloc[2:].isna().all()
    assert result["hp_relative"].iloc[2:].isna().all()


def test_garda_crime_keeps_mostly_inside_sa_and_conserves_across_kept_sas():
    # SA1 is 98% inside counted D0 and 2% inside uncounted D1.
    # SA2 is 100% inside counted D0.
    # SA3 is 20% inside counted D0 and 80% inside uncounted D1 -> dropped, D0 still conserved.
    areas = pd.DataFrame({"sa_code": ["SA1", "SA2", "SA3"], "saps_population": [100, 200, 500]})
    shapes = gpd.GeoDataFrame(
        {"sa_code": areas.sa_code},
        geometry=[box(0, 0, 100, 1), box(100, 0, 200, 1), box(98, 1, 108, 2)],
        crs=2157,
    )
    districts = gpd.GeoDataFrame(
        {"incidents": [300.0, None]},
        geometry=[box(0, 0, 98, 1).union(box(100, 0, 200, 1)).union(box(98, 1, 100, 2)), box(98, 0, 100, 1).union(box(100, 1, 108, 2))],
        crs=2157,
    )
    result = attach_garda_crime(areas, shapes, districts)
    assert pd.notna(result.loc[0, "allocated_incidents"])
    assert pd.notna(result.loc[1, "allocated_incidents"])
    assert pd.isna(result.loc[2, "allocated_incidents"])
    assert result["allocated_incidents"].sum() == pytest.approx(300.0)


def test_garda_crime_fails_loudly_on_unmatched_or_silent_district_drop():
    counts = pd.DataFrame(
        {"station_id": ["1", "2"], "station": ["Known, Galway Division", "Missing, Galway Division"], "incidents": [10.0, 20.0]}
    )
    districts = pd.DataFrame(
        {"stn_code": ["1A"], "sub_dstric": ["Known"], "sub_distri": ["Known"], "division": ["Galway"]}
    )
    with pytest.raises(ValueError, match="incomplete"):
        join_station_counts(districts, counts)

    # Collision of two CJA11 rows onto the same Garda district must also fail loudly.
    dup_counts = pd.DataFrame(
        {"station_id": ["1", "2"], "station": ["Known, Galway Division", "Known, Galway Division"], "incidents": [10.0, 20.0]}
    )
    with pytest.raises(ValueError, match="incomplete"):
        join_station_counts(districts, dup_counts)

    # Positive-incident district whose only SA is dropped (<50% counted) cannot be silently dropped.
    areas = pd.DataFrame({"sa_code": ["SA1"], "saps_population": [100]})
    shapes = gpd.GeoDataFrame({"sa_code": ["SA1"]}, geometry=[box(0, 0, 10, 1)], crs=2157)
    gd = gpd.GeoDataFrame({"incidents": [50.0, None]}, geometry=[box(0, 0, 2, 1), box(2, 0, 10, 1)], crs=2157)
    with pytest.raises(ValueError, match="not conserved"):
        attach_garda_crime(areas, shapes, gd)

    # Positive-incident district with no intersecting SA must raise (even when pairs is empty or non-empty).
    gd_no_sa = gpd.GeoDataFrame(
        {"incidents": [50.0, 25.0]},
        geometry=[box(0, 0, 10, 1), box(100, 100, 110, 110)],
        crs=2157,
    )
    with pytest.raises(ValueError, match="not conserved"):
        attach_garda_crime(areas, shapes, gd_no_sa)
    gd_empty_pairs = gpd.GeoDataFrame({"incidents": [25.0]}, geometry=[box(100, 100, 110, 110)], crs=2157)
    with pytest.raises(ValueError, match="not conserved"):
        attach_garda_crime(areas, shapes, gd_empty_pairs)

    # Positive-incident district whose kept SA has null population must raise with null-pop cause.
    areas_null_pop = pd.DataFrame({"sa_code": ["SA1"], "saps_population": [np.nan]})
    gd_ok_geom = gpd.GeoDataFrame({"incidents": [50.0]}, geometry=[box(0, 0, 10, 1)], crs=2157)
    with pytest.raises(ValueError, match="null population"):
        attach_garda_crime(areas_null_pop, shapes, gd_ok_geom)


def test_zonal_mean_reprojects_to_epsg3035_and_keeps_nodata_null(tmp_path: Path) -> None:
    import rasterio
    from pyproj import Transformer
    from rasterio.transform import from_origin

    from aequitas.ireland.air_quality import (
        crosscheck_grid_and_stations,
        sample_raster_at_points,
        zonal_mean_raster,
    )

    # Synthetic 1 km grid in EPSG:3035 (LAEA Europe) covering a 3x2 km patch over Ireland.
    tif_pm = tmp_path / "pm25_2022.tif"
    tif_no = tmp_path / "no2_2022.tif"
    origin_x, origin_y = 3_200_000.0, 3_400_000.0
    pm_arr = np.array([[10.0, 20.0, -9999.0], [30.0, -9999.0, -9999.0]], dtype="float32")
    no_arr = np.array([[12.0, 24.0, -9999.0], [36.0, -9999.0, -9999.0]], dtype="float32")
    for tif, arr in ((tif_pm, pm_arr), (tif_no, no_arr)):
        with rasterio.open(
            tif,
            "w",
            driver="GTiff",
            height=2,
            width=3,
            count=1,
            dtype="float32",
            crs="EPSG:3035",
            transform=from_origin(origin_x, origin_y, 1000, 1000),
            nodata=-9999.0,
        ) as dst:
            dst.write(arr, 1)

    # Build polygons in EPSG:3035, then reproject to EPSG:4326 (like CSO sa_2022.geojson)
    # to verify zonal_mean_raster reprojects polygons to EPSG:3035 accurately.
    sa_3035 = gpd.GeoDataFrame(
        {"sa_code": ["MIXED_2_CELLS", "PARTIAL_NODATA", "ALL_NODATA", "OUTSIDE"]},
        geometry=[
            # 75% in cell (0,0)=10 and 25% in cell (0,1)=20 -> 12.5 (PM2.5)
            box(origin_x + 250, origin_y - 1000, origin_x + 1250, origin_y),
            # 50% in valid cell (0,1)=20 and 50% in nodata cell (0,2) -> 20.0 (valid only)
            box(origin_x + 1500, origin_y - 1000, origin_x + 2500, origin_y),
            # Entirely inside nodata cell (1,1) -> null
            box(origin_x + 1100, origin_y - 1900, origin_x + 1900, origin_y - 1100),
            # Completely outside grid -> null
            box(origin_x + 10_000, origin_y + 10_000, origin_x + 11_000, origin_y + 11_000),
        ],
        crs=3035,
    )
    sa_wgs = sa_3035.to_crs(4326)
    pm_means = zonal_mean_raster(sa_wgs, tif_pm)
    assert pm_means.iloc[0] == pytest.approx(12.5, abs=1e-3)
    assert pm_means.iloc[1] == pytest.approx(20.0, abs=1e-3)
    assert pd.isna(pm_means.iloc[2])
    assert pd.isna(pm_means.iloc[3])

    # Verify point sampling & cross-check helper against synthetic stations in EPSG:4326.
    tr = Transformer.from_crs(3035, 4326, always_xy=True)
    pts_x = [origin_x + 500, origin_x + 1500, origin_x + 500, origin_x + 2500]
    pts_y = [origin_y - 500, origin_y - 500, origin_y - 1500, origin_y - 500]
    lons, lats = tr.transform(pts_x, pts_y)
    stations = pd.DataFrame(
        {
            "station_code": ["EPA-1", "EPA-2", "EPA-3", "EPA-4"],
            "location": ["A", "B", "C", "Nodata"],
            "lat": lats,
            "lon": lons,
            "pm25_hours": [8000, 8000, 8000, 8000],
            "pm25_ugm3": [10.0, 20.0, 30.0, 99.0],
            "no2_hours": [8000, 8000, 8000, 8000],
            "no2_ugm3": [12.0, 24.0, 36.0, 99.0],
        }
    )
    sampled = sample_raster_at_points(stations, tif_pm)
    assert sampled.iloc[:3].tolist() == pytest.approx([10.0, 20.0, 30.0])
    assert pd.isna(sampled.iloc[3])

    areas = pd.DataFrame(
        {
            "sa_code": ["MIXED_2_CELLS", "PARTIAL_NODATA", "ALL_NODATA", "OUTSIDE"],
            "pm25_ugm3": pm_means.to_numpy(),
            "no2_ugm3": zonal_mean_raster(sa_wgs, tif_no).to_numpy(),
            "pm25_station_idw_ugm3": [12.0, 21.0, 29.0, np.nan],
            "no2_station_idw_ugm3": [14.0, 25.0, 35.0, np.nan],
        }
    )
    report = crosscheck_grid_and_stations(areas, stations, {"pm25": tif_pm, "no2": tif_no})
    assert report["station_locations"]["pm25"]["n"] == 3
    assert report["station_locations"]["pm25"]["r"] == pytest.approx(1.0)
    assert report["small_areas"]["pm25"]["n"] == 2


def test_load_ie1_areas_applies_pm25_residuals_and_coastal_gap_rule(tmp_path: Path) -> None:
    import rasterio
    from pyproj import Transformer
    from rasterio.transform import from_origin

    from aequitas.ingestion.download import _write_meta
    from aequitas.ireland.air_quality import find_eea_rimm_rasters, validate_station_loo
    from aequitas.ireland.demographics import load_ie1_areas

    raw_ie = tmp_path / "ireland"
    rimm = tmp_path / "eea_rimm"
    raw_ie.mkdir()
    rimm.mkdir()

    origin_x, origin_y = 3_200_000.0, 3_400_000.0
    pm_arr = np.full((2, 32), np.nan, dtype="float32")
    no_arr = np.full_like(pm_arr, np.nan)
    pm_arr[:, :2] = [[8.0, 12.0], [-9999.0, 16.0]]
    no_arr[:, :2] = [[15.0, 25.0], [-9999.0, 35.0]]
    pm_arr[0, -1], no_arr[0, -1] = 22.0, 42.0
    for name, arr in (
        ("pm2.5_mean_annual_1km_s_20220101_20221231_eu_epsg.3035_v20250306.tif", pm_arr),
        ("no2_mean_annual_1km_s_20220101_20221231_eu_epsg.3035_v20250306.tif", no_arr),
    ):
        tif = rimm / name
        with rasterio.open(
            tif,
            "w",
            driver="GTiff",
            height=2,
            width=32,
            count=1,
            dtype="float32",
            crs="EPSG:3035",
            transform=from_origin(origin_x, origin_y, 1000, 1000),
            nodata=-9999.0,
        ) as dst:
            dst.write(arr, 1)
        _write_meta(tif, "https://zenodo.org/records/19566932", {}, None)

    sa_3035 = gpd.GeoDataFrame(
        {
            "SA_GUID_2022": ["SA1", "SA2", "SA_NEAR_GAP", "SA_FAR_GAP", "SA_FAR_GRID"],
            "SA_PUB2022": ["001", "002", "003", "004", "005"],
            "ED_GUID": "ed1",
            "ED_ID_STR": "000001",
            "SA_NUTS1": "IE0",
        },
        geometry=[
            box(origin_x + 100, origin_y - 900, origin_x + 900, origin_y - 100),
            box(origin_x + 1100, origin_y - 900, origin_x + 1900, origin_y - 100),
            box(origin_x + 100, origin_y - 1750, origin_x + 900, origin_y - 1150),
            box(origin_x + 6100, origin_y - 900, origin_x + 6900, origin_y - 100),
            box(origin_x + 31100, origin_y - 900, origin_x + 31900, origin_y - 100),
        ],
        crs=3035,
    )
    sa_3035.to_crs(4326).to_file(raw_ie / "sa_2022.geojson", driver="GeoJSON")

    tr = Transformer.from_crs(3035, 4326, always_xy=True)
    lons, lats = tr.transform(
        [origin_x + 500, origin_x + 1500, origin_x + 1500],
        [origin_y - 500, origin_y - 500, origin_y - 1500],
    )
    stations = pd.DataFrame(
        {
            "station_code": ["EPA-1", "EPA-2", "EPA-3"],
            "location": ["A", "B", "C"],
            "lat": lats,
            "lon": lons,
            "pm25_hours": [8000, 8000, 8000],
            "pm25_ugm3": [7.5, 11.5, 15.5],
            "no2_hours": [8000, 8000, 8000],
            "no2_ugm3": [14.0, 24.0, 34.0],
            "source_url": ["https://airquality.ie"] * 3,
        }
    )
    st_path = raw_ie / "airquality_ie_2022_stations.csv"
    stations.to_csv(st_path, index=False)
    _write_meta(st_path, "https://airquality.ie/assets/php/get-monitors.php", {}, None)

    out = load_ie1_areas(pd.DataFrame({"sa_code": sa_3035["SA_GUID_2022"]}), tmp_path)
    assert out["air_quality_source"].eq("eea_rimm_1km_epa_residual").all()
    assert out.loc[[0, 1, 2, 4], "pm25_ugm3"].tolist() == pytest.approx([7.5, 11.5, 7.5, 22.0])
    assert out.loc[[0, 1, 2, 4], "no2_ugm3"].tolist() == pytest.approx([15, 25, 15, 42])
    assert out.loc[3, ["pm25_ugm3", "no2_ugm3"]].isna().all()
    assert out["aq_gap_fill"].dropna().to_dict() == {2: "nearest_cell_<=3km"}
    # Station IDW cross-check stays independent and populated for SAs within station radius,
    # even where the raster cell itself is nodata.
    assert out.loc[0, "pm25_station_idw_ugm3"] == pytest.approx(7.5, abs=1e-2)
    assert out.loc[1, "no2_station_idw_ugm3"] == pytest.approx(24.0, abs=1e-2)
    assert pd.notna(out.loc[3, "pm25_station_idw_ugm3"])
    assert out.attrs["air_quality_crosscheck"]["station_locations"]["pm25"]["n"] == 3
    assert out.attrs["air_quality_crosscheck"]["station_locations"]["pm25"]["r"] == pytest.approx(1.0)
    loo = validate_station_loo(stations, find_eea_rimm_rasters(tmp_path))
    paired = loo.loc[loo["cohort"].eq("common")].set_index(["pollutant", "method"])
    assert paired["n"].eq(3).all()
    assert paired.loc[("pm25", "grid"), "bias"] == pytest.approx(0.5)
    assert paired.loc[("pm25", "grid_plus_residual_idw"), "rmse"] == pytest.approx(0)
    assert paired.loc[("no2", "station_idw"), "rmse"] > 0


def test_raster_gap_distance_is_inclusive_and_searches_past_polygon_bounds(tmp_path: Path) -> None:
    import rasterio
    from rasterio.transform import from_origin

    from aequitas.ireland.air_quality import nearest_cells_for_gaps

    tif = tmp_path / "coast.tif"
    with rasterio.open(
        tif, "w", driver="GTiff", height=1, width=2, count=1, dtype="float32",
        crs="EPSG:2157", transform=from_origin(500_000, 601_000, 1000, 1000),
    ) as dst:
        dst.write(np.array([[8.0, np.nan]], dtype="float32"), 1)
    boundaries = gpd.GeoDataFrame(
        geometry=[box(x - 5, 600_495, x + 5, 600_505) for x in (503_499, 503_500, 503_501)],
        crs=2157,
    )
    fill = nearest_cells_for_gaps(boundaries, tif)
    assert fill.iloc[:2].tolist() == [8.0, 8.0]
    assert pd.isna(fill.iloc[2])


def test_unrecognised_saps_columns_leave_population_null(tmp_path: Path) -> None:
    from aequitas.ireland.pipeline import _attach_population

    bad_saps = tmp_path / "bad_saps.csv"
    pd.DataFrame({"foo": ["a", "b"], "bar": [1, 2]}).to_csv(bad_saps, index=False)
    areas = pd.DataFrame({"sa_code": ["a", "b"], "lat": [53.35, 53.36], "lon": [-6.26, -6.27]})
    merged = _attach_population(areas, bad_saps)
    assert merged["population"].isna().all()


def test_population_merge_is_case_insensitive_and_leaves_misses_null(tmp_path: Path) -> None:
    from aequitas.ireland.pipeline import _attach_population
    from aequitas.ireland.process import build_ireland_areas

    saps = tmp_path / "saps.csv"
    pd.DataFrame({"GUID": ["IE0", "AbC-123"], "T1_1AGETT": [5000000, 250]}).to_csv(saps, index=False)
    areas = pd.DataFrame(
        {
            "sa_code": ["abc-123", "missing-guid"],
            "lat": [53.35, 53.36],
            "lon": [-6.26, -6.27],
            "region": ["dublin", "dublin"],
        }
    )
    merged = _attach_population(areas, saps)
    assert merged["population"].iloc[0] == 250
    assert pd.isna(merged["population"].iloc[1])

    stops = pd.DataFrame([{"stop_id": "S1", "stop_name": "Stop", "stop_lat": 53.3501, "stop_lon": -6.2601}])
    built = build_ireland_areas(areas=merged, stops=stops)
    assert built["stops_per_1k"].iloc[0] == pytest.approx(4.0)
    assert pd.isna(built["stops_per_1k"].iloc[1])
    assert pd.isna(built["trips_per_capita"].iloc[1])


def test_zonal_mean_raster_and_station_coverage_leave_uncovered_null(tmp_path: Path) -> None:
    import rasterio
    from rasterio.transform import from_origin

    from aequitas.ireland.air_quality import attach_station_zonal_means, zonal_mean_raster

    tif = tmp_path / "grid.tif"
    data = np.array([[10.0, 20.0], [-9999.0, 30.0]], dtype="float32")
    with rasterio.open(
        tif, "w", driver="GTiff", height=2, width=2, count=1, dtype="float32",
        crs="EPSG:2157", transform=from_origin(500_000, 600_000, 1000, 1000), nodata=-9999.0,
    ) as dst:
        dst.write(data, 1)

    sa_bounds = gpd.GeoDataFrame(
        {"sa_code": ["IN_TWO", "NODATA_ONLY", "OUTSIDE"]},
        geometry=[
            box(500_000, 599_000, 502_000, 600_000),  # equal overlap on pixels 10.0 and 20.0 -> 15.0
            box(500_100, 598_100, 500_900, 598_900),  # inside nodata cell -> null
            box(600_000, 600_000, 601_000, 601_000),  # outside grid -> null
        ],
        crs=2157,
    )
    means = zonal_mean_raster(sa_bounds, tif)
    assert means.iloc[0] == pytest.approx(15.0)
    assert means.iloc[1:].isna().all()

    sa_wgs = gpd.GeoDataFrame(
        {"sa_code": ["NEAR_DUB", "FAR_WEST"]},
        geometry=[box(-6.27, 53.34, -6.25, 53.36), box(-10.1, 54.0, -10.0, 54.1)],
        crs=4326,
    )
    stations = pd.DataFrame(
        {
            "station_code": ["EPA-1", "EPA-2", "EPA-3"],
            "location": ["Dub1", "Dub2", "LowCapture"],
            "lat": [53.35, 53.36, 54.05],
            "lon": [-6.26, -6.24, -10.05],
            "pm25_hours": [8000, 7000, 200],  # EPA-3 below min_hours
            "pm25_ugm3": [8.0, 12.0, 99.0],
            "no2_hours": [8000, 5000, 200],
            "no2_ugm3": [20.0, 30.0, 99.0],
        }
    )
    attached = attach_station_zonal_means(pd.DataFrame({"sa_code": ["NEAR_DUB", "FAR_WEST"]}), sa_wgs, stations)
    # EPA-1 sits at NEAR_DUB centroid (~0 m) while EPA-2 is ~1.7 km away, so IDW^2 pins NEAR_DUB to EPA-1.
    assert attached.loc[0, "pm25_ugm3"] == pytest.approx(8.0, abs=1e-4)
    assert attached.loc[0, "no2_ugm3"] == pytest.approx(20.0, abs=1e-4)
    assert pd.isna(attached.loc[1, "pm25_ugm3"])
    assert pd.isna(attached.loc[1, "no2_ugm3"])


def test_station_idw_power2_radii_and_station_type() -> None:
    from pyproj import Transformer

    from aequitas.ireland.air_quality import attach_station_zonal_means

    tr = Transformer.from_crs(2157, 4326, always_xy=True)
    sa_itm = gpd.GeoDataFrame(
        {"sa_code": ["SA_CENTER", "SA_15KM"]},
        geometry=[
            box(499_950, 599_950, 500_050, 600_050),
            box(514_950, 599_950, 515_050, 600_050),
        ],
        crs=2157,
    )
    # Station 1 at 1 km west of SA_CENTER; Station 2 at 2 km east of SA_CENTER (13 km west of SA_15KM).
    # Station 3 (traffic) at 500 m north of SA_CENTER -> excluded for NO2 when station_type is published.
    pts_itm = [(499_000, 600_000), (502_000, 600_000), (500_000, 600_500)]
    lons, lats = tr.transform([p[0] for p in pts_itm], [p[1] for p in pts_itm])
    stations = pd.DataFrame(
        {
            "station_code": ["EPA-BG1", "EPA-BG2", "EPA-TRF"],
            "location": ["West1km", "East2km", "Traffic500m"],
            "lat": lats,
            "lon": lons,
            "pm25_hours": [8000, 8000, 8000],
            "pm25_ugm3": [10.0, 30.0, 50.0],
            "no2_hours": [8000, 8000, 8000],
            "no2_ugm3": [20.0, 40.0, 90.0],
            "station_type": ["background", "suburban", "traffic"],
        }
    )
    res = attach_station_zonal_means(pd.DataFrame({"sa_code": ["SA_CENTER", "SA_15KM"]}), sa_itm, stations)
    # NO2 ignores EPA-TRF when station_type is published: weights 1/1^2 and 1/2^2 -> 0.8*20 + 0.2*40 = 24.0
    assert res.loc[0, "no2_ugm3"] == pytest.approx(24.0, rel=1e-4)
    # PM2.5 includes all 3 stations: weights 1/1000^2, 1/2000^2, 1/500^2 -> (1*10 + 0.25*30 + 4*50) / 5.25
    assert res.loc[0, "pm25_ugm3"] == pytest.approx((10.0 + 7.5 + 200.0) / 5.25, rel=1e-4)
    # SA_15KM is 13 km from EPA-BG2 (> 10 km NO2 radius, <= 25 km PM2.5 radius): PM2.5 present, NO2 null.
    assert pd.notna(res.loc[1, "pm25_ugm3"])
    assert pd.isna(res.loc[1, "no2_ugm3"])


def test_missing_or_unreadable_saps_leaves_population_null(tmp_path):
    import pandas as pd
    from aequitas.ireland.pipeline import _attach_population

    areas = pd.DataFrame({"sa_guid": ["a", "b"]})
    missing = _attach_population(areas, tmp_path / "absent.csv")
    assert missing["population"].isna().all()
    bad = tmp_path / "bad.csv"
    bad.write_bytes(b"\xff\xfe\x00garbage")
    unreadable = _attach_population(areas, bad)
    assert unreadable["population"].isna().all()
