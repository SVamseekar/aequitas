"""A-CORR verification of the France correlation sections from raw source files.

The service side of each pair (stops per 1,000, trips per capita, SQI and the
F-EDI score) comes from A-AREA's ``area_service`` table. The harness prepares
that dependency before A-CORR. Every socio-economic input is read here from
the raw INSEE, DREES, SSMSI and INERIS files. APL and crime pairs require
stable communes across their comparison windows and prefer published municipal
arrondissement observations. PM2.5 follows INSEE commune
successors to COG 2025, combining predecessor readings with INSEE population
or area weights. Pearson r comes from DuckDB ``corr()``. The two-sided p-value comes
from the t distribution of r with n - 2 degrees of freedom, through the regularised
incomplete beta function. Nothing is imported from ``aequitas.france`` or ``aequitas.analytics``.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable
from datetime import date
from functools import partial
from io import BytesIO
from math import fsum, isfinite, sumprod
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import duckdb
import pandas as pd
from scipy.special import betainc

from aequitas.verify.france.area import RP_MEMBER, _half, _input, _xlsx
from aequitas.verify.registry import FRANCE_SCOPES, CompareKind, Scope, SectionMetric

if TYPE_CHECKING:
    from aequitas.verify.second import SecondEvidence

# Plugin modules whose prepare must run first. A-AREA creates area_service.
REQUIRES = ("area",)

B5 = "b5_frequency_deprivation"
D1 = "d1_coverage_deprivation"
D2 = "d2_coverage_unemployment"
D3 = "d3_coverage_car"
D4 = "d4_coverage_elderly"
D5 = "d5_coverage_income"
D9A = "d9a_health_access"
D9B = "d9b_employment_access"
D9C = "d9c_crime_access"
D9D = "d9d_environment_access"
D9E = "d9e_barriers_access"
F3 = "f3_ethnic_access"
# Internal pair key for the d9e social-housing sub-statistics.
SOCIAL = "d9e_social_housing"
WITH_P_VALUE = (B5, D1, D2, D3, D4, D5, F3)
R_AND_N = (D9A, D9B, D9C, D9E)
# Production publishes r rounded to 4 places and p to 6 places. The reference
# is unrounded (see area._half).
R_TOLERANCE = _half(4)
P_TOLERANCE = _half(6)
UNAVAILABLE = (
    "Pearson r needs at least three matched observations that vary in both measures."
)
PM25_BOUNDARY_REASON = "COG movements do not identify comparable whole communes."
PM25_PREDECESSOR_REASON = "INERIS PM₂.₅ is missing at least one predecessor concentration."
PM25_WEIGHT_REASON = "Complete pre-merger population or area weights are unavailable."
PM25_READING_REASON = "No INERIS PM₂.₅ value for this commune."


def _metric(
    section: str, field: str, tolerance: float = 0, *,
    compare: CompareKind = "scalar", scopes: tuple[Scope, ...] = FRANCE_SCOPES,
) -> SectionMetric:
    """Use the harness's sibling unavailable[field] contract, including nested stats."""
    return SectionMetric(
        section,
        f"$.{field}",
        f"""SELECT payload FROM corr_section_stats WHERE section_id = '{section}'
            AND mode = getvariable('verify_mode') AND region = getvariable('verify_region')
            AND urban_rural = getvariable('verify_urban_rural')""",
        tolerance,
        compare,
        scopes,
    )


SECTION_METRICS = (
    *(
        metric
        for section in WITH_P_VALUE
        for metric in (
            _metric(section, "r", R_TOLERANCE),
            _metric(section, "p_value", P_TOLERANCE),
            _metric(section, "n"),
        )
    ),
    *(
        metric
        for section in R_AND_N
        for metric in (_metric(section, "r", R_TOLERANCE), _metric(section, "n"))
    ),
    _metric(D9D, "r", R_TOLERANCE),
    _metric(D9D, "n_communes"),
    # The reason breakdown is a property of the commune source, omitted for zero-IRIS scopes.
    _metric(D9D, "pm25_unavailable_reasons", compare="map", scopes=tuple(
        scope for scope in FRANCE_SCOPES if scope.region == scope.urban_rural == "all"
    )),
    _metric(D9E, "social_housing.r", R_TOLERANCE),
    _metric(D9E, "social_housing.n"),
)

