"""Generate deterministic hand-audit templates and read signed calculations."""

import csv
import json
import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from hashlib import file_digest
from io import TextIOWrapper
from itertools import islice
from math import isclose
from pathlib import Path
from statistics import median
from typing import Literal, TextIO
from zipfile import BadZipFile, ZipFile

import duckdb
import yaml
from pydantic import BaseModel, Field, PositiveInt, PrivateAttr

from aequitas.verify.compare import Check, close, number
from aequitas.verify.france.commune_rates import FIELDS as ML_RATE_FIELDS
from aequitas.verify.france.commune_rates import CommuneRates
from aequitas.verify.france.ml import FIELDS as ML_MODEL_FIELDS
from aequitas.verify.france.ml import ml_checks
from aequitas.verify.registry import METRICS

INPUTS = (
    "area_id",
    "country_region",
    "population",
    "deprivation",
    "deprivation_rank",
    "decile",
    "stop_count",
    "nearest_stop_m",
    "covered",
    "weekday",
    "evening",
    "evening_served",
    "quality",
)
SAMPLE_TOLERANCES = {
    "population_within_400m": 0.01,
    "weekday_trips": 0,
    "evening_trips": 0,
    "weekday_trips_per_person": 1e-8,
    "stops_per_1000": 1e-8,
    "area_score": 0.05,
    "regional_score": 0.05,
}
FENCE = re.compile(r"^\x60\x60\x60yaml\s*\n(.*?)^\x60\x60\x60\s*$", re.MULTILINE | re.DOTALL)


# Legacy citations also include prose about joins and aggregate ranges. Verify the
# explicit locators in that prose without treating the prose itself as a row key.
_TABLE_MEMBER = re.compile(r"(calendar\.txt/calendar_dates\.txt|[\w.-]+\.(?:csv|txt))\b", re.I)
_ROW_LOCATOR = re.compile(r"^rows?\b(?!\s*=)", re.IGNORECASE)
_ROW_NUMBERS = re.compile(r"(\d+)(?:\s*[-–]\s*(\d+))?")
_ROW_VALUE = re.compile(
    r"""(?:^|,\s*)([\w°]+(?: [\w°]+)*?)\s*=\s*("[^"]*"|'[^']*'|[^\s,;)="'\]]+)"""
)
_ROW_LIST = re.compile(
    r"(?:^|,\s*)([\w°]+(?: [\w°]+)*?) in "
    r"(?:route templates, including )?"
    r"(\[[^\]]*\]|\([^)]*\)|[\w.:#-]+(?:, [\w.:#-]+)*$)"
)
_ROW_PREDICATE = re.compile(r"^[\w° ]+\s*(?:=|\bin\b)")
_GTFS_AGGREGATE_LOCATOR = re.compile(
    r"(?:matching service_id(?:, \d{4}-\d{2}-\d{2} \(\w+\)| on \d{4}-\d{2}-\d{2})"
    r"|each matching trip_id, first/last stop_sequence and fixed-call count"
    r"|DISTINCT stop_id for the matching active trip IDs"
    r"|route stop IDs and WGS84 coordinates|stop_id in matching calls"
    r"|stop IDs,|trip/route/service IDs, calendar and exception rows, "
    r"and frequencies windows when present"
    r"|on \d{4}-\d{2}-\d{2} \((?:co-serving \w+|feeds: \d+\.zip(?:, \d+\.zip)*)\))"
)
_GTFS_STOP_DISTANCE_NOTE = re.compile(r" \([^()=]+ at [\d,.]+ m > [\d,.]+ m from \w+\)$")
_FILOSOFI_ORIGIN_LOCATOR = re.compile(
    r"\+ fr1_iris_polygons_2154\.parquet \(code_iris=\w+\) -> origin \(-?[\d.]+, -?[\d.]+\)"
)


def _archive_members(archive: ZipFile) -> dict[str, str]:
    return {
        Path(info.filename).name.casefold(): info.filename
        for info in archive.infolist() if not info.is_dir()
    }


@contextmanager
def _text_rows(
    path: Path, member: str | None, *, encoding: str = "utf-8-sig",
) -> Iterator[Iterator[list[str]]]:
    if member is None:
        with path.open(encoding=encoding, newline="") as stream:
            yield _delimited_rows(stream)
    else:
        with ZipFile(path) as archive:
            files = _archive_members(archive)
            if member.casefold() not in files:
                raise ValueError(f"cited member {member!r} is missing from {path.name}")
            with archive.open(files[member.casefold()]) as raw, TextIOWrapper(
                raw, encoding=encoding, newline="",
            ) as stream:
                yield _delimited_rows(stream)


def _delimited_rows(stream: TextIO) -> Iterator[list[str]]:
    header = stream.readline()
    try:
        dialect = csv.Sniffer().sniff(header, delimiters=",;\t")
    except csv.Error:
        dialect = "excel"
    yield from csv.reader([header], dialect)
    yield from csv.reader(stream, dialect)


def _column_rows(
    rows: Iterator[Sequence[object]], columns: set[str], *, header_rows: int = 1,
) -> Iterator[dict[str, str]]:
    for row in islice(rows, header_rows):
        if columns <= set(row):
            indices = {column: row.index(column) for column in columns}
            break
    else:
        raise ValueError(f"cited columns {sorted(columns)} are missing")
    for row in rows:
        yield {
            column: str(row[index]).strip()
            for column, index in indices.items() if index < len(row)
        }


def _match_cited_rows(
    rows: Iterable[dict], equal: dict[str, str], listed: dict[str, set[str]],
) -> bool:
    remaining = {column: values.copy() for column, values in listed.items()}
    for row in rows:
        if not all(str(row.get(column, "")).strip() == value for column, value in equal.items()):
            continue
        for column, values in remaining.items():
            values.discard(str(row.get(column, "")).strip())
        if not any(remaining.values()):
            return True
    return False


