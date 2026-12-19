import math
from pathlib import Path
from zipfile import ZipFile

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import shapely
from affine import Affine
from conftest import pin_iris_polygons, write_census, write_pinned_grid
from shapely.geometry import Point, box

from aequitas.france import demographics, download
from aequitas.france.constants import IRIS_POLYGONS_FILE
from aequitas.france.demographics import (
    CRIME_CATEGORIES,
    align_origin_table,
    attach_commune_observations,
    build_commune_crosswalk,
    build_iris_geography,
    build_iris_table,
    build_section_results,
    count_bpe_services,
    load_commune_observations,
    read_apl,
    read_bpe_counts,
    read_filosofi,
    read_filosofi_population_grid,
    require_census_grid,
    select_census_counts,
    split_cells_by_overlap,
    stable_communes,
    weighted_iris_origins,
    zonal_pm25,
)
from aequitas.ingestion.download import FetchResult


def test_melodi_selects_components_and_keeps_commune_fallback():
    source = pd.DataFrame(
        {
            "GEO": ["01001", "01001", "010010101", "010010101", "01002", "010010101"],
            "GEO_OBJECT": ["COM", "COM", "IRIS", "IRIS", "COM", "IRIS"],
            "SEX": ["_T", "_T", "_T", "_T", "_T", "M"],
            "AGE": ["_T", "Y_GE65", "_T", "Y_GE65", "_T", "_T"],
            "TIME_PERIOD": [2023] * 6,
            "OBS_VALUE": [50, 10, 40, 8, 20, 15],
        }
    )
    result = select_census_counts(
        source,
        {"population": {}, "elderly_65plus": {"AGE": "Y_GE65"}},
        totals={"SEX": "_T", "AGE": "_T"},
    ).set_index("iris_code")
    assert result.index.tolist() == ["010010101", "010020000"]
    assert result.loc["010010101", "population"] == 40
    assert result.loc["010010101", "elderly_65plus"] == 8
    assert math.isnan(result.loc["010020000", "elderly_65plus"])
    duplicate = pd.concat([source, source.iloc[[2]]])
    with pytest.raises(ValueError, match="duplicate"):
        select_census_counts(duplicate, {"population": {}}, totals={"SEX": "_T", "AGE": "_T"})


def test_filosofi_reads_disposable_median_and_preserves_suppression(tmp_path):
    path = tmp_path / "filosofi.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "BASE_TD_FILO_IRIS_2021_DISP.csv", "IRIS;DISP_MED21\n010010101;22000,50\n010020000;ns\n"
        )
    result = read_filosofi(path).set_index("iris_code")
    assert result.loc["010010101", "median_disposable_income"] == 22000.5
    assert math.isnan(result.loc["010020000", "median_disposable_income"])


def test_filosofi_grid_decodes_metropolitan_cell_centres(tmp_path: Path) -> None:
    path = tmp_path / "grid.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "Filosofi2021_carreaux_200m_met.csv",
            "idcar_200m,ind,i_est_200\n"
            "CRS3035RES200mN2800000E3600000,12.5,1\n"
            "CRS3035RES200mN2800000E3600200,0,0\n"
            "CRS3035RES200mN2800000E3600400,,0\n",
        )
        archive.writestr(
            "Filosofi2021_carreaux_200m_mart.csv",
            "idcar_200m,ind\nCRS5490RES200mN1600000E700000,99\n",
        )
    (cells,) = read_filosofi_population_grid(path)
    assert cells.crs.to_epsg() == 3035
    assert cells.geometry.tolist() == [Point(3600100, 2800100)]
    assert cells["ind"].tolist() == [12.5]


def _grid_case() -> tuple[pd.DataFrame, gpd.GeoDataFrame, gpd.GeoDataFrame]:
    # Squares are centre +/- 100 m in EPSG:3035: c1 straddles A/B 75/25, c2 inside B, c3 inside A,
    # c4 has its centre on the A/B boundary, c5 has zero count, c6 lies outside every IRIS.
    shapes = gpd.GeoDataFrame(
        {"code_iris": ["010010101", "010010102", "010010103"]},
        geometry=[
            box(3599800, 2800000, 3600150, 2800200),
            box(3600150, 2800000, 3600400, 2800200),
            box(3700000, 2800000, 3700200, 2800200),
        ],
        crs=3035,
    )
    legacy = gpd.GeoSeries([Point(3600000, 2800000)] * 2, crs=3035).to_crs(4326)
    areas = pd.DataFrame(
        {
            "iris_code": ["010010101", "010010102", "010010103", "010010104"],
            "lat": [*legacy.y, np.nan, 46.5],
            "lon": [*legacy.x, np.nan, 3.1],
        }
    )
    cells = gpd.GeoDataFrame(
        {"ind": [8.0, 2.0, 6.0, 4.0, 0.0, 50.0]},
        geometry=[
            Point(3600100, 2800100),
            Point(3600300, 2800100),
            Point(3599900, 2800100),
            Point(3600150, 2800100),
            Point(3600000, 2800100),
            Point(3800100, 2800100),
        ],
        crs=3035,
    )
    return areas, shapes, cells