# Published RP 2023 Mélodi cells. Each theme is (file, totals, measures, owners):
# a measure overrides some total dimensions. Owners are the sections that
# cannot be verified without the theme.
CENSUS: dict[str, tuple[str, dict[str, str], dict[str, dict[str, str]], tuple[str, ...]]] = {
    "population": (
        "fr1_population_2023_melodi.zip",
        {
            "SEX": "_T",
            "AGE": "_T",
            "IMMI": "_T",
            "NATIONALITY_TYPE": "_T",
            "HAR": "_T",
            "RP_MEASURE": "POP",
        },
        {"population": {}, "elderly": {"AGE": "Y_GE65"}, "immigrants": {"IMMI": "1"}},
        (D4, F3),
    ),
    "employment": (
        "fr1_employment_2023_melodi.zip",
        {"SEX": "_T", "AGE": "Y15T64", "EMPSTA_ENQ": "_T", "EDUC": "_T", "RP_MEASURE": "POP"},
        {
            "working_age": {},
            "active": {"EMPSTA_ENQ": "1T2"},
            "employed": {"EMPSTA_ENQ": "1"},
            "unemployed": {"EMPSTA_ENQ": "2"},
        },
        (D2, D9B),
    ),
    "housing": (
        "fr1_housing_2023_melodi.zip",
        {
            "OCS": "DW_MAIN",
            "L_STAY": "_T",
            "TDW": "_T",
            "NRG_SRC": "_T",
            "CARS": "_T",
            "RP_MEASURE": "DWELLINGS",
            "CARPARK": "_T",
            "NOR": "_T",
            "TSH": "_T",
            "BUILD_END": "_T",
            "UFS": "_T",
        },
        {"main_residences": {}, "no_car": {"CARS": "C0"}, "hlm": {"TSH": "221"}},
        (D3, SOCIAL),
    ),
}
# BPE 2025 codes for the d9e essential-service count: food retail, pharmacy,
# post and primary schools.
BPE_TYPES = (
    "A206", "A207", "A208", "B104", "B105", "B201", "B202", "B207", "C107", "C108", "C109", "D307",
)  # fmt: skip
CRIME_CATEGORIES = (
    "Vols avec armes",
    "Vols violents sans arme",
    "Destructions et dégradations volontaires",
)
APL_SHEET = "APL 2024"
APL_CODE = "Code commune INSEE"
APL_VALUE = "APL aux médecins généralistes"
# Municipal arrondissement codes and their parent communes.
ARRONDISSEMENTS = {
    **{f"751{n:02d}": "75056" for n in range(1, 21)},
    **{f"6938{n}": "69123" for n in range(1, 10)},
    **{f"132{n:02d}": "13055" for n in range(1, 17)},
}
ARRONDISSEMENT_ROWS = ", ".join(
    f"('{code}', '{parent}')" for code, parent in ARRONDISSEMENTS.items()
)
# A-AREA builds area_service on the COG of 1 January 2025 (fr1_cog_2025.csv).
GEOGRAPHY_YEAR = 2025
# APL and crime use different starting vintages and check changes through COG 2026.
STABLE_WINDOWS = (
    ("apl", date(2023, 1, 1), date(2026, 1, 1)),
    ("crime", date(2025, 1, 1), date(2026, 1, 1)),
)
RENAME = "10"
MERGERS = frozenset({"31", "32", "33"})
ADMINISTRATIVE = frozenset({"34", "35", "70", "71"})
SERVICE_COLUMNS = (
    "mode", "iris_code", "commune", "region", "urban_rural", "population", "fedi_score",
    "stops_per_1k", "trips_per_capita", "sqi", "weekday",
)  # fmt: skip
CODE = "regexp_full_match({0}, '[0-9]+|2[AB][0-9]+') AND length({0}) <= 5"
LOAD_ERRORS = (
    duckdb.Error,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    BadZipFile,
    ElementTree.ParseError,
)

TABLES = """
    CREATE OR REPLACE TEMP TABLE corr_census (iris_code VARCHAR, measure VARCHAR, value DOUBLE);
    CREATE OR REPLACE TEMP TABLE corr_income (iris_code VARCHAR, median_income DOUBLE);
    CREATE OR REPLACE TEMP TABLE corr_bpe (commune VARCHAR, bpe_count DOUBLE);
    CREATE OR REPLACE TEMP TABLE corr_apl (commune VARCHAR, gp_apl DOUBLE);
    CREATE OR REPLACE TEMP TABLE corr_crime (commune VARCHAR, crime_per_1k DOUBLE);
    CREATE OR REPLACE TEMP TABLE corr_affected (period VARCHAR, code VARCHAR);
    CREATE OR REPLACE TEMP TABLE corr_pm25 (
        iris_code VARCHAR, commune VARCHAR, value DOUBLE, reason VARCHAR
    );
"""

MOVES = """
    SELECT CAST(DATE_EFF AS DATE) AS day, trim("MOD") AS kind, trim(TYPECOM_AV) AS type_before,
           upper(trim(COM_AV)) AS code_before, trim(TYPECOM_AP) AS type_after,
           upper(trim(COM_AP)) AS code_after
    FROM read_csv(?, delim=',', header=true, all_varchar=true)
"""

