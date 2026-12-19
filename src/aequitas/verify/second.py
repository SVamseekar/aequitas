"""Load independent SQL and expose raw ZIP members to DuckDB as CSV relations."""

import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import date
from graphlib import TopologicalSorter
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

import duckdb

from aequitas.verify.calendar_inputs import holidays
from aequitas.verify.france import metric_modules
from aequitas.verify.registry import METRICS

SQL = Path(__file__).with_name("second_impl")
AREA_FILES = {
    "england": ("processed/master_lsoa_table.parquet", "audit/master_lsoa_table.parquet"),
    "ireland": ("processed/ireland/sa_table.parquet",),
    "netherlands": ("processed/netherlands/buurt_table_bus.parquet",),
    "france": ("processed/france/iris_table_bus.parquet",),
}
FEED_FILES = {
    "england": "bods/bods_gtfs_all.zip",
    "ireland": "tfi/GTFS_All.zip",
    "netherlands": "ovapi/gtfs-nl.zip",
}
CSV_COLUMNS = {
    "stops": "stop_id, try_cast(stop_lat AS DOUBLE) AS lat, try_cast(stop_lon AS DOUBLE) AS lon",
    "trips": "trip_id, route_id, service_id",
    "routes": "route_id, route_type",
    "calendar": "service_id, start_date, end_date, monday, tuesday, wednesday, thursday, "
    "friday, saturday, sunday",
    "calendar_dates": 'service_id, "date", exception_type',
    "frequencies": "trip_id, start_time, end_time, headway_secs",
    "stop_times": "trip_id, stop_id, departure_time, stop_sequence",
}
FRANCE_CSV_COLUMNS = {
    "location_groups": "location_group_id",
    "location_group_stops": "location_group_id, stop_id",
}
FLEX_CALL_COLUMNS = (
    "location_group_id", "location_id", "pickup_type",
    "start_pickup_drop_off_window", "end_pickup_drop_off_window",
)
CALENDAR_MEMBERS = ("trips", "routes", "calendar", "calendar_dates", "frequencies")
OPTIONAL_MEMBERS = {"calendar", "calendar_dates", "frequencies", *FRANCE_CSV_COLUMNS}
DAY_TYPES = ("weekday", "saturday", "sunday")


@dataclass
class SecondEvidence:
    inputs: list[str] = field(default_factory=list)
    reference_dates: dict[str, dict[str, str | None]] = field(default_factory=dict)
    national_reference_dates: dict[str, str | None] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    blocked: dict[str, str] = field(default_factory=dict)


def _run(db: duckdb.DuckDBPyConnection, script: str) -> None:
    sql = (SQL / f"{script}.sql").read_text(encoding="utf-8")
    if script != "calendar":
        db.execute(sql)
        return
    # DuckDB 1.5.0 on several threads intermittently drops a share of the calendar
    # join (France 80931 bus trips came out a quarter of the full count). The calendar
    # is small per feed, so it runs on one thread.
    (threads,) = db.execute("SELECT current_setting('threads')").fetchone()
    db.execute("SET threads = 1")
    try:
        db.execute(sql)
    finally:
        db.execute(f"SET threads = {int(threads)}")


def _feed_csv(
    db: duckdb.DuckDBPyConnection,
    path: Path,
    *,
    france: bool,
    parallel: bool = True,
) -> duckdb.DuckDBPyRelation:
    """Preserve the projected GTFS rows accepted by the French production readers.

    Feed 84240 omits trailing stops.txt fields, which pandas pads. Feed 78904
    has unescaped quotes in trips.txt headsigns, outside the columns production
    uses. Relax only these member-specific checks and still surface parse errors.
    """
    return db.read_csv(
        str(path),
        all_varchar=True,  # Blank fields are null. IDs such as NA and 001 are text.
        header=True,
        delimiter=",",
        quotechar='"',
        escapechar='"',
        strict_mode=not (france and path.name == "trips.txt"),
        null_padding=france and path.name == "stops.txt",
        parallel=parallel,
    )