def _split(cells: gpd.GeoDataFrame, shapes: gpd.GeoDataFrame) -> tuple[dict[int, float], float]:
    polygons = shapely.make_valid(shapes.geometry.array)
    index, weights, _, _, _ = split_cells_by_overlap(cells, polygons, shapely.STRtree(polygons))
    return dict(zip(index.tolist(), weights.tolist(), strict=True)), float(weights.sum())


def test_cell_split_75_25_and_total_conserved() -> None:
    _, shapes, cells = _grid_case()
    split, total = _split(cells.iloc[:1], shapes)
    assert split == pytest.approx({0: 6.0, 1: 2.0})
    assert total == pytest.approx(8.0)


def test_boundary_centre_cell_is_split_not_dropped() -> None:
    _, shapes, cells = _grid_case()
    split, total = _split(cells.iloc[3:4], shapes)  # centre exactly on the A/B boundary
    assert split == pytest.approx({0: 2.0, 1: 2.0})
    assert total == pytest.approx(4.0)


@pytest.mark.parametrize("covered_width, low_coverage", [(100, (0, 0.0)), (60, (1, 12.5))])
def test_coastal_cell_population_is_conserved(
    covered_width: int, low_coverage: tuple[int, float]
) -> None:
    cells = gpd.GeoDataFrame({"ind": [12.5]}, geometry=[Point(3600100, 2800100)], crs=3035)
    polygons = np.array(
        [
            box(3600000, 2800000, 3600000 + covered_width, 2800200),
            box(3601000, 2800000, 3601200, 2800200),
        ]
    )
    index, weights, _, count, population = split_cells_by_overlap(
        cells, polygons, shapely.STRtree(polygons)
    )
    assert index.tolist() == [0]
    assert weights.tolist() == pytest.approx([12.5])
    assert weights.sum() == pytest.approx(cells["ind"].sum())
    assert (count, population) == low_coverage


def test_weighted_iris_origins_use_area_weighted_pieces() -> None:
    areas, shapes, cells = _grid_case()
    result = weighted_iris_origins(areas, shapes, [cells.iloc[:3], cells.iloc[3:]])
    points = gpd.GeoSeries(
        gpd.points_from_xy(result.lon[:2], result.lat[:2]), crs=4326
    ).to_crs(3035)
    # A: 6 from c1's 75% piece (x 3600075), 6 from c3, 2 from c4's half piece (x 3600100).
    # B: 2 from c1's 25% piece (x 3600175), 2 from c2, 2 from c4's half piece (x 3600200).
    # On one line the weighted medoid is the weighted median piece.
    assert points[0].x == pytest.approx(3600075, abs=0.01)
    assert points[1].x == pytest.approx(3600200, abs=0.01)
    assert points[0].y == pytest.approx(2800100, abs=0.01)
    assert result.origin_method[:2].eq("filosofi_200m_2021_medoid").all()
    assert result.origin_method[2:].eq("legacy_no_grid_weight").all()
    assert (result.origin_shift_m[:2] > 0).all()
    pd.testing.assert_frame_equal(result.loc[2:, areas.columns], areas.loc[2:])
    assert math.isnan(result.origin_shift_m[2])
    assert result.origin_shift_m[3] == 0
    assert result.attrs["cells_below_half_coverage"] == 1
    assert result.attrs["population_below_half_coverage"] == 50.0


def _origin_case(
    polygon: shapely.Geometry, centres: list[tuple[float, float]], population: list[float]
) -> tuple[pd.DataFrame, gpd.GeoDataFrame, gpd.GeoDataFrame]:
    shapes = gpd.GeoDataFrame({"code_iris": ["010010101"]}, geometry=[polygon], crs=3035)
    legacy = gpd.GeoSeries([polygon.representative_point()], crs=3035).to_crs(4326)
    areas = pd.DataFrame({"iris_code": ["010010101"], "lat": legacy.y, "lon": legacy.x})
    cells = gpd.GeoDataFrame({"ind": population}, geometry=[Point(*xy) for xy in centres], crs=3035)
    return areas, shapes, cells