def _verify_locator(
    path: Path, member: str | None, equal: dict[str, str], listed: dict[str, set[str]],
) -> bool:
    columns = equal.keys() | listed.keys()
    match = _match_cited_rows
    if path.suffix == ".json":
        records = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(records, dict):
            records = records[member] if member else [records]
        return match(records, equal, listed)
    if path.suffix == ".parquet":
        import pyarrow.parquet as pq

        parquet = pq.ParquetFile(path)
        if missing := columns - set(parquet.schema_arrow.names):
            raise ValueError(f"cited columns {sorted(missing)} are missing")
        batches = parquet.iter_batches(columns=sorted(columns))
        return match((row for batch in batches for row in batch.to_pylist()), equal, listed)
    if path.suffix == ".xlsx":
        from openpyxl import load_workbook

        book = load_workbook(path, read_only=True, data_only=True)
        try:
            return match(_column_rows(book[member].values, columns, header_rows=64), equal, listed)
        finally:
            book.close()
    if path.suffix == ".ods":
        from aequitas.france.network import read_ods_sheet

        rows = read_ods_sheet(path, member, {column: column for column in columns})
        if "N° INSEE" in columns:
            # Cerema displays some official five-character commune IDs without the leading zero.
            rows["N° INSEE"] = rows["N° INSEE"].str.zfill(5)
        return match(rows.to_dict("records"), equal, listed)
    for encoding in ("utf-8-sig", "latin-1"):
        try:
            with _text_rows(path, member, encoding=encoding) as rows:
                return match(_column_rows(rows, columns), equal, listed)
        except UnicodeDecodeError:
            continue
    return False


def _cited_row_limit(locator: str, name: str) -> int | None:
    locator = locator.strip().removeprefix(":").strip()
    if not (prefix := _ROW_LOCATOR.match(locator)):
        return None
    last_row = 0
    for item in locator[prefix.end():].split(","):
        if not (numbers := _ROW_NUMBERS.fullmatch(item.strip())):
            raise ValueError(f"invalid cited row locator {locator!r} in {name}")
        first, last = int(numbers[1]), int(numbers[2] or numbers[1])
        if first < 2 or last < first:
            raise ValueError(f"invalid cited row range {first}–{last} in {name}")
        last_row = max(last_row, last)
    return last_row


def _verify_row_number(path: Path, member: str | None, last: int) -> None:
    with _text_rows(path, member) as rows:
        if next(islice(rows, last - 1, last), None) is None:
            raise ValueError(f"cited row {last} missing from {member or path.name}")


def _verify_row_key(path: Path, key: str) -> None:
    suffix = path.suffix.lower()
    if suffix == ".zip":
        sections = []
        row_limits: dict[str, int] = {}
        members = list(_TABLE_MEMBER.finditer(key))
        with ZipFile(path) as archive:
            files = _archive_members(archive)
        previous_member = None
        for index, member in enumerate(members):
            end = members[index + 1].start() if index + 1 < len(members) else len(key)
            tail = key[member.end():end].lstrip()
            # Legacy GTFS citations use calendar.txt/calendar_dates.txt for either calendar.
            name = next((item for item in member[1].split("/") if item.casefold() in files), None)
            if name is None:
                raise ValueError(f"cited member {member[1]!r} is missing from {path.name}")
            if index + 1 < len(members):
                tail = tail.rstrip()
                tail = "" if tail in {"and", "/"} else tail.removesuffix(" and")
            locator, *notes = tail.split(";")
            fields = locator.removeprefix(":").strip()
            for clause in (locator, *notes):
                if last := _cited_row_limit(clause, name):
                    row_limits[name] = max(last, row_limits.get(name, 0))
            if locator.strip() and not _ROW_LOCATOR.match(fields):
                sections.append((name, fields))
                # A plural locator can explicitly name two tables with the same key.
                if index and key[members[index - 1].end():member.start()].strip() == "and":
                    sections.append((previous_member, fields))
            previous_member = name
        for member, last in row_limits.items():
            _verify_row_number(path, member, last)
    elif suffix in {".xlsx", ".ods"}:
        sheet, separator, fields = key.partition(":")
        sections = [(sheet, fields.replace(";", ","))] if separator else []
    elif suffix == ".json":
        resource = re.search(r"(?:(\w+)\[\]\.)?resource_id=(\d+)\b", key)
        sections = [(resource[1], f"resource_id={resource[2]}")] if resource else [(None, key)]
    else:
        sections = [(None, key)]
        if suffix in {".csv", ".txt"}:
            locator, *notes = key.removeprefix(path.name).split(";")
            last = max(_cited_row_limit(clause, path.name) or 0 for clause in (locator, *notes))
            if last:
                _verify_row_number(path, None, last)
                if _ROW_LOCATOR.match(locator.strip().removeprefix(":").strip()):
                    return
            sections = [(None, locator.strip().removeprefix(":").strip())]
        if suffix in {".csv", ".txt"} and re.fullmatch(r"[\w.:-]+", key):
            for encoding in ("utf-8-sig", "latin-1"):
                try:
                    with _text_rows(path, None, encoding=encoding) as rows:
                        next(rows, None)
                        if any(row and row[0] == key for row in rows):
                            return
                except UnicodeDecodeError:
                    continue
                break
            raise ValueError(f"cited row key {key!r} missing from {path.name}")

    for member, fields in sections:
        # A semicolon begins a new table or explanatory note. Commas within a
        # list are values, not new predicates.
        fields = fields.split(";", 1)[0].strip()
        table = member or path.name
        if table == "carreaux_200m_met.csv" and _FILOSOFI_ORIGIN_LOCATOR.fullmatch(fields):
            continue
        invalid = f"invalid cited row locator {fields!r} in {table}"
        predicates = fields
        if member in {"trips.txt", "stop_times.txt"}:
            predicates = predicates.removeprefix(
                "retained matches for suppressed fingerprints, ",
            )
        if member == "stop_times.txt":
            predicates = predicates.removesuffix(", ordered stop_sequence")
        if member == "stops.txt":
            predicates = _GTFS_STOP_DISTANCE_NOTE.sub("", predicates)
        if table == "ds_bpe_iris_2025_geo_2025.csv":
            predicates = re.sub(r", \d+ BPE_TYPES$", "", predicates)
        equal: dict[str, str] = {}
        for column, raw_value in _ROW_VALUE.findall(predicates):
            value = raw_value.strip("\"'")
            if equal.setdefault(column, value) != value:
                raise ValueError(invalid)
        listed: dict[str, set[str]] = {}
        for column, raw_values in _ROW_LIST.findall(predicates):
            values = {v.strip().strip("\"'") for v in raw_values.strip("[]()").split(",")}
            if listed.setdefault(column, values) != values or (
                column in equal and values != {equal[column]}
            ):
                raise ValueError(invalid)
        strict = suffix == ".zip" or (
            suffix in {".csv", ".txt"}
            and (
                _ROW_PREDICATE.match(fields)
                or key.startswith((f"{path.name} ", f"{path.name}:"))
            )
        )
        if (
            strict and not _GTFS_AGGREGATE_LOCATOR.fullmatch(fields)
            and (
                not (equal or listed)
                or _ROW_LIST.sub("", _ROW_VALUE.sub("", predicates)).strip()
            )
        ):
            raise ValueError(invalid)
        # The legacy BPE commune citation names a derived aggregation across IRIS
        # and municipal arrondissements. It does not assert a literal source row.
        if member == "ds_bpe_iris_2025_geo_2025.csv" and "commune" in equal:
            equal.pop("commune")
        if (equal or listed) and not _verify_locator(path, member, equal, listed):
            raise ValueError(f"cited row key {fields!r} missing from {member or path.name}")