def _csv_view(
    db: duckdb.DuckDBPyConnection, folder: Path, member: str, alias: str, *, france: bool,
) -> None:
    path = folder / f"{member}.txt"
    columns = (CSV_COLUMNS | FRANCE_CSV_COLUMNS)[member]
    if path.is_file():
        relation = _feed_csv(db, path, france=france)
        if member == "stop_times":
            optional = {"departure_time", "stop_sequence"}
            if france:
                db.execute(
                    "SET VARIABLE fr_stop_sequence_missing = ?",
                    ["stop_sequence" not in relation.columns],
                )
                france_fields = ("arrival_time", "shape_dist_traveled", *FLEX_CALL_COLUMNS)
                columns += ", " + ", ".join(france_fields)
                optional.update(("stop_id", *france_fields))
            missing = optional - set(relation.columns)
            columns = ", ".join(
                f"NULL::VARCHAR AS {name}" if name in missing else name
                for name in columns.split(", ")
            )
        # Bind the file path directly. Each view must keep its own CSV reference.
        query = relation.project(columns).sql_query()
        # Both count queries consume stop_times. Keep this independent reader's
        # projection in DuckDB so the second query need not parse the CSV again.
        # stops is a table too: its rowid keeps file order for duplicate stop_id picks.
        kind = "TABLE" if member in ("stop_times", "stops") else "VIEW"
        db.execute(f"CREATE OR REPLACE TEMP {kind} {alias} AS {query}")
    elif member in OPTIONAL_MEMBERS or member == "routes":
        columns = ", ".join(f"NULL::VARCHAR AS {name}" for name in columns.split(", "))
        db.execute(f"CREATE OR REPLACE TEMP VIEW {alias} AS SELECT {columns} WHERE false")
    else:
        raise ValueError(f"missing {member}.txt")


def _extract(
    db: duckdb.DuckDBPyConnection,
    path: Path,
    scratch: Path,
) -> None:
    with ZipFile(path) as zipped:
        names = {Path(name).name.lower(): name for name in zipped.namelist()}
        required = {"trips.txt", "stops.txt", "stop_times.txt"}
        if db.execute("SELECT getvariable('bus_only')").fetchone()[0]:
            required.add("routes.txt")
        if missing := required - names.keys():
            raise ValueError(f"missing GTFS members: {', '.join(sorted(missing))}")
        for member in CSV_COLUMNS:
            name = f"{member}.txt"
            if name in names:
                with zipped.open(names[name]) as source, (scratch / name).open("wb") as target:
                    shutil.copyfileobj(source, target)
            alias = "exceptions" if member == "calendar_dates" else member
            _csv_view(
                db, scratch, member, "raw_trips" if member == "trips" else f"feed_{alias}",
                france=False,
            )


def _calendar(db: duckdb.DuckDBPyConnection, country: str) -> None:
    db.execute("""
        CREATE OR REPLACE TEMP VIEW feed_trips AS
        SELECT DISTINCT ON (trip_id) trip_id, route_id, service_id FROM raw_trips;
        CREATE OR REPLACE TEMP VIEW route_modes AS
        SELECT route_id, try_cast(route_type AS DOUBLE) AS mode FROM feed_routes
    """)
    db.execute("DELETE FROM excluded_holidays")
    first, last = db.execute("""
        SELECT min(y), max(y) FROM (
            SELECT try_cast(left(start_date, 4) AS INTEGER) AS y FROM feed_calendar
            UNION ALL SELECT try_cast(left(end_date, 4) AS INTEGER) FROM feed_calendar
            UNION ALL SELECT try_cast(left("date", 4) AS INTEGER) FROM feed_exceptions
        ) WHERE y BETWEEN 1900 AND 2200
    """).fetchone()
    excluded = sorted(
        {d for year in range(first or 1900, (last or 1899) + 1) for d in holidays(country, year)}
    )
    if excluded:
        db.execute("INSERT INTO excluded_holidays SELECT unnest(?::DATE[])", [excluded])
    _run(db, "frequencies")
    _run(db, "calendar")


