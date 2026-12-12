"""Independent IRIS verification from INSEE, IGN and NAP source files."""

from __future__ import annotations

import csv
import json
import os
import posixpath
import shutil
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from io import TextIOWrapper
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import duckdb
import pandas as pd
import shapely
from pyproj import Transformer

from aequitas.verify.france import carpool
from aequitas.verify.france.pins import (
    IRIS_POLYGONS_FILE,
    IRIS_POLYGONS_RECEIPT,
    check_iris_polygons,
)
from aequitas.verify.registry import FRANCE_SCOPES, CompareKind, SectionMetric

if TYPE_CHECKING:
    from aequitas.verify.second import SecondEvidence


# INSEE COG codes and the published section scope keys.
REGIONS = (
    ("84", "auvergne-rhone-alpes", "Auvergne-Rhône-Alpes"),
    ("27", "bourgogne-franche-comte", "Bourgogne-Franche-Comté"),
    ("53", "bretagne", "Bretagne"),
    ("24", "centre-val-de-loire", "Centre-Val de Loire"),
    ("94", "corse", "Corse"),
    ("44", "grand-est", "Grand Est"),
    ("32", "hauts-de-france", "Hauts-de-France"),
    ("11", "ile-de-france", "Île-de-France"),
    ("28", "normandie", "Normandie"),
    ("75", "nouvelle-aquitaine", "Nouvelle-Aquitaine"),
    ("76", "occitanie", "Occitanie"),
    ("52", "pays-de-la-loire", "Pays de la Loire"),
    ("93", "provence-alpes-cote-dazur", "Provence-Alpes-Côte d'Azur"),
)
DAYS = ("weekday", "saturday", "sunday")
DESTINATIONS = ("jobs", "gp", "school", "hospital", "supermarket")
RP_MEMBER = "DS_RP_POPULATION_PRINC_IRIS_2023_data.csv"
BUS_TYPES = "route_type IN (3, 11) OR route_type BETWEEN 700 AND 799"
ALL_TYPES = """
    route_type IN (0, 1, 2, 3, 4, 5, 6, 7, 11, 12)
    OR route_type BETWEEN 100 AND 299 OR route_type BETWEEN 400 AND 499
    OR route_type BETWEEN 700 AND 799 OR route_type BETWEEN 900 AND 999
"""
PROJECT = Transformer.from_crs(4326, 2154, always_xy=True)
# One COG row per code. Delegated (COMD) and associated (COMA) communes map to
# their parent commune and its region, so an IRIS polygon keyed by such a code
# is kept. A COMD sharing its parent's code is resolved to the COM row.
COMMUNES = """
    WITH cog AS (SELECT * FROM read_csv(?, all_varchar=true))
    SELECT c.COM, coalesce(nullif(c.COMPARENT, ''), c.COM) AS parent,
           coalesce(nullif(c.REG, ''), p.REG) AS region_code
    FROM cog c LEFT JOIN cog p ON p.COM = nullif(c.COMPARENT, '') AND p.TYPECOM = 'COM'
    WHERE c.TYPECOM IN ('COM', 'ARM', 'COMD', 'COMA')
    QUALIFY row_number() OVER (PARTITION BY c.COM ORDER BY c.TYPECOM != 'COM') = 1
"""
# Pandas and DuckDB sum fractional RP 2023 weights in different orders. The
# national-scale regression exercises 3e-6 of drift at 6.5e7 people. Allow that
# drift with headroom while keeping these unrounded sums accurate to 1e-5.
SUMMATION_DRIFT = 1e-5


def _half(places: int) -> float:
    """Half a unit in the last published decimal place, plus float headroom.

    Production rounds these values. The reference is unrounded, so a value
    exactly at a rounding boundary differs by half a unit plus binary error.
    """
    return 0.5 * 10**-places + 1e-9


def _metric(
    section: str,
    field: str,
    tolerance: float = 0,
    kind: CompareKind = "scalar",
) -> SectionMetric:
    return SectionMetric(
        section,
        f"$.{field}",
        f"""SELECT stats FROM area_section_stats WHERE section_id = '{section}'
            AND mode = getvariable('verify_mode') AND region = getvariable('verify_region')
            AND urban_rural = getvariable('verify_urban_rural')""",
        tolerance,
        kind,
    )


SECTION_METRICS = (
    _metric("a2_stop_density", "ranking", 1e-8, "list"),
    *(
        _metric("a3_walking_distance", field, 1e-7)
        for field in ("pct_covered", "sfca_score_norm")
    ),
    *(
        _metric("a3_walking_distance", field, SUMMATION_DRIFT)
        for field in ("pop_covered", "pop_total")
    ),
    _metric("a3_walking_distance", "n_sfca_iris"),
    *(
        _metric(
            "a3_walking_distance", f"reach.{kind}.t_{minutes}.{stat}", 1e-8 if stat == "mean" else 0
        )
        for kind in DESTINATIONS
        for minutes in (15, 30, 45)
        for stat in ("mean", "n_observed")
    ),
    _metric("a4_coverage_equity", "gini", _half(4)),
    _metric("a5_service_deserts", "pop_affected", SUMMATION_DRIFT),
    _metric("a5_service_deserts", "n_desert_lsoas"),
    *(
        _metric("a6_urban_rural_gap", field, 1e-8)
        for field in ("urban_value", "rural_value", "gap_pp")
    ),
    *(_metric("a7_investment_gap", field, 1e-7) for field in ("target", "mean_gap")),
    *(
        _metric("a7_investment_gap", field, SUMMATION_DRIFT)
        for field in ("gap_trips", "people_gap")
    ),
    _metric("a7_investment_gap", "n_below"),
    _metric("b1_frequency", "value", 1e-8),
    _metric("b1_frequency", '"by_région"', 1e-8, "list"),
    *(
        _metric(section, field, 1e-8 if field.startswith("pct") else 0)
        for section, stem in (
            ("b2_operating_hours", "evening_isolated"),
            ("b3_weekend_penalty", "sunday_deserts"),
        )
        for field in (f"pct_{stem}", f"n_{stem}", "n_observed")
    ),
    _metric("d7_deprivation_urban_rural", "n_with_fedi"),
    _metric("d7_deprivation_urban_rural", "coverage_by_cell.values", 1e-8, "matrix"),
    _metric("f1_gini", "gini", _half(4)),
    _metric("f1_gini", "palma", _half(3)),
    _metric("f1_gini", "concentration_index", _half(4)),
    _metric("f2_disparity_ratio", "ratio", _half(2)),
    _metric("f2_disparity_ratio", "by_decile", 1e-8, "list"),
    _metric("f5_rural_penalty", "penalty_pp", 1e-8),
    _metric("f6_equitable_regions", "ranking", 1e-8, "list"),
    _metric("j4_investment_priority", "ranking", SUMMATION_DRIFT, "list"),
)


