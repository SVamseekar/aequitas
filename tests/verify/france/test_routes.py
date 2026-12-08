"""Hand-calculated route verification from a raw GTFS and geography fixture."""

import math
import shutil
from collections.abc import Iterator
from pathlib import Path
from zipfile import ZipFile

import duckdb
import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from pyproj import Transformer
from shapely.geometry import box
from test_area import _pin_polygons, _workbook

from aequitas.france.constants import IRIS_POLYGONS_FILE, IRIS_POLYGONS_RECEIPT
from aequitas.france.network import topology_stats
from aequitas.verify import compare, registry
from aequitas.verify.france import a7_geometry, routes
from aequitas.verify.second import SecondEvidence
from aequitas.verify.second import prepare as prepare_reference


def test_national_topology_verifies_zero_crossings_as_an_observed_empty_map() -> None:
    stats = topology_stats(pd.DataFrame({"cross_aom": [False], "length_km": [1.2]}))
    assert stats["n_cross_aom"] == 0
    assert stats["cross_aom_by_region"] == {}
    metric = next(
        m for m in registry.section_metrics("france") if m.key.endswith("$.cross_aom_by_region")
    )
    actual = compare.SectionObservation(stats["cross_aom_by_region"])
    assert compare.compare_section(
        "a", metric, actual, compare.SectionObservation({})
    ).status == "PASS"
    assert compare.compare_section(
        "a", metric, actual, compare.SectionObservation({"Corse": 1})
    ).status == "FAIL"


def test_france_gtfs_readers_keep_rows_with_publisher_csv_quirks(tmp_path: Path) -> None:
    from aequitas.verify.second import _csv_view

    with ZipFile(tmp_path / "fixture.zip", "w") as archive:
        archive.writestr(
            "stops.txt", "stop_id,stop_lat,stop_lon,stop_accessible\nNA,42,9,1\n001,42,9.01\n"
        )
        archive.writestr(
            "trips.txt",
            'trip_id,route_id,service_id,trip_headsign,shape_id\n'
            'NA,001,NULL,"Centre "Terminus" Nord",0001\n',
        )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with duckdb.connect() as db:
        routes._feed_members(db, tmp_path / "fixture.zip", scratch)
        assert db.sql("SELECT stop_id FROM route_raw_stops ORDER BY row_id").fetchall() == [
            ("NA",), ("001",),
        ]
        assert db.sql("SELECT trip_id, service_id, shape_id FROM route_raw_trips").fetchall() == [
            ("NA", "NULL", "0001"),
        ]
        _csv_view(db, scratch, "stops", "feed_stops", france=True)
        _csv_view(db, scratch, "trips", "raw_trips", france=True)
        assert db.sql("SELECT * FROM feed_stops ORDER BY stop_id").fetchall() == [
            ("001", 42.0, 9.01), ("NA", 42.0, 9.0),
        ]
        assert db.sql("SELECT * FROM raw_trips").fetchall() == [("NA", "001", "NULL")]


def _write_feed(path: Path, *, placeholders: bool = False) -> None:
    placeholder_stops = "\nplaceholder,0,0" if placeholders else ""
    placeholder_calls = (
        "r,placeholder,2,09:03:00\nr,placeholder,3,09:04:00\n" if placeholders else ""
    )
    with ZipFile(path, "w") as archive:
        for member, contents in {
            "agency": "agency_id,agency_name\na,Alpha\nb,Beta",
            "routes": (
                "route_id,route_type,agency_id,route_short_name\n"
                "u,3,a,U\nr,700,a,R\nm,3,b,M\nx,100,b,X\nz,9999,b,Z"
            ),
            "trips": (
                "trip_id,route_id,service_id,shape_id\n"
                "u,u,w,bent\nremoved,u,removed,\nr,r,w,invalid\nm,m,w,\nx,x,s,\nx2,x,w,\nz,z,w,"
            ),
            "stops": (
                "stop_id,stop_lat,stop_lon\nu1,42,9\nu2,42,9.01\nr1,42,9.05\nr2,42,9.07"
                + placeholder_stops
            ),
            "stop_times": (
                "trip_id,stop_id,stop_sequence,departure_time\n"
                "u,u2,20,08:10:00\nu,u1,10,08:00:00\n"
                f"r,r2,4,09:10:00\nr,r1,1,09:00:00\n{placeholder_calls}"
                "m,r2,3,10:30:00\nm,u2,2,10:10:00\nm,u1,1,10:00:00\n"
                "m,u1,4,11:00:00\nx,r1,1,12:00:00\nx,r2,2,12:20:00\nx2,r2,1,15:00:00\n"
                "removed,r2,1,16:00:00\nz,r2,1,17:00:00"
            ),
            "shapes": (
                "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
                "bent,42,9.01,30\nbent,42,9,10\nbent,42.005,9.005,20\n"
                "invalid,42,9.05,1\ninvalid,45,9.05,2"
            ),
            "calendar": (
                "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                "removed,0,1,0,0,0,0,0,20261208,20261208"
            ),
            "calendar_dates": (
                "service_id,date,exception_type\nw,20261208,1\ns,20261213,1\nremoved,20261208,2"
            ),
            "frequencies": "trip_id,start_time,end_time,headway_secs\nu,08:00:00,09:00:00,600",
        }.items():
            archive.writestr(f"gtfs/{member}.txt", contents + "\n")