def _origin_xy(result: pd.DataFrame) -> Point:
    return gpd.GeoSeries(gpd.points_from_xy(result.lon, result.lat), crs=4326).to_crs(3035)[0]


@pytest.mark.parametrize("reverse", [False, True])
def test_two_cluster_iris_origin_is_a_populated_piece_not_the_empty_mean(reverse: bool) -> None:
    centres = [(3600100, 2800100), (3600300, 2800100), (3603100, 2800100), (3603300, 2800100)]
    areas, shapes, cells = _origin_case(
        box(3600000, 2800000, 3603400, 2800200), centres, [30.0, 30.0, 20.0, 20.0]
    )
    batches = [cells.iloc[:2], cells.iloc[2:]]
    result = weighted_iris_origins(areas, shapes, batches[::-1] if reverse else batches)
    origin = _origin_xy(result)
    # The weighted mean (x 3601400) is in the empty gap. The medoid is in the larger cluster.
    assert (origin.x, origin.y) == pytest.approx((3600300, 2800100), abs=0.01)
    assert result.origin_method.eq("filosofi_200m_2021_medoid").all()
    assert result.attrs["pop_share_500m_mean_median"] == 0.0
    assert result.attrs["pop_share_500m_mean_p10"] == 0.0
    assert result.attrs["pop_share_500m_medoid_median"] == pytest.approx(0.6)
    assert result.attrs["pop_share_500m_medoid_p10"] == pytest.approx(0.6)
    assert result.attrs["filosofi_allocated_population"] == pytest.approx(100.0)


def test_origin_of_concave_cell_piece_stays_inside_the_iris() -> None:
    u_shape = box(3600000, 2800000, 3600200, 2800200).difference(
        box(3600040, 2800040, 3600160, 2800200)
    )
    areas, shapes, cells = _origin_case(u_shape, [(3600100, 2800100)], [10.0])
    result = weighted_iris_origins(areas, shapes, [cells])
    assert not u_shape.contains(u_shape.centroid)
    assert u_shape.buffer(0.01).contains(_origin_xy(result))


@pytest.mark.parametrize("has_vertex_mean", [False, True])
def test_download_iris_origins_uses_shared_grid_fetch_and_vertex_means(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_vertex_mean: bool,
) -> None:
    folder = tmp_path / "france"
    folder.mkdir()
    target = folder / "iris_centroids.parquet"
    weighted = pd.DataFrame({
        "iris_code": ["010010101"], "lat": [46.0], "lon": [4.0],
        "origin_method": ["filosofi_200m_2021_medoid"],
    })
    weighted.to_parquet(target, index=False)
    shapes = gpd.GeoDataFrame(
        {"code_iris": ["010010101"], "code_insee": ["01001"],
         "nom_commune": ["Commune"], "nom_iris": ["IRIS"], "type_iris": ["H"]},
        geometry=[box(3600000, 2800000, 3600200, 2800200)],
        crs=3035,
    ).to_crs(2154)
    shapes.to_parquet(folder / IRIS_POLYGONS_FILE)
    pin_iris_polygons(folder)
    expected_vertex = download.vertex_mean_origins(shapes)
    legacy = folder / "iris_centroids_vertex_mean.parquet"
    if has_vertex_mean:
        expected_vertex.to_parquet(legacy, index=False)

    def fake_fetch(
        url: str, dest: Path, *, refresh: bool, min_bytes: int, stamp: str
    ) -> FetchResult:
        assert url.endswith("Filosofi2021_carreaux_200m_csv.zip")
        assert dest.parent == folder
        assert refresh and min_bytes == 80_000_000 and stamp == "2021"
        with ZipFile(dest, "w") as archive:
            archive.writestr(
                "carreaux_200m_met.csv", "idcar_200m,ind\nCRS3035RES200mN2800000E3600000,2\n"
            )
        return FetchResult(dest, True, "test", url)

    monkeypatch.setattr(download, "fetch_validated", fake_fetch)
    assert download.download_iris_origins(tmp_path) == target
    first = pd.read_parquet(target)
    assert first.loc[0, "origin_method"] == "filosofi_200m_2021_medoid"
    assert first.loc[0, "origin_shift_m"] > 0
    pd.testing.assert_frame_equal(pd.read_parquet(legacy), expected_vertex)
    download.download_iris_origins(tmp_path)
    pd.testing.assert_frame_equal(pd.read_parquet(target), first)