def _feed(
    db: duckdb.DuckDBPyConnection,
    path: Path,
    country: str,
    scratch: Path,
) -> dict[str, str | None]:
    _extract(db, path, scratch)
    _calendar(db, country)

    db.execute("DELETE FROM date_overrides")
    configured = json.loads(os.environ.get("AEQUITAS_GTFS_REFERENCE_DATES", "{}"))
    if not isinstance(configured, dict) or not isinstance(configured.get(path.name, {}), dict):
        raise ValueError("GTFS reference date overrides must be keyed by ZIP basename")
    for kind, value in configured.get(path.name, {}).items():
        if kind not in DAY_TYPES or not isinstance(value, str):
            raise ValueError(f"invalid {kind} reference date for {path.name}: {value}")
        day = date.fromisoformat(value)
        if (
            day.weekday()
            not in {
                "weekday": range(5),
                "saturday": (5,),
                "sunday": (6,),
            }[kind]
        ):
            raise ValueError(f"invalid {kind} reference date for {path.name}: {value}")
        db.execute("INSERT INTO date_overrides VALUES (?, ?)", [kind, day])
    _run(db, "reference_dates")
    dates = {
        kind: day.isoformat() if day else None
        for kind, day in db.execute("SELECT kind, day FROM reference_dates").fetchall()
    }
    _run(db, "stop_counts")
    if country == "england":
        _run(db, "england_service")
    elif country == "ireland":
        db.execute(
            """
            INSERT INTO proximity_stops
            SELECT ? || ':' || stop_id, lat, lon, weekday, evening
            FROM eligible_stops LEFT JOIN feed_counts USING (stop_id)
        """,
            [path.stem],
        )
    else:
        db.execute(
            """
            INSERT INTO proximity_stops
            SELECT ? || ':' || stop_id, lat, lon, weekday, evening
            FROM eligible_stops JOIN feed_counts USING (stop_id)
        """,
            [path.stem],
        )
    return dates


def _national_france_supply(
    db: duckdb.DuckDBPyConnection, root: Path, raw: Path, evidence: SecondEvidence,
) -> None:
    from aequitas.verify.france.area import _gtfs

    # Use the independently reconstructed NAP stop supply for both France checks.
    # The national metrics retain their own catchment and aggregation SQL.
    _gtfs(db, root, raw, evidence)
    evidence.national_reference_dates = dict.fromkeys(DAY_TYPES)
    evidence.national_reference_dates.update(
        (kind, day.isoformat())
        for kind, day in db.sql(
            "SELECT kind, day FROM area_national_days WHERE mode = 'bus'"
        ).fetchall()
    )
    evidence.reference_dates.update({
        name.removeprefix("area/bus/"): dates
        for name, dates in evidence.reference_dates.items()
        if name.startswith("area/bus/")
    })
    db.execute("""
        INSERT INTO proximity_stops
        SELECT feed || ':' || id, lat, lon, weekday, evening
        FROM area_stops WHERE mode = 'bus' AND weekday_covered
    """)


def _national_france_radius(db: duckdb.DuckDBPyConnection) -> None:
    from aequitas.verify.france.area import _project

    origins = db.sql("SELECT area_id, lat, lon FROM source_areas").df()
    stops = db.sql("SELECT lat, lon, weekday, evening FROM proximity_stops").df()
    _project(origins)
    _project(stops)
    db.register("radius_origins", origins)
    db.register("radius_stops", stops)
    try:
        _run(db, "radius")
    finally:
        db.unregister("radius_origins")
        db.unregister("radius_stops")


def prepare(db: duckdb.DuckDBPyConnection, country: str, root: Path) -> SecondEvidence:
    """Populate the temporary SQL inputs. Partial feeds are disclosed in evidence."""
    evidence = SecondEvidence()
    modules = tuple(metric_modules()) if country == "france" else ()
    try:
        _prepare_national(db, country, root, evidence)
    except (duckdb.Error, OSError, ValueError) as exc:
        if not modules:
            raise
        # Section plugins can have independent sources when the legacy area input is missing.
        message = str(exc).splitlines()[0]
        evidence.blocked.update(dict.fromkeys(METRICS, message))
    by_name = {module.__name__.rsplit(".", 1)[-1]: module for module in modules}
    dependencies = {name: getattr(module, "REQUIRES", ()) for name, module in by_name.items()}
    for name in TopologicalSorter(dependencies).static_order():
        module = by_name.get(name)
        if module is None:
            continue
        try:
            if missing := set(dependencies[name]) - by_name.keys():
                raise ValueError(f"missing verifier dependencies: {', '.join(sorted(missing))}")
            if name == "policy":
                from aequitas.verify.france.a7 import pattern_source

                with pattern_source(db):
                    module.prepare(db, root, evidence)
            else:
                module.prepare(db, root, evidence)
        except (duckdb.Error, OSError, ValueError, BadZipFile) as exc:
            message = f"{module.__name__}: {str(exc).splitlines()[0]}"
            evidence.blocked.update(dict.fromkeys((m.key for m in module.SECTION_METRICS), message))
    return evidence