class SourceRow(BaseModel, extra="forbid"):
    file: str = Field(min_length=1)
    key: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    fields: list[str] = Field(min_length=1)
    _checksum_verified: bool = PrivateAttr(default=False)

    @property
    def checksum_status(self) -> Literal["verified", "unchecked"]:
        return "verified" if self._checksum_verified else "unchecked"

    def verify_source(
        self, root: Path, digests: dict[Path, str | None], verified_keys: set[tuple[Path, str]],
    ) -> None:
        path = root / self.file
        if path not in digests:
            try:
                with path.open("rb") as source:
                    digests[path] = file_digest(source, "sha256").hexdigest()
            except FileNotFoundError:
                digests[path] = None
        digest = digests[path]
        if digest is not None and digest != self.sha256:
            raise ValueError(f"source SHA-256 mismatch for {self.file}")
        self._checksum_verified = digest is not None
        if digest is not None and (path, self.key) not in verified_keys:
            try:
                _verify_row_key(path, self.key)
            except (BadZipFile, KeyError, csv.Error, ValueError) as exc:
                raise ValueError(f"source row key in {self.file}: {exc}") from exc
            verified_keys.add((path, self.key))


class Sample(BaseModel, extra="forbid"):
    country: str
    area_id: str
    selected_for: str
    inputs: dict[str, object]
    reviewed_by: str | None = None
    reviewed_on: date | None = None
    arithmetic: dict[str, str] = Field(default_factory=dict)
    expected: dict[str, object] = Field(default_factory=dict)
    source_rows: list[SourceRow] = Field(default_factory=list)
    unavailable: dict[str, str] = Field(default_factory=dict)


class ReadinessInputs(BaseModel, extra="forbid"):
    legal_form: str
    name: str
    covered_population: float = Field(ge=0)
    # Counts among metropolitan AOMs with a published VM rate.
    vm_below: int = Field(ge=0)
    vm_tied: int = Field(ge=0)
    vm_count: int = Field(ge=0)


class CoveredInputs(BaseModel, extra="forbid"):
    iris_code: str
    # One (elapsed seconds, interval count) pair per daytime boarding group.
    covered_gaps: list[tuple[PositiveInt, PositiveInt]] = Field(min_length=1)
    other_gaps: list[tuple[PositiveInt, PositiveInt]]
    covered_scheduled_km: float = Field(gt=0)
    peer_headway_min: float = Field(gt=0)
    region: str
    regional_cohort_headway_min: float = Field(gt=0)


class RawSample(BaseModel, extra="forbid"):
    country: Literal["france"]
    kind: Literal["route", "ml", "scope", "aom"]
    sample_id: str
    row_key: str = Field(min_length=1)
    reference_weekday: date
    selected_for: str = Field(min_length=1)
    reviewed_by: str = Field(min_length=1)
    reviewed_on: date
    source_rows: list[SourceRow] = Field(min_length=1)
    expected: dict[str, str | float | int | bool | None] = Field(min_length=1)
    arithmetic: dict[str, str]
    unavailable: dict[str, str] = Field(default_factory=dict)
    readiness_inputs: ReadinessInputs | None = None
    covered_inputs: CoveredInputs | None = None