def test_cog_crosswalk_maps_mergers_and_tracks_splits():
    moves = pd.DataFrame(
        {
            "DATE_EFF": ["2023-01-01", "2023-01-01", "2025-01-01", "2026-01-01", "2026-01-01"],
            "TYPECOM_AV": ["COM"] * 5,
            "TYPECOM_AP": ["COM"] * 5,
            "COM_AV": ["01001", "01002", "01002", "01004", "01004"],
            "COM_AP": ["01002", "01002", "01003", "01004", "01005"],
        }
    )
    result = build_commune_crosswalk(moves, ["01001", "01002", "01004", "2A001"], 2021, 2026)
    assert result == {
        "01001": ("01003",),
        "01002": ("01003",),
        "01004": ("01004", "01005"),
        "2A001": ("2A001",),
    }


def test_geography_projected_area_and_parent_communes():
    shapes = gpd.GeoDataFrame(
        {"CODE_IRIS": ["010010000", "751010101", "971010000"]},
        geometry=[box(0, 0, 1000, 1000), box(0, 0, 100, 100), box(0, 0, 10, 10)],
        crs=2154,
    )
    cog = pd.DataFrame(
        {
            "TYPECOM": ["COM", "ARM", "COM"],
            "COM": ["01001", "75101", "97101"],
            "COMPARENT": [None, "75056", None],
            "REG": ["84", "11", "01"],
        }
    )
    result = build_iris_geography(shapes, cog)
    assert result["com"].tolist() == ["01001", "75056"]
    assert result["area_km2"].tolist() == [1, 0.01]
    assert result["geography_level"].tolist() == ["commune", "IRIS"]


def test_zonal_pm25_weights_partial_cells_and_masks_nodata():
    shapes = gpd.GeoDataFrame(
        {"iris_code": ["a", "b", "c"]},
        geometry=[box(0.5, 0, 2, 1), box(2, 0, 3, 1), box(3, 0, 4, 1)],
        crs=3035,
    )
    values = np.ma.array([[10.0, 16.0, -999.0]], mask=[[False, False, True]])
    result = zonal_pm25(shapes, values, Affine(1, 0, 0, 0, -1, 1), 3035)
    assert result["pm25_ug_m3"].iloc[0] == 14
    assert result["pm25_ug_m3"].iloc[1:].isna().all()


def test_bpe_counts_keeps_unlocated_inventory_unknown():
    geography = pd.DataFrame(
        {
            "iris_code": ["010010101", "010010102", "010020000", "010030000"],
            "com": ["01001", "01001", "01002", "01003"],
        }
    )
    records = pd.DataFrame(
        {
            "iris_code": ["010010101", None, None, "010020000"],
            "com": ["01001", "01001", "01002", "01002"],
            "TYPEQU": ["A101", "A101", "A101", "A101"],
        }
    )
    iris, communes = count_bpe_services(geography, records, {"A101"})
    assert iris["bpe_service_count"].iloc[:2].isna().all()
    assert iris["bpe_service_count"].iloc[2:].tolist() == [2, 0]
    assert communes["bpe_service_count"].tolist() == [2, 2, 0]


def test_table_recomputes_rates_measures_joins_and_keeps_missing():
    geos = pd.DataFrame(
        {
            "iris_code": ["010010101", "010010102", "010020000"],
            "com": ["01001", "01001", "01002"],
            "region": ["A", "A", "B"],
        }
    )
    counts = pd.DataFrame(
        {
            "iris_code": ["010010101", "010010102"],
            "population": [100, 0],
            "elderly_65plus": [20, 0],
            "weekday_trips": [0, 10],
            "stop_count": [0, 1],
        }
    )
    income = pd.DataFrame(
        {"iris_code": ["010010101", "010020000"], "median_disposable_income": [22000, np.nan]}
    )
    result, joins = build_iris_table(geos, {"counts": counts, "income": income})
    assert joins["counts"] == {"matched": 2, "total": 3, "rate": 2 / 3}
    assert joins["income"]["matched"] == 2
    assert result["stops_per_1k"].iloc[0] == result["trips_per_capita"].iloc[0] == 0
    assert result["elderly_share"].iloc[0] == 0.2
    assert result["stops_per_1k"].iloc[1:].isna().all()
    assert result["median_disposable_income"].iloc[1:].isna().all()
    with pytest.raises(ValueError, match="duplicate"):
        build_iris_table(geos, {"counts": pd.concat([counts, counts])})


