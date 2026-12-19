"""Hand-calculated France A-AREA fixtures. No warehouse or external services."""

import hashlib
import json
import shutil
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZipFile

import duckdb
import geopandas as gpd
import pytest
from pyproj import Transformer
from shapely.geometry import box

from aequitas.verify.compare import SectionObservation, compare_section, query_section
from aequitas.verify.france.area import REGIONS
from aequitas.verify.france.pins import (
    IGN_IRIS_ARCHIVE_SHA256,
    IGN_IRIS_ARCHIVE_URL,
    IGN_IRIS_EDITION,
    IRIS_POLYGONS_FILE,
    IRIS_POLYGONS_RECEIPT,
)
from aequitas.verify.registry import SectionMetric, section_metrics
from aequitas.verify.second import SecondEvidence
from aequitas.verify.second import prepare as prepare_reference

POINTS = [(42.1, 9.1), (42.2, 9.2), (48.1, -2.1), (48.2, -2.2)]
CODES = ("2A001", "2A002", "35001", "35002")


def _pin_polygons(raw: Path, *, edition: str = IGN_IRIS_EDITION) -> None:
    digest = hashlib.sha256((raw / IRIS_POLYGONS_FILE).read_bytes()).hexdigest()
    (raw / IRIS_POLYGONS_RECEIPT).write_text(json.dumps({
        "edition": edition, "url": IGN_IRIS_ARCHIVE_URL,
        "archive_sha256": IGN_IRIS_ARCHIVE_SHA256, "parquet_sha256": digest,
    }), encoding="utf-8")


def _workbook(path: Path, sheet: str, rows: list[tuple[str | int, ...]]) -> None:
    namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    relations = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    body = []
    for i, row in enumerate(rows, 1):
        cells = "".join(
            f'<c r="{chr(65 + j)}{i}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>'
            for j, value in enumerate(row)
        )
        body.append(f'<row r="{i}">{cells}</row>')
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{namespace}" xmlns:r="{relations}">'
            f'<sheets><sheet name="{sheet}" r:id="rId1"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships><Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{namespace}"><sheetData>{"".join(body)}</sheetData></worksheet>',
        )


def _geography(root: Path, db: duckdb.DuckDBPyConnection) -> Path:
    raw = root / "data/raw/france"
    raw.mkdir(parents=True)
    (raw / "fr1_cog_2025.csv").write_text(
        "TYPECOM,COM,COMPARENT,REG\nCOM,2A001,,94\nCOM,2A002,,94\n"
        "ARM,35001,35003,53\nCOM,35003,,53\nCOM,35002,,53\n"
    )
    rp = ["GEO;GEO_OBJECT;TIME_PERIOD;SEX;AGE;IMMI;NATIONALITY_TYPE;HAR;RP_MEASURE;OBS_VALUE"]
    edi = [("IRIS", "EDI2021")]
    density = [("INSEE",)] * 4 + [("CODGEO", "DENS7")]
    for code, level in zip(("2A001", "2A002", "35003", "35002"), (4, 5, 1, 7), strict=True):
        density.append((code, level))
    _workbook(raw / "fr1_density_2025.xlsx", "Maille communale", density)

    project = Transformer.from_crs(4326, 2154, always_xy=True)
    db.execute("CREATE TABLE polygons (code_iris VARCHAR, geometry BLOB)")
    db.execute("CREATE TABLE origins (iris_code VARCHAR, lat DOUBLE, lon DOUBLE)")
    for group, (code, (lat, lon)) in enumerate(zip(CODES, POINTS, strict=True)):
        x, y = project.transform(lon, lat)
        for i in range(15):
            iris = f"{code}{i + 1:04d}"
            rp.append(f"{iris};IRIS;2023;_T;_T;_T;_T;_T;POP;{200 if group == 1 else 100}")
            edi.append((iris, 60 - 15 * group - i))
            db.execute(
                "INSERT INTO polygons VALUES (?, ?)", [iris, box(x, y, x + 100, y + 100).wkb]
            )
            db.execute("INSERT INTO origins VALUES (?, ?, ?)", [iris, lat, lon])
    # Wrong vintage, sex subtotal, and overlapping commune total must never contribute.
    rp.extend(
        [
            "2A0010001;IRIS;2022;_T;_T;_T;_T;_T;POP;900",
            "2A0010001;IRIS;2023;F;_T;_T;_T;_T;POP;900",
            "2A001;COM;2023;_T;_T;_T;_T;_T;POP;900",
        ]
    )
    with ZipFile(raw / "fr1_population_2023_melodi.zip", "w") as archive:
        archive.writestr("DS_RP_POPULATION_PRINC_IRIS_2023_data.csv", "\n".join(rp))
    _workbook(raw / "EDI2021_IRIS_FM.xlsx", "EDI2021_IRIS", edi)
    polygons = db.table("polygons").df()
    geometry = gpd.GeoSeries.from_wkb(polygons.pop("geometry").map(bytes), crs=2154)
    gpd.GeoDataFrame(polygons, geometry=geometry).to_parquet(raw / IRIS_POLYGONS_FILE)
    _pin_polygons(raw)
    db.table("origins").write_parquet(str(raw / "iris_centroids.parquet"))
    processed = root / "data/processed/france"
    processed.mkdir(parents=True, exist_ok=True)
    db.sql("SELECT *, 0 AS origin_rank FROM origins").write_parquet(
        str(processed / "iris_origins.parquet")
    )
    return raw


def _feed(
    folder: Path,
    name: str = "mixed.zip",
    *,
    sunday: bool = True,
    undated: bool = False,
) -> None:
    folder.mkdir(exist_ok=True)
    stop_locs = POINTS[:3] if not undated else POINTS[3:]
    stops = [f"{i},{lat},{lon},Stop {lat}" for i, (lat, lon) in enumerate(stop_locs)]
    with ZipFile(folder / name, "w") as archive:
        archive.writestr("stops.txt", "stop_id,stop_lat,stop_lon,stop_name\n" + "\n".join(stops))
        archive.writestr("routes.txt", "route_id,route_type\nb,3\nr,100\nx,9999\n")
        if undated:
            archive.writestr("trips.txt", "trip_id,route_id,service_id\nu,b,missing\n")
            archive.writestr(
                "stop_times.txt", "trip_id,stop_id,departure_time,stop_sequence\nu,0,19:00:00,1\n"
            )
            return
        archive.writestr(
            "trips.txt",
            "trip_id,route_id,service_id\nf,b,w\nlate,b,w\nearly,b,w\nrail,r,w\n"
            "s,b,sun\nrs,r,sun\nunsupported,x,w\n",
        )
        archive.writestr(
            "stop_times.txt",
            "trip_id,stop_id,departure_time,stop_sequence\nf,0,08:00:00,1\nlate,0,24:00:00,1\n"
            "early,2,18:59:59,1\nrail,1,18:00:00,1\ns,0,12:00:00,1\nrs,1,12:00:00,1\n"
            "unsupported,2,19:59:00,1\n",
        )
        archive.writestr(
            "frequencies.txt",
            "trip_id,start_time,end_time,headway_secs\nf,18:30:00,19:30:00,1800\n",
        )
        archive.writestr(
            "calendar_dates.txt",
            "service_id,date,exception_type\nw,20261208,1\n"
            + ("sun,20261213,1\n" if sunday else ""),
        )