def _input(root: Path, path: Path, evidence: SecondEvidence) -> Path:
    relative = str(path.relative_to(root))
    if not path.is_file():
        raise FileNotFoundError(f"missing {relative}")
    if relative not in evidence.inputs:
        evidence.inputs.append(relative)
    return path


def _pinned_polygon_input(root: Path, raw: Path, evidence: SecondEvidence) -> Path:
    polygons = _input(root, raw / IRIS_POLYGONS_FILE, evidence)
    _input(root, raw / IRIS_POLYGONS_RECEIPT, evidence)
    check_iris_polygons(raw)
    return polygons


def _xlsx(path: Path, sheet: str, header: int, columns: tuple[str, ...]) -> pd.DataFrame:
    """Read the named cells from an XLSX using shared, inline or numeric cell values."""
    rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    with ZipFile(path) as archive:
        try:
            workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
            entry = next(
                (s for s in workbook.findall(".//{*}sheet") if s.get("name") == sheet), None
            )
            if entry is None:
                raise ValueError(f"{path.name}: missing worksheet {sheet}")
            links = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            target = next(r.attrib["Target"] for r in links if r.get("Id") == entry.get(rel + "id"))
            member = posixpath.normpath(posixpath.join("xl", target)).lstrip("/")
            strings = []
            if "xl/sharedStrings.xml" in archive.namelist():
                shared = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
                strings = [
                    "".join(n.text or "" for n in item.iterfind(".//{*}t")) for item in shared
                ]
            by_name = {}
            records = []
            with archive.open(member) as source:
                for _, row in ElementTree.iterparse(source, events=("end",)):
                    if not row.tag.endswith("}row"):
                        continue
                    index = int(row.attrib["r"])
                    if index < header:
                        row.clear()
                        continue
                    values = {}
                    for cell in row.findall("{*}c"):
                        col = cell.attrib["r"].rstrip("0123456789")
                        value = cell.findtext("{*}v")
                        kind = cell.get("t")
                        if kind == "s" and value is not None:
                            value = strings[int(value)]
                        elif kind == "inlineStr":
                            value = "".join(n.text or "" for n in cell.iterfind(".//{*}t"))
                        values[col] = value
                    if index == header:
                        by_name = {value: col for col, value in values.items()}
                    else:
                        records.append([values.get(by_name.get(name, "")) for name in columns])
                    row.clear()
        except (KeyError, IndexError, StopIteration, ElementTree.ParseError) as exc:
            raise ValueError(f"{path.name}: invalid XLSX worksheet {sheet}") from exc
    if missing := set(columns) - by_name.keys():
        raise ValueError(f"{path.name}: missing columns {', '.join(sorted(missing))}")
    return pd.DataFrame(records, columns=list(columns))


def _population(db: duckdb.DuckDBPyConnection, path: Path) -> None:
    with TemporaryDirectory(prefix="verify-fr-rp-") as scratch:
        csv_path = path
        if path.suffix == ".zip":
            with ZipFile(path) as archive:
                member = next(
                    (name for name in archive.namelist() if Path(name).name == RP_MEMBER), None
                )
                if member is None:
                    raise ValueError(f"{path.name}: missing {RP_MEMBER}")
                csv_path = Path(scratch) / RP_MEMBER
                with archive.open(member) as source, csv_path.open("wb") as target:
                    shutil.copyfileobj(source, target)
        db.execute(
            """
            CREATE TEMP TABLE area_rp AS
            SELECT CASE WHEN GEO_OBJECT = 'IRIS' THEN lpad(upper(trim(GEO)), 9, '0')
                        ELSE lpad(upper(trim(GEO)), 5, '0') || '0000' END AS iris_code,
                   try_cast(replace(OBS_VALUE, ',', '.') AS DOUBLE) AS population
            FROM read_csv(?, delim=';', all_varchar=true)
            WHERE TIME_PERIOD = '2023' AND SEX = '_T' AND AGE = '_T' AND IMMI = '_T'
              AND NATIONALITY_TYPE = '_T' AND HAR = '_T' AND RP_MEASURE = 'POP'
              AND GEO_OBJECT IN ('IRIS', 'COM') AND GEO IS NOT NULL
        """,
            [str(csv_path)],
        )
    if not db.execute("SELECT count(*) FROM area_rp").fetchone()[0]:
        raise ValueError(f"{path.name}: no metropolitan RP 2023 total population rows found")


def _project(frame: pd.DataFrame) -> None:
    frame["x"], frame["y"] = PROJECT.transform(frame["lon"].to_numpy(), frame["lat"].to_numpy())


