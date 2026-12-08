"""Verification fixtures with independent handwritten expectations."""

import csv
import json
import zipfile
from datetime import date
from hashlib import sha256
from io import StringIO
from pathlib import Path
from zipfile import ZipFile

import duckdb
import pytest
import yaml
from click.testing import CliRunner

from aequitas.verify.cli import main
from aequitas.verify.compare import close, compare, query
from aequitas.verify.golden import check_golden, snapshot
from aequitas.verify.official_checks import check_official, references
from aequitas.verify.registry import METRICS, Metric
from aequitas.verify.samples import RawSample, Sample, check_samples, generate, load
from aequitas.verify.second import FEED_FILES, SecondEvidence, _prepare_national, _run, prepare
from aequitas.verify.warehouse import COUNTRIES, open_warehouse
from aequitas.verify.warehouse import prepare as prepare_warehouse

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def database() -> duckdb.DuckDBPyConnection:
    with duckdb.connect() as db:
        yield db


def test_null_zeros_and_key_changes_fail() -> None:
    assert close(None, None, 0)
    assert not close(0, None, 100)
    assert not close(None, 0, 100)
    result = compare(
        "a", "trips", Metric("", "", grain="area"), {"A": 1, "B": 0}, {"A": 0, "B": 1, "C": None}
    )
    assert result.actual == result.expected == 0.5
    assert result.mismatched_areas == 3
    assert result.examples[-1]["actual_present"] is False


@pytest.mark.parametrize("country", COUNTRIES)
def test_references_have_citations_and_local_baselines(country: str) -> None:
    refs = references(country)
    confirmed = {ref.metric for ref in refs if ref.value is not None}
    unverified = {
        ref.metric for ref in refs if ref.status == "TODO" and ref.reason.startswith("UNVERIFIED:")
    }
    assert {"area_count", "total_population"} <= confirmed | unverified
    assert all(ref.source_url.scheme == "https" for ref in refs)


def test_france_census_references_use_rp2023_published_rows(
    database: duckdb.DuckDBPyConnection,
) -> None:
    refs = {(ref.metric, ref.region): ref for ref in references("france")}
    keys = [("area_count", None), ("total_population", None), ("total_population", "ile-de-france")]
    for ref in (refs[key] for key in keys):
        assert ref.year == 2023 and "DS_RP_POPULATION_PRINC" in ref.publication
        assert "Grade A" in ref.publication and "accessed 2026-12-08" in ref.publication
    # Published INSEE rows, written out: REG 11 = 12,463,067; FM = 66,165,815.
    assert refs[("total_population", "ile-de-france")].value == 12_463_067
    # RP 2023 and the pinned IGN CONTOURS-IRIS 2025-01-01 polygons share one IRIS grid.
    assert refs[("total_population", None)].value == 66_165_815
    area = refs[("area_count", None)]
    assert area.value == 48_512 and "48,512" in area.local_evidence
    assert "2025-01-01" in area.local_evidence
    database.execute("""
        CREATE TEMP VIEW warehouse_areas AS
        SELECT * FROM (VALUES
            ('751010101', 12463066.6, 'ile-de-france'),
            ('011940101', 53702748.4, 'auvergne-rhone-alpes')
        ) t(area_id, population, region)
    """)
    checks, _ = check_official(database, "france")
    by_metric = {row.metric: row.status for row in checks if row.metric != "decile_share"}
    assert by_metric["total_population[ile-de-france]"] == "PASS"
    assert by_metric["total_population"] == "PASS"
    assert by_metric["area_count"] == "FAIL"


def test_irish_decile_references_count_imputed_and_unranked_areas(
    database: duckdb.DuckDBPyConnection,
) -> None:
    _warehouse_views(database)
    checks, _ = check_official(database, "ireland")
    by_metric = {row.metric: row for row in checks}
    assert by_metric["decile_count[1]"].expected == 2136
    assert by_metric["decile_count[1]"].actual == 1
    assert by_metric["decile_count[unranked]"].expected == 168
    assert by_metric["decile_count[unranked]"].actual == 0


def _csv(rows: list[tuple]) -> str:
    output = StringIO()
    csv.writer(output, lineterminator="\n").writerows(rows)
    return output.getvalue()


def _gtfs(root: Path, *, dates_only: bool = False, frequency: bool = False) -> None:
    data = root / "data/raw/tfi"
    data.mkdir(parents=True)
    exception_rows = [
        ("regular", "20260804", 2),
        ("extra", "20260804", 1),
        ("regular", "20260805", 2),
        ("regular", "20260806", 1),
        ("expired", "20260804", 2),
    ]
    with ZipFile(data / "GTFS_All.zip", "w") as zip_file:
        if not dates_only:
            zip_file.writestr(
                "calendar.txt",
                _csv(
                    [
                        (
                            "service_id",
                            "monday",
                            "tuesday",
                            "wednesday",
                            "thursday",
                            "friday",
                            "saturday",
                            "sunday",
                            "start_date",
                            "end_date",
                        ),
                        ("regular", 1, 1, 1, 1, 1, 0, 0, "20260804", "20260806"),
                        ("expired", 1, 1, 1, 1, 1, 0, 0, "20260704", "20260705"),
                    ]
                ),
            )
        zip_file.writestr(
            "calendar_dates.txt",
            _csv(
                [
                    ("service_id", "date", "exception_type"),
                    *exception_rows,
                ]
            ),
        )
        zip_file.writestr("routes.txt", _csv([("route_id", "route_type"), ("bus", 3)]))
        zip_file.writestr(
            "trips.txt",
            _csv(
                [
                    ("route_id", "service_id", "trip_id"),
                    ("bus", "regular", "r1"),
                    ("bus", "regular", "r2"),
                    ("bus", "extra", "x1"),
                    ("bus", "expired", "old"),
                ]
            ),
        )
        zip_file.writestr(
            "stops.txt",
            _csv(
                [
                    ("stop_id", "stop_lat", "stop_lon"),
                    ("s1", 53.3, -6.2),
                    ("s2", 53.3, -6.21),
                ]
            ),
        )
        zip_file.writestr(
            "stop_times.txt",
            _csv(
                [
                    ("trip_id", "stop_id", "departure_time", "stop_headsign"),
                    ("r1", "s1", "17:59:59", "Ordinary"),
                    ("r2", "s2", "25:05:00", "City, via centre"),
                    ("x1", "s1", "19:00:00", "Ordinary"),
                    ("old", "s2", "22:00:00", "Ordinary"),
                ]
            ),
        )
        if frequency:
            zip_file.writestr(
                "frequencies.txt",
                _csv(
                    [
                        ("trip_id", "start_time", "end_time", "headway_secs"),
                        ("r1", "18:30:00", "20:00:00", 1800),
                    ]
                ),
            )


def _source_areas(db: duckdb.DuckDBPyConnection, root: Path) -> None:
    folder = root / "data/processed/ireland"
    folder.mkdir(parents=True)
    db.sql("""
        SELECT * FROM (VALUES
          ('A', 100, -10, 1, 53.3, -6.20), ('B', 100, 10, 10, 53.3, -6.21),
          ('C', 200, 0, 5, 53.3, -6.23)
        ) inputs(sa_code, population, hp_relative, hp_decile, lat, lon)
    """).write_parquet(str(folder / "sa_table.parquet"))


@pytest.mark.parametrize("dates_only", [False, True])
def test_sql_date_resolution_and_area_metrics(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
    dates_only: bool,
) -> None:
    _gtfs(tmp_path, dates_only=dates_only)
    _source_areas(database, tmp_path)
    evidence = prepare(database, "ireland", tmp_path)
    assert evidence.notes == []
    assert evidence.reference_dates["GTFS_All.zip"]["weekday"] == "2026-08-06"
    assert query(database, METRICS["area_count"].second_query) == 3
    assert query(database, METRICS["total_population"].second_query) == 400
    assert query(database, METRICS["population_within_400m"].second_query) == 200
    assert query(database, METRICS["weekday_trips_per_area"].second_query, keyed=True) == {
        "A": 1,
        "B": 1,
        "C": 0,
    }
    assert query(database, METRICS["evening_trips"].second_query, keyed=True) == {
        "A": 0,
        "B": 1,
        "C": 0,
    }
    assert query(database, METRICS["deprivation_service_r"].second_query) == pytest.approx(0)
    assert query(database, METRICS["composite_score"].second_query) == pytest.approx(56.6666667)
    assert query(database, METRICS["gini"].second_query) == pytest.approx(0.5)
    assert query(database, METRICS["palma"].second_query) == pytest.approx(0.4)
    assert query(database, METRICS["concentration_index"].second_query) == pytest.approx(0)


def test_frequency_templates_expand_and_keep_late_departures(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
) -> None:
    _gtfs(tmp_path, frequency=True)
    _source_areas(database, tmp_path)
    evidence = prepare(database, "ireland", tmp_path)
    assert evidence.reference_dates["GTFS_All.zip"]["weekday"] == "2026-08-06"
    assert query(database, METRICS["weekday_trips_per_area"].second_query, keyed=True)["A"] == 3
    assert query(database, METRICS["evening_trips"].second_query, keyed=True)["A"] == 2