def test_section_results_use_native_grain_and_english_chart_contract():
    iris = pd.DataFrame(
        {
            "iris_code": ["010010101", "010010102", "010020000", "010030000"],
            "com": ["01001", "01001", "01002", "01003"],
            "region": ["A", "A", "B", "B"],
            "population": [100, 300, 100, 100],
            "weekday_trips": [0, 80, 40, 60],
            "stops_per_1k": [1.0, 2.0, 3.0, 4.0],
            "fedi_score": [0.0, 1.0, 2.0, 3.0],
            "sqi": [10.0, 30.0, 40.0, 60.0],
        }
    )
    health = pd.DataFrame({"com": ["01001", "01002", "01003"], "gp_apl": [1.0, 2.0, 3.0]})
    results = build_section_results(iris, health=health)
    a2 = results["a2_stop_density"]
    assert a2["stats"]["national_avg"] == 2.5
    assert a2["chart_data"]["type"] == "horizontal_bar"
    assert len(a2["chart_data"]["data"]) == 2
    d1 = results["d1_coverage_deprivation"]
    assert d1["stats"]["r"] == 1 and d1["stats"]["p_value"] == 0
    assert d1["stats"]["x_label"] == "F-EDI 2021"
    assert d1["chart_data"]["sample_size"] == 4
    d9a = results["d9a_health_access"]
    assert d9a["stats"]["geography_level"] == "commune"
    assert d9a["stats"]["n"] == 3
    assert d9a["chart_data"]["data"][0] == {"id": "01001", "x": 1.0, "y": 0.2}
    assert results["d9c_crime_access"]["stats"]["r"] is None


def test_bpe_counts_treat_zero_as_zero_and_undetermined_iris_as_unknown(tmp_path):
    path = tmp_path / "bpe.zip"
    rows = [
        "GEO;FACILITY_TYPE;OBS_VALUE",
        "010010101;D307;2",
        "010010101;A101;9",
        "010020000;D307;1",
        "01001_IND;D307;1",
        "01002_IND;B207;3",
    ]
    with ZipFile(path, "w") as archive:
        archive.writestr("ds_bpe_iris_2025_geo_2025.csv", "\n".join(rows))
    universe = pd.DataFrame(
        {
            "iris_code": ["010010101", "010010102", "010020000", "010030000"],
            "com": ["01001", "01001", "01002", "01003"],
        }
    )
    result = read_bpe_counts(path, universe, {"D307", "B207"}).set_index("iris_code")[
        "bpe_service_count"
    ]
    assert result.iloc[:2].isna().all()  # commune 01001 has an unlocated pharmacy and two IRIS
    assert result["010020000"] == 4  # single-IRIS commune absorbs its unlocated shops
    assert result["010030000"] == 0  # nothing listed means none, not unknown


def test_apl_reads_commune_values_below_the_header_block(tmp_path):
    path = tmp_path / "apl.xlsx"
    header = ["Code commune INSEE", "Commune", "APL aux médecins généralistes"]
    frame = pd.DataFrame(
        [[None] * 3] * 8
        + [
            header,
            [None, None, "En nombre de consultations"],
            ["01001", "A", 1.953],
            ["2A004", "B", None],
        ],
    )
    with pd.ExcelWriter(path) as writer:
        frame.to_excel(writer, sheet_name="APL 2024", header=False, index=False)
    result = read_apl(path).set_index("com")["gp_apl"]
    assert result.loc["01001"] == 1.953
    assert math.isnan(result.loc["2A004"])


def test_stable_communes_exclude_both_ends_of_changes():
    moves = pd.DataFrame(
        {
            "DATE_EFF": ["2025-01-01", "2026-01-01"],
            "TYPECOM_AV": ["COM", "COM"],
            "TYPECOM_AP": ["COM", "COM"],
            "COM_AV": ["01001", "01004"],
            "COM_AP": ["01002", "01005"],
        }
    )
    assert stable_communes(moves, ["01001", "01002", "01003", "01004", "01005"], 2024, 2026) == {
        "01003"
    }