def _fixture_reach(
    root: Path,
    db: duckdb.DuckDBPyConnection,
    *,
    skip: str | None = None,
    odd_fingerprint: str | None = None,
    odd_date: str | None = None,
) -> None:
    """Write the 13 regional reach files. Only Bretagne and Corse hold fixture IRIS."""
    rows = {
        "corse": "('2A0010001', 'gp', 0, 2, 10, NULL), ('2A0020001', 'gp', NULL, 4, 20, NULL)",
        "bretagne": "('350010001', 'gp', 3, 6, 30, NULL), "
        "('350020001', 'gp', 0, 0, 0, 'Unroutable')",
    }
    for _, region, _ in REGIONS:
        if region == skip:
            continue
        folder = root / "data/processed/france/reach" / region
        folder.mkdir(parents=True, exist_ok=True)
        odd = region == "corse"
        fingerprint = odd_fingerprint if odd and odd_fingerprint else "one"
        day = odd_date if odd and odd_date else "2026-12-08"
        values = rows.get(region, f"('{region}', 'gp', 1, 1, 1, NULL)")
        attrs = json.dumps({"input_fingerprint": fingerprint})
        db.execute(f"""
            COPY (SELECT * REPLACE (reason::VARCHAR AS reason), '{day}' AS reference_date
                  FROM (VALUES {values})
                  t(iris_code, dest_type, t_15, t_30, t_45, reason))
            TO '{folder / "reach_france.parquet"}'
            (FORMAT parquet, KV_METADATA {{PANDAS_ATTRS: '{attrs}'}})
        """)


