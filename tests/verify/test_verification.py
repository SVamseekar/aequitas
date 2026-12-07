"""Verification fixtures with independent handwritten expectations."""

import csv
import json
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
from aequitas.verify.samples import check_samples, generate, load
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
    assert {"area_count", "total_population"} <= confirmed
    assert all(ref.source_url.scheme == "https" for ref in refs)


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