def _raw_inputs(root: Path) -> Path:
    raw = root / "data/raw/france"
    (raw / "nap_gtfs").mkdir(parents=True)
    (raw / "cerema_aom_2026").mkdir()
    _write_feed(raw / "nap_gtfs/fixture.zip")
    (raw / "fr1_cog_2025.csv").write_text(
        "TYPECOM,COM,COMPARENT,REG\nCOM,2A001,,94\nCOM,35001,,53\n", encoding="utf-8"
    )
    _workbook(
        raw / "fr1_density_2025.xlsx",
        "Maille communale",
        [("INSEE",)] * 4 + [("CODGEO", "DENS7"), ("2A001", 4), ("35001", 5)],
    )
    project = Transformer.from_crs(4326, 2154, always_xy=True)
    polygons = []
    for lon in (9.005, 9.06):
        x, y = project.transform(lon, 42)
        polygons.append(box(x - 1000, y - 1000, x + 1000, y + 1000))
    gpd.GeoDataFrame(
        {"code_iris": ["2A0010000", "350010000"]}, geometry=polygons, crs=2154
    ).to_parquet(raw / IRIS_POLYGONS_FILE)
    _pin_polygons(raw)
    with ZipFile(raw / "cerema_aom_2026/base-rt-2026.ods", "w") as archive:
        archive.writestr(
            "content.xml",
            "<office:document-content "
            'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
            'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
            '<table:table table:name="RT_2026_composition_communale">'
            + "".join(
                "<table:table-row>"
                + "".join(f"<table:table-cell><text:p>{v}</text:p></table:table-cell>" for v in row)
                + "</table:table-row>"
                for row in (
                    ("N° INSEE", "N° SIRENAOM"),
                    ("2A001", "111"),
                    ("2A001", "333"),
                    ("35001", "222"),
                )
            )
            + "</table:table></office:document-content>",
        )
    return raw


def test_route_projection_preserves_exact_offset_ties() -> None:
    stop = np.array([700_000.0, 6_600_000.0])
    # The first and last segments are quarter-turn rotations about the stop.
    points = stop + np.array([[-100, 49], [100, -51], [250, 250], [-49, -100], [51, 100]])
    km = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1) / 1000)]
    shape = routes._RouteShape(points, km, np.full(len(points), np.nan), km)

    positions, offsets = shape._projections(stop)

    assert offsets[0] == offsets[-1]
    assert offsets[0] == pytest.approx(0.8)
    assert positions[0] < km[1] and positions[-1] > km[-2]


def test_route_projection_ties_ignore_last_bit_rounding() -> None:
    stop = np.array([700_000.0, 6_600_000.0])
    points = stop + np.array([[-100, 49], [100, -51], [250, 250], [-49, -100], [51, 100]])
    km = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1) / 1000)]
    shape = routes._RouteShape(points, km, np.full(len(points), np.nan), km)

    # A nanometre shift moves the raw squared offsets about 1e-9 m² apart (well
    # inside one 2**-20 m² grid step), like CPU rounding on a retraced shape.
    _, offsets = shape._projections(stop + [1e-9, 0])

    assert offsets[0] == offsets[-1]
    assert offsets[0] * 2**20 == round(offsets[0] * 2**20)