@pytest.fixture
def prepared(tmp_path: Path) -> Iterator[tuple[duckdb.DuckDBPyConnection, SecondEvidence]]:
    from aequitas.verify.france.area import prepare

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        _feed(raw / "nap_gtfs")
        _fixture_reach(tmp_path, db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        yield db, evidence


def _metric(
    db: duckdb.DuckDBPyConnection,
    section: str,
    field: str,
    mode: str = "bus",
    region: str = "all",
    urban_rural: str = "all",
) -> SectionObservation:
    metric = next(m for m in section_metrics("france") if m.key == f"{section}:$.{field}")
    for key, value in (("mode", mode), ("region", region), ("urban_rural", urban_rural)):
        db.execute(f"SET VARIABLE verify_{key} = ?", [value])
    observation = query_section(db, metric.second, metric)
    assert observation.present
    return observation


def test_scoped_proximity_and_dated_service(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, evidence = prepared
    a3 = "a3_walking_distance"
    assert _metric(db, a3, "pct_covered").value == pytest.approx(40)
    assert _metric(db, a3, "pop_covered", "all").value == 6000
    assert _metric(db, a3, "pop_total").value == 7500
    assert _metric(db, a3, "pct_covered", "bus", "corse", "rural").value == 0
    assert _metric(db, "a5_service_deserts", "pop_affected").value == 4500
    assert _metric(db, "a5_service_deserts", "n_desert_lsoas").value == 30
    assert _metric(db, "a6_urban_rural_gap", "gap_pp", "bus", "corse", "rural").value == 100
    assert _metric(db, "f5_rural_penalty", "penalty_pp", "all", "corse").value == 0
    density = _metric(db, "a2_stop_density", "ranking").value
    assert density == [
        {"code": "bretagne", "label": "Bretagne", "value": 5},
        {"code": "corse", "label": "Corse", "value": 5},
    ]
    assert _metric(db, "b1_frequency", "value").value == pytest.approx(37.5)
    assert _metric(db, "b2_operating_hours", "pct_evening_isolated").value == 75
    assert _metric(db, "b2_operating_hours", "n_evening_isolated").value == 45
    assert _metric(db, "b3_weekend_penalty", "pct_sunday_deserts", "all").value == 50
    assert _metric(db, "b3_weekend_penalty", "n_sunday_deserts").value == 45
    assert db.execute("SELECT sum(area_km2) FROM area_geography").fetchone()[0] == pytest.approx(
        0.6
    )
    assert any(path.endswith("fr1_population_2023_melodi.zip") for path in evidence.inputs)


def test_geography_uses_only_primary_snapshot_origins(tmp_path: Path) -> None:
    from aequitas.verify.france.area import _geography as prepare_geography

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        processed = tmp_path / "data/processed/france"
        db.sql("""
            SELECT iris_code, lat + 0.05 AS lat, lon, 0 AS origin_rank FROM origins
            UNION ALL SELECT *, 1 AS origin_rank FROM origins
        """).write_parquet(str(processed / "iris_origins.parquet"))
        evidence = SecondEvidence()
        prepare_geography(db, tmp_path, raw, evidence)
        assert db.sql("SELECT count(*) FROM area_geography").fetchone() == (60,)
        point = db.sql("SELECT x, y FROM area_geography WHERE iris_code = '2A0010001'").fetchone()
        lat, lon = POINTS[0]
        expected = Transformer.from_crs(4326, 2154, always_xy=True).transform(lon, lat + 0.05)
        assert point == pytest.approx(expected)
        assert "data/processed/france/iris_origins.parquet" in evidence.inputs
        assert str((raw / IRIS_POLYGONS_RECEIPT).relative_to(tmp_path)) in evidence.inputs
        assert "data/raw/france/iris_centroids.parquet" not in evidence.inputs


def test_area_geography_refuses_a_2026_polygon_receipt(tmp_path: Path) -> None:
    from aequitas.verify.france.area import _geography as prepare_geography

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        _pin_polygons(raw, edition="2026-01-01")
        with pytest.raises(ValueError, match="not the pinned IGN CONTOURS-IRIS edition"):
            prepare_geography(db, tmp_path, raw, SecondEvidence())
        table = db.sql("SELECT count(*) FROM duckdb_tables() WHERE table_name = 'area_land'")
        assert table.fetchone() == (0,)


def test_geography_rejects_an_iris_with_only_a_secondary_medoid(tmp_path: Path) -> None:
    from aequitas.verify.france.area import _geography as prepare_geography

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        db.sql("""
            SELECT *, (iris_code = '2A0010001')::INTEGER AS origin_rank FROM origins
        """).write_parquet(str(tmp_path / "data/processed/france/iris_origins.parquet"))
        with pytest.raises(ValueError, match=r"1 IRIS missing.*iris_origins"):
            prepare_geography(db, tmp_path, raw, SecondEvidence())


def test_zero_population_has_no_sfca_score_but_is_known_demand(tmp_path: Path) -> None:
    from aequitas.verify.france.area import prepare

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        _feed(raw / "nap_gtfs")
        member = "DS_RP_POPULATION_PRINC_IRIS_2023_data.csv"
        with ZipFile(raw / "fr1_population_2023_melodi.zip") as archive:
            rp = archive.read(member).decode()
        (raw / member).write_text(
            rp.replace("2A0010001;IRIS;2023;_T;_T;_T;_T;_T;POP;100",
                       "2A0010001;IRIS;2023;_T;_T;_T;_T;_T;POP;0")
        )
        prepare(db, tmp_path, SecondEvidence())
        assert db.sql("""
            SELECT sfca_score_norm FROM area_sfca WHERE iris_code = '2A0010001'
        """).fetchone() == (None,)
        assert db.sql("""
            SELECT sfca_reason FROM area_sfca WHERE iris_code = '2A0010001'
        """).fetchone() == ("zero_population",)
        assert db.sql("""
            SELECT sfca_score_norm, sfca_reason FROM area_sfca WHERE iris_code = '2A0010002'
        """).fetchone() == (1.0, None)
        assert _metric(db, "a3_walking_distance", "n_sfca_iris").value == 59


def test_equity_and_rankings(prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence]) -> None:
    db, _ = prepared
    gini = "f1_gini"
    assert _metric(db, gini, "gini").value == pytest.approx(0.7)
    assert _metric(db, gini, "gini", "bus", "corse").value == pytest.approx(2 / 3)
    assert _metric(db, gini, "gini", "bus", "all", "urban").value == pytest.approx(0.25)
    # National tied population mid-ranks allocate service in six decile bands.
    midpoint = (18 * 0.04 + 18 * 0.12 + 9 * 0.22 + 6 * 0.64 + 6 * 0.72 + 3 * 0.8) / 60
    assert _metric(db, gini, "concentration_index").value == pytest.approx(2 * midpoint - 1)
    assert _metric(db, gini, "palma").value == 0
    assert _metric(db, "a4_coverage_equity", "gini").value == pytest.approx(0.7)
    assert _metric(db, "a7_investment_gap", "target").value == pytest.approx(0.005)
    assert _metric(db, "a7_investment_gap", "gap_trips").value == pytest.approx(22.5)
    assert _metric(db, "f2_disparity_ratio", "ratio").value == 0
    assert _metric(db, "f2_disparity_ratio", "by_decile").value[0] == {
        "decile": 1,
        "trips_per_capita": 0.03,
    }
    assert _metric(db, "d7_deprivation_urban_rural", "n_with_fedi").value == 60
    matrix = _metric(db, "d7_deprivation_urban_rural", "coverage_by_cell.values").value
    assert len(matrix) == 10
    assert matrix[0] == [100, None]
    assert matrix[-1] == [None, 0]
    assert _metric(db, "f6_equitable_regions", "ranking").value[0] == {
        "code": "bretagne",
        "label": "Bretagne",
        "value": 50,
    }
    assert _metric(db, "j4_investment_priority", "ranking").value[0] == {
        "code": "corse",
        "label": "Corse",
        "value": 3000,
    }


def test_reach_means_and_stop_catchment_sfca(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    a3 = "a3_walking_distance"
    assert _metric(db, a3, "reach.gp.t_15.mean", "all").value == 1.5
    assert _metric(db, a3, "reach.gp.t_15.n_observed", "all").value == 2
    # Population-weighted: (2 x 100 + 4 x 200) / 300.
    assert _metric(db, a3, "reach.gp.t_30.mean", "all", "corse").value == pytest.approx(10 / 3)
    assert _metric(db, a3, "sfca_score_norm", "all").value == pytest.approx(0.375)
    assert _metric(db, a3, "sfca_score_norm").value == pytest.approx(0.375)


def _registered(key: str) -> SectionMetric:
    return next(m for m in section_metrics("france") if m.key == key)


@pytest.mark.parametrize(
    "key",
    [
        "a3_walking_distance:$.pop_covered",
        "a3_walking_distance:$.pop_total",
        "a5_service_deserts:$.pop_affected",
        "a7_investment_gap:$.gap_trips",
        "a7_investment_gap:$.people_gap",
        "j4_investment_priority:$.ranking",
    ],
)
def test_population_sums_tolerate_summation_order_but_not_fractional_errors(key: str) -> None:
    metric = _registered(key)
    national = 65_432_109.123456
    # Re-ordering ~50,000 fractional RP 2023 weights moves the sum by far more than 1e-7.
    reordered = national + 3e-6
    def observe(value: float) -> SectionObservation:
        if metric.compare == "list":
            return SectionObservation([{"code": "corse", "value": value}])
        return SectionObservation(value)

    same = compare_section("a", metric, observe(national), observe(reordered))
    fractional = compare_section("a", metric, observe(national), observe(national + 0.4))
    assert same.status == "PASS"
    assert fractional.status == "FAIL"


@pytest.mark.parametrize(
    ("key", "rounded", "unrounded"),
    [
        ("f1_gini:$.gini", 0.1235, 0.12345),
        ("a4_coverage_equity:$.gini", 0.1235, 0.12345),
        ("f1_gini:$.palma", 1.235, 1.2345),
        ("f1_gini:$.concentration_index", -0.1235, -0.12345),
        ("f2_disparity_ratio:$.ratio", 2.35, 2.345),
    ],
)
def test_rounded_equity_values_pass_exactly_at_the_rounding_boundary(
    key: str, rounded: float, unrounded: float
) -> None:
    metric = _registered(key)
    boundary = compare_section(
        "a", metric, SectionObservation(rounded), SectionObservation(unrounded)
    )
    beyond = unrounded - 2 * (rounded - unrounded)
    outside = compare_section("a", metric, SectionObservation(rounded), SectionObservation(beyond))
    assert boundary.status == "PASS"
    assert outside.status == "FAIL"


def test_reasons_are_written_only_for_null_values(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    for section, field in (
        ("a3_walking_distance", "pct_covered"),
        ("a3_walking_distance", "pop_total"),
        ("a5_service_deserts", "pop_affected"),
        ("f1_gini", "gini"),
        ("b3_weekend_penalty", "pct_sunday_deserts"),
        ("a2_stop_density", "ranking"),
    ):
        observation = _metric(db, section, field)
        assert observation.value is not None and observation.reason is None, (section, field)
    # Empty urban or rural cells are explained once for the whole matrix.
    matrix = _metric(db, "d7_deprivation_urban_rural", "coverage_by_cell.values")
    assert None in matrix.value[0] and matrix.reason


def test_commune_geography_maps_delegated_and_associated_communes_to_parent(
    tmp_path: Path,
) -> None:
    from aequitas.verify.france.area import COMMUNES

    path = tmp_path / "cog.csv"
    path.write_text(
        "TYPECOM,COM,COMPARENT,REG\nCOM,01001,,84\nCOMD,01001,01001,\n"
        "COMD,01002,01001,\nCOMA,01003,01001,84\nARM,75101,75056,\nCOM,75056,,11\n",
        encoding="utf-8",
    )
    with closing(duckdb.connect()) as db:
        rows = db.execute(f"{COMMUNES} ORDER BY COM", [str(path)]).fetchall()
    assert rows == [
        ("01001", "01001", "84"),
        ("01002", "01001", "84"),
        ("01003", "01001", "84"),
        ("75056", "75056", "11"),
        ("75101", "75056", "11"),
    ]


def test_missing_days_are_null_and_plugin_runs_without_legacy_inputs(tmp_path: Path) -> None:
    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        _feed(raw / "nap_gtfs", sunday=False)
        _feed(raw / "nap_gtfs", "undated.zip", undated=True)
        evidence = prepare_reference(db, "france", tmp_path)
        sunday = _metric(db, "b3_weekend_penalty", "pct_sunday_deserts")
        assert sunday.value is None and sunday.reason
        assert _metric(db, "b3_weekend_penalty", "n_observed").value == 0
        assert _metric(db, "b2_operating_hours", "n_observed").value == 60
        assert _metric(db, "a3_walking_distance", "pop_covered").value == 3000
        assert _metric(db, "a3_walking_distance", "reach.gp.t_15.mean", "all").value is None
        assert "total_population" in evidence.blocked
        assert not any(key.startswith("a3_walking_distance") for key in evidence.blocked)


def test_modes_share_one_weekday_selected_using_calendar_exceptions(tmp_path: Path) -> None:
    from aequitas.verify.france.area import prepare

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        feeds = raw / "nap_gtfs"
        feeds.mkdir()
        with ZipFile(feeds / "different-dates.zip", "w") as archive:
            archive.writestr("routes.txt", "route_id,route_type\nb,3\nr,2\n")
            archive.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,42.1,9.1\n")
            archive.writestr(
                "trips.txt", "trip_id,route_id,service_id\nb,b,reg\nr1,r,extra\nr2,r,extra"
            )
            archive.writestr(
                "stop_times.txt",
                "trip_id,stop_id,departure_time,stop_sequence\n"
                "b,x,19:00:00,1\nr1,x,19:00:00,1\nr2,x,19:00:00,1\n",
            )
            archive.writestr(
                "calendar.txt",
                "service_id,monday,tuesday,wednesday,thursday,friday,"
                "saturday,sunday,start_date,end_date\nreg,0,1,1,0,0,0,0,20261208,20261209\n",
            )
            archive.writestr(
                "calendar_dates.txt",
                "service_id,date,exception_type\nreg,20261209,2\nextra,20261209,1\n",
            )
        with ZipFile(feeds / "flex.zip", "w") as archive:
            archive.writestr("routes.txt", "route_id,route_type\nb,3\n")
            archive.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nx,42.1,9.1\n")
            archive.writestr("trips.txt", "trip_id,route_id,service_id\nb,b,w\n")
            archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1")
            archive.writestr("stop_times.txt", "trip_id,location_group_id,stop_sequence\nb,g,1\n")
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        assert any("flex.zip" in note and "fixed stop" in note for note in evidence.notes)
        assert evidence.reference_dates["area/bus/different-dates.zip"]["weekday"] == "2026-12-09"
        assert evidence.reference_dates["area/all/different-dates.zip"]["weekday"] == "2026-12-09"
        assert db.execute("""
            SELECT mode, weekday, evening FROM area_service WHERE iris_code = '2A0010001'
            ORDER BY mode
        """).fetchall() == [("all", 2, 2), ("bus", 0, 0)]


def test_active_local_archives_follow_dated_geographic_admission(tmp_path: Path) -> None:
    from aequitas.verify.france.area import _gtfs

    raw = tmp_path / "data/raw/france"
    feeds = raw / "nap_gtfs"
    feeds.mkdir(parents=True)

    def write(
        name: str, *, day: str = "20261208", coords: str = "42.1,9.1", trip: str = "t",
        extra_routes: str = "", headsign: str = "Centre", service: str = "w",
    ) -> None:
        with ZipFile(feeds / f"{name}.zip", "w") as archive:
            archive.writestr("agency.txt", "agency_name\nFixture\n")
            archive.writestr(
                "routes.txt", "route_id,route_type,route_short_name\nb,3,1\n" + extra_routes,
            )
            archive.writestr(
                "trips.txt", "trip_id,route_id,service_id,trip_headsign\n"
                f"{trip},b,{service},{headsign}\n",
            )
            archive.writestr("stops.txt", f"stop_id,stop_lat,stop_lon\nx,{coords}\n")
            archive.writestr(
                "calendar_dates.txt", f"service_id,date,exception_type\n{service},{day},1\n",
            )
            archive.writestr(
                "stop_times.txt", f"trip_id,stop_id,departure_time\n{trip},x,08:00:00\n",
            )

    write("current")
    write("other-date", day="20261209")
    write("local", coords="42.2,9.2", headsign='"Service "Centre" Annex"', service="local")
    write("relabelled-copy", trip="other-id")
    write("blank", coords=",")
    write("conflicting-routes", extra_routes="b,3,2\n")
    shutil.copyfile(feeds / "current.zip", feeds / "flagged.zip")
    shutil.copyfile(feeds / "current.zip", feeds / "available-copy.zip")
    (raw / "nap_gtfs_manifest.json").write_text(json.dumps({"feeds": [
        {"path": f"{name}.zip", "status": "present"}
        for name in ("current", "other-date", "blank")
    ] + [{"path": "local.zip", "status": "orphan"}]}))
    (raw / "nap_gtfs_catalog.json").write_text(json.dumps([
        {"resource_id": name, "is_available": name != "flagged"}
        for name in (
            "current", "other-date", "blank", "flagged", "available-copy", "conflicting-routes",
        )
    ]))

    with closing(duckdb.connect()) as db:
        evidence = SecondEvidence()
        _gtfs(db, tmp_path, raw, evidence)
        assert evidence.reference_dates == {
            f"area/{mode}/{name}.zip": {"weekday": "2026-12-08", "saturday": None, "sunday": None}
            for mode in ("all", "bus") for name in ("available-copy", "local")
        }
        assert db.sql("SELECT lat, departures FROM area_sfca_supply ORDER BY lat").fetchall() == [
            (42.1, 1.0), (42.2, 1.0),
        ]


def test_copied_stops_and_trips_keep_the_largest_publisher_multiplicity(tmp_path: Path) -> None:
    from aequitas.verify.france.area import prepare

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        feeds = raw / "nap_gtfs"
        feeds.mkdir()
        for name, trip_ids in (("local.zip", ("1", "2")), ("regional.zip", ("A",))):
            with ZipFile(feeds / name, "w") as archive:
                archive.writestr("routes.txt", "route_id,route_type\nb,3\n")
                archive.writestr(
                    "stops.txt",
                    "stop_id,stop_lat,stop_lon,stop_name\nx,42.1,9.1,Église\ny,42.2,9.2,Gare\n",
                )
                archive.writestr(
                    "calendar_dates.txt",
                    "service_id,date,exception_type\nw,20261208,1\nw,20261213,1\n",
                )
                archive.writestr(
                    "trips.txt",
                    "trip_id,route_id,service_id\n" + "".join(f"{trip},b,w\n" for trip in trip_ids),
                )
                archive.writestr(
                    "stop_times.txt",
                    "trip_id,stop_id,departure_time,stop_sequence\n"
                    + "".join(f"{trip},x,19:00:00,1\n{trip},y,19:15:00,2\n" for trip in trip_ids),
                )
        prepare(db, tmp_path, SecondEvidence())
        assert db.execute("""
            SELECT stops, weekday, evening, sunday FROM area_service
            WHERE iris_code = '2A0010001' AND mode = 'bus'
        """).fetchone() == (1, 2, 2, 2)


def test_coverage_and_correlations_use_retained_weekday_pickups(tmp_path: Path) -> None:
    from aequitas.verify.france import area, correlations

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        with ZipFile(raw / "fr1_population_2023_melodi.zip") as archive:
            population = archive.read(area.RP_MEMBER).decode()
        (raw / area.RP_MEMBER).write_text(
            population + "\n2A0010001;IRIS;2023;_T;_T;1;_T;_T;POP;10"
            "\n2A0020001;IRIS;2023;_T;_T;1;_T;_T;POP;40\n"
            "2A0010001;IRIS;2023;_T;Y_GE65;_T;_T;_T;POP;20\n"
        )
        feeds = raw / "nap_gtfs"
        feeds.mkdir()
        # Endpoints and call counts match, but the middle stops differ. The larger
        # bus publisher's extra trip runs on Saturday outside the stop clip.
        # The smaller bus publisher has more trips once rail is included.
        for name, middle, flex in (
            ("a-broad.zip", "broad", "broad-flex"), ("z-local.zip", "local", "local-flex"),
        ):
            with ZipFile(feeds / name, "w") as archive:
                archive.writestr("routes.txt", "route_id,route_type\nr,3\nrail,100\n")
                archive.writestr(
                    "stops.txt",
                    "stop_id,stop_lat,stop_lon\nx,42.11,9.11\ny,42.21,9.21\n"
                    "broad,42.1,9.1\nlocal,42.2,9.2\nbroad-flex,48.1,-2.1\n"
                    "local-flex,48.2,-2.2\noutside,52,9\n",
                )
                archive.writestr(
                    "calendar_dates.txt",
                    "service_id,date,exception_type\nw,20261208,1\ns,20261212,1\n",
                )
                extras = [("extra", "r", "s")] if middle == "broad" else [
                    ("extra", "rail", "w"), ("extra2", "rail", "w"),
                ]
                archive.writestr(
                    "trips.txt", "trip_id,route_id,service_id\nt,r,w\n"
                    + "".join(f"{trip},{route},{service}\n" for trip, route, service in extras),
                )
                archive.writestr(
                    "stop_times.txt",
                    "trip_id,stop_id,stop_sequence,departure_time,pickup_type,"
                    "start_pickup_drop_off_window,end_pickup_drop_off_window\nt,x,1,19:00:00,,,\n"
                    f"t,{middle},2,19:10:00,,,\nt,{flex},3,,2,19:10:00,19:20:00\n"
                    "t,y,4,19:20:00,,,\n"
                    + "".join(f"{trip},outside,1,08:00:00,,,\n" for trip, _, _ in extras),
                )
        evidence = SecondEvidence()
        area.prepare(db, tmp_path, evidence)
        correlations.prepare(db, tmp_path, evidence)
        assert db.sql("""
            SELECT iris_code, stops, covered, weekday, evening FROM area_service
            WHERE right(iris_code, 4) = '0001' ORDER BY mode, iris_code
        """).fetchall() == [
            ("2A0010001", 0, False, 0, 0), ("2A0020001", 1, True, 1, 1),
            ("350010001", 0, False, 0, 0), ("350020001", 1, True, 0, 0),
        ] * 2
        assert db.sql("""
            SELECT section_id, key, yv FROM corr_pairs
            WHERE scope_region = 'all' AND scope_type = 'all'
              AND section_id IN ('d1_coverage_deprivation', 'f3_ethnic_access')
              AND key IN ('2A0010001', '2A0020001') ORDER BY mode, section_id, key
        """).fetchall() == [
            ("d1_coverage_deprivation", "2A0010001", 0),
            ("d1_coverage_deprivation", "2A0020001", 5),
            ("f3_ethnic_access", "2A0010001", 0),
            ("f3_ethnic_access", "2A0020001", 5),
        ] * 2


def test_retained_tram_sets_stop_coordinates_after_trip_deduplication(tmp_path: Path) -> None:
    from aequitas.verify.france.area import _gtfs

    raw = tmp_path / "data/raw/france"
    feeds = raw / "nap_gtfs"
    feeds.mkdir(parents=True)
    for name, lon in (("a-broad", 9.100001), ("z-local", 9.100004)):
        with ZipFile(feeds / f"{name}.zip", "w") as archive:
            archive.writestr("routes.txt", "route_id,route_type\nr,0\n")
            archive.writestr(
                "stops.txt", "stop_id,stop_lat,stop_lon,stop_name\n"
                f"x,42.1,{lon},Ralliement\ny,42.2,9.2,Terminus\ns,42.3,9.3,Stade\n",
            )
            archive.writestr(
                "calendar_dates.txt",
                "service_id,date,exception_type\nw,20261208,1\ns,20261213,1\n",
            )
            broad = name == "a-broad"
            archive.writestr(
                "trips.txt",
                "trip_id,route_id,service_id\nt,r,w\n" + ("sun,r,s\n" if broad else ""),
            )
            archive.writestr(
                "stop_times.txt", "trip_id,stop_id,stop_sequence,departure_time\n"
                "t,x,1,19:00:00\nt,y,2,19:20:00\n" + ("sun,s,1,12:00:00\n" if broad else ""),
            )
    with closing(duckdb.connect()) as db:
        _gtfs(db, tmp_path, raw, SecondEvidence())
        assert db.sql("""
            SELECT feed, lon, weekday_covered, weekday, evening, sunday FROM area_stops
            WHERE mode = 'all' AND id IN ('s', 'x') ORDER BY feed
        """).fetchall() == [
            ("a-broad.zip", 9.3, False, 0, 0, 1),
            ("z-local.zip", 9.100004, True, 1, 1, 0),
        ]


def test_all_mode_keeps_bus_stop_owners_and_five_decimal_cells(tmp_path: Path) -> None:
    from aequitas.verify.france.area import _gtfs

    raw = tmp_path / "data/raw/france"
    feeds = raw / "nap_gtfs"
    feeds.mkdir(parents=True)
    for feed, route_type, stops, calls in (
        ("a-tram", 0, "tram,42.1,9.100001,Le Hub\u00a0", "tram,1,08:00:00"),
        # One cell after 6-then-5 rounding; direct 5-decimal rounding would split them.
        ("b-bus", 3, "b,44.7511983,4.9203646,Gare", "b,1,07:00:00"),
        ("z-bus", 3, "z,44.751198,4.920365,Gare\nhub,42.1,9.100004,Le Hub",
         "z,1,07:10:00\nhub,2,08:00:00"),
    ):
        with ZipFile(feeds / f"{feed}.zip", "w") as archive:
            archive.writestr("routes.txt", f"route_id,route_type\nr,{route_type}\n")
            archive.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,w\n")
            archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
            archive.writestr("stops.txt", f"stop_id,stop_lat,stop_lon,stop_name\n{stops}\n")
            archive.writestr(
                "stop_times.txt", "trip_id,stop_id,stop_sequence,departure_time\n"
                + "\n".join(f"t,{call}" for call in calls.splitlines()),
            )
    with closing(duckdb.connect()) as db:
        _gtfs(db, tmp_path, raw, SecondEvidence())
        assert db.sql("""
            SELECT mode, feed, id, weekday FROM area_stops ORDER BY mode, feed, id
        """).fetchall() == [
            ("all", "b-bus.zip", "b", 2),
            ("all", "z-bus.zip", "hub", 2),
            ("bus", "b-bus.zip", "b", 2),
            ("bus", "z-bus.zip", "hub", 1),
        ]


def test_all_mode_keeps_bus_owners_from_a_different_sunday(tmp_path: Path) -> None:
    from aequitas.verify.france.area import _gtfs

    raw = tmp_path / "data/raw/france"
    feeds = raw / "nap_gtfs"
    feeds.mkdir(parents=True)
    with ZipFile(feeds / "z-mixed.zip", "w") as archive:
        archive.writestr("routes.txt", "route_id,route_type\nb,3\nr,0\n")
        archive.writestr("trips.txt", "trip_id,route_id,service_id\nw,b,w\nb,b,b\nr,r,r\n")
        archive.writestr(
            "calendar_dates.txt",
            "service_id,date,exception_type\nw,20261208,1\nb,20261213,1\nr,20261220,1\n",
        )
        archive.writestr(
            "stops.txt", "stop_id,stop_lat,stop_lon,stop_name\n"
            "w,42.1,9.1,Weekday\nhub,42.2,9.200004,Hub\nonly,42.3,9.3,Bus only\n",
        )
        archive.writestr(
            "stop_times.txt", "trip_id,stop_id,stop_sequence,departure_time\n"
            "w,w,1,08:00:00\nb,hub,1,09:00:00\nb,only,2,09:15:00\nr,w,1,10:00:00\n",
        )
    with ZipFile(feeds / "a-tram.zip", "w") as archive:
        archive.writestr("routes.txt", "route_id,route_type\nr,0\n")
        archive.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,t\n")
        archive.writestr(
            "calendar_dates.txt", "service_id,date,exception_type\nt,20261208,1\nt,20261220,1\n",
        )
        archive.writestr(
            "stops.txt", "stop_id,stop_lat,stop_lon,stop_name\ntram,42.2,9.200001,Hub\n",
        )
        archive.writestr("stop_times.txt", "trip_id,stop_id,departure_time\nt,tram,19:00:00\n")

    with closing(duckdb.connect()) as db:
        evidence = SecondEvidence()
        _gtfs(db, tmp_path, raw, evidence)
        assert evidence.reference_dates["area/bus/z-mixed.zip"]["sunday"] == "2026-12-13"
        assert evidence.reference_dates["area/all/z-mixed.zip"]["sunday"] == "2026-12-20"
        assert db.sql("""
            SELECT mode, feed, id, lon, weekday_covered, weekday, evening, sunday
            FROM area_stops ORDER BY mode, feed, id
        """).fetchall() == [
            ("all", "z-mixed.zip", "hub", 9.200004, True, 1, 1, 1),
            ("all", "z-mixed.zip", "only", 9.3, False, 0, 0, 0),
            ("all", "z-mixed.zip", "w", 9.1, True, 1, 0, 1),
            ("bus", "z-mixed.zip", "hub", 9.200004, False, 0, 0, 1),
            ("bus", "z-mixed.zip", "only", 9.3, False, 0, 0, 1),
            ("bus", "z-mixed.zip", "w", 9.1, True, 1, 0, 0),
        ]


def test_flex_group_resolves_literal_boarding_point_ids(tmp_path: Path) -> None:
    from aequitas.verify.france.area import _gtfs

    raw = tmp_path / "data/raw/france"
    feeds = raw / "nap_gtfs"
    feeds.mkdir(parents=True)
    with ZipFile(feeds / "flex.zip", "w") as archive:
        archive.writestr("routes.txt", "route_id,route_type\nNA,3\n")
        archive.writestr("trips.txt", "trip_id,route_id,service_id\nNA,NA,NA\n")
        archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nNA,20261208,1\n")
        archive.writestr(
            "stops.txt",
            "stop_id,stop_lat,stop_lon\nNA,42.1,9.1\n001,42.2,9.2\nunused,42.3,9.3\n"
            "fixed,42.4,9.4\ndrop,42.5,9.5\n",
        )
        archive.writestr(
            "location_groups.txt",
            "location_group_id,location_group_name\n007,Flex\ndrop_group,Drop-off only\n",
        )
        archive.writestr(
            "location_group_stops.txt",
            "location_group_id,stop_id\n007,NA\n007,001\nunknown,unused\ndrop_group,drop\n",
        )
        archive.writestr(
            "stop_times.txt",
            "trip_id,stop_id,location_group_id,stop_sequence,departure_time,"
            "start_pickup_drop_off_window,end_pickup_drop_off_window,pickup_type\n"
            "NA,,007,1,,19:00:00,21:00:00,2\n"
            "NA,,unknown,2,,19:00:00,21:00:00,2\n"
            "NA,,drop_group,3,,19:00:00,21:00:00,1\n"
            "NA,fixed,,4,21:10:00,,,0\n",
        )
    with closing(duckdb.connect()) as db:
        _gtfs(db, tmp_path, raw, SecondEvidence())
        assert db.sql("""
            SELECT id, weekday, evening FROM area_stops WHERE mode = 'bus' ORDER BY id
        """).fetchall() == [("001", 0, 0), ("NA", 0, 0), ("fixed", 1, 1)]
        assert db.sql("SELECT lat, lon, departures FROM area_sfca_supply").fetchall() == [
            (42.4, 9.4, 1.0),
        ]


def test_location_group_only_feed_covers_active_members(tmp_path: Path) -> None:
    from aequitas.verify.france.area import prepare

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        feeds = raw / "nap_gtfs"
        feeds.mkdir()
        with ZipFile(feeds / "group-only.zip", "w") as archive:
            archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
            archive.writestr("trips.txt", "trip_id,route_id,service_id\non,r,w\noff,r,other\n")
            archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
            archive.writestr(
                "stops.txt", "stop_id,stop_lat,stop_lon\nNA,42.1,9.1\n001,42.2,9.2\n",
            )
            archive.writestr("location_groups.txt", "location_group_id\n007\noff\n")
            archive.writestr(
                "location_group_stops.txt", "location_group_id,stop_id\n007,NA\noff,001\n",
            )
            archive.writestr(
                "stop_times.txt",
                "trip_id,location_group_id,stop_sequence,pickup_type,"
                "start_pickup_drop_off_window,end_pickup_drop_off_window\n"
                "on,007,1,2,19:00:00,21:00:00\noff,off,1,2,19:00:00,21:00:00\n",
            )
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        assert evidence.reference_dates.get("area/bus/group-only.zip", {}).get("weekday") == (
            "2026-12-08"
        ), evidence.notes
        assert db.sql("""
            SELECT iris_code, stops, weekday, evening FROM area_service
            WHERE mode = 'bus' AND iris_code IN ('2A0010001', '2A0020001') ORDER BY iris_code
        """).fetchall() == [("2A0010001", 1, 0, 0), ("2A0020001", 0, 0, 0)]
        assert db.sql("SELECT count(*) FROM area_sfca_supply").fetchone() == (0,)


@pytest.mark.parametrize("frequency", [False, True])
def test_fixed_flex_windows_are_coverage_only(tmp_path: Path, frequency: bool) -> None:
    from aequitas.verify.france.area import _gtfs

    raw = tmp_path / "data/raw/france"
    feeds = raw / "nap_gtfs"
    feeds.mkdir(parents=True)
    with ZipFile(feeds / "fixed-flex.zip", "w") as archive:
        archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
        archive.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,w\n")
        archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
        archive.writestr(
            "stops.txt", "stop_id,stop_lat,stop_lon\nfirst,42.1,9.1\nflex,42.2,9.2\n"
            "conflict,42.3,9.3\nlast,42.4,9.4\ndrop,42.5,9.5\n",
        )
        archive.writestr(
            "stop_times.txt",
            "trip_id,stop_id,stop_sequence,departure_time,pickup_type,"
            "start_pickup_drop_off_window,end_pickup_drop_off_window\n"
            "t,first,1,18:50:00,,,\nt,flex,2,,2,19:00:00,20:00:00\n"
            "t,conflict,3,23:00:00,2,19:00:00,20:00:00\nt,last,4,19:30:00,,,\n"
            "t,drop,5,,1,19:00:00,20:00:00\n",
        )
        if frequency:
            archive.writestr(
                "frequencies.txt",
                "trip_id,start_time,end_time,headway_secs\nt,18:50:00,19:10:00,600\n",
            )
    with closing(duckdb.connect()) as db:
        _gtfs(db, tmp_path, raw, SecondEvidence())
        n = 2 if frequency else 1
        assert db.sql("""
            SELECT id, weekday, evening FROM area_stops WHERE mode = 'bus' ORDER BY id
        """).fetchall() == [("conflict", 0, 0), ("first", n, n - 1), ("flex", 0, 0), ("last", n, n)]
        assert db.sql("SELECT lat, departures FROM area_sfca_supply ORDER BY lat").fetchall() == [
            (42.1, n), (42.4, n),
        ]


@pytest.mark.parametrize("weekend_service", [False, True])
def test_without_weekday_departures_or_windows_no_stop_covers(
    tmp_path: Path, weekend_service: bool,
) -> None:
    from aequitas.verify.france.area import prepare

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        feeds = raw / "nap_gtfs"
        feeds.mkdir()
        with ZipFile(feeds / "empty-weekday.zip", "w") as archive:
            archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
            archive.writestr(
                "trips.txt", "trip_id,route_id,service_id\nt,r,w\ns,r,sun\nx,r,missing\n",
            )
            archive.writestr(
                "calendar_dates.txt",
                "service_id,date,exception_type\nw,20261208,1\n"
                + ("sun,20261213,1\n" if weekend_service else ""),
            )
            archive.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nstop,42.1,9.1\n")
            archive.writestr(
                "stop_times.txt", "trip_id,stop_id,departure_time,stop_sequence\n"
                + ("t,stop,,1\ns,stop,19:00:00,1\nx,stop,19:00:00,1\n" if weekend_service else ""),
            )
        prepare(db, tmp_path, SecondEvidence())
        assert db.sql("""
            SELECT stops, covered, weekday, evening, sunday FROM area_service
            WHERE mode = 'bus' AND iris_code = '2A0010001'
        """).fetchone() == (0, False, 0, 0, 1 if weekend_service else None)


@pytest.mark.parametrize("frequency", [False, True])
def test_bounded_clocks_change_sfca_supply_and_exclude_unplaced_stops(
    tmp_path: Path, frequency: bool,
) -> None:
    from aequitas.verify.france.area import prepare

    with closing(duckdb.connect()) as db:
        raw = _geography(tmp_path, db)
        feeds = raw / "nap_gtfs"
        feeds.mkdir()
        with ZipFile(feeds / "clock.zip", "w") as archive:
            archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
            archive.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,w\n")
            archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
            archive.writestr(
                "stops.txt",
                "stop_id,stop_lat,stop_lon\n496732,48.1,-2.1\nstart,42.2,9.2\n"
                "between,42.1,9.1\nend,42.2,9.2\ntrailing,48.2,-2.2\n",
            )
            end = "19:00:00" if frequency else "19:00:01"
            archive.writestr(
                "stop_times.txt",
                "trip_id,stop_id,stop_sequence,departure_time\nt,between,3,\n"
                f"t,496732,1,\nt,start,2,18:59:59\nt,end,20,{end}\nt,trailing,21,\n",
            )
            if frequency:
                archive.writestr(
                    "frequencies.txt",
                    "trip_id,start_time,end_time,headway_secs\nt,18:59:59,19:00:02,2\n",
                )
        prepare(db, tmp_path, SecondEvidence())
        departures = 2 if frequency else 1
        assert db.sql("""
            SELECT lat, lon, departures FROM area_sfca_supply ORDER BY lat, lon
        """).fetchall() == [(42.1, 9.1, departures), (42.2, 9.2, 2 * departures)]
        assert db.sql("""
            SELECT id, weekday, evening FROM area_stops WHERE mode = 'bus' ORDER BY id
        """).fetchall() == [
            ("between", departures, 1), ("end", departures, departures),
            ("start", departures, departures - 1),
        ]
        urban = _metric(db, "a3_walking_distance", "sfca_score_norm", urban_rural="urban")
        assert urban.value == 0.5


def test_reach_reads_the_regional_files_not_the_national_file(tmp_path: Path) -> None:
    from aequitas.verify.france.area import _reach

    processed = tmp_path / "data/processed/france"
    with closing(duckdb.connect()) as db:
        _fixture_reach(tmp_path, db)
        db.sql(
            "SELECT '2A0010001' AS iris_code, 'gp' AS dest_type, 99.0 AS t_15, 99.0 AS t_30, "
            "99.0 AS t_45"
        ).write_parquet(str(processed / "reach_france.parquet"))
        evidence = SecondEvidence()
        _reach(db, tmp_path, processed, evidence)
        assert db.sql(
            "SELECT t_15, t_30, t_45 FROM area_reach WHERE iris_code = '2A0010001'"
        ).fetchall() == [(0, 2, 10)]
        assert sorted(evidence.inputs) == sorted(
            f"data/processed/france/reach/{region}/reach_france.parquet"
            for _, region, _ in REGIONS
        )


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ({"skip": "normandie"}, "normandie"),
        ({"odd_fingerprint": "two"}, "input_fingerprint"),
        ({"odd_date": "2026-12-01"}, "reference_date"),
    ],
)
def test_reach_refuses_an_incomplete_or_mixed_regional_set(
    tmp_path: Path, fault: dict[str, str], message: str
) -> None:
    from aequitas.verify.france.area import _reach

    with closing(duckdb.connect()) as db:
        _fixture_reach(tmp_path, db, **fault)
        evidence = SecondEvidence()
        _reach(db, tmp_path, tmp_path / "data/processed/france", evidence)
        assert db.sql("SELECT count(*) FROM area_reach").fetchone() == (0,)
        assert any(message in note for note in evidence.notes), evidence.notes
        assert not evidence.inputs


def _stop_feed(
    folder: Path,
    name: str,
    stops: dict[str, tuple[float, float, str]],
    trips: list[tuple[int, str, tuple[str, ...]]],
) -> None:
    """Write (route_type, service, stop_ids) trips; services are w (Tuesday) and s (Saturday)."""
    folder.mkdir(parents=True, exist_ok=True)
    with ZipFile(folder / f"{name}.zip", "w") as archive:
        types = sorted({route_type for route_type, _, _ in trips})
        archive.writestr(
            "routes.txt", "route_id,route_type\n" + "".join(f"r{t},{t}\n" for t in types)
        )
        archive.writestr(
            "stops.txt",
            "stop_id,stop_lat,stop_lon,stop_name\n"
            + "".join(f"{i},{lat},{lon},{label}\n" for i, (lat, lon, label) in stops.items()),
        )
        archive.writestr(
            "trips.txt",
            "trip_id,route_id,service_id\n"
            + "".join(f"t{n},r{t},{service}\n" for n, (t, service, _) in enumerate(trips)),
        )
        archive.writestr(
            "calendar_dates.txt",
            "service_id,date,exception_type\nw,20261208,1\ns,20261212,1\n",
        )
        archive.writestr(
            "stop_times.txt",
            "trip_id,stop_id,stop_sequence,departure_time\n"
            + "".join(
                f"t{n},{stop},{k},{8 + n:02d}:{k:02d}:00\n"
                for n, (_, _, path) in enumerate(trips)
                for k, stop in enumerate(path, 1)
            ),
        )


def _owned_stops(root: Path, mode: str) -> list[tuple[str, str]]:
    from aequitas.verify.france.area import _gtfs

    with closing(duckdb.connect()) as db:
        _gtfs(db, root, root / "data/raw/france", SecondEvidence())
        return db.execute(
            "SELECT feed, id FROM area_stops WHERE mode = ? ORDER BY feed, id", [mode]
        ).fetchall()


HUB = (42.1, 9.1, "Hub")


def test_all_mode_prefers_the_bus_mode_owner_over_another_bus_copy(tmp_path: Path) -> None:
    feeds = tmp_path / "data/raw/france/nap_gtfs"
    # a: one bus stop, three stops in all mode. b: two bus stops, two in all mode.
    _stop_feed(
        feeds, "a", {"hub": HUB, "m": (42.2, 9.2, "M"), "n": (42.3, 9.3, "N")},
        [(3, "w", ("hub",)), (0, "w", ("m", "n"))],
    )
    _stop_feed(feeds, "b", {"hub": HUB, "q": (42.4, 9.4, "Q")}, [(3, "w", ("hub", "q"))])
    assert _owned_stops(tmp_path, "all") == [
        ("a.zip", "hub"), ("a.zip", "m"), ("a.zip", "n"), ("b.zip", "q"),
    ]


@pytest.mark.parametrize("mode", ["bus", "all"])
def test_a_saturday_only_bus_stop_can_own_a_point(tmp_path: Path, mode: str) -> None:
    feeds = tmp_path / "data/raw/france/nap_gtfs"
    # a needs one weekday trip elsewhere to be admitted at all.
    _stop_feed(
        feeds, "a", {"hub": HUB, "r": (42.2, 9.2, "R")}, [(3, "s", ("hub",)), (3, "w", ("r",))]
    )
    _stop_feed(
        feeds, "b", {"hub": HUB, "q": (42.4, 9.4, "Q"), "z": (42.5, 9.5, "Z")},
        [(3, "w", ("hub", "q", "z"))],
    )
    assert _owned_stops(tmp_path, mode) == [
        ("a.zip", "hub"), ("a.zip", "r"), ("b.zip", "q"), ("b.zip", "z"),
    ]


def test_owner_rank_counts_stops_before_trip_deduplication(tmp_path: Path) -> None:
    feeds = tmp_path / "data/raw/france/nap_gtfs"
    shared = {"u": (42.2, 9.2, "U"), "v": (42.3, 9.3, "V")}
    _stop_feed(feeds, "a", shared, [(3, "w", ("u", "v"))])
    # b serves three stops. c serves four, but two only on the trip that copies a.
    _stop_feed(
        feeds, "b", {"hub": HUB, "q": (42.4, 9.4, "Q"), "z": (42.5, 9.5, "Z")},
        [(3, "w", ("hub", "q", "z"))],
    )
    _stop_feed(
        feeds, "c", {**shared, "hub": HUB, "x": (42.6, 9.6, "X")},
        [(3, "w", ("u", "v")), (3, "w", ("hub", "x"))],
    )
    assert _owned_stops(tmp_path, "bus") == [
        ("a.zip", "u"), ("a.zip", "v"), ("b.zip", "hub"), ("b.zip", "q"), ("b.zip", "z"),
        ("c.zip", "x"),
    ]


def test_a_saturday_trip_copied_from_another_feed_does_not_serve_its_stop(tmp_path: Path) -> None:
    feeds = tmp_path / "data/raw/france/nap_gtfs"
    ends = {"u": (42.1, 9.1, "U"), "v": (42.2, 9.2, "V")}
    _stop_feed(
        feeds, "a",
        {**ends, "p": (42.3, 9.3, "P"), "q": (42.4, 9.4, "Q"), "r": (42.5, 9.5, "R")},
        [(3, "s", ("u", "v")), (3, "w", ("p", "q", "r"))],
    )
    # b has fewer stops, but its Saturday trip is a's trip, so only a serves u and v.
    _stop_feed(
        feeds, "b", {**ends, "m": (42.6, 9.6, "M"), "n": (42.7, 9.7, "N")},
        [(3, "s", ("u", "v")), (3, "w", ("m", "n"))],
    )
    assert _owned_stops(tmp_path, "bus") == [
        ("a.zip", "p"), ("a.zip", "q"), ("a.zip", "r"), ("a.zip", "u"), ("a.zip", "v"),
        ("b.zip", "m"), ("b.zip", "n"),
    ]


@pytest.mark.parametrize(("label", "kept"), [(" Église ", 2), ("église", 3), ("Eglise", 3)])
def test_the_fold_name_is_trimmed_and_keeps_case_and_accents(
    tmp_path: Path, label: str, kept: int
) -> None:
    feeds = tmp_path / "data/raw/france/nap_gtfs"
    _stop_feed(feeds, "a", {"hub": (42.1, 9.1, "Église")}, [(3, "w", ("hub",))])
    _stop_feed(
        feeds, "b", {"hub": (42.1, 9.1, label), "q": (42.4, 9.4, "Q")},
        [(3, "w", ("hub", "q"))],
    )
    assert len(_owned_stops(tmp_path, "bus")) == kept


NBSP = chr(0xA0)


@pytest.mark.parametrize(
    ("label", "kept"),
    [
        (f"{NBSP}La  Gare  Sud{NBSP}", 2),  # ends trimmed, two inner spaces kept
        ("La Gare Sud", 3),
        (f"La  Gare{NBSP}Sud", 3),
    ],
)
def test_the_fold_name_keeps_inner_whitespace(tmp_path: Path, label: str, kept: int) -> None:
    feeds = tmp_path / "data/raw/france/nap_gtfs"
    _stop_feed(feeds, "a", {"hub": (42.1, 9.1, "La  Gare  Sud")}, [(3, "w", ("hub",))])
    _stop_feed(
        feeds, "b", {"hub": (42.1, 9.1, label), "q": (42.4, 9.4, "Q")},
        [(3, "w", ("hub", "q"))],
    )
    assert len(_owned_stops(tmp_path, "bus")) == kept