PAIRS = f"""
CREATE OR REPLACE TEMP TABLE corr_members AS
SELECT s.mode, s.region AS scope_region, s.urban_rural AS scope_type, a.iris_code, a.commune,
       a.population::DOUBLE AS population, a.fedi_score::DOUBLE AS fedi_score,
       -- A-AREA supplies the density of retained weekday stops, including Flex pickups.
       a.stops_per_1k::DOUBLE AS weekday_stops_per_1k,
       a.trips_per_capita::DOUBLE AS trips_per_capita,
       a.sqi::DOUBLE AS sqi
FROM corr_scopes s JOIN area_service a
  ON a.mode = s.mode AND (s.region = 'all' OR a.region = s.region)
 AND (s.urban_rural = 'all' OR a.urban_rural = s.urban_rural);

-- Service uses every IRIS of the commune or arrondissement, regardless of scope.
-- A total exists only when every IRIS in that geography has the component.
CREATE OR REPLACE TEMP TABLE corr_commune_service AS
WITH arrondissements(code, parent) AS (VALUES {ARRONDISSEMENT_ROWS}), parts AS (
    SELECT a.mode, g.code AS commune, a.population::DOUBLE AS population,
           a.weekday::DOUBLE AS weekday,
           CASE WHEN a.population = 0 THEN 0 ELSE a.sqi * a.population END AS weighted
    FROM area_service a
    LEFT JOIN arrondissements r ON r.code = left(a.iris_code, 5) AND r.parent = a.commune
    CROSS JOIN LATERAL (VALUES (a.commune), (r.code)) g(code)
    WHERE g.code IS NOT NULL
), totals AS (
    SELECT mode, commune,
           CASE WHEN count(population) = count(*) THEN sum(population) END AS population,
           CASE WHEN count(weekday) = count(*) THEN sum(weekday) END AS weekday,
           CASE WHEN count(weighted) = count(*) THEN sum(weighted) END AS weighted
    FROM parts GROUP BY mode, commune
)
SELECT mode, commune,
       CASE WHEN population > 0 THEN weekday / population END AS trips_per_capita,
       CASE WHEN population > 0 THEN weighted / population END AS sqi
FROM totals;

CREATE OR REPLACE TEMP TABLE corr_commune_observations AS
WITH geographies AS (
    SELECT DISTINCT commune AS parent, left(iris_code, 5) AS local FROM area_service
), sources AS (
    SELECT 'apl' AS period, commune AS code, gp_apl AS value FROM corr_apl
    UNION ALL
    SELECT 'crime', commune, crime_per_1k FROM corr_crime
), selected AS (
    SELECT g.parent, g.local, p.period, coalesce(l.code, c.code) AS code,
           CASE WHEN l.code IS NOT NULL THEN l.value ELSE c.value END AS value
    FROM geographies g CROSS JOIN (VALUES ('apl'), ('crime')) p(period)
    LEFT JOIN corr_affected a ON a.period = p.period AND a.code = g.parent
    LEFT JOIN sources l ON l.period = p.period AND l.code = g.local AND a.code IS NULL
    LEFT JOIN sources c ON c.period = p.period AND c.code = g.parent AND a.code IS NULL
)
SELECT * REPLACE (CASE WHEN isfinite(value) THEN value END AS value), CASE
    WHEN code IS NULL AND period = 'apl'
        THEN 'No comparable DREES GP APL observation for this area or its parent commune.'
    WHEN code IS NULL
        THEN 'No comparable SSMSI crime observation for this area or its parent commune.'
    WHEN NOT coalesce(isfinite(value), false) AND period = 'apl'
        THEN 'DREES did not publish a GP APL value for this area.'
    WHEN NOT coalesce(isfinite(value), false)
        THEN 'SSMSI did not publish all inputs for the selected-offence rate for this area.'
END AS reason
FROM selected;

CREATE OR REPLACE TEMP TABLE corr_pairs AS
WITH census AS (
    SELECT iris_code,
           max(value) FILTER (WHERE measure = 'population') AS population,
           max(value) FILTER (WHERE measure = 'elderly') AS elderly,
           max(value) FILTER (WHERE measure = 'immigrants') AS immigrants,
           max(value) FILTER (WHERE measure = 'working_age') AS working_age,
           max(value) FILTER (WHERE measure = 'active') AS active,
           max(value) FILTER (WHERE measure = 'employed') AS employed,
           max(value) FILTER (WHERE measure = 'unemployed') AS unemployed,
           max(value) FILTER (WHERE measure = 'main_residences') AS main_residences,
           max(value) FILTER (WHERE measure = 'no_car') AS no_car,
           max(value) FILTER (WHERE measure = 'hlm') AS hlm
    FROM corr_census GROUP BY iris_code
), shares AS (
    SELECT iris_code,
           CASE WHEN population > 0 THEN elderly / population * 100 END AS elderly_share,
           CASE WHEN population > 0 THEN immigrants / population * 100 END AS immig_share,
           CASE WHEN active > 0 THEN unemployed / active * 100 END AS unemp_rate,
           CASE WHEN working_age > 0 THEN employed / working_age * 100 END AS employment_rate,
           CASE WHEN main_residences > 0 THEN no_car / main_residences * 100 END AS no_car_share,
           CASE WHEN main_residences > 0 THEN hlm / main_residences * 100 END AS hlm_share
    FROM census
), iris AS (
    SELECT m.*, s.elderly_share, s.immig_share, s.unemp_rate, s.employment_rate,
           s.no_car_share, s.hlm_share, f.median_income
    FROM corr_members m LEFT JOIN shares s ON s.iris_code = m.iris_code
    LEFT JOIN corr_income f ON f.iris_code = m.iris_code
), iris_pairs AS (
    SELECT i.mode, i.scope_region, i.scope_type, i.iris_code AS key, v.section_id, v.xv, v.yv
    FROM iris i CROSS JOIN LATERAL (VALUES
        ('b5_frequency_deprivation', i.fedi_score, i.sqi),
        ('d1_coverage_deprivation', i.fedi_score, i.weekday_stops_per_1k),
        ('d2_coverage_unemployment', i.unemp_rate, i.trips_per_capita),
        ('d3_coverage_car', i.no_car_share, i.trips_per_capita),
        ('d4_coverage_elderly', i.elderly_share, i.trips_per_capita),
        ('d5_coverage_income', i.median_income, i.trips_per_capita),
        ('d9b_employment_access', i.employment_rate, i.trips_per_capita),
        ('d9e_social_housing', i.hlm_share, i.trips_per_capita),
        ('f3_ethnic_access', i.immig_share, i.weekday_stops_per_1k)
    ) v(section_id, xv, yv)
), scope_communes AS (
    SELECT DISTINCT mode, scope_region, scope_type, commune FROM corr_members
), scope_observations AS (
    SELECT DISTINCT m.mode, m.scope_region, m.scope_type, o.period, o.code, o.value
    FROM corr_members m
    JOIN corr_commune_observations o ON o.parent = m.commune AND o.local = left(m.iris_code, 5)
    WHERE o.reason IS NULL
), commune_pairs AS (
    SELECT s.mode, s.scope_region, s.scope_type, s.code AS key,
           CASE s.period WHEN 'apl' THEN '{D9A}' ELSE '{D9C}' END AS section_id,
           s.value AS xv, CASE s.period WHEN 'apl' THEN c.trips_per_capita ELSE c.sqi END AS yv
    FROM scope_observations s
    JOIN corr_commune_service c ON c.mode = s.mode AND c.commune = s.code
    UNION ALL
    SELECT s.mode, s.scope_region, s.scope_type, s.commune,
           'd9e_barriers_access', b.bpe_count, c.trips_per_capita
    FROM scope_communes s
    JOIN corr_commune_service c ON c.mode = s.mode AND c.commune = s.commune
    JOIN corr_bpe b ON b.commune = s.commune
), environment_pairs AS (
    -- One observation per INERIS commune: population-weighted over scoped IRIS.
    SELECT m.mode, m.scope_region, m.scope_type, p.commune AS key,
           'd9d_environment_access' AS section_id,
           sum(p.value * m.population) / sum(m.population) AS xv,
           sum(m.sqi * m.population) / sum(m.population) AS yv
    FROM corr_members m JOIN corr_pm25 p USING (iris_code)
    WHERE p.commune IS NOT NULL AND p.value >= 0 AND isfinite(p.value)
      AND isfinite(m.sqi) AND m.population > 0 AND isfinite(m.population)
    GROUP BY m.mode, m.scope_region, m.scope_type, p.commune
)
SELECT * FROM (
    SELECT * FROM iris_pairs
    UNION ALL SELECT * FROM commune_pairs
    UNION ALL SELECT * FROM environment_pairs
) WHERE key IS NOT NULL AND isfinite(xv) AND isfinite(yv);
"""