def test_apl_and_crime_match_published_arrondissement_or_parent(tmp_path: Path) -> None:
    areas = pd.DataFrame({
        "iris_code": ["751090101", "751090102", "751100101", "693810101", "132010101", "010020000"],
        "com": ["75056", "75056", "75056", "69123", "13055", "01002"],
        "region": ["test"] * 6,
        "population": [100, 300, 100, 100, 100, 100],
        "weekday_trips": [40, 80, 80, 20, 10, 10],
        "sqi": [10, 30, 50, 60, 70, 80],
        "stops_per_1k": [1.0] * 6,
    })
    apl = pd.DataFrame([
        *([[None, None]] * 8),
        ["Code commune INSEE", "APL aux médecins généralistes"],
        [None, "En nombre de consultations"],
        ["75109", 6.833],
        ["75056", 3.0],
        ["01002", 2.0],
        ["69123", 4.0],
    ])
    apl.to_excel(tmp_path / "fr1_apl.xlsx", sheet_name="APL 2024", header=False, index=False)
    pd.DataFrame([
        {
            "CODGEO_2026": code, "annee": 2025, "indicateur": category,
            "unite_de_compte": "Infraction", "nombre": count, "est_diffuse": status,
            "insee_pop": 1000,
        }
        for code, count, status in (
            ("75109", 6, "diff"), ("75056", 10, "diff"), ("01002", 2, "diff"),
            ("69381", 4, "ndiff"), ("69123", 5, "diff"),
        )
        for category in CRIME_CATEGORIES
    ]).to_parquet(tmp_path / "fr1_crime_2025.parquet", index=False)
    (tmp_path / "fr1_cog_movements_2026.csv").write_text(
        "DATE_EFF,TYPECOM_AV,TYPECOM_AP,COM_AV,COM_AP\n2026-01-01,COM,COM,69124,69123\n",
        encoding="utf-8",
    )

    apl, crime = load_commune_observations(tmp_path, areas)
    result = attach_commune_observations(areas, health=apl, crime=crime)
    assert result["gp_apl"].tolist()[:3] == [6.833, 6.833, 3.0]
    assert result["crime_per_1k"].tolist()[:3] == [18.0, 18.0, 30.0]
    for field in ("gp_apl", "crime_per_1k"):
        assert result[f"{field}_commune_code"].tolist()[:3] == ["75109", "75109", "75056"]
        assert result[f"{field}_reason"].iloc[:3].isna().all()
        assert result[field].iloc[3:5].isna().all()
        assert result[f"{field}_reason"].iloc[3:5].str.startswith("No comparable").all()

    sections = build_section_results(result, health=apl, crime=crime)
    health = sections["d9a_health_access"]
    safety = sections["d9c_crime_access"]
    for section in (health, safety):
        assert section["stats"]["geography_level"] == "commune / municipal arrondissement"
        assert section["stats"]["n"] == 3
    assert health["chart_data"]["data"][1:] == [
        {"id": "75056", "x": 3.0, "y": 0.4},
        {"id": "75109", "x": 6.833, "y": 0.3},
    ]
    assert safety["chart_data"]["data"][1:] == [
        {"id": "75056", "x": 30.0, "y": 30.0},
        {"id": "75109", "x": 18.0, "y": 25.0},
    ]

    suppressed = pd.DataFrame({"com": ["75109", "75056"], "crime_per_1k": [np.nan, 30.0]})
    result = attach_commune_observations(areas, health=apl, crime=suppressed)
    assert result["crime_per_1k"].iloc[:2].isna().all()
    assert result["crime_per_1k_commune_code"].iloc[:2].tolist() == ["75109", "75109"]
    assert result["crime_per_1k_reason"].iloc[:2].str.startswith("SSMSI did not publish").all()


def test_bpe_d9e_includes_unlocated_arrondissement_equipment_at_commune_grain(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bpe.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "bpe.csv",
            "GEO;FACILITY_TYPE;OBS_VALUE\n"
            "751170101;D307;2\n75117_IND;D307;3\n"
            "132010101;D307;1\n13201_IND;D307;6\n"
            "693810101;D307;1\n69381_IND;D307;2\n",
        )
    areas = pd.DataFrame({
        "iris_code": ["751170101", "751180101", "132010101", "132020101", "693810101"],
        "com": ["75056", "75056", "13055", "13055", "69123"],
        "region": ["test"] * 5,
        "population": [100] * 5,
        "weekday_trips": [20, 30, 30, 40, 30],
        "stops_per_1k": [1] * 5,
    })
    counts = read_bpe_counts(path, areas)
    assert counts["bpe_service_count"].tolist() == [5, 0, 7, 0, 3]
    result = build_section_results(areas.merge(counts, on="iris_code"))["d9e_barriers_access"]
    assert result["stats"]["geography_level"] == "commune"
    assert [(row["id"], row["x"], row["y"]) for row in result["chart_data"]["data"]] == [
        ("13055", 7, 0.35), ("69123", 3, 0.3), ("75056", 5, 0.25),
    ]