def _geography(
    db: duckdb.DuckDBPyConnection, root: Path, raw: Path, evidence: SecondEvidence
) -> None:
    polygons = _pinned_polygon_input(root, raw, evidence)
    plain = raw / RP_MEMBER
    rp = plain if plain.is_file() else raw / "fr1_population_2023_melodi.zip"
    _population(db, _input(root, rp, evidence))
    edi = _input(root, raw / "EDI2021_IRIS_FM.xlsx", evidence)
    density = _input(root, raw / "fr1_density_2025.xlsx", evidence)
    cog = _input(root, raw / "fr1_cog_2025.csv", evidence)
    origins = _input(root, root / "data/processed/france/iris_origins.parquet", evidence)
    db.register("area_edi_source", _xlsx(edi, "EDI2021_IRIS", 1, ("IRIS", "EDI2021")))
    db.register("area_density_source", _xlsx(density, "Maille communale", 5, ("CODGEO", "DENS7")))
    db.execute(
        "CREATE TEMP TABLE area_regions (region_code VARCHAR, region VARCHAR, label VARCHAR)"
    )
    db.executemany("INSERT INTO area_regions VALUES (?, ?, ?)", REGIONS)
    conversion = db.execute("SELECT current_setting('enable_geoparquet_conversion')").fetchone()[0]
    db.execute("SET enable_geoparquet_conversion = false")
    try:
        try:
            db.execute("LOAD spatial")
        except duckdb.IOException:
            # Use the same Lambert-93 planar area if the optional extension is absent.
            def planar_area(wkb: bytes) -> float:
                return float(shapely.area(shapely.make_valid(shapely.from_wkb(wkb))))

            db.create_function("area_wkb_m2", planar_area, ["BLOB"], "DOUBLE")
            area_expression = "area_wkb_m2(geometry)"
        else:
            area_expression = "ST_Area(ST_MakeValid(ST_GeomFromWKB(geometry)))"
        db.execute(
            f"""
            CREATE TEMP TABLE area_land AS
            SELECT lpad(upper(trim(code_iris::VARCHAR)), 9, '0') AS iris_code,
                   nullif({area_expression}, 0) / 1000000 AS area_km2
            FROM read_parquet(?)
        """,
            [str(polygons)],
        )
    finally:
        db.execute("SET enable_geoparquet_conversion = ?", [conversion])
    points = db.execute(
        """
        SELECT lpad(upper(trim(iris_code::VARCHAR)), 9, '0') AS iris_code,
               try_cast(lat AS DOUBLE) AS lat, try_cast(lon AS DOUBLE) AS lon
        FROM read_parquet(?)
        WHERE origin_rank = 0
    """,
        [str(origins)],
    ).df()
    if points["iris_code"].duplicated().any():
        raise ValueError(f"Duplicate primary IRIS origins in {origins.name}.")
    valid = points["lat"].between(41.30, 51.20) & points["lon"].between(-5.20, 9.70)
    points.loc[~valid, ["lat", "lon"]] = float("nan")
    _project(points)
    db.register("area_origin_source", points)
    db.execute(
        f"""
        CREATE TEMP TABLE area_geography AS
        WITH cog AS ({COMMUNES}), density AS (
            SELECT lpad(upper(trim(CODGEO::VARCHAR)), 5, '0') AS commune,
                   try_cast(DENS7 AS DOUBLE) AS level
            FROM area_density_source WHERE CODGEO IS NOT NULL
        ), edi AS (
            SELECT lpad(upper(trim(IRIS::VARCHAR)), 9, '0') AS iris_code,
                   try_cast(replace(EDI2021::VARCHAR, ',', '.') AS DOUBLE) AS score
            FROM area_edi_source WHERE IRIS IS NOT NULL
        ), base AS (
            SELECT l.iris_code, c.parent AS commune, r.region, r.label, l.area_km2,
                   CASE WHEN d.level BETWEEN 1 AND 4 THEN 'urban'
                        WHEN d.level BETWEEN 5 AND 7 THEN 'rural' END AS urban_rural,
                   CASE WHEN isfinite(p.population) AND p.population >= 0 THEN p.population
                        END AS population,
                   CASE WHEN isfinite(e.score) THEN e.score END AS fedi_score,
                   o.x, o.y
            FROM area_land l JOIN cog c ON c.COM = left(l.iris_code, 5)
            JOIN area_regions r USING (region_code)
            LEFT JOIN density d ON d.commune = c.parent
            LEFT JOIN area_rp p USING (iris_code)
            LEFT JOIN edi e USING (iris_code)
            LEFT JOIN area_origin_source o USING (iris_code)
        ), ranks AS (
            SELECT iris_code, rank() OVER (ORDER BY fedi_score DESC)
                   + (count(*) OVER (PARTITION BY fedi_score) - 1) / 2.0 AS midrank
            FROM base WHERE fedi_score IS NOT NULL
        ), cuts AS (
            SELECT count(*) AS n, list_distinct(quantile_cont(midrank,
                [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0])) AS edges
            FROM ranks
        )
        SELECT base.*, CASE WHEN n >= 10 AND len(edges) > 1 AND midrank IS NOT NULL THEN
            greatest(1, len(list_filter(edges, edge -> edge < midrank))) END AS decile
        FROM base LEFT JOIN ranks USING (iris_code) CROSS JOIN cuts
    """,
        [str(cog)],
    )
    (absent,) = db.sql("""
        SELECT count(*) FROM area_geography ANTI JOIN area_origin_source USING (iris_code)
    """).fetchone()
    if absent:
        raise ValueError(
            f"{absent} IRIS missing from {origins.name}. Refresh with reach --supply-only."
        )
    db.execute("ALTER TABLE area_geography ADD PRIMARY KEY (iris_code)")


def _archives(root: Path, raw: Path, evidence: SecondEvidence) -> list[Path]:
    for name in ("nap_gtfs_catalog.json", "nap_gtfs_manifest.json"):
        path = raw / name
        if path.is_file():
            _input(root, path, evidence)
    return sorted(
        p for p in (raw / "nap_gtfs").glob("*.zip") if p.stem not in {"84305", "84306", "81943"}
    )


def _current_catalogue(raw: Path) -> set[str]:
    catalogue = raw / "nap_gtfs_catalog.json"
    manifest = raw / "nap_gtfs_manifest.json"
    if catalogue.is_file():
        rows = json.loads(catalogue.read_text(encoding="utf-8"))
        return {str(row["resource_id"]) for row in rows if row.get("is_available") is not False}
    if manifest.is_file():
        receipts = json.loads(manifest.read_text(encoding="utf-8"))
        return {
            str(row.get("resource_id") or Path(row["path"]).stem)
            for row in receipts.get("feeds", [])
            if (row.get("resource_id") or row.get("path"))
            and row.get("status") != "orphan" and row.get("nap_is_available") is not False
        }
    return set()


def _overrides(path: Path, config: dict) -> dict[str, date]:
    result = {}
    for kind, value in config.get(path.name, {}).items():
        day = date.fromisoformat(value)
        if kind not in DAYS or (
            kind == "weekday"
            and day.weekday() > 4
            or kind == "saturday"
            and day.weekday() != 5
            or kind == "sunday"
            and day.weekday() != 6
        ):
            raise ValueError(f"{path.name}: invalid {kind} reference date {value}")
        result[kind] = day
    return result


type Points = tuple[tuple[float, float], ...]
type RouteLabels = tuple[tuple[str, float, str, str], ...]


@dataclass(frozen=True)
class _ArchiveIndex:
    timetable: tuple[tuple[str, int, int], ...]
    stops: Points
    routes: RouteLabels | None


def _members(archive: ZipFile) -> dict[str, str]:
    return {
        Path(name).name.lower(): name for name in archive.namelist()
        if not name.startswith("__MACOSX/")
    }