def test_geographic_radius_counts_stops_across_grid_cells(
    database: duckdb.DuckDBPyConnection,
) -> None:
    database.execute("""
        CREATE TEMP TABLE source_areas AS
        SELECT 'A' AS area_id, 53.00999 AS lat, -6.00001 AS lon;
        CREATE TEMP TABLE proximity_stops AS
        SELECT * FROM (VALUES
            (53.01349, -5.99999, 3, 1),
            (53.00999, -6.00001, 2, 0),
            (53.01369, -5.99999, 9, 9),
            (NULL, -6.00001, 9, 9)
        ) stops(lat, lon, weekday, evening);
    """)
    # The northward offsets are roughly 390 m and 412 m and cross a grid cell.
    _run(database, "radius_geographic")
    assert database.sql("SELECT * FROM radius_counts").fetchall() == [("A", 2, 5, 1)]


@pytest.mark.parametrize(
    ("country", "folder", "filename", "columns", "lat", "lon"),
    [
        ("ireland", "ireland", "sa_table", "sa_code, hp_relative, hp_decile", 53.3, -6.2),
        ("netherlands", "netherlands", "buurt_table_bus", "buurt_code, ses_score, ses_decile",
         52.1, 5.1),
    ],
)
def test_stop_rate_requires_finite_positive_population(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
    country: str,
    folder: str,
    filename: str,
    columns: str,
    lat: float,
    lon: float,
) -> None:
    feed = tmp_path / "data/raw" / FEED_FILES[country]
    feed.parent.mkdir(parents=True)
    with ZipFile(feed, "w") as archive:
        archive.writestr("stops.txt", f"stop_id,stop_lat,stop_lon\ns,{lat},{lon}\n")
        archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
        archive.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,w\n")
        archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20260806,1\n")
        archive.writestr("stop_times.txt", "trip_id,stop_id,departure_time\nt,s,09:00:00\n")
    area_file = tmp_path / "data/processed" / folder / f"{filename}.parquet"
    area_file.parent.mkdir(parents=True)
    code, score, decile = columns.split(", ")
    database.sql(f"""
        SELECT area AS {code}, population, 1 AS {score}, 1 AS {decile}, {lat} AS lat, {lon} AS lon
        FROM (VALUES
            ('A', 100), ('B', NULL), ('C', 0), ('D', -1),
            ('E', 'NaN'::DOUBLE), ('F', 'Infinity'::DOUBLE)
        ) inputs(area, population)
    """).write_parquet(str(area_file))
    prepare(database, country, tmp_path)
    rates = database.sql("SELECT area_id, nearby, stop_rate FROM second_areas ORDER BY area_id")
    assert rates.fetchall() == [("A", 1, 10.0), *((area, 1, None) for area in "BCDEF")]


def test_france_national_trips_deduplicate_same_day_nap_copies(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
) -> None:
    feeds = tmp_path / "data/raw/france/nap_gtfs"
    feeds.mkdir(parents=True)
    for name, trip_ids in (("local", ("1", "2")), ("regional", ("A",))):
        with ZipFile(feeds / f"{name}.zip", "w") as archive:
            archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
            archive.writestr(
                "stops.txt",
                "stop_id,stop_lat,stop_lon,stop_name\na,48.85,2.35,A\nb,48.86,2.36,B\n",
            )
            archive.writestr("calendar_dates.txt", "service_id,date,exception_type\nw,20260806,1\n")
            archive.writestr(
                "trips.txt", "trip_id,route_id,service_id\n"
                + "".join(f"{trip},r,w\n" for trip in trip_ids),
            )
            archive.writestr(
                "stop_times.txt", "trip_id,stop_id,stop_sequence,departure_time\n"
                + "".join(f"{trip},a,1,19:00:00\n{trip},b,2,19:15:00\n" for trip in trip_ids),
            )
    areas = tmp_path / "data/processed/france"
    areas.mkdir(parents=True)
    database.sql("""
        SELECT 'A' AS iris_code, 100 AS population, 1 AS fedi_score, 1 AS fedi_decile,
               48.85 AS lat, 2.35 AS lon
    """).write_parquet(str(areas / "iris_table_bus.parquet"))
    evidence = SecondEvidence()
    _prepare_national(database, "france", tmp_path, evidence)
    assert {
        name: dates["weekday"]
        for name, dates in evidence.reference_dates.items()
        if "/" not in name
    } == dict.fromkeys(("local.zip", "regional.zip"), "2026-08-06")
    assert database.sql("SELECT nearby, weekday, evening FROM second_areas").fetchone() == (1, 2, 2)


def test_france_national_radius_uses_lambert93(
    database: duckdb.DuckDBPyConnection, tmp_path: Path,
) -> None:
    feeds = tmp_path / "data/raw/france/nap_gtfs"
    feeds.mkdir(parents=True)
    with ZipFile(feeds / "fixture.zip", "w") as archive:
        # These points are 399.860 m and 400.100 m from the origin in Lambert-93.
        # The legacy geographic approximation puts both outside.
        archive.writestr(
            "stops.txt", "stop_id,stop_lat,stop_lon\n"
            "inside,46.099871317198868,5.825172713747775\n"
            "outside,46.099871239891378,5.825175818455394\nsunday,46.1,5.82\n",
        )
        archive.writestr("routes.txt", "route_id,route_type\nr,3\n")
        archive.writestr("trips.txt", "trip_id,route_id,service_id\nt,r,w\ns,r,sun\n")
        archive.writestr(
            "calendar_dates.txt", "service_id,date,exception_type\nw,20260806,1\nsun,20260809,1\n",
        )
        archive.writestr(
            "stop_times.txt",
            "trip_id,stop_id,departure_time,stop_sequence\nt,inside,19:00:00,1\n"
            "t,outside,19:01:00,2\ns,sunday,19:00:00,1\n",
        )
    areas = tmp_path / "data/processed/france"
    areas.mkdir(parents=True)
    database.sql("""
        SELECT '010530401' AS iris_code, 100 AS population, 1 AS fedi_score,
               1 AS fedi_decile, 46.1 AS lat, 5.82 AS lon
    """).write_parquet(str(areas / "iris_table_bus.parquet"))
    _prepare_national(database, "france", tmp_path, SecondEvidence())
    assert database.sql("SELECT nearby, weekday, evening FROM second_areas").fetchone() == (1, 1, 1)