def test_bpe_record_counts_assign_unknown_iris_to_parent_communes() -> None:
    geography = pd.DataFrame({
        "iris_code": ["751170101", "751170102", "751180101"],
        "com": ["75056"] * 3,
    })
    records = pd.DataFrame({
        "iris_code": ["75117_IND", "751180101"],
        "com": ["75117", "75118"],
        "TYPEQU": ["D307", "D307"],
    })
    iris, commune = count_bpe_services(geography, records)
    assert commune["bpe_service_count"].tolist() == [2]
    assert iris["bpe_service_count"].iloc[:2].isna().all()
    assert iris["bpe_service_count"].iloc[2] == 1


def _census(codes: list[str]) -> pd.DataFrame:
    return pd.DataFrame({"iris_code": codes, "population": 1.0})


def test_census_grid_must_equal_metropolitan_rp2023_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grid = pd.DataFrame({"iris_code": ["011940101", "011940102", "440150000"]})
    monkeypatch.setattr(demographics, "IGN_IRIS_FEATURES", 3)
    monkeypatch.setattr(demographics, "POPULATION_REFERENCE_2023", 3)
    # Overseas census rows are outside the metropolitan polygon set.
    require_census_grid(grid, _census(["011940101", "011940102", "440150000", "971010101"]))
    edition_2026 = pd.DataFrame({"iris_code": ["011940103", "011940104", "440150101"]})
    message = r"3 polygon codes have no census row, 3 census codes have no polygon; communes "
    with pytest.raises(ValueError, match=message + "01194, 44015"):
        require_census_grid(edition_2026, _census(["011940101", "011940102", "440150000"]))
    with pytest.raises(ValueError, match="0 polygon codes have no census row, 1 census"):
        require_census_grid(grid.iloc[:2], _census(["011940101", "011940102", "440150000"]))


def test_matching_grid_still_requires_official_count_and_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    codes = ["011940101", "440150000"]
    write_pinned_grid(tmp_path, codes)
    shapes, _ = download.read_pinned_iris_polygons(tmp_path)
    grid = shapes.rename(columns={"code_iris": "iris_code"})
    census = pd.DataFrame({
        "iris_code": [*codes, "971010101"], "population": [66_165_813.9999, 1, 100],
    })
    with pytest.raises(ValueError, match="2 areas; expected 48,512"):
        require_census_grid(grid, census)
    monkeypatch.setattr(demographics, "IGN_IRIS_FEATURES", 2)
    require_census_grid(grid, census)
    census.loc[1, "population"] = 0
    with pytest.raises(ValueError, match="expected 66,165,815"):
        require_census_grid(grid, census)
    census.loc[1, "population"] = None
    with pytest.raises(ValueError, match="missing or invalid metropolitan population"):
        require_census_grid(grid, census)


def test_vertex_mean_origins_average_the_first_exterior_ring_in_wgs84() -> None:
    first = box(700_000, 6_600_000, 700_400, 6_600_200)
    shapes = gpd.GeoDataFrame(
        {
            "code_iris": ["011940101", "440150000"],
            "code_insee": ["01194", "44015"],
            "nom_commune": ["Fareins", "Blain"],
            "nom_iris": ["Nord", ""],
            "type_iris": ["H", "Z"],
        },
        geometry=[
            shapely.MultiPolygon([first, box(710_000, 6_600_000, 710_100, 6_600_100)]),
            box(300_000, 6_700_000, 300_100, 6_700_100).buffer(0),
        ],
        crs=2154,
    )
    result = download.vertex_mean_origins(shapes)
    ring = gpd.GeoSeries([shapely.Point(xy) for xy in first.exterior.coords], crs=2154).to_crs(4326)
    assert result.loc[0, "lon"] == pytest.approx(ring.x.mean(), abs=1e-12)
    assert result.loc[0, "lat"] == pytest.approx(ring.y.mean(), abs=1e-12)
    # Five vertices: the closing vertex is counted, as in the WFS harvest.
    assert len(first.exterior.coords) == 5
    assert result["iris_code"].tolist() == ["011940101", "440150000"]
    assert result["name"].tolist() == ["Nord", "Blain"]
    assert result[["com", "commune_name", "type_iris"]].values.tolist() == [
        ["01194", "Fareins", "H"], ["44015", "Blain", "Z"],
    ]