def _prepare_national(
    db: duckdb.DuckDBPyConnection, country: str, root: Path, evidence: SecondEvidence
) -> None:
    area_paths = [root / "data" / name for name in AREA_FILES[country]]
    areas = next((path for path in area_paths if path.is_file()), area_paths[0])
    db.execute("SET VARIABLE areas_path = ?", [str(areas)])
    db.execute("SET VARIABLE country = ?", [country])
    db.execute("SET VARIABLE bus_only = ?", [country in {"netherlands", "france"}])
    db.execute("SET VARIABLE score_population = NULL")
    db.execute("""
        CREATE TEMP TABLE proximity_stops (
            stop_id VARCHAR, lat DOUBLE, lon DOUBLE, weekday BIGINT, evening BIGINT
        );
        CREATE TEMP TABLE england_service (
            area_id VARCHAR, weekday BIGINT, evening BIGINT, evening_served BOOLEAN, quality DOUBLE
        );
        CREATE TEMP TABLE date_overrides (kind VARCHAR, day DATE);
        CREATE TEMP TABLE national_dates (kind VARCHAR, day DATE);
        CREATE TEMP TABLE excluded_holidays (day DATE);
        CREATE TEMP TABLE feed_stops AS SELECT NULL::VARCHAR AS stop_id,
            NULL::DOUBLE AS lat, NULL::DOUBLE AS lon WHERE false;
        CREATE TEMP MACRO is_public_holiday(d) AS d IN (SELECT day FROM excluded_holidays);
    """)
    evidence.inputs.append(str(areas.relative_to(root)))
    england = country == "england"
    proximity = False
    if england:
        for variable, name in (
            ("centroids_path", "data/processed/lsoa_centroids.parquet"),
            ("stops_path", "data/processed/naptan_stops.parquet"),
            ("boundaries_path", "data/raw/boundaries/lsoa_2021_england_buc.geojson"),
        ):
            db.execute(f"SET VARIABLE {variable} = ?", [str(root / name)])
            if (root / name).is_file():
                evidence.inputs.append(name)
        proximity = True
    _run(db, country)

    raw = root / "data/raw"
    paths = (
        sorted((raw / "france/nap_gtfs").glob("*.zip"))
        if country == "france"
        else [raw / FEED_FILES[country]]
    )
    unavailable = None
    if not paths or not any(path.is_file() for path in paths):
        missing = paths[0].relative_to(root) if paths else "data/raw/france/nap_gtfs/*.zip"
        unavailable = f"missing national GTFS input: {missing}"
    elif england and not (raw / "boundaries/lsoa_2021_england_buc.geojson").is_file():
        unavailable = "missing data/raw/boundaries/lsoa_2021_england_buc.geojson"
    elif england:
        try:
            db.execute("LOAD spatial")
        except duckdb.Error:
            unavailable = (
                "DuckDB spatial extension required locally for England boundary assignment"
            )

    if unavailable is None and country == "france":
        _national_france_supply(db, root, raw / "france", evidence)
    elif unavailable is None:
        for path in paths:
            folder = None
            try:
                with TemporaryDirectory(prefix="aequitas-verify-") as folder:
                    dates = _feed(db, path, country, Path(folder))
                evidence.inputs.append(str(path.relative_to(root)))
                evidence.reference_dates[path.name] = dates
            except (duckdb.Error, OSError, ValueError, BadZipFile) as exc:
                message = str(exc)
                if folder:
                    message = message.replace(str(folder), "<extracted archive>")
                evidence.notes.append(f"{path.name}: {message.splitlines()[0]}")
    national_feeds = [dates for name, dates in evidence.reference_dates.items() if "/" not in name]
    service = any(dates["weekday"] is not None for dates in national_feeds)
    proximity = proximity or (not england and bool(national_feeds))
    if not service:
        reason = unavailable or "no readable GTFS with a reference weekday"
        evidence.blocked.update(
            dict.fromkeys(
                (
                    "weekday_trips_per_area",
                    "evening_trips",
                    "composite_score",
                    "gini",
                    "palma",
                    "concentration_index",
                ),
                reason,
            )
        )
        if not proximity:
            evidence.blocked.update(
                dict.fromkeys(
                    ("population_within_400m", "deprivation_service_r"),
                    reason,
                )
            )
    elif evidence.notes and country != "france":
        evidence.notes.insert(
            0, "GTFS coverage is limited to readable local feeds listed in inputs."
        )
    db.execute("SET VARIABLE proximity_available = ?", [proximity])
    db.execute("SET VARIABLE service_available = ?", [service])
    if country == "france":
        _national_france_radius(db)
    else:
        _run(db, "radius_geographic")
    _run(db, "metrics")