# These are native bus-mode rows. Other worksheet fields can document additional
# evidence without treating an unexposed model output as a matching observation.
RAW_SAMPLE_TARGETS = {
    "route": ("route_geometries", "route_id", {
        "length_km": 0.001, "stop_count": 0, "n_trips_per_day": 0,
        "agency_name": 0, "cross_aom": 0,
    }),
    "ml": ("iris_service_by_mode", "iris_code", {
        "population": 0.01, "fedi_score": 1e-8, "elderly_share": 1e-8,
        "unemp_rate": 1e-8, "no_car_share": 1e-8, "urban_rural": 0,
        "weekday_trips": 0, "trips_per_capita": 1e-8, "sqi": 1e-8, "stops_per_1k": 1e-8,
        "bpe_service_count": 0, "pm25_ug_m3": 1e-8,
    }),
    "scope": ("warehouse_section_stats", "mode|region|urban_rural", {
        "pct_covered": ("a3_walking_distance", "pct_covered", 1e-7),
        "gini": ("f1_gini", "gini", 5e-5 + 1e-9),
        "palma": ("f1_gini", "palma", 5e-4 + 1e-9),
        "concentration_index": ("f1_gini", "concentration_index", 5e-5 + 1e-9),
        "decile_ratio": ("f2_disparity_ratio", "ratio", 5e-3 + 1e-9),
        "d1_r": ("d1_coverage_deprivation", "r", 5e-5 + 1e-9),
        "hhi": ("c3_operator_hhi", "hhi", 5e-2 + 1e-9),
        "route_density": ("a1_route_density", "regions", 1e-8),
    }),
    "aom": ("aom_governance", "aom_id", {
        "governance_tier": 0,
        "tier_points": 1e-6,
        "vm_taux": 1e-8,
        "vm_percentile": 1e-6,
        "coverage_pct": 1e-6,
        "franchising_readiness": 1e-6,
    }),
}
WEEKDAY_ROUTE_COLUMNS = {
    "length_km": "weekday_length_km",
    "stop_count": "weekday_stop_count",
    "cross_aom": "weekday_cross_aom",
}
ML_DOCUMENTED_FIELDS = {"gp_apl", "crime_per_1k", "shap_additivity", "nearest_centroid_cluster"}
AOM_AGGREGATE_TOLERANCES = {
    "rp2023_population": 0.01,
    "n_iris": 0,
    "covered_iris": 0,
    "weekday_trips": 0,
    "evening_trips": 0,
}
AOM_CONTEXT_TOLERANCES = {
    "scheduled_bus_km_2027": 0.01,
    "scheduled_standard_bus_km_2027": 0.01,
    "outturn_voyages": 0,
    "outturn_veh_km": 0,
    "calibration_factor": 1e-6,
    "boardings_per_veh_km": 1e-6,
    "tcu_2016_voyages": 0,
    "tcu_2016_veh_km": 0,
    "tcu_opex_2022_eur_per_vkm": 1e-6,
    "quinet_2019_carbon_eur_per_t": 1e-6,
}
AOM_FEED_MILEAGE = {"scheduled_bus_km_2027", "scheduled_standard_bus_km_2027"}
AOM_FEED_MILEAGE_REASON = (
    "Rodez feed 81175 is unscoped in the route crosswalk. The retained AOM validation "
    "has no matched scheduled mileage for the feed's 22 routes or 12 standard routes."
)
AOM_CALIBRATION_FIELDS = {
    "scheduled_bus_km_2027", "outturn_voyages", "outturn_veh_km",
    "calibration_factor", "boardings_per_veh_km",
}
AOM_CONTEXT_FIELDS = {
    "200054807": AOM_CALIBRATION_FIELDS | {"tcu_opex_2022_eur_per_vkm"},
    "212902993": set(),
    "241200187": AOM_FEED_MILEAGE | {
        "tcu_2016_voyages", "tcu_2016_veh_km", "tcu_opex_2022_eur_per_vkm",
    },
    "253100986": AOM_CALIBRATION_FIELDS | {"tcu_opex_2022_eur_per_vkm"},
    "287500078": {"tcu_opex_2022_eur_per_vkm"},
}
AOM_SCHEME_TOLERANCES = {
    "vot_dgitm_eur_per_h": 1e-6,
    "vot_igedd_eur_per_h": 1e-6,
    "opex_low_eur_per_vkm": 1e-6,
    "opex_high_eur_per_vkm": 1e-6,
    "carbon_price_eur_per_t": 1e-6,
    "time_benefit_eur": 0.01,
    "covered_time_benefit_eur": 0.01,
    "pv_benefits_eur": 0.01,
    "pv_costs_eur": 0.01,
    "bcr": 1e-6,
    "co2_saving_tonnes": 1e-6,
    "co2_value": 0.01,
}
FRANCE_AOM_SELECTORS = {"200054807", "212902993", "241200187", "253100986", "287500078"}
FRANCE_ROUTE_SELECTORS = {"cross-aom", "fewest-trips", "longest", "most-trips", "shortest"}
FRANCE_SCOPE_ROWS = {"corse-bus": "bus|corse|all", "corse-all": "all|corse|all"}
FRANCE_IRIS_COLUMNS = {
    "sunday_trips": ("sunday_trips", 1, 0),
    "d2_unemp_rate": ("unemp_rate", 100, 1e-8),
    "d3_no_car_share": ("no_car_share", 100, 1e-8),
    "d4_elderly_share": ("elderly_share", 100, 1e-8),
    "d5_median_income": ("median_disposable_income", 1, 0),
    "d9a_gp_apl": ("gp_apl", 1, 1e-8),
    "d9b_employment_rate": ("employment_rate", 100, 1e-8),
    "d9c_crime_per_1k": ("crime_per_1k", 1, 1e-8),
    "d9d_pm25": ("pm25_commune_ug_m3", 1, 1e-8),
    "d9e_bpe_count": ("bpe_commune_service_count", 1, 0),
    "d9e_hlm_share": ("hlm_share", 100, 1e-8),
    "f3_immig_share": ("immig_share", 100, 1e-8),
}
FRANCE_IRIS_OLDER_SNAPSHOT_REASONS = {
    "d9a_gp_apl": "The DREES commune APL value is not published at IRIS row level.",
    "d9c_crime_per_1k": "The SSMSI commune crime rate is not published at IRIS row level.",
}