def test_route_length_breaks_exact_ties_in_traversal_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(a7_geometry, "PROJECT", Transformer.from_crs(2154, 2154, always_xy=True))
    points = np.array([
        [0, 0], [-200, 0], [0, 0], [200, 0], [200, 200],
        [0, 200], [0, 0], [0, -200], [200, -200], [200, 0],
    ], dtype=float)
    km = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1) / 1000)]
    shape = routes._RouteShape(points, km, np.full(len(points), np.nan), km)

    # Both directions have zero-cost solutions. Forward picks the first visit to
    # the final stop (vertex 3) and the latest preceding start (vertex 2).
    trace = shape.trace(points[[0, 3], ::-1], np.full(2, np.nan), np.array([0.2]))

    assert trace is not None
    assert trace[0] == pytest.approx([0.2])


def test_route_lengths_require_shape_endpoints_for_anchored_detours(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    project = Transformer.from_crs(4326, 2154, always_xy=True)
    unproject = Transformer.from_crs(2154, 4326, always_xy=True)
    x, y = project.transform(9, 42)

    def point(east: int, north: int) -> str:
        lon, lat = unproject.transform(x + east, y + north)
        return f"{lat},{lon}"

    detour = [(-300, 0), (0, 0), (0, 400), (260, 400), (260, 0), (260, -300)]
    patterns = [
        ("anchored", "complete", "a", "b", 300, 1360, "08:02:00"),
        ("unanchored", "interior", "a", "b", 300, 1360, "08:02:00"),
        ("misaligned", "complete", "a", "b", 300, 1420, "08:02:00"),
        ("too_fast", "complete", "a", "b", 300, 1360, "08:00:25"),
        ("same_time", "complete", "a", "b", 300, 1360, "08:00:20"),
        ("full_shape", "endpoints", "past", "b", 0, 1060, "08:02:00"),
        ("reverse", "short", "b", "a", "", "", "08:02:00"),
        ("blank", "", "a", "b", "", "", "08:02:00"),
    ]
    with ZipFile(raw / "nap_gtfs/lengths.zip", "w") as archive:
        archive.writestr(
            "stops.txt", f"stop_id,stop_lat,stop_lon\na,{point(0, 0)}\nb,{point(260, 0)}\n"
            f"past,{point(0, -40)}\n",
        )
        archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
        archive.writestr(
            "routes.txt", "route_id,route_type\n" + "".join(f"{r},3\n" for r, *_ in patterns)
        )
        archive.writestr(
            "trips.txt", "trip_id,route_id,service_id,shape_id\n"
            + "".join(f"{r},{r},w,{shape}\n" for r, shape, *_ in patterns),
        )
        archive.writestr(
            "stop_times.txt",
            "trip_id,stop_id,stop_sequence,arrival_time,departure_time,shape_dist_traveled\n"
            + "".join(
                f"{r},{b},20,{arrival},08:03:00,{end}\n{r},{a},10,08:00:00,08:00:20,{start}\n"
                for r, _, a, b, start, end, arrival in patterns
            ),
        )
        archive.writestr(
            "shapes.txt",
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence,shape_dist_traveled\n"
            + "".join(
                f"{shape},{point(*xy)},{i},{distance}\n"
                for shape, points, distances in (
                    ("complete", detour, [0, 300, 700, 960, 1360, 1660]),
                    ("interior", detour, ["", 300, 700, 960, 1360, ""]),
                    ("endpoints", detour[1:-1], [0, 400, 660, 1060]),
                    ("short", [(-40, 0), (0, 0), (130, 100), (260, 0), (300, 0)], [""] * 5),
                )
                for i, (xy, distance) in enumerate(zip(points, distances, strict=True))
            ),
        )
    with duckdb.connect() as db:
        routes.prepare(db, tmp_path, SecondEvidence())
        lengths = dict(db.sql("""
            SELECT route_id, length_km FROM route_lines WHERE feed = 'lengths.zip' AND mode = 'bus'
        """).fetchall())
    assert lengths == pytest.approx({
        "anchored": 1.060,
        "unanchored": 0.260,
        "misaligned": 0.260,
        "too_fast": 0.260,
        "same_time": 1.060,
        "full_shape": 1.060,
        "reverse": 0.328,
        "blank": 0.260,
    }, abs=0.004)


def _observe(
    db: duckdb.DuckDBPyConnection, section: str, field: str, **filters: str
) -> compare.SectionObservation:
    metric = next(m for m in registry.section_metrics("france") if m.key == f"{section}:$.{field}")
    for key, default in (("mode", "bus"), ("region", "all"), ("urban_rural", "all")):
        db.execute(f"SET VARIABLE verify_{key} = ?", [filters.get(key, default)])
    return compare.query_section(db, metric.second, metric)


def _read(
    db: duckdb.DuckDBPyConnection, section: str, field: str, **filters: str
) -> compare.JSONValue:
    return _observe(db, section, field, **filters).value


@pytest.fixture
def prepared(tmp_path: Path) -> Iterator[tuple[duckdb.DuckDBPyConnection, SecondEvidence]]:
    _raw_inputs(tmp_path)
    evidence = SecondEvidence()
    matches = [m for m in registry.metric_modules() if m.__name__.endswith(".routes")]
    assert len(matches) == 1
    with duckdb.connect() as db:
        matches[0].prepare(db, tmp_path, evidence)
        yield db, evidence


def test_empty_land_and_missing_attributes_preserve_observed_values(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    db.execute("UPDATE route_lines SET length_km = NULL, stop_count = NULL")
    db.execute("""
        CREATE TEMP TABLE land_without_area AS
        SELECT * REPLACE (NULL::DOUBLE AS area_km2) FROM route_land;
        DROP VIEW route_land;
        CREATE TEMP VIEW route_land AS SELECT * FROM land_without_area;
    """)
    for table in ("route_computed", "route_scoped", "route_section_stats"):
        db.execute(f"DROP TABLE {table}")
    sql = Path(routes.__file__).with_suffix(".sql").read_text(encoding="utf-8")
    _, start, summary = sql.partition("CREATE TEMP TABLE route_scoped AS")
    db.execute(start + summary)
    assert _read(db, "a1_route_density", "regions") == []
    assert _read(db, "a1_route_density", "national_routes_per_km2") is None
    for section in ("c1_route_length", "c2_stops_per_route"):
        assert _read(db, section, "n_observed") == 0
        assert _observe(db, section, "mean").reason
        assert _read(db, section, "n_observed", region="normandie") is None


def test_route_module_is_discovered() -> None:
    sections = {metric.section_id for metric in registry.section_metrics("france")}
    assert {
        "a1_route_density",
        "b4_route_frequency",
        "c1_route_length",
        "c2_stops_per_route",
        "c3_operator_hhi",
        "c4_urban_rural_routes",
        "c5_length_vs_frequency",
        "c7_network_topology",
        "bsa2_operator_concentration",
    } <= sections


def test_route_supply_from_calendar_shape_and_ordered_stops(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, evidence = prepared
    top = _read(db, "b4_route_frequency", "top_routes")
    assert [row["n_trips_per_day"] for row in top] == [6, 1, 1]
    assert top[0]["route_short_name"] == "U"
    assert _read(db, "b4_route_frequency", "bottom_routes") == []
    assert _read(db, "b4_route_frequency", "n_routes", mode="all") == 4
    assert _read(db, "a1_route_density", "national_routes_per_km2") == pytest.approx(3 / 8)
    assert _read(db, "a1_route_density", "national_routes_per_km2", urban_rural="rural") == 0.25
    regions = _read(db, "a1_route_density", "regions")
    assert sum(row["n_routes"] for row in regions) == 3
    # Unrounded: the published 4-decimal value is compared with a half-unit tolerance.
    assert _read(db, "c2_stops_per_route", "mean") == pytest.approx(7 / 3, abs=1e-12)
    assert _read(db, "c2_stops_per_route", "median") == 2
    assert _read(db, "c1_route_length", "n_observed") == 3
    # R's corrupt shape must fall back to its 0.02-degree longitude chord.
    chord = 2 * 6371 * math.asin(math.cos(math.radians(42)) * math.sin(math.radians(0.01)))
    assert _read(db, "c1_route_length", "median") == pytest.approx(chord, abs=0.00005)
    # U's valid three-point shape is longer than its 0.01-degree stop chord (~0.83 km).
    assert _read(db, "c1_route_length", "median", urban_rural="urban") == pytest.approx(
        1.3859, abs=0.001
    )
    assert _read(db, "c1_route_length", "bins") == [
        {"label": "0–5 km", "value": 2},
        {"label": "10–20 km", "value": 1},
    ]
    assert [group["label"] for group in _read(db, "c1_route_length", "groups")] == [
        "Bretagne",
        "Corse",
    ]
    assert _read(db, "c5_length_vs_frequency", "r") > 0.99
    assert evidence.reference_dates["routes/bus/fixture.zip"]["weekday"] == "2026-12-08"


def test_route_length_skips_placeholder_coordinates(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    _write_feed(raw / "nap_gtfs/fixture.zip", placeholders=True)
    with duckdb.connect() as db:
        routes.prepare(db, tmp_path, SecondEvidence())
        chord = 2 * 6371 * math.asin(math.cos(math.radians(42)) * math.sin(math.radians(0.01)))
        length = db.sql("SELECT DISTINCT stop_km FROM route_trips WHERE trip_id = 'r'")
        assert length.fetchone() == (pytest.approx(chord),)
        coords = db.sql("SELECT DISTINCT lat, lon FROM route_stops WHERE stop_id = 'placeholder'")
        assert coords.fetchall() == [(None, None)]


def test_spatial_authority_counts_and_operator_concentration(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, evidence = prepared
    mix = "c4_urban_rural_routes"
    assert [_read(db, mix, field) for field in ("n_urban", "n_rural", "n_mixed")] == [1, 1, 1]
    assert _read(db, mix, "n_cross_aom") == 1
    assert _read(db, mix, "pct_cross_aom") == pytest.approx(100 / 3, abs=1e-12)
    assert _read(db, mix, "n_cross_aom", urban_rural="urban") == 0
    assert _read(db, "c7_network_topology", "cross_aom_by_region") == {"Corse": 1}
    assert _read(db, "c7_network_topology", "n_cross_aom", region="bretagne") == 0
    assert _read(db, "c7_network_topology", "mean_length", region="bretagne") == pytest.approx(
        1.7, abs=0.05
    )
    assert _read(db, "c3_operator_hhi", "hhi") == pytest.approx(50000 / 9, abs=1e-9)
    assert _read(db, "bsa2_operator_concentration", "hhi") == pytest.approx(50000 / 9, abs=1e-9)
    assert _read(db, "c3_operator_hhi", "hhi", mode="all") == 5000
    assert [row["hhi"] for row in _read(db, "c3_operator_hhi", "by_region")] == [10000, 5000]
    assert _read(db, "c3_operator_hhi", "by_region")[1]["top_operator"] == "Alpha"
    assert any(path.endswith("base-rt-2026.ods") for path in evidence.inputs)


def test_correct_nulls_and_missing_scopes_carry_field_reasons(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    # Corse has two bus routes: a correlation needs three.
    r = _observe(db, "c5_length_vs_frequency", "r", region="corse")
    assert r.present and r.value is None and r.reason
    assert _observe(db, "c5_length_vs_frequency", "n", region="corse").value == 2
    # Normandie has no routes: every route section still has a row with reasoned nulls.
    for section, field in (
        ("b4_route_frequency", "n_routes"),
        ("b4_route_frequency", "top_routes"),
        ("c1_route_length", "mean"),
        ("c2_stops_per_route", "groups"),
        ("c3_operator_hhi", "hhi"),
        ("bsa2_operator_concentration", "by_region"),
        ("c4_urban_rural_routes", "n_cross_aom"),
        ("c5_length_vs_frequency", "r"),
        ("c7_network_topology", "pct_cross_aom"),
    ):
        missing = _observe(db, section, field, region="normandie")
        assert missing.present and missing.value is None and missing.reason, (section, field)
        metric = next(
            m for m in registry.section_metrics("france") if m.key == f"{section}:$.{field}"
        )
        assert compare.compare_section("a", metric, missing, missing).status == "PASS"
    # Reasons are written only beside null values.
    for section, field in (("c3_operator_hhi", "hhi"), ("c5_length_vs_frequency", "r")):
        observed = _observe(db, section, field)
        assert observed.value is not None and observed.reason is None, (section, field)


def test_rounded_route_values_pass_at_the_rounding_boundary() -> None:
    for key, rounded, unrounded in (
        ("c3_operator_hhi:$.hhi", 5555.6, 5555.55),
        ("c4_urban_rural_routes:$.pct_cross_aom", 33.4, 33.35),
        ("c7_network_topology:$.mean_length", 1.8, 1.75),
        ("c2_stops_per_route:$.mean", 2.3334, 2.33335),
        ("c5_length_vs_frequency:$.r", 0.9999, 0.99985),
    ):
        metric = next(m for m in registry.section_metrics("france") if m.key == key)
        check = compare.compare_section(
            "a", metric, compare.SectionObservation(rounded), compare.SectionObservation(unrounded)
        )
        assert check.status == "PASS", key


def test_reference_prepares_routes_when_cerema_source_is_missing(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    (raw / "cerema_aom_2026/base-rt-2026.ods").unlink()
    with duckdb.connect() as db:
        evidence = prepare_reference(db, "france", tmp_path)
        assert str((raw / IRIS_POLYGONS_RECEIPT).relative_to(tmp_path)) in evidence.inputs
        assert "Cerema source unavailable" in evidence.blocked["c7_network_topology:$.n_cross_aom"]
        assert "c3_operator_hhi:$.hhi" not in evidence.blocked
        assert _read(db, "c3_operator_hhi", "hhi") == pytest.approx(50000 / 9, rel=1e-12)


def test_route_geography_refuses_a_2026_polygon_receipt(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    _pin_polygons(raw, edition="2026-01-01")
    with duckdb.connect() as db:
        with pytest.raises(ValueError, match="not the pinned IGN CONTOURS-IRIS edition"):
            routes._geography(db, tmp_path, raw, SecondEvidence())
        table = db.sql("SELECT count(*) FROM duckdb_tables() WHERE table_name = 'route_polygons'")
        assert table.fetchone() == (0,)


def test_frequency_rankings_deduplicate_mirror_feed_and_keep_disjoint_tails(tmp_path: Path) -> None:
    from aequitas.verify.france.routes import prepare

    raw = _raw_inputs(tmp_path)
    path = raw / "nap_gtfs/fixture.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("agency.txt", "agency_name\nAlpha\n")
        archive.writestr("stops.txt", "stop_id,stop_lat,stop_lon\na,42,9\nb,42,9.01\n")
        archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
        archive.writestr(
            "routes.txt",
            "route_id,route_short_name,route_type\n"
            + "".join(f"r{i},Route {i},3\n" for i in range(1, 12)),
        )
        archive.writestr(
            "trips.txt",
            "trip_id,route_id,service_id\n" + "".join(f"t{i},r{i},w\n" for i in range(1, 12)),
        )
        archive.writestr(
            "stop_times.txt",
            "trip_id,stop_id,departure_time\n"
            + "".join(f"t{i},a,08:{i:02d}:00\nt{i},b,09:{i:02d}:00\n" for i in range(1, 12)),
        )
        archive.writestr(
            "frequencies.txt",
            "trip_id,start_time,end_time,headway_secs\n"
            + "".join(f"t{i},08:00:00,08:{i:02d}:00,60\n" for i in range(1, 12)),
        )
    shutil.copyfile(path, path.with_name("mirror.zip"))
    with duckdb.connect() as db:
        prepare(db, tmp_path, SecondEvidence())
        frequency = "b4_route_frequency"
        assert _read(db, frequency, "n_routes") == 11
        assert [row["n_trips_per_day"] for row in _read(db, frequency, "top_routes")] == [
            11,
            10,
            9,
            8,
            7,
        ]
        assert [row["n_trips_per_day"] for row in _read(db, frequency, "bottom_routes")] == [
            1,
            2,
            3,
            4,
            5,
        ]


def test_frequency_ties_use_the_tail_of_the_published_route_key_order(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    with ZipFile(raw / "nap_gtfs/fixture.zip", "w") as archive:
        archive.writestr("stops.txt", "stop_id,stop_lat,stop_lon\na,42,9\n")
        archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
        keys = [f"{i:02d}" for i in range(12, 0, -1)]
        archive.writestr("routes.txt", "route_id,route_short_name,route_type\n"
                         + "".join(f"{i},Route {i},3\n" for i in keys))
        archive.writestr("trips.txt", "trip_id,route_id,service_id\n"
                         + "".join(f"{i},{i},w\n" for i in keys))
        archive.writestr("stop_times.txt", "trip_id,stop_id,departure_time\n"
                         + "".join(f"{i},a,08:00:00\n" for i in keys))
    with duckdb.connect() as db:
        routes.prepare(db, tmp_path, SecondEvidence())
        frequency = "b4_route_frequency"
        assert [r["route_short_name"] for r in _read(db, frequency, "top_routes")] == [
            "Route 01", "Route 02", "Route 03", "Route 04", "Route 05",
        ]
        assert [r["route_short_name"] for r in _read(db, frequency, "bottom_routes")] == [
            "Route 08", "Route 09", "Route 10", "Route 11", "Route 12",
        ]


def test_all_mode_weekday_keeps_bus_owner_when_rail_changes_feed_priority(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    for feed, extra_trips in (
        ("mixed", [("rail-1", "rail"), ("rail-2", "rail")]),
        ("bus", [("local", "bus")]),
    ):
        with ZipFile(raw / f"nap_gtfs/{feed}.zip", "w") as archive:
            archive.writestr("routes.txt", "route_id,route_type\nbus,3\nrail,100\n")
            archive.writestr(
                "trips.txt", "trip_id,route_id,service_id\nmirror,bus,w\n"
                + "".join(f"{trip},{route},w\n" for trip, route in extra_trips),
            )
            archive.writestr(
                "calendar_dates.txt",
                "service_id,date,exception_type\nw,20261208,1\nw,20261213,1\n",
            )
            archive.writestr("stops.txt", "stop_id,stop_lat,stop_lon\na,42,9\nb,42,9.01\n")
            archive.writestr(
                "stop_times.txt",
                "trip_id,stop_id,stop_sequence,departure_time\n"
                "mirror,a,1,06:00:00\nmirror,b,2,06:10:00\n"
                + "".join(f"{trip},a,1,07:0{i}:00\n" for i, (trip, _) in enumerate(extra_trips)),
            )
    with duckdb.connect() as db:
        routes.prepare(db, tmp_path, SecondEvidence())
        assert db.sql("""
            SELECT mode, kind, feed FROM route_kept_days WHERE trip_id = 'mirror'
            ORDER BY mode, kind
        """).fetchall() == [
            ("all", "sunday", "bus.zip"), ("all", "weekday", "mixed.zip"),
            ("bus", "sunday", "mixed.zip"), ("bus", "weekday", "mixed.zip"),
        ]


def test_route_cohort_distinguishes_inactive_dated_feeds_from_undated_structure(
    tmp_path: Path,
) -> None:
    initial, per_feed, _ = Path(routes.__file__).with_suffix(".sql").read_text().split(
        "-- next phase\n"
    )
    with duckdb.connect() as db:
        db.execute(initial)
        db.execute("""
            SET VARIABLE country = 'france';
            SET VARIABLE bus_only = true;
            CREATE TEMP TABLE excluded_holidays (day DATE);
            CREATE TEMP MACRO is_public_holiday(d) AS false;
            CREATE TEMP TABLE route_feed_dates (
                feed VARCHAR, mode VARCHAR, kind VARCHAR, day DATE, national_day DATE
            );
        """)
        for name in ("dated", "undated"):
            path = tmp_path / f"{name}.zip"
            with ZipFile(path, "w") as archive:
                archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
                archive.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,w\n")
                archive.writestr("stops.txt", "stop_id,stop_lat,stop_lon\na,42,9\n")
                archive.writestr("stop_times.txt", "trip_id,stop_id,departure_time\nt,a,08:00:00\n")
                if name == "dated":
                    archive.writestr(
                        "calendar_dates.txt", "service_id,date,exception_type\nw,20261208,2\n"
                    )
            scratch = tmp_path / name
            scratch.mkdir()
            routes._feed(db, path, scratch, per_feed)
        assert db.sql("""
            SELECT feed, undated, weekday FROM route_trips WHERE mode = 'bus' ORDER BY feed
        """).fetchall() == [("undated.zip", True, None)]


def test_route_dedup_drops_the_first_copy_before_geographic_scope(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    for feed in ("a", "z"):
        with ZipFile(raw / f"nap_gtfs/{feed}.zip", "w") as archive:
            archive.writestr(
                "stops.txt",
                "stop_id,stop_lat,stop_lon\na,42,8\nb,42,9\nc,42,8.1\noutside,42,8.05\n",
            )
            archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
            trips = ["01"] if feed == "a" else ["01", "02"]
            archive.writestr("routes.txt", "route_id,route_type\n"
                             + "".join(f"{t},3\n" for t in trips))
            archive.writestr("trips.txt", "trip_id,route_id,service_id\n"
                             + "".join(f"{t},{t},w\n" for t in trips))
            middle = "outside" if feed == "a" else "b"
            departure = "08:00" if feed == "a" else "08:00:00"
            archive.writestr("stop_times.txt", "trip_id,stop_id,stop_sequence,departure_time\n"
                             + "".join(f"{t},a,1,{departure}\n{t},{middle},2,08:10:00\n"
                                       f"{t},c,3,08:20:00\n" for t in trips))
    with duckdb.connect() as db:
        routes.prepare(db, tmp_path, SecondEvidence())
        assert db.sql("""
            SELECT feed, route_id FROM route_lines WHERE mode = 'bus' AND feed IN ('a.zip', 'z.zip')
            ORDER BY feed, route_id
        """).fetchall() == [("z.zip", "02")]


def test_route_region_ties_use_lowest_insee_code(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    # AURA sorts before Île-de-France by slug, but its INSEE code is higher.
    (raw / "fr1_cog_2025.csv").write_text(
        "TYPECOM,COM,COMPARENT,REG\nCOM,2A001,,84\nCOM,35001,,11\n",
        encoding="utf-8",
    )
    with ZipFile(raw / "nap_gtfs/tied.zip", "w") as archive:
        archive.writestr("stops.txt", "stop_id,stop_lat,stop_lon\na,42,9\nb,42,9.06\n")
        archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
        archive.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,w\n")
        archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
        archive.writestr(
            "stop_times.txt", "trip_id,stop_id,stop_sequence,departure_time\n"
            "t,a,1,07:00:00\nt,b,2,07:30:00\n",
        )
    with duckdb.connect() as db:
        routes.prepare(db, tmp_path, SecondEvidence())
        assert db.sql("""
            SELECT region FROM route_lines WHERE mode = 'bus' AND feed = 'tied.zip'
        """).fetchall() == [("ile-de-france",)]
        assert db.sql("""
            SELECT region FROM route_lines
            WHERE mode = 'bus' AND feed = 'fixture.zip' AND route_id = 'm'
        """).fetchall() == [("auvergne-rhone-alpes",)]


def test_mirror_routes_share_pandas_endpoint_cell(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    for feed, latitude in (("a", "48.6704999"), ("z", "48.6705")):
        with ZipFile(raw / f"nap_gtfs/{feed}.zip", "w") as archive:
            archive.writestr(
                "stops.txt", f"stop_id,stop_lat,stop_lon\na,{latitude},2.4\nb,48.68,2.5\n"
            )
            archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
            archive.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,w\n")
            archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20261208,1\n")
            archive.writestr(
                "stop_times.txt",
                "trip_id,stop_id,stop_sequence,departure_time\nt,a,1,08:00:00\nt,b,2,08:10:00\n",
            )
    with duckdb.connect() as db:
        routes.prepare(db, tmp_path, SecondEvidence())
        assert db.sql("""
            SELECT feed FROM route_kept_days
            WHERE mode = 'bus' AND kind = 'weekday' AND feed IN ('a.zip', 'z.zip')
            ORDER BY feed
        """).fetchall() == [("a.zip",)]


def test_operator_display_whitespace_is_normalized(tmp_path: Path) -> None:
    raw = _raw_inputs(tmp_path)
    with ZipFile(raw / "nap_gtfs/fixture.zip") as original:
        members = {name: original.read(name) for name in original.namelist()}
    members["gtfs/agency.txt"] = (
        "agency_id,agency_name\na,\t Alpha\u00a0 \t Transit \nb,Beta\n".encode()
    )
    with ZipFile(raw / "nap_gtfs/fixture.zip", "w") as archive:
        for name, contents in members.items():
            archive.writestr(name, contents)
    with duckdb.connect() as db:
        routes.prepare(db, tmp_path, SecondEvidence())
        rows = _read(db, "b4_route_frequency", "top_routes")
        operator = next(r["agency_name"] for r in rows if r["route_short_name"] == "U")
        assert operator == "Alpha Transit"