SUMMARY = """
    SELECT mode, scope_region, scope_type, section_id, count(*) AS n,
           count(DISTINCT xv) AS nx, count(DISTINCT yv) AS ny, corr(xv, yv) AS r
    FROM corr_pairs GROUP BY ALL
"""


def p_value(r: float, n: int) -> float | None:
    """Two-sided p-value of Pearson r under H0: rho = 0, from Student's t.

    With t^2 = (n - 2) r^2 / (1 - r^2), the two-sided tail probability equals
    the regularised incomplete beta I_{1 - r^2}((n - 2) / 2, 1 / 2).
    """
    freedom = n - 2
    if freedom < 1 or not isfinite(r) or abs(r) > 1:
        return None
    return float(betainc(freedom / 2, 0.5, max(0.0, 1.0 - r * r)))


type Movement = tuple[date, str, str | None, str | None, str | None, str | None]


def commune_successors(events: Iterable[Movement]) -> dict[str, str | None]:
    """Map changed commune codes to their comparable destination, if any."""
    successors, _ = _commune_lineage(events)
    return successors


def _commune_lineage(
    events: Iterable[Movement],
) -> tuple[dict[str, str | None], dict[str, frozenset[str]]]:
    """Track original source-year commune codes through dated whole-commune mergers."""
    by_day: dict[date, list[Movement]] = defaultdict(list)
    for event in events:
        by_day[event[0]].append(event)
    crosswalk: dict[str, str | None] = {}
    lineage: dict[str, frozenset[str]] = {}
    for day in sorted(by_day):
        blocked: set[str] = set()
        whole: dict[str, set[str]] = {}
        absorbed: set[str] = set()
        for _, change, type_before, before, type_after, after in by_day[day]:
            if change == RENAME and before is not None and before == after:
                continue
            if change in ADMINISTRATIVE:
                if before is not None and before != after:
                    blocked.add(before)
            elif change in MERGERS:
                if type_before == "COM" and before is not None:
                    absorbed.add(before)
                    if type_after == "COM":
                        destinations = whole.setdefault(before, set())
                        if after is not None:
                            destinations.add(after)
            else:
                blocked.update(code for code in (before, after) if code is not None)
        for code, destinations in whole.items():
            if len(destinations) > 1:
                blocked.add(code)
                blocked.update(destinations)
        changes: dict[str, str | None] = dict.fromkeys(blocked)
        incoming: dict[str, set[str]] = defaultdict(set)
        for code, destinations in whole.items():
            target = next(iter(destinations)) if len(destinations) == 1 else None
            changes[code] = target if code not in blocked and target not in blocked else None
            for destination in destinations:
                incoming[destination].add(code)
        # Read every source's pre-event lineage before updating any destination on this day.
        updated: dict[str, frozenset[str]] = dict.fromkeys(blocked, frozenset())
        for destination, sources in incoming.items():
            changes.setdefault(destination, destination)
            origins = [lineage.get(code, frozenset({code})) for code in sources]
            comparable = all(changes[code] == destination for code in sources) and all(origins)
            updated[destination] = frozenset().union(*origins) if comparable else frozenset()
        lineage.update(updated)
        for code in absorbed:
            changes.setdefault(code, None)
        current: dict[str, str | None] = {code: code for code in changes} | crosswalk
        crosswalk = {
            code: None if now is None else changes.get(now, now) for code, now in current.items()
        }
    return crosswalk, lineage


def _owner(metric: SectionMetric) -> str:
    if metric.section_id == D9E and metric.json_path.startswith("$.social_housing."):
        return SOCIAL
    return metric.section_id


def _block(evidence: SecondEvidence, owners: Collection[str], reason: str) -> None:
    for metric in SECTION_METRICS:
        if _owner(metric) in owners:
            evidence.blocked.setdefault(metric.key, reason)


def _load(
    evidence: SecondEvidence, owners: Collection[str], label: str, loader: Callable[[], None]
) -> bool:
    """Run one source reader. A failure blocks only the sections that need it."""
    try:
        loader()
    except LOAD_ERRORS as exc:
        detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        reason = f"A-CORR {label} unavailable: {detail}"
        evidence.notes.append(reason)
        _block(evidence, owners, reason)
        return False
    return True


def _unique(db: duckdb.DuckDBPyConnection, table: str, keys: tuple[str, ...], label: str) -> None:
    columns = ", ".join(keys)
    row = db.execute(
        f"SELECT {columns} FROM {table} GROUP BY ALL HAVING count(*) > 1 LIMIT 1"
    ).fetchone()
    if row:
        raise ValueError(f"{label}: duplicate rows for {row}")


def _member(path: Path, suffix: str, scratch: Path) -> Path:
    """Extract the one data CSV with the suffix; Mélodi `meta_` members are skipped."""
    with ZipFile(path) as archive:
        names = [
            name
            for name in archive.namelist()
            if Path(name).name.endswith(suffix) and not Path(name).name.startswith("meta_")
        ]
        if len(names) != 1:
            raise ValueError(f"{path.name}: expected one *{suffix} member, found {len(names)}")
        target = scratch / f"{path.stem}-{Path(names[0]).name}"
        with archive.open(names[0]) as source, target.open("wb") as stream:
            shutil.copyfileobj(source, stream)
    return target