def test_inactive_override_has_no_service_observation(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gtfs(tmp_path)
    _source_areas(database, tmp_path)
    monkeypatch.setenv("AEQUITAS_GTFS_REFERENCE_DATES", '{"GTFS_All.zip":{"weekday":"2026-08-05"}}')
    evidence = prepare(database, "ireland", tmp_path)
    assert evidence.reference_dates["GTFS_All.zip"]["weekday"] is None
    assert query(database, METRICS["weekday_trips_per_area"].second_query, keyed=True)["A"] is None


def test_france_prefers_date_shared_by_more_feeds(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
) -> None:
    _gtfs(tmp_path, dates_only=True, frequency=True)
    feeds = tmp_path / "data/raw/france/nap_gtfs"
    feeds.mkdir(parents=True)
    with (
        ZipFile(tmp_path / "data/raw/tfi/GTFS_All.zip") as source,
        ZipFile(feeds / "first.zip", "w") as first,
    ):
        for name in source.namelist():
            if name != "stops.txt":
                first.writestr(name, source.read(name))
        first.writestr("stops.txt", "stop_id,stop_lat,stop_lon\ns1,48.85,2.35\ns2,48.86,2.36\n")
    with ZipFile(feeds / "first.zip") as first, ZipFile(feeds / "second.zip", "w") as second:
        for name in first.namelist():
            if name != "calendar_dates.txt":
                second.writestr(name, first.read(name))
        second.writestr("calendar_dates.txt", "service_id,date,exception_type\nextra,20260804,1\n")
    areas = tmp_path / "data/processed/france"
    areas.mkdir(parents=True)
    database.sql("""
        SELECT 'A' AS iris_code, 100 AS population, 1 AS fedi_score, 1 AS fedi_decile,
               48.85 AS lat, 2.35 AS lon
    """).write_parquet(str(areas / "iris_table_bus.parquet"))
    evidence = prepare(database, "france", tmp_path)
    assert evidence.national_reference_dates["weekday"] == "2026-08-04"
    assert {
        evidence.reference_dates[name]["weekday"] for name in ("first.zip", "second.zip")
    } == {"2026-08-04"}


def test_override_and_overnight_evening_count(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gtfs(tmp_path)
    _source_areas(database, tmp_path)
    monkeypatch.setenv(
        "AEQUITAS_GTFS_REFERENCE_DATES",
        '{"GTFS_All.zip":{"weekday":"2026-08-06"}}',
    )
    evidence = prepare(database, "ireland", tmp_path)
    assert evidence.reference_dates["GTFS_All.zip"]["weekday"] == "2026-08-06"
    assert query(database, METRICS["weekday_trips_per_area"].second_query, keyed=True) == {
        "A": 1,
        "B": 1,
        "C": 0,
    }
    assert query(database, METRICS["evening_trips"].second_query, keyed=True) == {
        "A": 0,
        "B": 1,
        "C": 0,
    }
    # B's departure is after midnight on its GTFS service day.
    assert query(database, METRICS["palma"].second_query) == pytest.approx(0.4)


def test_missing_gtfs_is_explicit_and_does_not_create_zero(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
) -> None:
    _source_areas(database, tmp_path)
    result = prepare(database, "ireland", tmp_path)
    assert "missing national GTFS" in result.blocked["weekday_trips_per_area"]
    assert result.blocked["gini"]
    assert query(database, METRICS["gini"].second_query) is None
    assert query(database, METRICS["area_count"].second_query) == 3


def _warehouse_views(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("""
        CREATE TABLE warehouse_areas AS
        SELECT x AS area_id, 'dublin' AS region, 100.0::DOUBLE AS population,
               (i * 10.0)::DOUBLE AS deprivation, NULL::INTEGER AS deprivation_rank,
               i AS decile, i::DOUBLE AS stop_count, 200.0::DOUBLE AS nearest_stop_m,
               i > 2 AS covered, i AS weekday, 0 AS evening, false AS evening_served,
               i / 10.0 AS quality
        FROM (VALUES ('A', 1), ('B', 2), ('C', 3), ('D', 4), ('E', 5)) t(x, i);
        CREATE TABLE warehouse_published AS SELECT
            0.0 AS r, 50.0 AS score, 0.3::DOUBLE AS gini, 1.2 AS palma,
            NULL::DOUBLE AS concentration_index;
    """)


def test_golden_drift_checks_full_series_and_tolerance(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
) -> None:
    _warehouse_views(database)
    path = tmp_path / "tests/golden/ireland.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(snapshot(database, "ireland", "fixture")), encoding="utf-8")
    assert all(row.status == "PASS" for row in check_golden(database, tmp_path, "ireland"))
    database.execute("""
        UPDATE warehouse_areas SET weekday = 3 - weekday WHERE area_id IN ('A', 'B');
        UPDATE warehouse_published SET gini = gini + 0.00004, concentration_index = 0;
    """)
    failures = {
        row.metric: row
        for row in check_golden(database, tmp_path, "ireland")
        if row.status == "FAIL"
    }
    assert failures.keys() == {"weekday_trips_per_area", "concentration_index"}
    assert failures["weekday_trips_per_area"].mismatched_areas == 2
    assert failures["concentration_index"].expected is None


def test_samples_require_reviewer_arithmetic_and_numeric_agreement(
    database: duckdb.DuckDBPyConnection,
    tmp_path: Path,
) -> None:
    _warehouse_views(database)
    paths = generate(database, tmp_path, "ireland")
    assert len(set(paths)) == 5
    assert paths == generate(database, tmp_path, "ireland")
    assert {r.status for r in check_samples(database, tmp_path, "ireland")} == {"TODO"}
    path = paths[0]
    sample = load(path)
    path.write_text(
        "```yaml\n"
        + yaml.safe_dump(
            {
                **sample.model_dump(),
                "reviewed_by": "Fixture Reviewer",
                "reviewed_on": "2026-12-02",
                "arithmetic": {"stops_per_1000": "1000 x 1 / 100", "evening_trips": "unavailable"},
                "expected": {"stops_per_1000": 10, "evening_trips": None},
            }
        )
        + "```\n",
        encoding="utf-8",
    )
    assert generate(database, tmp_path, "ireland")[0] == path
    results = {r.metric: r.status for r in check_samples(database, tmp_path, "ireland")}
    assert results[f"{sample.area_id}:stops_per_1000"] == "PASS"
    assert results[f"{sample.area_id}:evening_trips"] == "FAIL"
    database.execute(
        "UPDATE warehouse_areas SET nearest_stop_m = 250 WHERE area_id = ?", [sample.area_id]
    )
    assert any(
        row.status == "FAIL" and "nearest_stop_m" in (row.detail or "")
        for row in check_samples(database, tmp_path, "ireland")
    )


def test_unknown_legacy_metric_fails(database: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    _warehouse_views(database)
    path = generate(database, tmp_path, "ireland")[0]
    sample = load(path)
    assert isinstance(sample, Sample)
    sample.reviewed_by = "Fixture Reviewer"
    sample.reviewed_on = date(2026, 12, 7)
    sample.arithmetic = {"area_scor": "raw calculation"}
    sample.expected = {"area_scor": 50}
    path.write_text(f"```yaml\n{yaml.safe_dump(sample.model_dump())}```\n", encoding="utf-8")

    result = next(check for check in check_samples(database, tmp_path, "ireland")
                  if check.metric == sample.area_id)
    assert result.status == "FAIL"
    assert "unknown sample metric 'area_scor'" in result.detail


def _bus_reference_weekday(database: duckdb.DuckDBPyConnection) -> None:
    database.execute("""
        CREATE TABLE metadata AS
        SELECT 'gtfs_service_sources' AS key,
               '{"bus":{"national_reference_dates":{"weekday":"2026-12-08"}}}' AS value;
    """)


ROUTE_SAMPLE_IDS = ("shortest", "longest", "most-trips", "fewest-trips", "cross-aom")
AOM_SAMPLE_IDS = ("200054807", "212902993", "241200187", "253100986", "287500078")


def _write_aom_worksheets(folder: Path, root: Path) -> None:
    aom_dir = folder / "aom"
    aom_dir.mkdir()
    raw_bytes = "aom_id,name\n33,Réseau\n".encode("latin-1")
    (root / "aom.csv").write_bytes(raw_bytes)
    digest = sha256(raw_bytes).hexdigest()
    config = Path("src/aequitas/analytics/appraisal_parameters/france.yaml")
    profile = (ROOT / config).read_bytes()
    (root / config).parent.mkdir(parents=True)
    (root / config).write_bytes(profile)
    parameter_fields = [
        "vot_dgitm_eur_per_h", "vot_igedd_eur_per_h", "opex_low_eur_per_vkm",
        "opex_high_eur_per_vkm", "carbon_price_eur_per_t", "quinet_2019_carbon_eur_per_t",
    ]
    base_expected = {
        "governance_tier": 2,
        "tier_points": 200.0 / 3.0,
        "vm_taux": 0.8,
        "vm_percentile": 62.5,
        "coverage_pct": 90.0,
        "franchising_readiness": (200.0 / 3.0 + 62.5 + 90.0) / 3.0,
        "rp2023_population": 100.0,
        "n_iris": 2,
        "covered_iris": 1,
        "weekday_trips": 300,
        "evening_trips": 20,
        "vot_dgitm_eur_per_h": 10.4004561748646,
        "vot_igedd_eur_per_h": 11.3647082637291,
        "opex_low_eur_per_vkm": 2.2402,
        "opex_high_eur_per_vkm": 6.7206,
        "carbon_price_eur_per_t": 259.9735642243977,
        "quinet_2019_carbon_eur_per_t": 221.499775,
        "time_benefit_eur": None,
        "covered_time_benefit_eur": None,
        "pv_benefits_eur": None,
        "pv_costs_eur": None,
        "bcr": None,
        "co2_saving_tonnes": None,
        "co2_value_eur": None,
    }
    unavailable = {
        "time_benefit_eur": "No below-target IRIS.",
        "covered_time_benefit_eur": "No covered IRIS below target.",
        "pv_benefits_eur": "No 15-year benefit stream.",
        "pv_costs_eur": "No capital or fare account.",
        "bcr": "Incomplete PV streams.",
        "co2_saving_tonnes": "No cited bus vehicle-km emission factor.",
        "co2_value_eur": "Depends on net CO2 saving.",
    }
    for i, aom_id in enumerate(AOM_SAMPLE_IDS):
        exp = dict(base_expected)
        unavail = dict(unavailable)
        if i == 1:
            exp["vm_taux"] = None
            exp["vm_percentile"] = None
            exp["franchising_readiness"] = (200.0 / 3.0 + 90.0) / 2.0
            unavail["vm_taux"] = "No VM rate published."
            unavail["vm_percentile"] = "No VM rate published."
        else:
            exp["tcu_opex_2022_eur_per_vkm"] = {0: 6.89, 2: 3.99, 3: 6.89, 4: 16.65}[i]
        if i in (0, 3):
            exp.update(
                scheduled_bus_km_2027=100, outturn_voyages=200, outturn_veh_km=80,
                calibration_factor=0.8, boardings_per_veh_km=2.5,
            )
        if i == 0:
            exp["covered_time_benefit_eur"] = 21.8733149419819
            unavail.pop("covered_time_benefit_eur")
        if i == 2:
            exp.update(
                tcu_2016_voyages=2316000, tcu_2016_veh_km=1218821,
                scheduled_bus_km_2027=804622.1487, scheduled_standard_bus_km_2027=717707.6188,
            )
        fields = sorted(exp.keys() - unavail.keys())
        data = {
            "country": "france",
            "kind": "aom",
            "sample_id": aom_id,
            "row_key": aom_id,
            "reference_weekday": "2026-12-08",
            "selected_for": f"fixture tier {i}",
            "reviewed_by": "Fixture Reviewer",
            "reviewed_on": "2026-12-07",
            "source_rows": [
                {"file": "aom.csv", "key": "33", "sha256": digest,
                 "fields": sorted(set(fields) - set(parameter_fields))},
                {"file": str(config), "key": "vot, carbon, opex bounds and sensitivities",
                 "sha256": sha256(profile).hexdigest(), "fields": parameter_fields},
            ],
            "readiness_inputs": {
                "legal_form": "CA", "name": f"fixture {i}", "covered_population": 90,
                "vm_below": 0, "vm_tied": 0 if i == 1 else 4, "vm_count": 4,
            },
            "expected": exp,
            "arithmetic": dict.fromkeys(fields, "raw tally"),
            "unavailable": unavail,
        }
        if i == 0:
            data["covered_inputs"] = {
                "iris_code": f"{aom_id}A",
                "covered_gaps": [[4800, 1]],
                "other_gaps": [[7200, 1]],
                "covered_scheduled_km": 5,
                "peer_headway_min": 60,
                "region": "occitanie",
                "regional_cohort_headway_min": 90,
            }
        (aom_dir / f"{aom_id}.md").write_text(
            f"```yaml\n{yaml.safe_dump(data, sort_keys=False)}```\n", encoding="utf-8",
        )

@pytest.fixture
def france_raw_samples(database: duckdb.DuckDBPyConnection, tmp_path: Path) -> Path:
    _warehouse_views(database)
    _bus_reference_weekday(database)
    generate(database, tmp_path, "france")
    folder = tmp_path / "docs/verify/samples/france"
    database.execute("""
        CREATE TABLE route_geometries AS
        SELECT 'bus' AS mode, i::VARCHAR AS route_id, 9.0 AS length_km,
               4 AS stop_count, true AS cross_aom, 3.5 AS weekday_length_km,
               2 AS weekday_stop_count, false AS weekday_cross_aom,
               'Fixture Bus' AS agency_name, 2 AS n_trips_per_day
        FROM range(5) t(i);
        CREATE TABLE iris_service_by_mode AS
        SELECT 'bus' AS mode, i::VARCHAR AS iris_code, 0.5 AS elderly_share,
               100 AS population, 1.5 AS fedi_score, 0.1 AS unemp_rate, 0.2 AS no_car_share,
               'urban' AS urban_rural, 2 AS weekday_trips, 0.02 AS trips_per_capita,
               75 AS sqi, 20 AS stops_per_1k, NULL::INTEGER AS bpe_service_count,
               8.3 AS pm25_ug_m3
        FROM range(5) t(i);
    """)

    route = {
        "length_km": 3.5, "stop_count": 2, "cross_aom": False, "agency_name": "Fixture Bus",
        "n_trips_per_day": 2,
    }
    ml = {
        "elderly_share": 0.5, "population": 100, "fedi_score": 1.5,
        "unemp_rate": 0.1, "no_car_share": 0.2, "urban_rural": "urban",
        "weekday_trips": 2, "trips_per_capita": 0.02, "sqi": 75, "stops_per_1k": 20,
        "bpe_service_count": None, "pm25_ug_m3": 8.3, "gp_apl": 1.0, "crime_per_1k": 1.0,
        "shap_additivity": None, "nearest_centroid_cluster": None,
    }
    unavailable = {
        "bpe_service_count": "A selected facility has no IRIS code.",
        "shap_additivity": "No row-level output was retained.",
        "nearest_centroid_cluster": "No row-level output was retained.",
    }
    source = b"row,value\n0,1\n1,1\n2,1\n3,1\n4,1\n"
    (tmp_path / "raw.csv").write_bytes(source)
    for kind, expected, reasons in [("route", route, {}), ("ml", ml, unavailable)]:
        (folder / kind).mkdir()
        fields = sorted(expected.keys() - reasons.keys())
        for i in range(5):
            row_key = str(i)
            sample_id = ROUTE_SAMPLE_IDS[i] if kind == "route" else row_key
            path = folder / kind / f"{sample_id}.md"
            data = {
                "kind": kind, "country": "france", "sample_id": sample_id, "row_key": row_key,
                "selected_for": "fixture", "reviewed_by": "Fixture Reviewer",
                "reference_weekday": "2026-12-08", "reviewed_on": "2026-12-07",
                "source_rows": [{
                    "file": "raw.csv", "key": row_key,
                    "sha256": sha256(source).hexdigest(), "fields": fields,
                }],
                "expected": expected, "arithmetic": dict.fromkeys(fields, "raw tally"),
                "unavailable": reasons,
            }
            path.write_text(f"```yaml\n{yaml.safe_dump(data)}```\n", encoding="utf-8")
    scope_expected = {
        "pct_covered": 50.0, "gini": 0.5, "palma": 0.4, "concentration_index": 0.0,
        "decile_ratio": 1.0, "d1_r": 0.1, "hhi": 2500.0, "route_density": 0.1,
    }
    scope_fields = sorted(scope_expected)
    (folder / "scope").mkdir()
    for mode, sample_id in (("bus", "corse-bus"), ("all", "corse-all")):
        data = {
            "kind": "scope", "country": "france", "sample_id": sample_id,
            "row_key": f"{mode}|corse|all", "reference_weekday": "2026-12-08",
            "selected_for": f"corse scope (mode={mode})", "reviewed_by": "Fixture Reviewer",
            "reviewed_on": "2026-12-07",
            "source_rows": [{
                "file": "raw.csv", "key": "0",
                "sha256": sha256(source).hexdigest(), "fields": scope_fields,
            }],
            "expected": scope_expected,
            "arithmetic": dict.fromkeys(scope_fields, "raw tally"),
            "unavailable": {},
        }
        (folder / "scope" / f"{sample_id}.md").write_text(
            f"```yaml\n{yaml.safe_dump(data)}```\n", encoding="utf-8",
        )
    _write_aom_worksheets(folder, tmp_path)
    return folder


def _raw_worksheet(path: Path) -> dict:
    return yaml.safe_load(path.read_text().split("```")[1].removeprefix("yaml\n"))


def test_france_raw_samples_use_weekday_geometry_and_compare_published_features(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
) -> None:
    assert france_raw_samples.is_dir()
    results = {r.metric: r.status for r in check_samples(database, tmp_path, "france")}
    assert "FAIL" not in results.values()
    assert results["route/shortest:length_km"] == results["route/shortest:stop_count"] == "PASS"
    assert results["route/shortest:cross_aom"] == "PASS"
    assert results["ml/0:elderly_share"] == results["ml/0:pm25_ug_m3"] == "PASS"
    assert results["ml/0:bpe_service_count"] == "PASS"
    assert results["ml/0:shap_additivity"] == "UNVERIFIED"
    database.execute("""
        UPDATE iris_service_by_mode SET bpe_service_count=9, pm25_ug_m3=8.4 WHERE iris_code='0';
        UPDATE route_geometries SET n_trips_per_day=9 WHERE route_id='0';
    """)
    failures = {r.metric for r in check_samples(database, tmp_path, "france") if r.status == "FAIL"}
    assert failures == {
        "route/shortest:n_trips_per_day", "ml/0:bpe_service_count", "ml/0:pm25_ug_m3",
    }


@pytest.mark.parametrize("kind", ["route", "ml"])
def test_france_raw_samples_require_matching_reference_weekday(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path, kind: str,
) -> None:
    sample_id = "shortest" if kind == "route" else "0"
    path = france_raw_samples / kind / f"{sample_id}.md"
    source = _raw_worksheet(path)
    source["reference_weekday"] = "2000-01-04"
    path.write_text(f"```yaml\n{yaml.safe_dump(source)}```\n", encoding="utf-8")
    result = next(
        r for r in check_samples(database, tmp_path, "france") if r.metric == f"{kind}/{sample_id}"
    )
    assert result.status == "FAIL"
    assert "does not match published bus reference weekday 2026-12-08" in result.detail

    del source["reference_weekday"]
    path.write_text(f"```yaml\n{yaml.safe_dump(source)}```\n", encoding="utf-8")
    with pytest.raises(ValueError, match="reference_weekday"):
        load(path)


@pytest.mark.parametrize(("kind", "field"), [("route", "stop_count"), ("ml", "pm25_ug_m3")])
def test_france_raw_samples_require_fields_and_groups(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
    kind: str, field: str,
) -> None:
    sample_id = "shortest" if kind == "route" else "0"
    path = france_raw_samples / kind / f"{sample_id}.md"
    source = _raw_worksheet(path)
    del source["expected"][field]
    del source["arithmetic"][field]
    source["source_rows"][0]["fields"].remove(field)
    path.write_text(f"```yaml\n{yaml.safe_dump(source)}```\n", encoding="utf-8")
    with pytest.raises(ValueError, match=f"missing expected raw fields: {field}"):
        load(path)
    for path in (france_raw_samples / kind).glob("*.md"):
        path.unlink()
    failures = {r.metric: r.detail for r in check_samples(database, tmp_path, "france")
                if r.status == "FAIL"}
    assert failures == {kind: "expected 5 samples, found 0"}


def test_france_raw_sample_citation_checksum(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
) -> None:
    path = france_raw_samples / "route" / "shortest.md"
    sample = load(path)
    assert isinstance(sample, RawSample)
    assert sample.source_rows[0].checksum_status == "verified"
    worksheet = _raw_worksheet(path)
    worksheet["source_rows"][0]["key"] = "missing-row"
    path.write_text(f"```yaml\n{yaml.safe_dump(worksheet)}```\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cited row key 'missing-row'"):
        load(path)
    worksheet["source_rows"][0]["key"] = "row=0, value=7"
    path.write_text(f"```yaml\n{yaml.safe_dump(worksheet)}```\n", encoding="utf-8")
    with pytest.raises(ValueError, match="row=0, value=7"):
        load(path)
    worksheet["source_rows"][0]["key"] = "row=0, value="
    path.write_text(f"```yaml\n{yaml.safe_dump(worksheet)}```\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid cited row locator"):
        load(path)
    worksheet["source_rows"][0]["key"] = "row=0, value=1"
    path.write_text(f"```yaml\n{yaml.safe_dump(worksheet)}```\n", encoding="utf-8")
    assert load(path).source_rows[0].checksum_status == "verified"
    raw = tmp_path / "raw.csv"
    raw.write_text("changed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="source SHA-256 mismatch for raw.csv"):
        load(path)
    raw.unlink()
    assert load(path).source_rows[0].checksum_status == "unchecked"
    result = next(r for r in check_samples(database, tmp_path, "france")
                  if r.metric == "citation:raw.csv")
    assert result.status == "UNVERIFIED"
    source = _raw_worksheet(path)
    source["source_rows"][0]["fields"].remove("length_km")
    path.write_text(f"```yaml\n{yaml.safe_dump(source)}```\n", encoding="utf-8")
    with pytest.raises(ValueError, match="needs a source row"):
        load(path)


def test_france_citation_checks_archive_member_and_row(
    tmp_path: Path, france_raw_samples: Path,
) -> None:
    raw = tmp_path / "feed.zip"
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr("source/trips.txt", "trip_id,route_id\nt1,r1\nt2,r2\n")
        archive.writestr("source/routes.txt", "route_id\nr1\nr2\n")
        archive.writestr("source/calls.txt", "row,value\n0,1\n")
    path = france_raw_samples / "route" / "shortest.md"
    worksheet = _raw_worksheet(path)
    citation = worksheet["source_rows"][0]
    citation.update(file=raw.name, sha256=sha256(raw.read_bytes()).hexdigest())
    for key, error in [
        ("trips.txt: trip_id=t2, route_id=r2; routes.txt row 3", None),
        ("trips.txt: trip_id=t2, route_id=r1", "cited row key"),
        ("trips.txt rows 2–4", "cited row 4 missing"),
        ("trips.txt:row 2", None),
        ("trips.txt rows 2, 3", None),
        ("trips.txt: row 2; row 3", None),
        ("trips.txt: row 2; row 999999999", "cited row 999999999 missing"),
        ("trips.txt: oops", "invalid cited row locator"),
        ("trips.txt oops", "invalid cited row locator"),
        ("trips.txt: route_id=r2 oops", "invalid cited row locator"),
        ("trips.txt: route_id=r0, route_id=r2", "invalid cited row locator"),
        ("trips.txt: route_id in [r0], route_id in [r2]", "invalid cited row locator"),
        ("trips.txt: route_id=r2, route_id=r2", None),
        ("calls.txt: row=0, value=1", None),
        ("calls.txt: row=0, value=", "invalid cited row locator"),
        ("calls.txt row=0, value=7", "cited row key"),
        ("trips.txt : trip_id=t2", None),
        ("trips.txt:row 999999999", "cited row 999999999 missing"),
        ("trips.txt rows 2, 999999999", "cited row 999999999 missing"),
        ("trips.txt rows 2, 1, 3", "invalid cited row range"),
        ("trips.txt rows 2, oops", "invalid cited row locator"),
        ("trips.txt:row 2-", "invalid cited row locator"),
        ("trips.txt : trip_id=t2, route_id=", "invalid cited row locator"),
        ("stops.txt:row 2", "cited member 'stops.txt' is missing"),
        ("stops.txt", "cited member 'stops.txt' is missing"),
        ("stops.txt: stop_id=t2", "cited member 'stops.txt' is missing"),
    ]:
        citation["key"] = key
        path.write_text(f"```yaml\n{yaml.safe_dump(worksheet)}```\n", encoding="utf-8")
        if error:
            with pytest.raises(ValueError, match=error):
                load(path)
        else:
            assert load(path).source_rows[0].checksum_status == "verified"


@pytest.mark.parametrize(("kind", "sample_id", "row_key"), [
    ("route", "shortest", "1"), ("ml", "1", "0"),
])
def test_france_raw_samples_reject_duplicate_rows(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
    kind: str, sample_id: str, row_key: str,
) -> None:
    path = france_raw_samples / kind / f"{sample_id}.md"
    worksheet = _raw_worksheet(path)
    worksheet["row_key"] = row_key
    path.write_text(f"```yaml\n{yaml.safe_dump(worksheet)}```\n", encoding="utf-8")
    assert any(
        check.status == "FAIL" and f"duplicate {kind} sample row key" in check.detail
        for check in check_samples(database, tmp_path, "france")
    )


def test_france_route_sample_checks_shortest_rank_and_selector_coverage(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
) -> None:
    database.execute("UPDATE route_geometries SET weekday_length_km = 3 WHERE route_id = '1'")
    checks = check_samples(database, tmp_path, "france")
    failures = {c.detail for c in checks if c.status == "FAIL"}
    assert "shortest published weekday bus route is 1" in failures
    path = france_raw_samples / "route" / "shortest.md"
    worksheet = _raw_worksheet(path)
    worksheet["sample_id"] = "different"
    path.unlink()
    path.with_name("different.md").write_text(
        f"```yaml\n{yaml.safe_dump(worksheet)}```\n", encoding="utf-8",
    )
    assert any(
        c.status == "FAIL" and c.detail == "missing route selectors: shortest"
        for c in check_samples(database, tmp_path, "france")
    )


def test_france_iris_extras_and_scope_samples_load_and_compare(
    database: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    _warehouse_views(database)
    _bus_reference_weekday(database)
    generate(database, tmp_path, "france")
    database.execute("""
        INSERT INTO warehouse_areas VALUES
        ('F', 'dublin', 100.0, 20.0, NULL, 2, 2.0, 200.0, false, 2, 0, false, 0.2);
        CREATE TABLE iris_service_by_mode AS
        SELECT 'F' AS iris_code, 'bus' AS mode, 1 AS sunday_trips,
               .1432 AS unemp_rate, .36 AS no_car_share, .25 AS elderly_share,
               NULL::DOUBLE AS median_disposable_income, .52 AS employment_rate,
               1.0 AS pm25_ug_m3, 6.5 AS pm25_commune_ug_m3, 9 AS bpe_service_count,
               2 AS bpe_commune_service_count, .20 AS hlm_share, .11 AS immig_share;
    """)
    folder = tmp_path / "docs/verify/samples/france"
    extra = folder / "F.md"
    documented = {
        "sunday_trips": 1, "d2_unemp_rate": 14.32, "d3_no_car_share": 36,
        "d4_elderly_share": 25, "d9a_gp_apl": 1.5, "d9b_employment_rate": 52,
        "d9c_crime_per_1k": 25, "d9d_pm25": 6.5, "d9e_bpe_count": 2,
        "d9e_hlm_share": 20, "f3_immig_share": 11,
    }
    extra.write_text(
        "```yaml\n"
        + yaml.safe_dump(
            {
                "country": "france",
                "area_id": "F",
                "selected_for": "extra (corse)",
                "inputs": {
                    "area_id": "F",
                    "country_region": "dublin",
                    "population": 100.0,
                    "deprivation": 20.0,
                    "deprivation_rank": None,
                    "decile": 2,
                    "stop_count": 2.0,
                    "nearest_stop_m": 200.0,
                    "covered": False,
                    "weekday": 2,
                    "evening": 0,
                    "evening_served": False,
                    "quality": 0.2,
                },
                "reviewed_by": "Fixture Reviewer",
                "reviewed_on": "2026-12-07",
                "source_rows": [
                    {
                        "file": "raw.csv",
                        "key": "F",
                        "sha256": "b" * 64,
                        "fields": ["stops_per_1000", *documented],
                    }
                ],
                "arithmetic": {
                    "stops_per_1000": "1000 x 2 / 100",
                    **dict.fromkeys(documented, "raw tally"),
                    "d5_median_income": "Suppressed cell",
                },
                "expected": {
                    "stops_per_1000": 20.0,
                    **documented,
                    "d5_median_income": None,
                },
                "unavailable": {"d5_median_income": "Suppressed cell"},
            }
        )
        + "```\n",
        encoding="utf-8",
    )
    scope_dir = folder / "scope"
    scope_dir.mkdir()
    scope_fields = [
        "pct_covered", "gini", "palma", "concentration_index",
        "decile_ratio", "d1_r", "hhi", "route_density",
    ]
    for mode, sample_id in (("bus", "corse-bus"), ("all", "corse-all")):
        scope_path = scope_dir / f"{sample_id}.md"
        scope_path.write_text(
            "```yaml\n"
            + yaml.safe_dump(
                {
                    "kind": "scope",
                    "country": "france",
                    "sample_id": sample_id,
                    "row_key": f"{mode}|corse|all",
                    "reference_weekday": "2026-12-08",
                    "selected_for": f"corse scope (mode={mode})",
                    "reviewed_by": "Fixture Reviewer",
                    "reviewed_on": "2026-12-07",
                    "source_rows": [
                        {
                            "file": "raw.csv",
                            "key": "corse",
                            "sha256": "c" * 64,
                            "fields": scope_fields,
                        }
                    ],
                    "arithmetic": dict.fromkeys(scope_fields, "raw tally"),
                    "expected": {
                        "pct_covered": 50.0,
                        "gini": 0.6 if mode == "bus" else 0.5,
                        "palma": 0.4,
                        "concentration_index": 0.0,
                        "decile_ratio": 1.0,
                        "d1_r": 0.1,
                        "hhi": 2500.0,
                        "route_density": 0.1,
                    },
                    "unavailable": {},
                }
            )
            + "```\n",
            encoding="utf-8",
        )
    scope_bus = scope_dir / "corse-bus.md"
    assert isinstance(load(extra), Sample)
    assert load(scope_bus).kind == "scope"
    unverified = {r.metric: r.status for r in check_samples(database, tmp_path, "france")}
    assert unverified["F:stops_per_1000"] == "PASS"
    for metric in documented.keys() | {"d5_median_income"}:
        want = "UNVERIFIED" if metric in {"d9a_gp_apl", "d9c_crime_per_1k"} else "PASS"
        assert unverified[f"F:{metric}"] == want
    assert unverified["scope/corse-bus:pct_covered"] == "UNVERIFIED"
    assert not any(
        r.metric in {"hand_samples", "scope"} and r.status == "FAIL"
        for r in check_samples(database, tmp_path, "france")
    )

    database.execute("""
        CREATE VIEW warehouse_section_stats AS
        SELECT * FROM (VALUES
            ('bus', 'corse', 'all', 'a3_walking_distance', '{"pct_covered": 50.0}'::JSON),
            ('bus', 'corse', 'all', 'f1_gini', '{"gini": 0.5}'::JSON),
            ('bus', 'corse', 'all', 'a1_route_density',
             '{"regions": [{"code": "corse", "value": 0.1}]}'::JSON)
        ) t(mode, region, urban_rural, section_id, stats)
    """)
    results = {r.metric: r.status for r in check_samples(database, tmp_path, "france")}
    assert results["scope/corse-bus:pct_covered"] == "PASS"
    assert results["scope/corse-bus:gini"] == "FAIL"
    assert results["scope/corse-bus:route_density"] == "PASS"


@pytest.mark.parametrize("country", COUNTRIES)
@pytest.mark.parametrize(
    ("field", "recorded", "status"),
    [
        ("nearest_stop_m", 200.0 * (1 - 1e-9), "TODO"),
        ("population", 100.0 * (1 + 1e-6), "FAIL"),
        ("quality", 1e-12, "TODO"),
        ("weekday", 2, "FAIL"),
        ("weekday", "1", "FAIL"),
        ("decile", 1.0, "TODO"),
        ("country_region", "Dublin", "FAIL"),
    ],
)
def test_recorded_inputs_match_at_float_representation_precision(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, country: str,
    field: str, recorded: object, status: str,
) -> None:
    _warehouse_views(database)
    database.execute("""
        UPDATE warehouse_areas SET quality = 0 WHERE area_id = 'A';
        CREATE TABLE section_results (region VARCHAR, urban_rural VARCHAR,
                                      section_id VARCHAR, stats JSON);
    """)
    paths = generate(database, tmp_path, country)
    path = next(path for path in paths if path.stem == "A")
    sample = load(path)
    assert isinstance(sample, Sample)
    sample.inputs[field] = recorded
    path.write_text(f"```yaml\n{yaml.safe_dump(sample.model_dump())}```\n", encoding="utf-8")

    result = next(
        check for check in check_samples(database, tmp_path, country) if check.metric == "A"
    )
    assert result.status == status
    if status == "FAIL":
        assert result.detail == f"recorded inputs differ from warehouse: {field}"


def test_france_iris_input_round_off_and_missing_bus_row(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
) -> None:
    path = france_raw_samples / "A.md"
    sample = load(path)
    assert isinstance(sample, Sample)
    raw = tmp_path / "raw.csv"
    digest = sha256(raw.read_bytes()).hexdigest()
    database.execute("""
        DELETE FROM iris_service_by_mode WHERE iris_code = '0';
        INSERT INTO iris_service_by_mode (
            mode, iris_code, elderly_share, population, fedi_score, unemp_rate, no_car_share,
            urban_rural, weekday_trips, trips_per_capita, sqi, stops_per_1k,
            bpe_service_count, pm25_ug_m3
        ) VALUES ('bus', 'A', 0.5, 100, 1.0, 0.1, 0.2, 'urban', 1, 0.01, 10, 10, 1, 7.0);
    """)
    payload = {
        **sample.model_dump(),
        "inputs": {
            **sample.inputs,
            "nearest_stop_m": 200.0 + 1.66e-9,
            "quality": 0.1 + 5.56e-17,
        },
        "reviewed_by": "Fixture Reviewer",
        "reviewed_on": "2026-12-07",
        "source_rows": [
            {"file": "raw.csv", "key": "0", "sha256": digest, "fields": ["d2_unemp_rate"]},
        ],
        "arithmetic": {"d2_unemp_rate": "100 * 0.1 = 10"},
        "expected": {"d2_unemp_rate": 10.0},
    }
    path.write_text(f"```yaml\n{yaml.safe_dump(payload)}```\n", encoding="utf-8")
    checks = {r.metric: r.status for r in check_samples(database, tmp_path, "france")}
    assert checks["A:d2_unemp_rate"] == "PASS"

    database.execute("DELETE FROM iris_service_by_mode WHERE iris_code = 'A'")
    failure = next(c for c in check_samples(database, tmp_path, "france") if c.metric == "A")
    assert failure.status == "FAIL"
    assert "expected one published bus IRIS row for A" in (failure.detail or "")


def test_france_scope_requires_both_worksheets_all_fields_and_compares_nulls(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
) -> None:
    bus_path = france_raw_samples / "scope" / "corse-bus.md"
    all_path = france_raw_samples / "scope" / "corse-all.md"
    database.execute("""
        CREATE VIEW warehouse_section_stats AS
        SELECT * FROM (VALUES
            ('bus', 'corse', 'all', 'c3_operator_hhi', '{"hhi": 99.0}'::JSON),
            ('all', 'corse', 'all', 'c3_operator_hhi', '{"hhi": null}'::JSON)
        ) t(mode, region, urban_rural, section_id, stats)
    """)
    for path in (bus_path, all_path):
        ws = _raw_worksheet(path)
        ws["expected"]["hhi"] = None
        del ws["arithmetic"]["hhi"]
        ws["source_rows"][0]["fields"].remove("hhi")
        ws["unavailable"] = {"hhi": "No operator share published."}
        path.write_text(f"```yaml\n{yaml.safe_dump(ws)}```\n", encoding="utf-8")

    results = {r.metric: r.status for r in check_samples(database, tmp_path, "france")}
    assert results["scope/corse-bus:hhi"] == "FAIL"
    assert results["scope/corse-all:hhi"] == "PASS"

    # Missing required scope field is rejected on load.
    bus_contents = bus_path.read_text(encoding="utf-8")
    broken = _raw_worksheet(bus_path)
    del broken["expected"]["hhi"]
    del broken["unavailable"]["hhi"]
    bus_path.write_text(f"```yaml\n{yaml.safe_dump(broken)}```\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing expected raw fields: hhi"):
        load(bus_path)
    bus_path.write_text(bus_contents, encoding="utf-8")

    # Wrong scope selector name fails, and deleting a scope worksheet fails.
    other = all_path.with_name("corse-rail.md")
    ws_other = _raw_worksheet(all_path)
    ws_other["sample_id"] = "corse-rail"
    all_path.unlink()
    other.write_text(f"```yaml\n{yaml.safe_dump(ws_other)}```\n", encoding="utf-8")
    assert any(
        c.metric == "scope" and c.status == "FAIL"
        and c.detail == "missing scope selectors: corse-all"
        for c in check_samples(database, tmp_path, "france")
    )
    other.unlink()
    assert any(
        c.metric == "scope" and c.status == "FAIL" and c.detail == "expected 2 samples, found 1"
        for c in check_samples(database, tmp_path, "france")
    )


@pytest.mark.parametrize(
    ("sample_id", "row_key", "required"),
    [
        ("corse-bus", "all|corse|urban", "bus|corse|all"),
        ("corse-all", "all|corse|urban", "all|corse|all"),
    ],
)
def test_france_scope_requires_selector_row_key(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
    sample_id: str, row_key: str, required: str,
) -> None:
    path = france_raw_samples / "scope" / f"{sample_id}.md"
    worksheet = _raw_worksheet(path)
    worksheet["row_key"] = row_key
    path.write_text(f"```yaml\n{yaml.safe_dump(worksheet)}```\n", encoding="utf-8")

    checks = check_samples(database, tmp_path, "france")
    assert any(
        check.metric == f"scope/{sample_id}" and check.status == "FAIL"
        and f"must be {required!r}" in (check.detail or "")
        for check in checks
    )


def test_france_scope_rejects_cited_unknown_metric(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
) -> None:
    path = france_raw_samples / "scope" / "corse-all.md"
    worksheet = _raw_worksheet(path)
    worksheet["expected"]["bogus_metric"] = 5
    worksheet["arithmetic"]["bogus_metric"] = "raw tally"
    worksheet["source_rows"][0]["fields"].append("bogus_metric")
    path.write_text(f"```yaml\n{yaml.safe_dump(worksheet)}```\n", encoding="utf-8")

    checks = check_samples(database, tmp_path, "france")
    assert any(
        check.metric == "scope/corse-all" and check.status == "FAIL"
        and check.detail == "unknown sample metric 'bogus_metric'"
        for check in checks
    )


def test_france_aom_samples_load_and_compare(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from aequitas.france.schemes import SCHEME_METADATA, scheme_service_sha256

    path = france_raw_samples / "aom" / f"{AOM_SAMPLE_IDS[0]}.md"
    first = f"aom/{AOM_SAMPLE_IDS[0]}"
    assert load(path).kind == "aom"
    no_table = {r.metric: r.status for r in check_samples(database, tmp_path, "france")}
    assert no_table[f"{first}:governance_tier"] == "UNVERIFIED"

    database.execute("""
        CREATE TABLE aom_governance (
            aom_id VARCHAR, aom_name VARCHAR, region_code VARCHAR,
            forme_juridique VARCHAR, vm_taux DOUBLE, region VARCHAR
        );
        INSERT INTO aom_governance VALUES
            ('200054807', 'Fixture A', '76', 'CA', 0.8, 'occitanie'),
            ('212902993', 'Fixture B', '76', 'CA', NULL, 'occitanie'),
            ('241200187', 'Fixture C', '76', 'CA', 0.8, 'occitanie'),
            ('253100986', 'Fixture D', '76', 'CA', 0.8, 'occitanie'),
            ('287500078', 'Fixture E', '76', 'Métropole', 0.8, 'occitanie');
        CREATE TABLE section_results AS
        SELECT 'bus' AS mode, 'all' AS region, 'all' AS urban_rural,
               'bsa3_tier_distribution' AS section_id,
               '{"top_lad":"Fixture A","top_score":73.05555555555556}'::JSON AS stats;
        ALTER TABLE iris_service_by_mode ADD COLUMN aom_id VARCHAR;
        ALTER TABLE iris_service_by_mode ADD COLUMN within_400m BOOLEAN;
        ALTER TABLE iris_service_by_mode ADD COLUMN region VARCHAR;
        ALTER TABLE iris_service_by_mode ADD COLUMN fedi_decile INTEGER;
        ALTER TABLE iris_service_by_mode ADD COLUMN evening_trips INTEGER;
        INSERT INTO iris_service_by_mode
            (mode, iris_code, aom_id, within_400m, population, region, fedi_decile,
             weekday_trips, evening_trips)
        SELECT 'bus', aom_id || suffix, aom_id, covered, pop, region, 1, trips, evening
        FROM aom_governance CROSS JOIN (VALUES ('A', true, 90, 240, 20), ('B', false, 10, 60, 0))
            t(suffix, covered, pop, trips, evening);
    """)
    bus = database.sql("SELECT * FROM iris_service_by_mode WHERE mode = 'bus'").df()
    scheme_path = tmp_path / "data/processed/france/schemes.parquet"
    scheme_path.parent.mkdir(parents=True)
    pins = {
        "reference_date": "2026-12-08",
        "service_sha256_by_mode": {"bus": scheme_service_sha256(bus)},
    }
    regional = {"headway_before_min": 90, "headway_after_min": 60,
                "covered_annual_time_benefit_eur": 17.7154436845194}

    def section(
        section_id: str, stats: dict, region: str = "all", aom_id: str | None = None,
    ) -> dict:
        return {
            "record_type": "section", "section_id": section_id, "mode": "bus",
            "region": region, "urban_rural": "all", "opening_year": 2027, "price_year": 2022,
            "aom_id": aom_id, "stats_json": json.dumps(stats),
        }

    rows = [
        {
            "record_type": "iris_mileage", "mode": "bus", "opening_year": 2027,
            "iris_code": "200054807A", "aom_id": "200054807", "headway_min": 100.0,
            "scheduled_km": 5.0, "baseline_boardings": 10.0, "run_share": 1.0,
        },
        {
            "record_type": "aom_validation", "mode": "bus", "opening_year": 2027,
            "aom_id": "241200187", "year": 2016, "boardings": 2316000, "vehicle_km": 1218821,
            "scope": "historical_operator_network_including_deadhead",
        },
        *[
            {
                "record_type": "aom_validation", "mode": "bus", "opening_year": 2027,
                "aom_id": aom_id, "year": year, "scheduled_km": 100.0,
                "boardings": 200, "vehicle_km": 80, "scope": "urban_regular_bus_commercial",
                "calibration_factor": 0.8, "boardings_per_vehicle_km": 2.5,
            }
            for aom_id, year in ((AOM_SAMPLE_IDS[0], 2024), (AOM_SAMPLE_IDS[3], 2025))
        ],
        section("a7", {"tcu_cost_benchmarks": [{
            "source": {"price_base": 2022}, "price_year": 2022,
            "eur_per_vehicle_km_by_tier": {"a_plus": 6.89, "b": 3.99, "idf": 16.65},
        }]}),
        section("j3", {
            "carbon_price": 259.9735642243977, "diversion_valuation_year": 2027,
            "quinet_2019_sensitivity": {
                "carbon_price": 221.499775, "carbon_valuation_year": 2027, "price_year": 2022,
            },
        }),
        section("ps1", regional, region="occitanie"),
        section("ps1", {"annual_time_benefit_eur": None}, aom_id=AOM_SAMPLE_IDS[0]),
        section("j2", {"pv_benefits": None, "pv_costs": None, "bcr": None},
                aom_id=AOM_SAMPLE_IDS[0]),
        section("j3", {"net_tonnes_saved": None, "annual_carbon_benefit_eur": None},
                aom_id=AOM_SAMPLE_IDS[0]),
    ]

    def store(rows: list[dict]) -> None:
        schema = pa.unify_schemas([pa.Table.from_pylist([row]).schema for row in rows])
        records = pa.Table.from_pylist(rows, schema=schema)
        pq.write_table(
            records.replace_schema_metadata({SCHEME_METADATA: json.dumps(pins).encode()}),
            scheme_path,
        )

    store(rows)
    results = {r.metric: r for r in check_samples(database, tmp_path, "france")}
    with_table = {metric: r.status for metric, r in results.items()}
    assert with_table[f"{first}:governance_tier"] == "PASS"
    assert with_table[f"{first}:franchising_readiness"] == "PASS"
    assert with_table["aom/212902993:vm_taux"] == "PASS"
    for field in (
        "time_benefit_eur", "covered_time_benefit_eur", "pv_benefits_eur", "pv_costs_eur",
        "bcr", "co2_saving_tonnes", "co2_value_eur", "regional_covered_time_benefit_eur",
        "vot_dgitm_eur_per_h", "vot_igedd_eur_per_h", "carbon_price_eur_per_t",
        "published_carbon_price_eur_per_t", "worksheet_franchising_readiness",
        "published_franchising_readiness",
    ):
        assert with_table[f"{first}:{field}"] == "PASS"
    assert results[f"{first}:covered_time_benefit_eur"].actual == pytest.approx(21.8733149419819)
    assert results[f"{first}:vot_dgitm_eur_per_h"].actual == pytest.approx(10.4004561748646)
    assert results[f"{first}:vot_igedd_eur_per_h"].actual == pytest.approx(11.3647082637291)
    assert results[f"{first}:carbon_price_eur_per_t"].actual == pytest.approx(259.9735642243977)
    for aom_id in AOM_SAMPLE_IDS:
        for field in ("rp2023_population", "n_iris", "covered_iris", "weekday_trips",
                      "evening_trips", "quinet_2019_carbon_eur_per_t"):
            assert with_table[f"aom/{aom_id}:{field}"] == "PASS"
    for aom_id in (AOM_SAMPLE_IDS[0], AOM_SAMPLE_IDS[3]):
        for field in ("scheduled_bus_km_2027", "outturn_voyages", "outturn_veh_km",
                      "calibration_factor", "boardings_per_veh_km"):
            assert with_table[f"aom/{aom_id}:{field}"] == "PASS"
    for aom_id in (AOM_SAMPLE_IDS[0], *AOM_SAMPLE_IDS[2:]):
        assert with_table[f"aom/{aom_id}:tcu_opex_2022_eur_per_vkm"] == "PASS"
    for field in ("tcu_2016_voyages", "tcu_2016_veh_km"):
        assert with_table[f"aom/241200187:{field}"] == "PASS"
    for field in ("scheduled_bus_km_2027", "scheduled_standard_bus_km_2027"):
        check = results[f"aom/241200187:{field}"]
        assert check.status == "UNVERIFIED"
        assert "feed 81175 is unscoped" in check.detail
    assert with_table["aom/253100986:bcr"] == "UNVERIFIED"
    assert with_table["aom/287500078:governance_tier"] == "FAIL"

    rows = [
        section("ps1", {**regional, "covered_annual_time_benefit_eur": 18.0}, region="occitanie")
        if row.get("section_id") == "ps1" and row.get("region") == "occitanie" else row
        for row in rows
    ]
    store(rows)
    database.execute("""
        UPDATE iris_service_by_mode SET evening_trips = 21 WHERE mode = 'bus' AND iris_code = ?
    """, ["200054807A"])
    mismatches = {r.metric: r.status for r in check_samples(database, tmp_path, "france")}
    assert mismatches[f"{first}:regional_covered_time_benefit_eur"] == "FAIL"
    assert mismatches[f"{first}:covered_time_benefit_eur"] == "PASS"
    assert mismatches[f"{first}:evening_trips"] == "FAIL"

    ws = _raw_worksheet(path)
    ws["expected"]["bcr"] = 1.0
    ws["unavailable"].pop("bcr")
    ws["source_rows"][0]["fields"].append("bcr")
    ws["arithmetic"]["bcr"] = "incorrect fixture value"
    path.write_text(f"```yaml\n{yaml.safe_dump(ws)}```\n", encoding="utf-8")
    assert any(
        r.metric == f"{first}:bcr" and r.status == "FAIL"
        for r in check_samples(database, tmp_path, "france")
    )
    del ws["expected"]["bcr"], ws["arithmetic"]["bcr"]
    ws["source_rows"][0]["fields"].remove("bcr")
    path.write_text(f"```yaml\n{yaml.safe_dump(ws)}```\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing expected raw fields: bcr"):
        load(path)


@pytest.mark.parametrize(
    ("idfm_region", "other_region", "target", "published", "status"),
    [
        ("ile-de-france", "centre-val-de-loire", 60, None, "PASS"),
        ("ile-de-france", "centre-val-de-loire", 60, 0, "FAIL"),
        ("ile-de-france", "centre-val-de-loire", 59, None, "UNVERIFIED"),
        ("centre-val-de-loire", "ile-de-france", 60, None, "UNVERIFIED"),
    ],
)
def test_france_aom_compares_idfm_regional_ps1(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
    idfm_region: str, other_region: str, target: int, published: int | None, status: str,
) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from aequitas.france.schemes import SCHEME_METADATA, scheme_service_sha256
    from aequitas.verify.samples import _check_aom_sample

    database.execute("""
        CREATE TABLE aom_governance AS
        SELECT '287500078' AS aom_id, 'Île-de-France Mobilités' AS aom_name,
               '11' AS region_code, 'Établissement Public' AS forme_juridique, 3.2 AS vm_taux;
        ALTER TABLE iris_service_by_mode ADD COLUMN aom_id VARCHAR;
        ALTER TABLE iris_service_by_mode ADD COLUMN within_400m BOOLEAN;
        ALTER TABLE iris_service_by_mode ADD COLUMN region VARCHAR;
        ALTER TABLE iris_service_by_mode ADD COLUMN fedi_decile INTEGER;
        ALTER TABLE iris_service_by_mode ADD COLUMN evening_trips INTEGER;
    """)
    database.execute("""
        INSERT INTO iris_service_by_mode
            (mode, iris_code, aom_id, within_400m, population, region, fedi_decile)
        VALUES ('bus', 'IDFM', '287500078', true, 90, ?, 1),
               ('bus', 'out-of-region', '287500078', true, 10, 'centre-val-de-loire', 9),
               ('bus', 'other-aom', NULL, true, 90, ?, 1)
    """, [idfm_region, other_region])
    bus = database.sql("SELECT * FROM iris_service_by_mode WHERE mode = 'bus'").df()
    pins = {
        "reference_date": "2026-12-08",
        "service_sha256_by_mode": {"bus": scheme_service_sha256(bus)},
    }
    path = tmp_path / "data/processed/france/schemes.parquet"
    path.parent.mkdir(parents=True)
    stats = {
        "headway_after_min": target, "scoped_iris": 1,
        "annual_time_benefit_eur": published, "covered_annual_time_benefit_eur": published,
        "net_tonnes_saved": published, "annual_carbon_benefit_eur": published,
    }
    section = {
        "record_type": "section", "mode": "bus",
        "region": "ile-de-france", "urban_rural": "all", "opening_year": 2027,
        "price_year": 2022, "aom_id": None,
        "year": None, "scope": None, "scheduled_km": None, "boardings": None,
        "vehicle_km": None, "calibration_factor": None, "boardings_per_vehicle_km": None,
    }
    snapshot = pa.Table.from_pylist([
        {**section, "section_id": "ps1", "stats_json": json.dumps(stats)},
        {**section, "section_id": "j2", "stats_json": json.dumps({
            "pv_benefits": None, "pv_costs": None, "bcr": None,
        })},
    ])
    pq.write_table(
        snapshot.replace_schema_metadata({SCHEME_METADATA: json.dumps(pins).encode()}), path,
    )

    sample = load(france_raw_samples / "aom/287500078.md")
    results = {r.metric: r for r in _check_aom_sample(database, sample, tmp_path)}
    for field in (
        "time_benefit_eur", "covered_time_benefit_eur", "co2_saving_tonnes", "co2_value_eur",
    ):
        check = results[f"aom/287500078:{field}"]
        assert check.status == status
        if status != "UNVERIFIED":
            assert check.expected is None
            assert check.actual == published
    for field in ("pv_benefits_eur", "pv_costs_eur", "bcr"):
        check = results[f"aom/287500078:{field}"]
        assert check.status == "UNVERIFIED"
        assert sample.unavailable[field] in check.detail


def test_france_aom_selection_and_row_key_are_required(
    database: duckdb.DuckDBPyConnection, tmp_path: Path, france_raw_samples: Path,
) -> None:
    folder = france_raw_samples / "aom"
    path = folder / f"{AOM_SAMPLE_IDS[0]}.md"
    ws = _raw_worksheet(path)
    ws["row_key"] = AOM_SAMPLE_IDS[1]
    path.write_text(f"```yaml\n{yaml.safe_dump(ws)}```\n", encoding="utf-8")
    with pytest.raises(ValueError, match="AOM row key must match"):
        load(path)

    ws["sample_id"] = ws["row_key"] = "999999999"
    path.unlink()
    (folder / "999999999.md").write_text(
        f"```yaml\n{yaml.safe_dump(ws)}```\n", encoding="utf-8",
    )
    checks = check_samples(database, tmp_path, "france")
    assert any(r.metric == "aom" and r.status == "FAIL" and AOM_SAMPLE_IDS[0] in r.detail
               for r in checks)
    folder.rename(folder.with_name("removed"))
    assert any(
        r.metric == "aom" and r.status == "FAIL"
        for r in check_samples(database, tmp_path, "france")
    )


def test_cli_produces_reports_on_failure_without_creating_a_warehouse(tmp_path: Path) -> None:
    extra = tmp_path / "extra.json"
    run = CliRunner().invoke(
        main, ["verify", "england", "--root", str(tmp_path), "--method", "a", "--json", str(extra)]
    )
    assert run.exit_code == 1
    assert "1 FAIL" in run.output
    assert "0 UNVERIFIED" in run.output
    assert not (tmp_path / "data").exists()
    report = json.loads(extra.read_text(encoding="utf-8"))
    assert report["summary"]["a"]["UNVERIFIED"] == 0
    default = list(tmp_path.glob("docs/verify/reports/*.json"))
    assert len(default) == 1 and json.loads(default[0].read_text()) == report


@pytest.mark.requires_data
@pytest.mark.parametrize("country", COUNTRIES)
def test_warehouse_matches_golden(country: str) -> None:
    with open_warehouse(ROOT, country) as db:
        prepare_warehouse(db, country)
        failures = [row for row in check_golden(db, ROOT, country) if row.status != "PASS"]
    assert not failures, failures