def _rows(archive: ZipFile, member: str) -> list[dict[str, str]]:
    with archive.open(member) as source, TextIOWrapper(source, encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def _archive_index(path: Path, used_routes: set[str]) -> _ArchiveIndex:
    with ZipFile(path) as archive:
        members = _members(archive)
        with archive.open(members["stop_times.txt"]) as source, TextIOWrapper(
            source, encoding="utf-8-sig",
        ) as stream:
            columns = set(next(csv.reader(stream), ()))
        if "trip_id" not in columns:
            raise ValueError("stop_times.txt is missing trip_id")
        group_fields = {
            "location_group_id", "start_pickup_drop_off_window", "end_pickup_drop_off_window",
        }
        group_tables = {"location_groups.txt", "location_group_stops.txt"}
        has_groups = group_fields <= columns and group_tables <= members.keys()
        if "stop_id" not in columns and not has_groups:
            raise ValueError("stop_times.txt requires fixed stop IDs or location group windows")
        stops = {}
        for row in _rows(archive, members["stops.txt"]):
            stop = row["stop_id"]
            if not stop.strip():
                continue
            point = row["stop_lat"], row["stop_lon"]
            if stops.setdefault(stop, point) != point:
                raise ValueError("conflicting duplicate stop_id in stops.txt")
        points = set()
        for latitude, longitude in stops.values():
            try:
                lat, lon = float(latitude), float(longitude)
            except (TypeError, ValueError):
                continue
            if 41.30 <= lat <= 51.20 and -5.20 <= lon <= 9.70:
                points.add((round(lat, 5), round(lon, 5)))
        if not points:
            raise ValueError("no usable metropolitan stops")
        tables = {
            "routes.txt", "trips.txt", "stops.txt", "stop_times.txt", "calendar.txt",
            "calendar_dates.txt", "frequencies.txt", "shapes.txt",
            "location_groups.txt", "location_group_stops.txt",
        }
        signature = tuple(
            (name, entry.CRC, entry.file_size)
            for name in sorted(tables & members.keys()) if (entry := archive.getinfo(members[name]))
        )
        agency = _rows(archive, members["agency.txt"]) if "agency.txt" in members else []
        routes = _rows(archive, members["routes.txt"])
        seen_routes = {}
        for row in routes:
            route = row["route_id"]
            if not route.strip() or not _public_route_type(row["route_type"]):
                continue
            identity = row["route_type"], row.get("route_short_name"), row.get("route_long_name")
            if seen_routes.setdefault(route, identity) != identity:
                raise ValueError("conflicting duplicate route_id in routes.txt")
        labels = _route_labels(agency, routes, used_routes)
        return _ArchiveIndex(signature, tuple(sorted(points)), labels)


def _public_route_type(value: str) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    extended = ((100, 299), (400, 499), (700, 799), (900, 999))
    return number.is_integer() and (
        number in {0, 1, 2, 3, 4, 5, 6, 7, 11, 12}
        or any(start <= number <= end for start, end in extended)
    )


def _route_labels(
    agencies: list[dict[str, str]], routes: list[dict[str, str]], used: set[str],
) -> RouteLabels | None:
    def normalize(value: str | None) -> str:
        return " ".join((value or "").casefold().split())

    names = {row.get("agency_id"): normalize(row.get("agency_name")) for row in agencies}
    if len(names) != len(agencies):
        return None
    labels = []
    for row in routes:
        if row["route_id"] not in used:
            continue
        agency = names.get(row.get("agency_id"))
        if len(agencies) == 1:
            agency = next(iter(names.values()))
        if not agency:
            return None
        short, long = normalize(row.get("route_short_name")), normalize(row.get("route_long_name"))
        if not short and not long:
            short = normalize(row["route_id"])
        labels.append((agency, float(row["route_type"]), short, long))
    return tuple(sorted(labels)) or None


def _shape_geometry(path: Path) -> frozenset[Points] | tuple[int, int] | None:
    with ZipFile(path) as archive:
        member = _members(archive).get("shapes.txt")
        if member is None:
            return None
        shapes = defaultdict(list)
        try:
            for row in _rows(archive, member):
                lat, lon = float(row["shape_pt_lat"]), float(row["shape_pt_lon"])
                point = round(lat, 5), round(lon, 5)
                shapes[row["shape_id"]].append((float(row["shape_pt_sequence"]), point))
        except (KeyError, TypeError, ValueError):
            info = archive.getinfo(member)
            return info.CRC, info.file_size
        return frozenset(
            tuple(point for _, point in sorted(shape, key=lambda row: row[0]))
            for shape in shapes.values()
        ) or None


def _extract_archive(
    db: duckdb.DuckDBPyConnection, path: Path, scratch: Path, *, calendar_only: bool,
) -> None:
    from aequitas.verify.second import CALENDAR_MEMBERS, CSV_COLUMNS, FRANCE_CSV_COLUMNS, _csv_view

    with ZipFile(path) as archive:
        members = _members(archive)
        for required in ("routes.txt", "trips.txt", "stops.txt", "stop_times.txt"):
            if required not in members:
                raise ValueError(f"missing {required}")
        for table in CALENDAR_MEMBERS if calendar_only else CSV_COLUMNS | FRANCE_CSV_COLUMNS:
            name = f"{table}.txt"
            if name in members:
                with archive.open(members[name]) as source, (scratch / name).open("wb") as target:
                    shutil.copyfileobj(source, target)
            if table == "trips":
                # Publishers can leave unescaped quotes in unused free-text fields.
                db.execute("""
                    CREATE OR REPLACE TEMP TABLE area_clean_trips AS
                    SELECT trip_id, min(route_id) AS route_id, min(service_id) AS service_id,
                           min(to_json(t)->>'shape_id') AS shape_id
                    FROM read_csv(
                        ?, all_varchar=true, header=true, delim=',', quote='"', escape='"',
                        strict_mode=false, nullstr=''
                    ) t
                    GROUP BY trip_id
                    HAVING nullif(trim(trip_id), '') IS NOT NULL
                       AND count(DISTINCT (route_id, service_id)) = 1
                """, [str(scratch / name)])
                db.execute(
                    "CREATE OR REPLACE TEMP VIEW raw_trips AS SELECT * FROM area_clean_trips"
                )
            else:
                alias = "exceptions" if table == "calendar_dates" else table
                _csv_view(db, scratch, table, f"feed_{alias}", france=True)
        # Carpool routes (carpool.py) get a NULL route_type, so route_modes drops them.
        carpool.register(db, archive)
        db.execute("CREATE OR REPLACE TEMP TABLE area_raw_routes AS SELECT * FROM feed_routes")
        db.execute(
            "CREATE OR REPLACE TEMP VIEW feed_routes AS "
            # A route_id listed twice keeps its first row in file order (as routes.sql
            # does), so the bus-trip join never picks a route_type by thread order.
            + carpool.without_carpool_sql(
                "SELECT * FROM area_raw_routes "
                "QUALIFY row_number() OVER (PARTITION BY route_id ORDER BY rowid) = 1"
            )
        )


def _repaired_calendar(db: duckdb.DuckDBPyConnection) -> None:
    """Independently keep unambiguous trips and the intersection of calendar rules."""
    from aequitas.verify.second import _calendar

    db.execute("""
        CREATE OR REPLACE TEMP TABLE area_clean_calendar AS
        SELECT service_id, max(start_date) AS start_date, min(end_date) AS end_date,
               min(monday) AS monday, min(tuesday) AS tuesday, min(wednesday) AS wednesday,
               min(thursday) AS thursday, min(friday) AS friday, min(saturday) AS saturday,
               min(sunday) AS sunday
        FROM feed_calendar
        WHERE regexp_full_match(start_date, '[0-9]{8}') AND regexp_full_match(end_date, '[0-9]{8}')
          AND start_date >= '18500101' AND end_date <= '22001231'
          AND try_strptime(start_date, '%Y%m%d') <= try_strptime(end_date, '%Y%m%d')
        GROUP BY service_id;
        CREATE OR REPLACE TEMP TABLE area_clean_exceptions AS
        SELECT service_id, "date", max(exception_type) AS exception_type FROM feed_exceptions
        WHERE exception_type IN ('1', '2') GROUP BY service_id, "date";
        CREATE OR REPLACE TEMP VIEW feed_calendar AS SELECT * FROM area_clean_calendar;
        CREATE OR REPLACE TEMP VIEW feed_exceptions AS SELECT * FROM area_clean_exceptions;
    """)
    _calendar(db, "france")


def _calendar_index(
    db: duckdb.DuckDBPyConnection, paths: list[Path], evidence: SecondEvidence,
) -> list[Path]:
    from aequitas.verify.second import _run

    db.execute("""
        CREATE TEMP TABLE area_feed_days (
            feed VARCHAR, mode VARCHAR, day DATE, kind VARCHAR, trips BIGINT, holiday BOOLEAN
        );
        CREATE TEMP TABLE area_overrides (feed VARCHAR, kind VARCHAR, day DATE);
        CREATE TEMP TABLE area_archive_candidates (feed VARCHAR, in_catalogue BOOLEAN);
        CREATE TEMP TABLE area_admitted (feed VARCHAR);
        CREATE OR REPLACE TEMP TABLE excluded_holidays (day DATE);
        CREATE OR REPLACE TEMP MACRO is_public_holiday(d) AS
            d IN (SELECT day FROM excluded_holidays);
        SET VARIABLE country = 'france';
        SET VARIABLE bus_only = true;
    """)
    config = json.loads(os.environ.get("AEQUITAS_GTFS_REFERENCE_DATES", "{}"))
    current = _current_catalogue(paths[0].parent.parent) if paths else set()
    indexed: dict[Path, _ArchiveIndex] = {}
    signatures = set()
    for path in sorted(paths, key=lambda p: (p.stem not in current, p.name)):
        try:
            overrides = _overrides(path, config)
            with TemporaryDirectory(prefix="verify-fr-area-") as scratch:
                _extract_archive(db, path, Path(scratch), calendar_only=True)
                _repaired_calendar(db)
                used = db.sql(f"""
                    SELECT DISTINCT t.route_id FROM feed_trips t JOIN (
                        SELECT route_id, mode AS route_type FROM route_modes
                    ) r USING (route_id) WHERE {ALL_TYPES}
                """).fetchall()
                archive = _archive_index(path, {route for (route,) in used})
                if archive.timetable in signatures:
                    continue
                db.execute(
                    """
                    INSERT INTO area_feed_days
                    SELECT ?, 'all', *, is_public_holiday(day) FROM days_with_service
                """,
                    [path.name],
                )
                db.execute(f"""
                    CREATE OR REPLACE TEMP VIEW feed_trips AS
                    SELECT DISTINCT ON (trip_id) trip_id, t.route_id, service_id
                    FROM raw_trips t JOIN (
                        SELECT route_id, mode AS route_type FROM route_modes
                    ) r USING (route_id) WHERE {BUS_TYPES}
                """)
                _run(db, "calendar")
                db.execute(
                    """
                    INSERT INTO area_feed_days
                    SELECT ?, 'bus', *, is_public_holiday(day) FROM days_with_service
                """,
                    [path.name],
                )
                for kind, day in overrides.items():
                    db.execute(
                        "INSERT INTO area_overrides VALUES (?, ?, ?)", [path.name, kind, day]
                    )
                db.execute(
                    "INSERT INTO area_archive_candidates VALUES (?, ?)",
                    [path.name, path.stem in current],
                )
            indexed[path] = archive
            signatures.add(archive.timetable)
        except (
            BadZipFile, duckdb.Error, OSError, TypeError, ValueError, KeyError, csv.Error,
        ) as err:
            db.execute("DELETE FROM area_feed_days WHERE feed = ?", [path.name])
            message = str(err).splitlines()[0]
            evidence.notes.append(f"A-AREA {path.name} (calendar): {message}")
    db.execute("""
        CREATE TEMP TABLE area_weekday AS
        WITH eligible AS (
            SELECT d.day, d.trips, in_catalogue FROM area_feed_days d
            JOIN area_archive_candidates USING (feed)
            WHERE mode = 'all' AND kind = 'weekday' AND NOT holiday AND NOT EXISTS (
                SELECT 1 FROM area_overrides o
                WHERE d.feed = o.feed AND o.kind = 'weekday' AND d.day != o.day
            )
        )
        SELECT day FROM eligible WHERE in_catalogue OR NOT EXISTS (
            SELECT 1 FROM eligible WHERE in_catalogue
        ) GROUP BY day ORDER BY count(*) DESC, sum(trips) DESC, day LIMIT 1;
    """)
    active = {name for (name,) in db.sql("""
        SELECT feed FROM area_feed_days d JOIN area_weekday USING (day) WHERE mode = 'all'
          AND NOT EXISTS (SELECT 1 FROM area_overrides o
                          WHERE d.feed = o.feed AND o.kind = 'weekday' AND d.day != o.day)
    """).fetchall()}
    readable = []
    owners = defaultdict(list)
    for path, archive in indexed.items():
        if path.name not in active:
            continue
        if archive.routes is not None:
            matches = owners[archive.routes, archive.stops]
            if path.stem not in current and matches:
                geometry = _shape_geometry(path)
                if any(geometry == _shape_geometry(p) for p in matches):
                    continue
            matches.append(path)
        db.execute("INSERT INTO area_admitted VALUES (?)", [path.name])
        readable.append(path)
    db.execute("""
        CREATE TEMP TABLE area_national_days AS
        SELECT mode, kind, first(day ORDER BY n_feeds DESC, trips DESC, day) AS day
        FROM (
            SELECT mode, kind, day, count(*) AS n_feeds, sum(trips) AS trips
            FROM area_feed_days d SEMI JOIN area_admitted USING (feed)
            WHERE kind IN ('saturday', 'sunday') AND NOT holiday GROUP BY mode, kind, day
        ) GROUP BY mode, kind
        UNION ALL
        SELECT mode, 'weekday', day FROM area_weekday CROSS JOIN (VALUES ('all'), ('bus')) m(mode);
        CREATE TEMP TABLE area_feed_dates AS
        WITH best AS (
            SELECT feed, mode, kind, first(day ORDER BY trips DESC, day) AS day
            FROM area_feed_days WHERE kind IS NOT NULL AND NOT holiday GROUP BY feed, mode, kind
        )
        SELECT f.feed, m.mode, k.kind, n.day AS national_day,
               CASE WHEN k.kind = 'weekday' THEN n.day
                    WHEN shared.day IS NOT NULL AND NOT shared.holiday THEN shared.day
                    WHEN o.day IS NOT NULL THEN exact.day
                    ELSE b.day END AS day
        FROM area_admitted f CROSS JOIN (VALUES ('all'), ('bus')) m(mode)
        CROSS JOIN (VALUES ('weekday'), ('saturday'), ('sunday')) k(kind)
        LEFT JOIN area_overrides o ON o.feed = f.feed AND o.kind = k.kind
        LEFT JOIN area_feed_days exact
          ON exact.feed = f.feed AND exact.mode = m.mode AND exact.day = o.day
        LEFT JOIN area_national_days n ON n.mode = m.mode AND n.kind = k.kind
        LEFT JOIN area_feed_days shared
          ON shared.feed = f.feed AND shared.mode = m.mode AND shared.day = n.day
        LEFT JOIN best b ON b.feed = f.feed AND b.mode = m.mode AND b.kind = k.kind;
    """)
    for mode, kind, day in db.execute(
        "SELECT * FROM area_national_days ORDER BY mode, kind"
    ).fetchall():
        evidence.notes.append(f"A-AREA {mode} national {kind}: {day.isoformat()}")
    return readable


def _feed_calls(db: duckdb.DuckDBPyConnection, path: Path, scratch: Path) -> None:
    from aequitas.verify.second import _feed_csv

    _extract_archive(db, path, scratch, calendar_only=False)
    _repaired_calendar(db)
    db.execute("SET VARIABLE area_feed = ?", [path.name])
    for member, key, columns in (
        ("stops", "stop_id", ("stop_name",)),
        ("routes", "route_id", ("route_short_name", "route_long_name", "route_desc", "agency_id")),
    ):
        relation = _feed_csv(db, scratch / f"{member}.txt", france=True)
        projection = ", ".join(
            name if name in relation.columns else f"NULL::VARCHAR AS {name}"
            for name in (key, *columns)
        )
        db.execute(
            f"CREATE OR REPLACE TEMP VIEW area_feed_{member}_labels AS "
            + relation.project(projection).sql_query()
        )
    db.execute(f"""
        CREATE OR REPLACE TEMP TABLE area_trip_modes AS
        WITH routes AS (
            SELECT route_id, min(mode) AS route_type FROM route_modes GROUP BY route_id
        )
        SELECT 'all' AS mode, t.*, r.route_type FROM feed_trips t JOIN routes r USING (route_id)
        WHERE {ALL_TYPES}
        UNION ALL
        SELECT 'bus' AS mode, t.*, r.route_type FROM feed_trips t JOIN routes r USING (route_id)
        WHERE {BUS_TYPES};

        CREATE OR REPLACE TEMP TABLE area_trip_dates AS
        WITH dates AS (SELECT * FROM area_feed_dates WHERE feed = getvariable('area_feed')),
        active AS (
            SELECT d.mode, d.kind, c.service_id FROM dates d JOIN regular_service c
              ON d.day BETWEEN c.starts AND c.ends AND c.flags[dayofweek(d.day) + 1] = '1'
            ANTI JOIN exceptions e ON e.service_date = d.day AND e.service_id = c.service_id
            UNION
            SELECT d.mode, d.kind, e.service_id FROM dates d JOIN exceptions e
              ON e.service_date = d.day AND e.kind = 1
        )
        SELECT t.mode, t.trip_id,
               bool_or(a.kind = 'weekday') AS weekday,
               bool_or(a.kind = 'saturday') AS saturday,
               bool_or(a.kind = 'sunday') AS sunday
        FROM area_trip_modes t JOIN active a USING (mode, service_id) GROUP BY t.mode, t.trip_id;

        CREATE OR REPLACE TEMP TABLE area_stop_rows AS
        WITH classified AS (
            SELECT *, rowid AS file_row,
                   start_pickup_drop_off_window IS NOT NULL
                       OR end_pickup_drop_off_window IS NOT NULL AS has_window,
                   gtfs_seconds(end_pickup_drop_off_window)
                       > gtfs_seconds(start_pickup_drop_off_window)
                       AND coalesce(pickup_type, '') != '1' AND location_id IS NULL AS flex_pickup
            FROM feed_stop_times
        ), sequenced AS (
            SELECT trip_id, stop_id, has_window,
                   coalesce(pickup_type, '0') = '0' AND NOT has_window AS boardable,
                   gtfs_seconds(coalesce(arrival_time, departure_time)) AS arrival,
                   gtfs_seconds(coalesce(departure_time, arrival_time)) AS departure,
                   try_cast(shape_dist_traveled AS DOUBLE) AS shape_distance,
                   CASE WHEN NOT has_window AND stop_id IS NOT NULL
                        THEN gtfs_seconds(departure_time) END AS seconds,
                   CASE WHEN NOT has_window
                        THEN gtfs_clock_minute(coalesce(departure_time, arrival_time))
                   END AS fp_minute,
                   nullif(try_cast(stop_sequence AS DOUBLE), 'NaN'::DOUBLE) AS sequence,
                   file_row AS row_id,  -- file order: ties never depend on threads
                   flex_pickup AND location_group_id IS NULL AS fixed_flex_pickup,
                   CASE WHEN flex_pickup AND stop_id IS NULL
                        THEN location_group_id END AS boarding_group
            FROM classified
        )
        SELECT * FROM sequenced JOIN (SELECT DISTINCT trip_id FROM area_trip_modes) USING (trip_id);

        CREATE OR REPLACE TEMP TABLE area_trip_meta AS
        WITH endpoints AS (
            SELECT r.trip_id,
                   gtfs_endpoint_cell(first(s.lat ORDER BY r.sequence NULLS LAST, r.row_id)) AS a,
                   gtfs_endpoint_cell(first(s.lon ORDER BY r.sequence NULLS LAST, r.row_id)) AS b,
                   gtfs_endpoint_cell(last(s.lat ORDER BY r.sequence NULLS LAST, r.row_id)) AS c,
                   gtfs_endpoint_cell(last(s.lon ORDER BY r.sequence NULLS LAST, r.row_id)) AS d,
                   first(r.fp_minute ORDER BY r.sequence NULLS LAST, r.row_id) AS start_minute,
                   last(r.fp_minute ORDER BY r.sequence NULLS LAST, r.row_id) AS end_minute,
                   count(*) AS n_stops
            FROM area_stop_rows r LEFT JOIN feed_stops s ON r.stop_id = s.stop_id
                AND s.lat BETWEEN 35 AND 72 AND s.lon BETWEEN -25 AND 45
            WHERE isfinite(r.sequence) OR getvariable('fr_stop_sequence_missing')
            GROUP BY r.trip_id
        )
        SELECT t.mode, t.trip_id,
               CASE WHEN (a != c OR b != d) AND start_minute IS NOT NULL
                              AND a IS NOT NULL AND b IS NOT NULL
                              AND c IS NOT NULL AND d IS NOT NULL THEN
                   concat_ws('|', route_type, a, b, c, d, start_minute,
                             coalesce(end_minute, -1), n_stops) END AS signature,
               ({BUS_TYPES}) AS is_bus
        FROM area_trip_modes t JOIN endpoints USING (trip_id);

        INSERT INTO area_active_trips
        SELECT getvariable('area_feed'), mode, trip_id, signature, weekday, sunday, is_bus, saturday
        FROM area_trip_meta JOIN area_trip_dates USING (mode, trip_id);

        -- Place untimed fixed stops only inside their trip's timed intervals.
        -- Positions are computed before filtering out any stop-time rows.
        CREATE OR REPLACE TEMP TABLE area_placed_calls AS
        WITH ordered AS (
            SELECT *, row_number() OVER (
                PARTITION BY trip_id ORDER BY sequence NULLS LAST, row_id
            ) AS position
            FROM area_stop_rows
        ), bounds AS (
            SELECT *,
                   last_value((CASE WHEN seconds IS NOT NULL THEN position END)
                              IGNORE NULLS) OVER preceding_calls AS prior_position,
                   last_value(seconds IGNORE NULLS) OVER preceding_calls AS prior_seconds,
                   first_value((CASE WHEN seconds IS NOT NULL THEN position END)
                               IGNORE NULLS) OVER following_calls AS next_position,
                   first_value(seconds IGNORE NULLS) OVER following_calls AS next_seconds,
                   first_value(seconds IGNORE NULLS) OVER whole_trip AS origin
            FROM ordered
            WINDOW trip_order AS (PARTITION BY trip_id ORDER BY position),
                   preceding_calls AS (trip_order ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW),
                   following_calls AS (trip_order ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING),
                   whole_trip AS (
                       trip_order ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
                   )
        ), placed AS (
            SELECT trip_id, stop_id, origin,
                   CASE WHEN seconds IS NOT NULL THEN seconds
                        WHEN position < next_position THEN
                            prior_seconds + (next_seconds - prior_seconds)
                                * (position - prior_position) / (next_position - prior_position)
                   END AS seconds
            FROM bounds WHERE NOT has_window
        )
        SELECT * FROM placed WHERE seconds IS NOT NULL AND stop_id IS NOT NULL;

        CREATE OR REPLACE TEMP TABLE area_call_minutes AS
        WITH active AS (
            SELECT c.* FROM area_placed_calls c SEMI JOIN area_trip_dates USING (trip_id)
        )
        SELECT trip_id, stop_id, floor(seconds / 60)::BIGINT AS minute
        FROM active ANTI JOIN frequency_weights USING (trip_id)
        UNION ALL
        SELECT trip_id, stop_id, floor((seconds - origin + departure) / 60)::BIGINT AS minute
        FROM active JOIN frequency_windows USING (trip_id),
             unnest(range(starts, ends, headway)) times(departure);

        CREATE OR REPLACE TEMP TABLE area_feed_stop_info AS
        SELECT DISTINCT ON (s.stop_id) s.stop_id, s.lat, s.lon,
               -- Spec: trim Unicode whitespace at the ends only (trim() keeps no-break space).
               regexp_replace(n.stop_name,
                    '^[\\s\\p{{Z}}\\v\\x{{85}}\\x{{1C}}-\\x{{1F}}]+|[\\s\\p{{Z}}\\v\\x{{85}}\\x{{1C}}-\\x{{1F}}]+$',
                    '', 'g') AS name
        FROM feed_stops s LEFT JOIN area_feed_stops_labels n USING (stop_id)
        WHERE s.lat BETWEEN 41.30 AND 51.20 AND s.lon BETWEEN -5.20 AND 9.70
        ORDER BY s.stop_id, s.rowid;
    """)
    db.execute("""
        -- Keep coverage at trip grain so duplicate trips can be removed before
        -- a stop is eligible. Flex pickups add coverage without departures.
        CREATE OR REPLACE TEMP TABLE area_current_calls AS
        WITH scheduled AS (
            SELECT trip_id, stop_id, count(*) AS calls,
                   count(*) FILTER (WHERE minute >= 1140) AS late
            FROM area_call_minutes GROUP BY trip_id, stop_id
        ), flex AS (
            SELECT trip_id, stop_id FROM area_stop_rows WHERE fixed_flex_pickup
            UNION
            SELECT t.trip_id, m.stop_id FROM area_stop_rows t
            JOIN feed_location_group_stops m ON t.boarding_group = m.location_group_id
            SEMI JOIN feed_location_groups g USING (location_group_id)
        ), service AS (
            SELECT d.mode, d.trip_id, s.stop_id, d.weekday AS weekday_covered,
                   CASE WHEN d.weekday THEN s.calls ELSE 0 END AS weekday,
                   CASE WHEN d.weekday THEN s.late ELSE 0 END AS evening,
                   CASE WHEN d.sunday THEN s.calls ELSE 0 END AS sunday,
                   CASE WHEN d.saturday THEN s.calls ELSE 0 END AS saturday
            FROM scheduled s JOIN area_trip_dates d USING (trip_id)
            UNION ALL
            SELECT d.mode, d.trip_id, f.stop_id, true, 0, 0, 0, 0
            FROM flex f JOIN area_trip_dates d USING (trip_id) WHERE d.weekday
        )
        SELECT s.* FROM service s SEMI JOIN area_feed_stop_info i USING (stop_id);

        INSERT INTO area_calls SELECT getvariable('area_feed'), * FROM area_current_calls;
    """)
    stops = db.sql("""
        SELECT i.* FROM area_feed_stop_info i SEMI JOIN area_current_calls USING (stop_id)
    """).df()
    _project(stops)
    db.execute("INSERT INTO area_feed_stops SELECT ?, * FROM stops", [path.name])
    from aequitas.verify.france.a7 import retain_feed

    retain_feed(db, path, scratch)
    # FR-3 uses only feeds active on the shared all-mode weekday. Compare event
    # multiplicities across feeds at the route, stop-coordinate and minute grain.
    db.execute("""
        INSERT INTO area_supply_events
        SELECT s.lat, s.lon, concat(m.route_type, '/', lower(trim(coalesce(
                   nullif(r.route_short_name, ''), nullif(r.route_long_name, ''), m.route_id
               )))) AS line,
               c.minute, count(*) AS departures
        FROM area_call_minutes c JOIN area_trip_modes m USING (trip_id)
        JOIN area_trip_dates d USING (mode, trip_id)
        JOIN area_feed_stop_info s USING (stop_id)
        LEFT JOIN area_feed_routes_labels r USING (route_id)
        WHERE m.mode = 'all' AND d.weekday AND c.minute IS NOT NULL AND EXISTS (
            SELECT 1 FROM area_feed_dates WHERE feed = getvariable('area_feed')
                AND mode = 'all' AND kind = 'weekday' AND day = national_day
        ) GROUP BY ALL
    """)


def _gtfs(db: duckdb.DuckDBPyConnection, root: Path, raw: Path, evidence: SecondEvidence) -> None:
    from aequitas.verify.france.a7 import finish_retention, initialize

    initialize(db)
    db.execute("""
        CREATE TEMP TABLE area_feed_stops (
            feed VARCHAR, stop_id VARCHAR, lat DOUBLE, lon DOUBLE, name VARCHAR, x DOUBLE, y DOUBLE
        );
        CREATE TEMP TABLE area_calls (
            feed VARCHAR, mode VARCHAR, trip_id VARCHAR, stop_id VARCHAR,
            weekday_covered BOOLEAN, weekday BIGINT, evening BIGINT, sunday BIGINT,
            saturday BIGINT
        );
        CREATE TEMP TABLE area_active_trips (
            feed VARCHAR, mode VARCHAR, trip_id VARCHAR, signature VARCHAR,
            weekday BOOLEAN, sunday BOOLEAN, is_bus BOOLEAN, saturday BOOLEAN
        );
        CREATE TEMP TABLE area_supply_events (
            lat DOUBLE, lon DOUBLE, line VARCHAR, minute BIGINT, departures BIGINT
        );
        CREATE TEMP TABLE area_readable_feeds (feed VARCHAR);
    """)
    paths = _calendar_index(db, _archives(root, raw, evidence), evidence)
    for path in paths:
        try:
            db.execute("BEGIN")
            try:
                with TemporaryDirectory(prefix="verify-fr-area-") as scratch:
                    _feed_calls(db, path, Path(scratch))
                db.execute("INSERT INTO area_readable_feeds VALUES (?)", [path.name])
            except (duckdb.Error, OSError, ValueError, BadZipFile):
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
            _input(root, path, evidence)
        except (duckdb.Error, OSError, ValueError, BadZipFile) as exc:
            evidence.notes.append(f"A-AREA {path.name} (stop times): {str(exc).splitlines()[0]}")
    if not paths:
        evidence.notes.append("A-AREA has no readable raw NAP calendars or stop-time archives.")
    for mode, feed, kind, day in db.execute("""
        SELECT mode, feed, kind, day FROM area_feed_dates
        SEMI JOIN area_readable_feeds USING (feed) ORDER BY mode, feed, kind
    """).fetchall():
        evidence.reference_dates.setdefault(f"area/{mode}/{feed}", dict.fromkeys(DAYS))[kind] = (
            day.isoformat() if day else None
        )
    supply = db.sql("""
        SELECT lat, lon, sum(departures)::DOUBLE AS departures FROM (
            SELECT lat, lon, line, minute, max(departures) AS departures
            FROM area_supply_events GROUP BY ALL
        ) GROUP BY lat, lon
    """).df()
    _project(supply)
    db.register("area_sfca_supply", supply)
    db.execute("DROP TABLE area_supply_events")
    finish_retention(db)
    db.execute(Path(__file__).with_name("area_stops.sql").read_text(encoding="utf-8"))


def _reach_fingerprint(db: duckdb.DuckDBPyConnection, path: Path) -> str | None:
    """Read the routing input fingerprint stored in the Parquet file metadata."""
    row = db.execute(
        "SELECT decode(value) FROM parquet_kv_metadata(?) WHERE decode(key) = 'PANDAS_ATTRS'",
        [str(path)],
    ).fetchone()
    return json.loads(row[0]).get("input_fingerprint") if row else None


def _reach(
    db: duckdb.DuckDBPyConnection, root: Path, processed: Path, evidence: SecondEvidence
) -> None:
    """Load the 13 regional reach files of one routing snapshot, or none of them."""
    paths = [processed / "reach" / region / "reach_france.parquet" for _, region, _ in REGIONS]
    db.execute(
        "CREATE TEMP TABLE area_reach (iris_code VARCHAR, dest_type VARCHAR, "
        "t_15 DOUBLE, t_30 DOUBLE, t_45 DOUBLE, PRIMARY KEY (iris_code, dest_type))"
    )
    if missing := [path.parent.name for path in paths if not path.is_file()]:
        evidence.notes.append(
            f"A-AREA reach unavailable: missing regional files for {', '.join(missing)}"
        )
        return
    try:
        fingerprints = {_reach_fingerprint(db, path) for path in paths}
        reach = db.read_parquet([str(path) for path in paths])
        dates = {day for (day,) in reach.project("reference_date").distinct().fetchall()}
        for name, values in (("input_fingerprint", fingerprints), ("reference_date", dates)):
            if len(values) != 1 or None in values:
                evidence.notes.append(
                    f"A-AREA reach unavailable: regional files do not share one {name}"
                )
                return
        iris = "iris_code" if "iris_code" in reach.columns else "lsoa"
        if "reason" in reach.columns:
            reach = reach.filter("reason IS NULL")
        reach.project(
            f"{iris} AS iris_code, dest_type, "
            + ", ".join(
                f"CASE WHEN isfinite({col}) AND {col} >= 0 THEN {col} END AS {col}"
                for col in ("t_15", "t_30", "t_45")
            )
        ).insert_into("area_reach")
    except (duckdb.Error, ValueError) as exc:
        evidence.notes.append(f"A-AREA reach unavailable: {str(exc).splitlines()[0]}")
    else:
        for path in paths:
            _input(root, path, evidence)


def prepare(db: duckdb.DuckDBPyConnection, root: Path, evidence: SecondEvidence) -> None:
    """Materialize the independent comparison JSON for every France scope."""
    raw = root / "data/raw/france"
    _geography(db, root, raw, evidence)
    if not db.sql("""
        SELECT count(*) FROM duckdb_tables() WHERE temporary AND table_name = 'area_stops'
    """).fetchone()[0]:
        _gtfs(db, root, raw, evidence)
    _reach(db, root, root / "data/processed/france", evidence)
    scopes = pd.DataFrame(
        [(s.mode, s.region, s.urban_rural) for s in FRANCE_SCOPES],
        columns=["mode", "region", "urban_rural"],
    )
    db.register("area_scopes", scopes)
    db.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