def _tables(db: duckdb.DuckDBPyConnection) -> None:
    db.execute(TABLES)


def _census(
    db: duckdb.DuckDBPyConnection,
    path: Path,
    totals: dict[str, str],
    measures: dict[str, dict[str, str]],
    scratch: Path,
) -> None:
    """Select each 2023 cell once per IRIS, or per commune without IRIS rows."""
    csv_path = path if path.suffix == ".csv" else _member(path, "_data.csv", scratch)
    selects = " UNION ALL ".join(
        f"SELECT iris_code, '{name}' AS measure, value FROM kept WHERE "
        + " AND ".join(f"{column} = '{value}'" for column, value in (totals | overrides).items())
        for name, overrides in measures.items()
    )
    db.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE corr_census_stage AS
        WITH source AS (
            SELECT *, try_cast(replace(OBS_VALUE, ',', '.') AS DOUBLE) AS value,
                   CASE WHEN GEO_OBJECT = 'IRIS' THEN lpad(upper(trim(GEO)), 9, '0')
                        ELSE lpad(upper(trim(GEO)), 5, '0') || '0000' END AS iris_code
            FROM read_csv(?, delim=';', header=true, all_varchar=true)
            WHERE TIME_PERIOD = '2023' AND GEO_OBJECT IN ('IRIS', 'COM') AND GEO IS NOT NULL
        ), kept AS (
            SELECT * FROM source WHERE GEO_OBJECT = 'IRIS' OR left(iris_code, 5) NOT IN (
                SELECT DISTINCT left(iris_code, 5) FROM source WHERE GEO_OBJECT = 'IRIS'
            )
        )
        {selects}
    """,
        [str(csv_path)],
    )
    present = dict(
        db.execute("SELECT measure, count(*) FROM corr_census_stage GROUP BY measure").fetchall()
    )
    if missing := [name for name in measures if not present.get(name)]:
        raise ValueError(f"{path.name}: no 2023 cells for {', '.join(missing)}")
    _unique(db, "corr_census_stage", ("iris_code", "measure"), path.name)
    db.execute("INSERT INTO corr_census SELECT iris_code, measure, value FROM corr_census_stage")
    db.execute("DROP TABLE corr_census_stage")


def _income(db: duckdb.DuckDBPyConnection, path: Path, scratch: Path) -> None:
    """Filosofi 2021 median disposable income. Suppressed cells stay null."""
    db.execute(
        """
        CREATE OR REPLACE TEMP TABLE corr_income_stage AS
        SELECT lpad(upper(trim(IRIS)), 9, '0') AS iris_code,
               try_cast(replace(DISP_MED21, ',', '.') AS DOUBLE) AS median_income
        FROM read_csv(?, delim=';', header=true, all_varchar=true) WHERE IRIS IS NOT NULL
    """,
        [str(_member(path, "_DISP.csv", scratch))],
    )
    _unique(db, "corr_income_stage", ("iris_code",), path.name)
    db.execute("INSERT INTO corr_income SELECT * FROM corr_income_stage")
    db.execute("DROP TABLE corr_income_stage")


def _bpe(db: duckdb.DuckDBPyConnection, path: Path, scratch: Path) -> None:
    """Count located and unlocated BPE equipment once per parent commune."""
    types = ", ".join(f"'{code}'" for code in BPE_TYPES)
    db.execute(
        f"""
        INSERT INTO corr_bpe
        WITH source AS (
            SELECT upper(trim(GEO)) AS geo,
                   try_cast(replace(OBS_VALUE, ',', '.') AS DOUBLE) AS value
            FROM read_csv(?, delim=';', header=true, all_varchar=true)
            WHERE FACILITY_TYPE IN ({types}) AND GEO IS NOT NULL
        ), universe AS (
            SELECT DISTINCT iris_code, commune FROM area_service
        ), located AS (
            SELECT u.commune, sum(s.value) AS value
            FROM source s JOIN universe u ON u.iris_code = lpad(s.geo, 9, '0')
            WHERE NOT ends_with(s.geo, '_IND') GROUP BY 1
        ), unlocated AS (
            SELECT lpad(replace(geo, '_IND', ''), 5, '0') AS local_code, value
            FROM source WHERE ends_with(geo, '_IND')
        ), totals AS (
            SELECT commune, sum(value) AS value FROM (
                SELECT commune, value FROM located
                UNION ALL
                SELECT coalesce(a.parent, u.local_code), u.value FROM unlocated u
                LEFT JOIN (VALUES {ARRONDISSEMENT_ROWS}) a(code, parent) ON a.code = u.local_code
            ) GROUP BY commune
        )
        SELECT u.commune, coalesce(t.value, 0)
        FROM (SELECT DISTINCT commune FROM universe) u LEFT JOIN totals t USING (commune)
    """,
        [str(_member(path, ".csv", scratch))],
    )


def _apl_rows(path: Path) -> pd.DataFrame:
    """Find the DREES header row (row 9 in the 2024 release) and read the commune rows."""
    error: ValueError | None = None
    for header in dict.fromkeys((9, *range(1, 21))):
        try:
            return _xlsx(path, APL_SHEET, header, (APL_CODE, APL_VALUE))
        except ValueError as exc:
            if "missing columns" not in str(exc):
                raise
            error = exc
    raise ValueError(f"{path.name}: no header row with {APL_CODE} and {APL_VALUE}") from error


def _apl(db: duckdb.DuckDBPyConnection, path: Path) -> None:
    """DREES APL to general practitioners per commune (unit and note rows are skipped)."""
    db.register("corr_apl_source", _apl_rows(path))
    try:
        db.execute(
            f"""
            CREATE OR REPLACE TEMP TABLE corr_apl_stage AS
            WITH codes AS (
                SELECT regexp_replace(upper(trim("{APL_CODE}")), '\\.0$', '') AS code,
                       try_cast(replace("{APL_VALUE}", ',', '.') AS DOUBLE) AS gp_apl
                FROM corr_apl_source
            )
            SELECT lpad(code, 5, '0') AS commune, gp_apl FROM codes WHERE {CODE.format("code")}
        """
        )
    finally:
        db.unregister("corr_apl_source")
    _unique(db, "corr_apl_stage", ("commune",), path.name)
    db.execute("INSERT INTO corr_apl SELECT * FROM corr_apl_stage")
    db.execute("DROP TABLE corr_apl_stage")


def _crime(db: duckdb.DuckDBPyConnection, path: Path) -> None:
    """SSMSI 2025 selected offences per 1,000 residents.

    A commune has a rate only when every category is published ('diff') and
    all categories share one positive INSEE population.
    """
    names = ", ".join("'" + name.replace("'", "''") + "'" for name in CRIME_CATEGORIES)
    db.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE corr_crime_stage AS
        WITH source AS (
            SELECT regexp_replace(upper(trim(CODGEO_2026::VARCHAR)), '\\.0$', '') AS code,
                   indicateur,
                   try_cast(replace(insee_pop::VARCHAR, ',', '.') AS DOUBLE) AS population,
                   CASE WHEN est_diffuse = 'diff'
                        THEN try_cast(replace(nombre::VARCHAR, ',', '.') AS DOUBLE) END AS offences
            FROM read_parquet(?)
            WHERE annee::VARCHAR = '2025' AND indicateur IN ({names})
              AND unite_de_compte = 'Infraction'
        )
        SELECT lpad(code, 5, '0') AS commune, indicateur, population, offences
        FROM source WHERE {CODE.format("code")}
    """,
        [str(path)],
    )
    _unique(db, "corr_crime_stage", ("commune", "indicateur"), path.name)
    n = len(CRIME_CATEGORIES)
    db.execute(f"""
        INSERT INTO corr_crime
        SELECT commune,
               CASE WHEN count(offences) = {n} AND count(population) = {n}
                         AND min(population) = max(population) AND min(population) > 0
                    THEN 1000 * (sum(offences) / min(population)) END
        FROM corr_crime_stage GROUP BY commune
    """)
    db.execute("DROP TABLE corr_crime_stage")