def test_origin_table_is_aligned_to_the_pinned_grid() -> None:
    table = pd.DataFrame({
        "iris_code": ["010010000", "011940103", "011940104"],
        "com": ["01001", "01194", "01194"], "region": "auvergne-rhone-alpes",
        "name": ["L'Abergement", "Fareins 3", "Fareins 4"],
        "stop_count": [3, 1, 2], "no_service": [False, True, False],
        "population": [10.0, 20.0, 30.0], "lat": 46.0, "lon": 4.8,
    })
    geography = pd.DataFrame({
        "iris_code": ["010010000", "011940101", "011940102"],
        "com": ["01001", "01194", "01194"], "region": "Auvergne-Rhône-Alpes",
    })
    legacy = pd.DataFrame({
        "iris_code": ["010010000", "011940101", "011940102"],
        "name": ["L'Abergement", "Nord", "Sud"], "commune_name": "Fareins",
        "type_iris": ["Z", "H", "H"],
    }).set_index("iris_code")
    cog = pd.DataFrame({"TYPECOM": "COM", "COM": ["01001", "01194"], "REG": "84", "DEP": "01"})
    out = align_origin_table(table, geography, legacy, cog)
    assert out["iris_code"].tolist() == ["010010000", "011940101", "011940102"]
    kept = out.iloc[0]
    assert (kept["stop_count"], kept["no_service"], kept["population"]) == (3, False, 10.0)
    added = out.iloc[1:]
    assert added["region"].tolist() == ["auvergne-rhone-alpes"] * 2
    assert added["name"].tolist() == ["Nord", "Sud"]
    # The full pack rebuild fills service and population; until then they are null.
    assert added[["stop_count", "no_service", "population", "lat", "lon"]].isna().all().all()
    assert str(out["stop_count"].dtype) == "Int64" and str(out["no_service"].dtype) == "boolean"
    assert "reg" not in out and "dep" not in out
    unchanged = align_origin_table(table.iloc[:1], geography.iloc[:1], legacy, cog)
    pd.testing.assert_frame_equal(unchanged, table.iloc[:1])


def test_processed_origins_refuse_a_grid_other_than_rp2023(tmp_path: Path) -> None:
    grid = ["011940103", "011940104"]
    write_pinned_grid(tmp_path, grid)
    write_census(tmp_path, pd.DataFrame({
        "iris_code": ["011940101", "011940102"], "population": 100,
    }))
    pd.DataFrame({"iris_code": grid, "region": "auvergne-rhone-alpes"}).to_parquet(
        tmp_path / "iris_table.parquet"
    )
    with pytest.raises(ValueError, match="do not match the RP 2023 IRIS geography"):
        demographics.write_processed_origins(tmp_path, tmp_path)
    (tmp_path / "fr1_iris_polygons_2154.parquet.source.json").unlink()
    with pytest.raises(ValueError, match="pinned receipt"):
        demographics.write_processed_origins(tmp_path, tmp_path)


def test_processed_origins_gain_and_lose_iris_with_the_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    grid = ["011940101", "011940102"]
    write_pinned_grid(tmp_path, grid)
    write_census(tmp_path, pd.DataFrame({"iris_code": grid, "population": 100}))
    monkeypatch.setattr(demographics, "IGN_IRIS_FEATURES", 2)
    monkeypatch.setattr(demographics, "POPULATION_REFERENCE_2023", 200)
    pd.DataFrame({
        "iris_code": ["011940101", "011940103"], "region": "auvergne-rhone-alpes",
        "lat": 46.0, "lon": 4.8,
    }).to_parquet(tmp_path / "iris_table.parquet")
    vertex = download.vertex_mean_origins(
        gpd.read_parquet(tmp_path / "fr1_iris_polygons_2154.parquet").assign(
            nom_commune="Fareins", nom_iris=["Nord", "Sud"], type_iris="H",
        )
    )
    vertex.to_parquet(tmp_path / "iris_centroids_vertex_mean.parquet")
    seen = []

    def pieces(
        legacy: pd.DataFrame, _shapes: gpd.GeoDataFrame, _grid: object,
    ) -> tuple[pd.DataFrame, pd.DataFrame]:
        seen.append(legacy["iris_code"].tolist())
        iris = legacy.assign(origin_shift_m=0.0, origin_method="fixture")
        points = iris[["iris_code", "lat", "lon"]].assign(origin_rank=0, weight=1.0)
        return iris, points

    monkeypatch.setattr(demographics, "read_filosofi_population_grid", lambda *_: None)
    monkeypatch.setattr(demographics, "weighted_iris_origin_pieces", pieces)
    demographics.write_processed_origins(tmp_path, tmp_path)
    assert seen == [grid]
    table = pd.read_parquet(tmp_path / "iris_table.parquet")
    assert table["iris_code"].tolist() == grid
    assert table["lat"].tolist() == vertex["lat"].tolist()
    assert pd.read_parquet(tmp_path / demographics.ORIGINS_FILE)["iris_code"].tolist() == grid