def _france_iris_values(
    db: duckdb.DuckDBPyConnection, area: str, requested: set[str],
) -> dict[str, tuple[float | None, float]]:
    if not requested:
        return {}
    columns = {
        row[0] for row in db.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'iris_service_by_mode'
        """).fetchall()
    }
    if not {"mode", "iris_code"} <= columns:
        return {}
    selected = {
        key: (column, scale, tolerance)
        for key, (column, scale, tolerance) in FRANCE_IRIS_COLUMNS.items()
        if key in requested and column in columns
    }
    if not selected:
        return {}
    expressions = ", ".join(f"{column} * {scale}" for column, scale, _ in selected.values())
    rows = db.execute(
        f"SELECT {expressions} FROM iris_service_by_mode WHERE mode = 'bus' AND iris_code = ?",
        [area],
    ).fetchall()
    if len(rows) != 1:
        raise ValueError(f"expected one published bus IRIS row for {area}, found {len(rows)}")
    return {
        key: (number(observed), tolerance)
        for (key, (_, _, tolerance)), observed in zip(selected.items(), rows[0], strict=True)
    }


def _input_matches(recorded: object, actual: object) -> bool:
    if isinstance(recorded, dict) and isinstance(actual, dict):
        return recorded.keys() == actual.keys() and all(
            _input_matches(recorded[key], value) for key, value in actual.items()
        )
    if isinstance(recorded, float) and isinstance(actual, float):
        return isclose(recorded, actual, rel_tol=1e-9, abs_tol=1e-12)
    if isinstance(recorded, bool) != isinstance(actual, bool):
        return False
    return recorded == actual


def _rows(db: duckdb.DuckDBPyConnection) -> list[dict]:
    rows = db.execute("""
        SELECT area_id, region, population, deprivation, deprivation_rank, decile, stop_count,
               nearest_stop_m, covered, weekday, evening, evening_served, quality
        FROM warehouse_areas ORDER BY area_id
    """).fetchall()
    return [dict(zip(INPUTS, row, strict=True)) for row in rows]


def _sample_values(db: duckdb.DuckDBPyConnection, inputs: dict) -> dict:
    result = db.execute(
        """
        SELECT CASE WHEN ? THEN ? WHEN NOT ? THEN 0 END,
               ?::DOUBLE / nullif(?, 0), 1000 * ?::DOUBLE / nullif(?, 0),
               (SELECT 100 * sum(w * v) / nullif(sum(w), 0)
                FROM (VALUES (0.40, ?::DOUBLE), (0.25, ?::DOUBLE), (0.20, ?::DOUBLE))
                terms(w, v) WHERE v IS NOT NULL)
    """,
        [
            inputs["covered"],
            inputs["population"],
            inputs["covered"],
            inputs["weekday"],
            inputs["population"],
            inputs["stop_count"],
            inputs["population"],
            inputs["covered"],
            inputs["evening_served"],
            inputs["quality"],
        ],
    ).fetchone()
    return dict(
        zip(
            SAMPLE_TOLERANCES,
            (
                result[0],
                inputs["weekday"],
                inputs["evening"],
                *result[1:],
                inputs.get("regional_score"),
            ),
            strict=True,
        )
    )


def _local_score(row: dict) -> float | None:
    terms = [(0.40, row["covered"]), (0.25, row["evening_served"]), (0.20, row["quality"])]
    present = [(weight, value) for weight, value in terms if value is not None]
    return (
        (
            100
            * sum(weight * value for weight, value in present)
            / sum(weight for weight, _ in present)
        )
        if present
        else None
    )


def _attach_regional_terms(
    db: duckdb.DuckDBPyConnection,
    rows: list[dict],
) -> None:
    from aequitas.api.services.score import _REGION_NAMES, score_for_filter

    region_codes = {name: code for code, name in _REGION_NAMES.items() if code.startswith("E120")}
    regional = {name: score_for_filter(db, code, mode="bus") for name, code in region_codes.items()}
    for row in rows:
        score = regional.get(row["country_region"])
        if score:
            row["regional_score"] = score.to_dict()["score"]
            row["regional_score_terms"] = {part.id: part.value for part in score.components}


def _selected(db: duckdb.DuckDBPyConnection, country: str) -> list[tuple[str, dict]]:
    rows = _rows(db)
    scores = {row["area_id"]: _local_score(row) for row in rows}
    score_basis = "area composite with available local terms"
    if not any(score is not None for score in scores.values()):
        # Legacy England only stores score inputs at regional/national grain.
        _attach_regional_terms(db, rows)
        scores = {row["area_id"]: row.get("regional_score") for row in rows}
        score_basis = "published regional score, area chosen as representative"
    scored = [row for row in rows if scores[row["area_id"]] is not None]
    ranked = [
        row
        for row in rows
        if row["deprivation"] is not None and row["decile"] is not None and 1 <= row["decile"] <= 10
    ]
    lower_is_more = country in {"ireland", "netherlands"}
    if len(scored) < 3 or len(ranked) < 2:
        raise ValueError("insufficient warehouse observations for the five sample selectors")
    midpoint = median(scores[r["area_id"]] for r in scored)

    def deprivation(row: dict) -> float:
        if row["deprivation_rank"] is not None:
            return row["deprivation_rank"]
        return row["deprivation"] * (1 if lower_is_more else -1)

    selectors = (
        (f"minimum score ({score_basis})", scored, lambda r: scores[r["area_id"]]),
        (f"maximum score ({score_basis})", scored, lambda r: -scores[r["area_id"]]),
        (f"median score ({score_basis})", scored, lambda r: abs(scores[r["area_id"]] - midpoint)),
        ("most deprived", ranked, deprivation),
        ("least deprived", ranked, lambda r: -deprivation(r)),
    )
    seen: set[str] = set()
    selected = []
    for label, candidates, order in selectors:
        row = min(
            (r for r in candidates if r["area_id"] not in seen),
            key=lambda r: (order(r), r["area_id"]),
        )
        seen.add(row["area_id"])
        selected.append((label, {**row, "selection_score": scores[row["area_id"]]}))
    return selected


def generate(db: duckdb.DuckDBPyConnection, root: Path, country: str) -> list[Path]:
    destination = root / "docs/verify/samples" / country
    destination.mkdir(parents=True, exist_ok=True)
    paths = []
    for label, inputs in _selected(db, country):
        area = inputs["area_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", area):
            raise ValueError(f"invalid area ID for filename: {area!r}")
        path = destination / f"{area}.md"
        if not path.exists():
            sample = Sample(country=country, area_id=area, selected_for=label, inputs=inputs)
            body = yaml.safe_dump(sample.model_dump(), sort_keys=False, allow_unicode=True)
            path.write_text(
                f"# {area}\n\n"
                f"Selected for {label}. Inputs are from the current warehouse.\n\n"
                "Fill in the reviewer and YYYY-MM-DD date. For every recorded value, "
                "write the arithmetic or source tally under the same metric key. "
                "Use a YAML null only for an explicitly reviewed unavailable value.\n\n"
                "- Population within 400 m is population when covered and zero when uncovered. "
                "Use nearest-stop distance to check coverage where available.\n"
                "- Divide weekday trips by population for trips per person. "
                "Multiply stop count by 1,000 and divide by population for stops per 1,000.\n"
                "- Check weekday and evening trip tallies with the area's source timetable.\n"
                "- For area score, multiply coverage, evening service and weekday quality "
                "by 0.40, 0.25 and 0.20. Divide by the weights of observed terms and multiply "
                "by 100. England's legacy samples have only regional score terms.\n"
                "- Where regional terms are present, multiply the deprivation-service term "
                "by 0.15 and use the three other design weights above. The deprivation term "
                "already represents 1 minus absolute r. Record this as `regional_score`.\n"
                "- To record a national calculation, use `national.<registry metric>` "
                "with its separate inputs and arithmetic.\n\n"
                f"```yaml\n{body}```\n",
                encoding="utf-8",
            )
        paths.append(path)
    return paths


def _validate_citations(
    expected: dict[str, object],
    arithmetic: dict[str, str],
    unavailable: dict[str, str],
    source_rows: list[SourceRow],
    allowed_cited: set[str],
) -> None:
    null_keys = {key for key, value in expected.items() if value is None}
    if null_keys != unavailable.keys() or not all(
        reason.strip() for reason in unavailable.values()
    ):
        raise ValueError("every null raw value needs a field-level reason")
    observed = expected.keys() - null_keys
    cited = {key for row in source_rows for key in row.fields}
    if (
        not observed <= cited <= allowed_cited
        or not observed <= arithmetic.keys() <= expected.keys()
        or not all(value.strip() for value in arithmetic.values())
    ):
        raise ValueError("every observed raw value needs a source row and arithmetic")


def load(
    path: Path, *, root: Path | None = None, digests: dict[Path, str | None] | None = None,
    verified_keys: set[tuple[Path, str]] | None = None,
) -> Sample | RawSample:
    blocks = FENCE.findall(path.read_text(encoding="utf-8"))
    if len(blocks) != 1:
        raise ValueError("sample must contain one YAML block")
    data = yaml.safe_load(blocks[0])
    sample: Sample | RawSample
    if isinstance(data, dict) and "kind" in data:
        sample = RawSample.model_validate(data)
        if sample.sample_id != path.stem or sample.kind != path.parent.name:
            raise ValueError("raw sample ID and kind must match its filename and folder")
        required = RAW_SAMPLE_TARGETS[sample.kind][2].keys()
        if sample.kind == "ml":
            required = required | ML_DOCUMENTED_FIELDS
        elif sample.kind == "aom":
            if sample.row_key != sample.sample_id:
                raise ValueError("AOM row key must match the worksheet AOM ID")
            required = (
                required | AOM_AGGREGATE_TOLERANCES.keys() | AOM_SCHEME_TOLERANCES.keys()
                | {"quinet_2019_carbon_eur_per_t"} | AOM_CONTEXT_FIELDS.get(sample.sample_id, set())
            )
            if unknown := sample.expected.keys() - required:
                raise ValueError(f"unknown AOM sample metric {min(unknown)!r}")
            if sample.expected.get("covered_time_benefit_eur") is not None and not (
                sample.covered_inputs
            ):
                raise ValueError(
                    "non-null covered benefit needs cited timetable and mileage inputs"
                )
            if sample.covered_inputs is not None:
                for field in ("outturn_voyages", "scheduled_bus_km_2027"):
                    value = number(sample.expected.get(field))
                    if value is None or value <= 0:
                        raise ValueError(f"covered benefit needs a positive {field}")
        elif sample.kind == "scope":
            scope_row = FRANCE_SCOPE_ROWS.get(sample.sample_id)
            if scope_row is None:
                raise ValueError(f"unknown scope selector {sample.sample_id!r}")
            if sample.row_key != scope_row:
                raise ValueError(f"scope row_key must be {scope_row!r}, got {sample.row_key!r}")
            if unknown := sample.expected.keys() - required:
                raise ValueError(f"unknown sample metric {min(unknown)!r}")
        if missing := required - sample.expected.keys():
            raise ValueError(f"missing expected raw fields: {', '.join(sorted(missing))}")
        allowed_cited = set(sample.expected)
    else:
        sample = Sample.model_validate(data)
        if sample.area_id != path.stem:
            raise ValueError("sample area ID must match its filename")
        allowed_cited = set(sample.expected) | set(sample.inputs)
    if sample.source_rows:
        _validate_citations(
            sample.expected,
            sample.arithmetic,
            sample.unavailable,
            sample.source_rows,
            allowed_cited,
        )
        if root is None:
            root = next(
                (
                    p.parents[2] for p in path.parents
                    if p.parts[-3:] == ("docs", "verify", "samples")
                ),
                path.parent,
            )
        if digests is None:
            digests = {}
        if verified_keys is None:
            verified_keys = set()
        for citation in sample.source_rows:
            citation.verify_source(root, digests, verified_keys)
    return sample


def _compare_raw_fields(
    sample: RawSample,
    actual: dict[str, object],
    tolerances: dict[str, float],
    missing_detail: str,
    *,
    field_reasons: dict[str, str] | None = None,
) -> list[Check]:
    checks = []
    for key, expected in sample.expected.items():
        metric = f"{sample.kind}/{sample.sample_id}:{key}"
        if key not in actual:
            detail = (field_reasons or {}).get(key) or sample.unavailable.get(key, missing_detail)
            checks.append(Check("c", metric, "UNVERIFIED", detail=detail))
            continue
        observed, tolerance = actual[key], tolerances[key]
        detail = f"Reviewed by {sample.reviewed_by} on {sample.reviewed_on}"
        if isinstance(expected, (str, bool)):
            checks.append(
                Check(
                    "c",
                    metric,
                    "PASS" if observed == expected else "FAIL",
                    detail=detail,
                    examples=[{"actual": observed, "expected": expected}],
                )
            )
        else:
            if expected is None and key in sample.unavailable:
                detail += f". {sample.unavailable[key]}"
            observed_num, expected_num = number(observed), number(expected)
            checks.append(
                Check(
                    "c",
                    metric,
                    "PASS" if close(observed_num, expected_num, tolerance) else "FAIL",
                    observed_num,
                    expected_num,
                    tolerance,
                    detail,
                )
            )
    return checks


def _check_scope_sample(db: duckdb.DuckDBPyConnection, sample: RawSample) -> list[Check]:
    mode, region, urban_rural = sample.row_key.split("|")
    has_view = bool(
        db.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_name = 'warehouse_section_stats'"
        ).fetchone()[0]
    )
    _, _, targets = RAW_SAMPLE_TARGETS["scope"]
    actual: dict[str, object] = {}
    if has_view:
        section_ids = sorted({spec[0] for spec in targets.values()})
        placeholders = ", ".join("?" for _ in section_ids)
        rows = db.execute(
            f"""
            SELECT section_id, stats FROM warehouse_section_stats
            WHERE mode = ? AND region = ? AND urban_rural = ? AND section_id IN ({placeholders})
            """,
            [mode, region, urban_rural, *section_ids],
        ).fetchall()
        by_section = {
            sid: json.loads(stats) if isinstance(stats, str) else stats for sid, stats in rows
        }
        for key, (section_id, field, _) in targets.items():
            if section_id not in by_section:
                continue
            payload = by_section[section_id] or {}
            if key == "route_density":
                match = next(
                    (item for item in payload.get("regions", []) if item.get("code") == region),
                    None,
                )
                if match is not None and "value" in match:
                    actual[key] = match["value"]
            elif field in payload:
                actual[key] = payload[field]
    tolerances = {key: spec[2] for key, spec in targets.items()}
    return _compare_raw_fields(
        sample, actual, tolerances, "No published section comparison in method c"
    )


def _check_aom_sample(
    db: duckdb.DuckDBPyConnection, sample: RawSample, root: Path,
) -> list[Check]:
    from aequitas.verify.france.aom import aom_values, worksheet_readiness

    _, _, tolerances = RAW_SAMPLE_TARGETS["aom"]
    actual, checks = aom_values(
        db, root, sample.row_key, sample.reference_weekday.isoformat(), sample.expected,
        sample.covered_inputs, AOM_SCHEME_TOLERANCES["covered_time_benefit_eur"],
    )
    if sample.readiness_inputs is not None:
        calculated = worksheet_readiness(
            sample.readiness_inputs, number(sample.expected["rp2023_population"]),
            number(sample.expected["vm_taux"]),
        )
        for field, value in calculated.items():
            expected = number(sample.expected[field])
            checks.append(Check(
                "c", f"aom/{sample.sample_id}:worksheet_{field}",
                "PASS" if close(value, expected, tolerances[field]) else "FAIL",
                value, expected, tolerances[field], "Independent arithmetic on worksheet tallies.",
            ))
    missing = {
        field: f"No like-for-like appraisal result is published for this AOM. {reason}"
        for field, reason in sample.unavailable.items() if field in AOM_SCHEME_TOLERANCES
    }
    if sample.sample_id == "241200187":
        for field in AOM_FEED_MILEAGE:
            actual.pop(field, None)
            missing[field] = AOM_FEED_MILEAGE_REASON
    return checks + _compare_raw_fields(
        sample, actual,
        tolerances | AOM_SCHEME_TOLERANCES | AOM_AGGREGATE_TOLERANCES | AOM_CONTEXT_TOLERANCES,
        "No like-for-like retained AOM value", field_reasons=missing,
    )


def _check_ml_rates(
    db: duckdb.DuckDBPyConnection, sample: RawSample, rates: CommuneRates,
) -> list[Check]:
    """Compare the published IRIS row and the worksheet with the raw commune figure."""
    columns = {
        row[0] for row in db.execute("""
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'iris_service_by_mode'
        """).fetchall()
    }
    tolerances = {column: tolerance for column, _, tolerance in FRANCE_IRIS_COLUMNS.values()}
    checks = []
    for field in ML_RATE_FIELDS:
        metric = f"ml/{sample.sample_id}:{field}"
        published, reason = rates.value(sample.row_key, field)
        if published is not None and field not in columns:
            published, reason = None, f"The published bus IRIS table has no {field} column."
        if published is None:
            checks.append(Check("c", metric, "UNVERIFIED", detail=reason))
            continue
        observed = number(db.execute(
            f"SELECT {field} FROM iris_service_by_mode WHERE mode = 'bus' AND iris_code = ?",
            [sample.row_key],
        ).fetchone()[0])
        recorded = number(sample.expected[field])
        tolerance = tolerances[field]
        hand_ok = close(recorded, published, tolerance)
        detail = f"Raw file value. Reviewed by {sample.reviewed_by} on {sample.reviewed_on}"
        if not hand_ok:
            detail = f"Worksheet value {recorded} differs from the raw file. {detail}"
        status = "PASS" if hand_ok and close(observed, published, tolerance) else "FAIL"
        checks.append(Check("c", metric, status, observed, published, tolerance, detail))
    return checks


def _check_raw_sample(
    db: duckdb.DuckDBPyConnection, sample: RawSample, root: Path, rates: CommuneRates,
) -> list[Check]:
    row = db.execute("""
        SELECT json_extract_string(value, '$.bus.national_reference_dates.weekday')
        FROM metadata WHERE key = 'gtfs_service_sources'
    """).fetchone()
    published_weekday = row[0] if row else None
    if published_weekday != sample.reference_weekday.isoformat():
        raise ValueError(
            f"reference weekday {sample.reference_weekday} does not match "
            f"published bus reference weekday {published_weekday or 'unavailable'}"
        )
    if sample.kind == "scope":
        return _check_scope_sample(db, sample)
    if sample.kind == "aom":
        return _check_aom_sample(db, sample, root)
    table, key_column, tolerances = RAW_SAMPLE_TARGETS[sample.kind]
    fields = list(tolerances)
    if sample.kind == "route":
        columns = ", ".join(WEEKDAY_ROUTE_COLUMNS.get(key, key) for key in fields)
        active = "AND n_trips_per_day > 0"
    else:
        columns = ", ".join(fields)
        active = ""
    rows = db.execute(
        f"SELECT {columns} FROM {table} WHERE mode = 'bus' AND {key_column} = ? {active}",
        [sample.row_key],
    ).fetchall()
    if len(rows) != 1:
        raise ValueError(f"expected one published bus row for {sample.row_key}, found {len(rows)}")
    if sample.kind == "route" and sample.sample_id == "shortest":
        shortest = db.execute("""
            SELECT route_id FROM route_geometries
            WHERE mode = 'bus' AND n_trips_per_day > 0
                AND weekday_length_km > 0 AND isfinite(weekday_length_km)
            ORDER BY weekday_length_km, split_part(route_id, ':', 1), route_id LIMIT 1
        """).fetchone()
        if shortest is None or shortest[0] != sample.row_key:
            winner = shortest[0] if shortest else "unavailable"
            raise ValueError(f"shortest published weekday bus route is {winner}")
    actual = dict(zip(fields, rows[0], strict=True))
    detail = "No published row-level comparison in method c"
    if sample.kind != "ml":
        return _compare_raw_fields(sample, actual, tolerances, detail)
    others = sample.model_copy(update={"expected": {
        key: value for key, value in sample.expected.items()
        if key not in ML_RATE_FIELDS and key not in ML_MODEL_FIELDS
    }})
    return (
        _compare_raw_fields(others, actual, tolerances, detail)
        + _check_ml_rates(db, sample, rates)
        + ml_checks(db, sample.sample_id, sample.row_key, sample.expected)
    )


def check_samples(
    db: duckdb.DuckDBPyConnection,
    root: Path,
    country: str,
) -> list[Check]:
    root = root.resolve()
    folder = root / "docs/verify/samples" / country
    paths = sorted(folder.glob("*.md"))
    if (country != "france" and len(paths) != 5) or (country == "france" and len(paths) < 5):
        return [
            Check("c", "hand_samples", "FAIL", detail=f"expected 5 samples, found {len(paths)}")
        ]
    inputs = _rows(db)
    if country == "england":
        _attach_regional_terms(db, inputs)
    rows = {row["area_id"]: row for row in inputs}
    checks: list[Check] = []
    digests: dict[Path, str | None] = {}
    verified_keys: set[tuple[Path, str]] = set()
    selector_count = 0
    rates = CommuneRates(root)
    for path in paths:
        area = path.stem
        try:
            sample = load(path, root=root, digests=digests, verified_keys=verified_keys)
            if not isinstance(sample, Sample) or sample.country != country or area not in rows:
                raise ValueError("sample country or area does not match the warehouse")
            if not sample.selected_for.startswith("extra"):
                selector_count += 1
            current = rows[area]
            changed = [
                key
                for key in current
                if key not in sample.inputs
                or not _input_matches(sample.inputs[key], current[key])
            ]
            if changed:
                raise ValueError(f"recorded inputs differ from warehouse: {', '.join(changed)}")
            if not (
                sample.expected or sample.reviewed_by or sample.reviewed_on or sample.arithmetic
            ):
                checks.append(
                    Check("c", area, "TODO", detail="awaiting hand arithmetic and reviewer")
                )
                continue
            if not sample.reviewed_by or not sample.reviewed_by.strip() or not sample.reviewed_on:
                raise ValueError("record who reviewed the arithmetic and when")
            if not sample.expected or sample.expected.keys() != sample.arithmetic.keys():
                raise ValueError("every expected value needs corresponding arithmetic")
            actual = _sample_values(db, current)
            extras = (
                _france_iris_values(db, area, sample.expected.keys() & FRANCE_IRIS_COLUMNS.keys())
                if country == "france" and sample.source_rows else {}
            )
            recorded = []
            for key, value in sample.expected.items():
                if not sample.arithmetic[key].strip():
                    raise ValueError(f"missing arithmetic for {key}")
                if key.startswith("national."):
                    metric = METRICS[key.removeprefix("national.")]
                    if metric.grain != "national":
                        raise ValueError(f"{key} needs an area observation")
                    observed = db.execute(metric.warehouse_query).fetchone()[0]
                    tolerance = metric.tolerance
                elif key in SAMPLE_TOLERANCES:
                    observed, tolerance = actual[key], SAMPLE_TOLERANCES[key]
                elif key in extras:
                    observed, tolerance = extras[key]
                elif (
                    country == "france" and sample.source_rows
                    and key in FRANCE_IRIS_COLUMNS
                ):
                    detail = sample.unavailable.get(key) or FRANCE_IRIS_OLDER_SNAPSHOT_REASONS.get(
                        key, "Published bus IRIS value is unavailable for comparison"
                    )
                    recorded.append(Check("c", f"{area}:{key}", "UNVERIFIED", detail=detail))
                    continue
                else:
                    raise ValueError(f"unknown sample metric {key!r}")
                observed, expected = number(observed), number(value)
                recorded.append(
                    Check(
                        "c",
                        f"{area}:{key}",
                        "PASS" if close(observed, expected, tolerance) else "FAIL",
                        observed,
                        expected,
                        tolerance,
                        f"Reviewed by {sample.reviewed_by} on {sample.reviewed_on}",
                    )
                )
            checks.extend(recorded)
        except (OSError, ValueError, KeyError, duckdb.Error, yaml.YAMLError) as exc:
            checks.append(Check("c", area, "FAIL", detail=str(exc).splitlines()[0]))
    if country == "france" and selector_count != 5:
        checks.append(
            Check(
                "c",
                "hand_samples",
                "FAIL",
                detail=f"expected 5 selector samples, found {selector_count}",
            )
        )
    if country == "france":
        for kind in RAW_SAMPLE_TARGETS:
            raw_paths = sorted((folder / kind).glob("*.md"))
            expected_selectors = {
                "route": FRANCE_ROUTE_SELECTORS,
                "scope": FRANCE_SCOPE_ROWS.keys(),
                "aom": FRANCE_AOM_SELECTORS,
            }.get(kind)
            expected_count = len(expected_selectors) if expected_selectors else 5
            if len(raw_paths) != expected_count:
                checks.append(
                    Check(
                        "c",
                        kind,
                        "FAIL",
                        detail=f"expected {expected_count} samples, found {len(raw_paths)}",
                    )
                )
            elif expected_selectors is not None:
                missing_selectors = expected_selectors - {p.stem for p in raw_paths}
                if missing_selectors:
                    checks.append(Check(
                        "c", kind, "FAIL",
                        detail=f"missing {kind} selectors: {', '.join(sorted(missing_selectors))}",
                    ))
            seen_rows: set[str] = set()
            for path in raw_paths:
                try:
                    sample = load(path, root=root, digests=digests, verified_keys=verified_keys)
                    if not isinstance(sample, RawSample) or sample.kind != kind:
                        raise ValueError("expected a raw worksheet")
                    if sample.row_key in seen_rows:
                        raise ValueError(f"duplicate {kind} sample row key {sample.row_key!r}")
                    seen_rows.add(sample.row_key)
                    checks.extend(_check_raw_sample(db, sample, root, rates))
                except (OSError, ValueError, duckdb.Error, yaml.YAMLError) as exc:
                    checks.append(
                        Check("c", f"{kind}/{path.stem}", "FAIL", detail=str(exc).splitlines()[0])
                    )
    checks.extend(
        Check("c", f"citation:{path.relative_to(root, walk_up=True)}", "UNVERIFIED",
              detail="Raw source file is unavailable for SHA-256 verification")
        for path, digest in digests.items() if digest is None
    )
    return checks