def _movement_release(
    db: duckdb.DuckDBPyConnection, path: Path, year: int,
) -> None:
    """The annual COG history includes movements effective on its January 1 cutoff."""
    latest = db.execute(f"SELECT max(day) FROM ({MOVES})", [str(path)]).fetchone()[0]
    cutoff = date(year, 1, 1)
    if latest != cutoff:
        actual = latest.isoformat() if latest is not None else "no effective dates"
        raise ValueError(
            f"{path.name}: expected COG {year} cutoff {cutoff}, latest effective date is {actual}"
        )


def _movements(
    db: duckdb.DuckDBPyConnection, root: Path, raw: Path, evidence: SecondEvidence
) -> None:
    """Load the INSEE commune movements and the codes changed in each stability window."""
    end_year = max(until.year for _, _, until in STABLE_WINDOWS)
    required = raw / f"fr1_cog_movements_{end_year}.csv"
    paths = [_input(root, required, evidence)]
    _movement_release(db, paths[0], end_year)
    earlier = raw / f"fr1_cog_movements_{GEOGRAPHY_YEAR}.csv"
    if earlier.is_file() and earlier != required:
        paths.append(_input(root, earlier, evidence))
        _movement_release(db, paths[-1], GEOGRAPHY_YEAR)
    windows = ", ".join(
        f"('{period}', DATE '{after.isoformat()}', DATE '{until.isoformat()}')"
        for period, after, until in STABLE_WINDOWS
    )
    db.execute(f"""
        INSERT INTO corr_affected
        WITH movements AS ({MOVES}),
        windows(period, first_day, last_day) AS (VALUES {windows}), changed AS (
            SELECT w.period, m.code_before, m.code_after
            FROM movements m JOIN windows w ON m.day > w.first_day AND m.day <= w.last_day
            WHERE m.type_before = 'COM' AND m.type_after = 'COM'
              AND m.code_before != m.code_after
        )
        SELECT period, code_before FROM changed
        UNION SELECT period, code_after FROM changed
    """, [[str(path) for path in paths]])


def _snapshot(root: Path, folder: Path, source: dict[str, Any], evidence: SecondEvidence) -> Path:
    name = source["file"]
    if not isinstance(name, str) or Path(name).name != name:
        raise ValueError(f"invalid snapshot file name {name!r}")
    path = _input(root, folder / name, evidence)
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != source["sha256"]:
            raise ValueError(f"{name}: SHA-256 differs from its latest.json receipt")
    return path


def _pm25_crosswalk(
    db: duckdb.DuckDBPyConnection, root: Path, raw: Path, evidence: SecondEvidence, year: int
) -> tuple[dict[str, str | None], dict[str, frozenset[str]]]:
    """Read the COG movements after the INERIS vintage and through the geography vintage."""
    pointer = raw / "cog_movements/latest.json"
    local = raw / f"fr1_cog_movements_{GEOGRAPHY_YEAR}.csv"
    release_year = GEOGRAPHY_YEAR
    source = None
    if pointer.is_file():
        source = json.loads(_input(root, pointer, evidence).read_text(encoding="utf-8"))
    if source is not None and int(source["year"]) == GEOGRAPHY_YEAR:
        path = _snapshot(root, pointer.parent, source, evidence)
    elif local.is_file():
        path = _input(root, local, evidence)
    elif source is not None and int(source["year"]) > GEOGRAPHY_YEAR:
        path = _snapshot(root, pointer.parent, source, evidence)
        release_year = int(source["year"])
    else:
        raise FileNotFoundError(
            f"INSEE commune movements through COG {GEOGRAPHY_YEAR} required "
            f"({local.name} or a covering snapshot)"
        )
    _movement_release(db, path, release_year)
    events = db.execute(
        f"SELECT * FROM ({MOVES}) WHERE day > ? AND day <= ?",
        [str(path), date(year, 1, 1), date(GEOGRAPHY_YEAR, 1, 1)],
    ).fetchall()
    return _commune_lineage(events)


def _weights(
    rows: Iterable[tuple[str | None, str | None]], *, allow_zero: bool,
) -> dict[str, float]:
    """Keep one finite, usable weight per commune code."""
    records = [(code.strip().upper(), text) for code, text in rows if code is not None]
    counts = Counter(code for code, _ in records)
    weights = {}
    for code, text in records:
        if counts[code] != 1 or text is None:
            continue
        try:
            weight = float(text)
        except ValueError:
            continue
        if isfinite(weight) and (weight > 0 or (allow_zero and weight == 0)):
            weights[code] = weight
    return weights


def _weighted_reading(readings: dict[str, float], weights: dict[str, float]) -> float | None:
    if readings.keys() - weights.keys():
        return None
    selected = [weights[code] for code in readings]
    total = fsum(selected)
    if total == 0:
        return None
    return sumprod(readings.values(), (weight / total for weight in selected))


def _area_weights(
    db: duckdb.DuckDBPyConnection, root: Path, path: Path, evidence: SecondEvidence,
) -> dict[str, float]:
    pointer = _input(root, path.parent / "commune_areas/latest.json", evidence)
    receipt = json.loads(pointer.read_text(encoding="utf-8"))
    payload = _input(root, path, evidence).read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    if not isinstance(receipt, dict) or digest != receipt.get("csv_sha256"):
        raise ValueError(f"{path.name}: SHA-256 differs from its latest.json receipt")
    rows = db.read_csv(
        BytesIO(payload), delimiter=",", header=True, all_varchar=True,
    ).project("CODGEO, SUPERF").fetchall()
    return _weights(rows, allow_zero=False)


def _merger_readings(
    db: duckdb.DuckDBPyConnection, root: Path, raw: Path, evidence: SecondEvidence,
    targets: Collection[str], lineage: dict[str, frozenset[str]], values: dict[str, float | None],
) -> dict[str, tuple[float | None, str | None]]:
    population_path = raw / "grille_densite_7_niveaux_2024.xlsx"
    area_path = raw / "fr1_commune_areas_2024.csv"
    populations = areas = None
    results = {}
    for target in sorted(targets):
        origins = lineage.get(target)
        if not origins:
            results[target] = (None, PM25_BOUNDARY_REASON)
            continue
        readings = {
            code: value for code in sorted(origins) if (value := values.get(code)) is not None
        }
        if len(readings) != len(origins):
            results[target] = (None, PM25_PREDECESSOR_REASON)
            continue
        if len(readings) == 1:
            results[target] = (next(iter(readings.values())), None)
            continue
        if populations is None:
            populations = {}
            if population_path.is_file():
                try:
                    data = _xlsx(
                        _input(root, population_path, evidence), "Grille_Densite", 5,
                        ("CODGEO", "PMUN21"),
                    )
                except ValueError as exc:
                    if not str(exc).startswith(f"{population_path.name}: missing columns "):
                        raise
                else:
                    populations = _weights(
                        data.itertuples(index=False, name=None), allow_zero=True,
                    )
        value = _weighted_reading(readings, populations)
        if value is None:
            if areas is None:
                areas = _area_weights(db, root, area_path, evidence) if area_path.is_file() else {}
            value = _weighted_reading(readings, areas)
        results[target] = (value, PM25_WEIGHT_REASON if value is None else None)
    return results


def _pm25(db: duckdb.DuckDBPyConnection, root: Path, raw: Path, evidence: SecondEvidence) -> None:
    """INERIS commune annual mean PM2.5 joined to each IRIS through the crosswalk."""
    folder = raw / "pm25"
    source = json.loads(_input(root, folder / "latest.json", evidence).read_text(encoding="utf-8"))
    if source.get("resolution") != "commune":
        raise ValueError(
            f"A-CORR reproduces the INERIS commune source only, not {source.get('resolution')!r}"
        )
    path = _snapshot(root, folder, source, evidence)
    year = int(source["year"])
    values: dict[str, float | None] = {}
    for code, text in db.execute(
        """
        SELECT upper(trim(geocode_commune)), trim(valeur)
        FROM read_csv(?, delim=',', header=true, all_varchar=true)
        WHERE date_mesure = ? AND polluant = 'PM2.5'
    """,
        [str(path), f"{year}-01-01"],
    ).fetchall():
        if code is None or code in values:
            raise ValueError(f"{path.name}: missing or duplicate commune {code!r}")
        value = float(text) if text else None
        if value is not None and not (isfinite(value) and value >= 0):
            raise ValueError(f"{path.name}: invalid PM2.5 value {text!r} for {code}")
        values[code] = value
    if not any(value is not None for value in values.values()):
        raise ValueError(f"{path.name}: no {year} PM2.5 annual means")
    evidence.notes.append(f"A-CORR PM2.5: INERIS {year}, {len(values)} communes")
    crosswalk, lineage = _pm25_crosswalk(db, root, raw, evidence, year)
    parents = {
        iris: ARRONDISSEMENTS.get(iris[:5], iris[:5])
        for (iris,) in db.execute("SELECT DISTINCT iris_code FROM area_service").fetchall()
    }
    targets = {code for parent in parents.values() if (code := crosswalk.get(parent)) is not None}
    merged = _merger_readings(db, root, raw, evidence, targets, lineage, values)
    rows = []
    for iris, parent in parents.items():
        commune = crosswalk.get(parent, parent)
        if parent not in crosswalk:
            value = values.get(parent)
            reason = PM25_READING_REASON if values.get(iris[:5], value) is None else None
        elif commune is None:
            value, reason = None, PM25_BOUNDARY_REASON
        else:
            value, reason = merged[commune]
        rows.append((iris, commune, value, reason))
    db.register(
        "corr_pm25_source", pd.DataFrame(rows, columns=["iris_code", "commune", "value", "reason"])
    )
    try:
        db.execute("""
            INSERT INTO corr_pm25
            SELECT iris_code, commune, value, reason FROM corr_pm25_source
        """)
    finally:
        db.unregister("corr_pm25_source")


def _pearson(
    summary: tuple[int, int, int, float | None], *, with_p: bool = True
) -> dict[str, Any]:
    n, distinct_x, distinct_y, r = summary
    stats: dict[str, Any] = {"r": None, "p_value": None, "n": n}
    if n >= 3 and distinct_x >= 2 and distinct_y >= 2 and r is not None and isfinite(r):
        stats["r"] = min(1.0, max(-1.0, float(r)))
        stats["p_value"] = p_value(stats["r"], n)
    if not with_p:
        del stats["p_value"]
    if nulls := [field for field, value in stats.items() if value is None]:
        stats["unavailable"] = dict.fromkeys(nulls, UNAVAILABLE)
    return stats


def _payloads(db: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    summaries = {
        tuple(row[:4]): tuple(row[4:]) for row in db.execute(SUMMARY).fetchall()
    }
    pm25_reasons: dict[tuple[str, str, str], dict[str, int]] = defaultdict(dict)
    for mode, region, scope_type, reason, count in db.execute("""
        SELECT m.mode, m.scope_region, m.scope_type, p.reason, count(*)
        FROM corr_members m JOIN corr_pm25 p USING (iris_code)
        WHERE p.reason IS NOT NULL GROUP BY ALL
    """).fetchall():
        pm25_reasons[mode, region, scope_type][reason] = count
    rows = []
    for scope in FRANCE_SCOPES:
        key = (scope.mode, scope.region, scope.urban_rural)

        def stats(section: str, *, with_p: bool = True, key: tuple[str, ...] = key) -> dict:
            return _pearson(summaries.get((*key, section), (0, 0, 0, None)), with_p=with_p)

        for section in (*WITH_P_VALUE, *R_AND_N):
            payload = stats(section)
            if section == D9E:
                payload["social_housing"] = stats(SOCIAL)
            rows.append((*key, section, json.dumps(payload)))
        environment = stats(D9D, with_p=False)
        environment["n_communes"] = environment.pop("n")
        environment["pm25_unavailable_reasons"] = pm25_reasons.get(key, {})
        rows.append((*key, D9D, json.dumps(environment)))
    return pd.DataFrame(rows, columns=["mode", "region", "urban_rural", "section_id", "payload"])


def prepare(db: duckdb.DuckDBPyConnection, root: Path, evidence: SecondEvidence) -> None:
    """Recompute r, p and n for every correlation section and France scope."""
    try:
        db.execute(f"SELECT {', '.join(SERVICE_COLUMNS)} FROM area_service LIMIT 0")
    except duckdb.Error as exc:
        raise ValueError("A-CORR needs the A-AREA area_service table, which is missing") from exc
    raw = root / "data/raw/france"
    _tables(db)
    with TemporaryDirectory(prefix="verify-fr-corr-") as scratch_dir:
        scratch = Path(scratch_dir)
        for theme, (filename, totals, measures, owners) in CENSUS.items():
            plain = raw / RP_MEMBER
            path = plain if theme == "population" and plain.is_file() else raw / filename

            def census(path: Path = path, totals: dict = totals, measures: dict = measures) -> None:
                _census(db, _input(root, path, evidence), totals, measures, scratch)

            _load(evidence, owners, f"RP 2023 {theme}", census)
        _load(
            evidence,
            (D5,),
            "Filosofi 2021",
            lambda: _income(
                db, _input(root, raw / "fr1_filosofi_disposable_2021.zip", evidence), scratch
            ),
        )
        _load(
            evidence,
            (D9E,),
            "BPE 2025",
            lambda: _bpe(db, _input(root, raw / "fr1_bpe_counts_2025.zip", evidence), scratch),
        )
    _load(
        evidence,
        (D9A, D9C),
        "INSEE commune movements",
        partial(_movements, db, root, raw, evidence),
    )
    _load(
        evidence,
        (D9A,),
        "DREES APL",
        lambda: _apl(db, _input(root, raw / "fr1_apl.xlsx", evidence)),
    )
    _load(
        evidence,
        (D9C,),
        "SSMSI 2025",
        lambda: _crime(db, _input(root, raw / "fr1_crime_2025.parquet", evidence)),
    )
    _load(evidence, (D9D,), "PM2.5", partial(_pm25, db, root, raw, evidence))
    for table in ("corr_census", "corr_income", "corr_bpe", "corr_apl", "corr_crime", "corr_pm25"):
        count = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        evidence.notes.append(f"A-CORR {table}: {count} rows")

    scopes = pd.DataFrame(
        [(s.mode, s.region, s.urban_rural) for s in FRANCE_SCOPES],
        columns=["mode", "region", "urban_rural"],
    )
    db.register("corr_scopes", scopes)
    db.execute(PAIRS)
    db.register("corr_section_source", _payloads(db))
    try:
        db.execute(
            "CREATE OR REPLACE TEMP TABLE corr_section_stats AS SELECT * FROM corr_section_source"
        )
    finally:
        db.unregister("corr_section_source")
