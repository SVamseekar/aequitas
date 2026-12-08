"""Hand-built France A-CORR fixtures: raw readers, COG crosswalks and Pearson statistics."""

import hashlib
import json
from collections.abc import Iterator
from datetime import date
from math import sqrt
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape
from zipfile import ZipFile

import duckdb
import numpy as np
import pandas as pd
import pytest
from scipy import stats

from aequitas.verify import second, warehouse
from aequitas.verify.compare import compare_section, query_section
from aequitas.verify.france import area, correlations
from aequitas.verify.france.correlations import commune_successors, p_value, prepare
from aequitas.verify.registry import Scope
from aequitas.verify.second import SecondEvidence

# code, commune, region, urban_rural, population, F-EDI, stops per 1k, weekday trips, SQI
IRIS = [
    ("350010001", "35001", "bretagne", "urban", 1000, 0.10, 2.0, 3000, 80.0),
    ("350010002", "35001", "bretagne", "urban", 500, 0.30, 4.0, 1000, 60.0),
    ("350010003", "35001", "bretagne", "urban", 800, 0.25, 1.0, 400, 50.0),
    ("350020000", "35002", "bretagne", "rural", 300, 0.50, 0.0, 30, 20.0),
    ("2A0040000", "2A004", "corse", "rural", 200, 0.70, 5.0, 100, 30.0),
    ("2A0410101", "2A041", "corse", "urban", 600, 0.40, 3.0, 900, 55.0),
    ("2A0410102", "2A041", "corse", "urban", 400, None, 2.5, 200, 45.0),
]
# In the all-mode fixture the third IRIS has no SQI.
ALL_MODE_MISSING_SQI = "350010003"
ELDERLY = [150, 100, 120, 90, 70, 80, 60]
IMMIGRANTS = [100, 80, 40, 5, 10, 60, 20]
WORKING_AGE = [700, 300, 500, 180, 110, 400, 250]
ACTIVE = [500, 220, 380, 120, 80, 300, 0]
EMPLOYED = [450, 180, 340, 115, 72, 255, 170]
UNEMPLOYED = [50, 40, 40, 5, 8, 45, 0]
MAIN_RESIDENCES = [400, 230, 350, 130, 90, 280, 190]
NO_CAR = [80, 90, 50, 5, 9, 70, 20]
HLM = [100, 60, 20, 0, 0, 90, 10]
INCOME = ["22000", "19500,5", "24000", "s", "21000", "20000", "26000"]
BPE = {"35001": 4, "35002": 1, "2A004": 2, "2A041": 3}
APL = {"35001": 3.5, "35002": 2.0, "2A004": 4.2, "2A041": 3.0}
CRIME = {"35001": (2300, [10, 5, 20]), "35002": (300, [1, 0, 2]), "2A041": (1000, [4, 2, 6])}
PM25 = {"35001": 9.0, "35002": 8.0, "2A004": 6.5, "2A041": 7.2}


def _workbook(path: Path, sheet: str, rows: list[tuple[str | int | float, ...]]) -> None:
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


def _geo(code: str) -> tuple[str, str]:
    """Undivided communes are published on their commune row."""
    return (code[:5], "COM") if code.endswith("0000") else (code, "IRIS")


def _melodi(path: Path, member: str, theme: str, measures: dict[str, list[int]]) -> None:
    _, totals, overrides, _ = correlations.CENSUS[theme]
    columns = list(totals)
    lines = [";".join(["GEO", "GEO_OBJECT", "TIME_PERIOD", *columns, "OBS_VALUE"])]

    def line(geo: str, kind: str, period: str, cells: dict[str, str], value: str) -> str:
        return ";".join([geo, kind, period, *(cells[c] for c in columns), value])

    for name, values in measures.items():
        cells = totals | overrides[name]
        for (code, *_), value in zip(IRIS, values, strict=True):
            text = f"{value},0" if code == "350010001" else str(value)
            lines.append(line(*_geo(code), "2023", cells, text))
            # Another vintage never contributes.
            lines.append(line(*_geo(code), "2018", cells, "99999"))
    # A subdivided commune's total row is not an IRIS observation.
    lines.append(line("35001", "COM", "2023", totals, "99999"))
    with ZipFile(path, "w") as archive:
        archive.writestr(f"{member}_data.csv", "\n".join(lines) + "\n")
        archive.writestr(f"meta_{member}_data.csv", "ignored")


def _raw(root: Path) -> Path:
    raw = root / "data/raw/france"
    raw.mkdir(parents=True)
    pops = [row[4] for row in IRIS]
    _melodi(
        raw / "fr1_population_2023_melodi.zip",
        "DS_RP_POPULATION_PRINC_IRIS_2023",
        "population",
        {"population": pops, "elderly": ELDERLY, "immigrants": IMMIGRANTS},
    )
    _melodi(
        raw / "fr1_employment_2023_melodi.zip",
        "DS_RP_EMPLOI_LR_PRINC_IRIS_2023",
        "employment",
        {
            "working_age": WORKING_AGE,
            "active": ACTIVE,
            "employed": EMPLOYED,
            "unemployed": UNEMPLOYED,
        },
    )
    _melodi(
        raw / "fr1_housing_2023_melodi.zip",
        "DS_RP_LOGEMENT_PRINC_IRIS_2023",
        "housing",
        {"main_residences": MAIN_RESIDENCES, "no_car": NO_CAR, "hlm": HLM},
    )
    with ZipFile(raw / "fr1_filosofi_disposable_2021.zip", "w") as archive:
        rows = [f"{code};{value}" for (code, *_), value in zip(IRIS, INCOME, strict=True)]
        archive.writestr("BASE_TD_FILO_IRIS_2021_DISP.csv", "IRIS;DISP_MED21\n" + "\n".join(rows))
        archive.writestr("meta_BASE_TD_FILO_IRIS_2021_DISP.csv", "ignored")
    with ZipFile(raw / "fr1_bpe_counts_2025.zip", "w") as archive:
        archive.writestr(
            "ds_bpe_iris_2025_geo_2025.csv",
            "GEO;FACILITY_TYPE;OBS_VALUE\n"
            "350010001;B104;2\n350010002;D307;1\n350010001;X999;5\n35001_IND;B104;1\n"
            "2A004_IND;B104;2\n2A0410101;A206;3\n350020000;C107;1\n",
        )
    apl = [("Accessibilité potentielle localisée",)] + [("",)] * 7
    apl.append(("Code commune INSEE", "Libellé", "APL aux médecins généralistes"))
    apl.append(("", "", "consultations par an et par habitant"))
    apl.extend((code, f"Commune {code}", value) for code, value in APL.items())
    apl.append(("1001", "Commune 01001", "2.8"))
    _workbook(raw / "fr1_apl.xlsx", "APL 2024", apl)

    crime = []
    first = correlations.CRIME_CATEGORIES[0]
    for code, (people, counts) in CRIME.items():
        for name, count in zip(correlations.CRIME_CATEGORIES, counts, strict=True):
            crime.append((2025, name, "Infraction", code, people, count, "diff"))
        # Another year, another category and another counting unit never contribute.
        crime.append((2024, first, "Infraction", code, people, 99, "diff"))
        crime.append((2025, "Cambriolages de logement", "Infraction", code, people, 99, "diff"))
        crime.append((2025, first, "Victime", code, people, 99, "diff"))
    # 2A004 has an unpublished category, so it has no rate.
    statuses = ("diff", "ndiff", "diff")
    for name, status in zip(correlations.CRIME_CATEGORIES, statuses, strict=True):
        crime.append((2025, name, "Infraction", "2A004", 200, 3, status))
    pd.DataFrame(
        crime,
        columns=[
            "annee", "indicateur", "unite_de_compte", "CODGEO_2026", "insee_pop", "nombre",
            "est_diffuse",
        ],
    ).to_parquet(raw / "fr1_crime_2025.parquet")  # fmt: skip

    moves = [
        "MOD,DATE_EFF,TYPECOM_AV,COM_AV,LIBELLE_AV,TYPECOM_AP,COM_AP,LIBELLE_AP",
        "10,2023-03-01,COM,2A004,C,COM,2A004,C bis",
        "21,2023-06-01,COM,35002,B,COM,35002,B",
        "32,2024-01-01,COM,2A099,X,COM,2A041,D",
        "32,2024-01-01,COM,2A041,D,COM,2A041,D",
    ]
    moves += [
        "21,2024-01-01,COM,60054,Old,COM,60054,Beaumont",
        "21,2024-01-01,COM,60054,Old,COM,60694,Hauts-Talican",
        "10,2025-01-01,COM,35003,E,COM,35003,E bis",
    ]
    (raw / "fr1_cog_movements_2025.csv").write_text("\n".join(moves) + "\n")
    later = [*moves, "31,2026-01-01,COM,35077,Y,COM,35078,Z"]
    (raw / "fr1_cog_movements_2026.csv").write_text("\n".join(later) + "\n")

    pm = raw / "pm25"
    pm.mkdir()
    lines = ["geocode_commune,date_mesure,polluant,valeur"]
    lines += [f"{code},2024-01-01,PM2.5,{value}" for code, value in PM25.items()]
    lines += ["35001,2023-01-01,PM2.5,99", "35001,2024-01-01,NO2,20", "60054,2024-01-01,PM2.5,7.5"]
    data = ("\n".join(lines) + "\n").encode()
    digest = hashlib.sha256(data).hexdigest()
    name = f"2026-12-03-{digest}.csv"
    (pm / name).write_bytes(data)
    (pm / "latest.json").write_text(
        json.dumps(
            {"name": "INERIS", "year": 2024, "resolution": "commune",
             "file": name, "sha256": digest}
        )
    )
    return raw


def _service(db: duckdb.DuckDBPyConnection) -> None:
    db.execute(
        "CREATE TEMP TABLE area_service (mode VARCHAR, iris_code VARCHAR, commune VARCHAR, "
        "region VARCHAR, urban_rural VARCHAR, population DOUBLE, fedi_score DOUBLE, "
        "stops_per_1k DOUBLE, trips_per_capita DOUBLE, sqi DOUBLE, weekday DOUBLE)"
    )
    rows = []
    for mode in ("bus", "all"):
        for code, commune, region, ur, pop, fedi, stops, weekday, sqi in IRIS:
            if mode == "all" and code == ALL_MODE_MISSING_SQI:
                sqi = None
            trips = weekday / pop
            rows.append((mode, code, commune, region, ur, pop, fedi, stops, trips, sqi, weekday))
    db.executemany("INSERT INTO area_service VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)


@pytest.fixture
def prepared(tmp_path: Path) -> Iterator[tuple[duckdb.DuckDBPyConnection, SecondEvidence]]:
    _raw(tmp_path)
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        yield db, evidence


def _payload(
    db: duckdb.DuckDBPyConnection,
    section: str,
    mode: str = "bus",
    region: str = "all",
    ur: str = "all",
) -> dict:
    (text,) = db.execute(
        "SELECT payload FROM corr_section_stats WHERE section_id = ? AND mode = ? "
        "AND region = ? AND urban_rural = ?",
        [section, mode, region, ur],
    ).fetchone()
    return json.loads(text)


def _publish(
    db: duckdb.DuckDBPyConnection, scope: Scope, section: str, payload: dict,
) -> None:
    db.execute("""
        CREATE TABLE section_results (
            mode VARCHAR, region VARCHAR, urban_rural VARCHAR, section_id VARCHAR, stats JSON
        )
    """)
    db.execute(
        "INSERT INTO section_results VALUES (?, ?, ?, ?, ?)",
        [scope.mode, scope.region, scope.urban_rural, section, json.dumps(payload)],
    )
    warehouse.prepare_sections(db)
    for name in ("mode", "region", "urban_rural"):
        db.execute(f"SET VARIABLE verify_{name} = ?", [getattr(scope, name)])


def _pearson(xs: list, ys: list) -> tuple[int, float]:
    pairs = [(x, y) for x, y in zip(xs, ys, strict=True) if x is not None and y is not None]
    x, y = np.array(pairs, dtype=float).T
    return len(pairs), float(np.corrcoef(x, y)[0, 1])


def _share(numerators: list[int], denominators: list[int]) -> list[float | None]:
    return [n / d * 100 if d > 0 else None for n, d in zip(numerators, denominators, strict=True)]


POPULATION = [row[4] for row in IRIS]
FEDI = [row[5] for row in IRIS]
STOPS = [row[6] for row in IRIS]
TRIPS = [row[7] / row[4] for row in IRIS]
SQI = [row[8] for row in IRIS]
COMMUNE_TRIPS = {"35001": 4400 / 2300, "35002": 30 / 300, "2A004": 100 / 200, "2A041": 1100 / 1000}
COMMUNE_SQI = {"35001": 150000 / 2300, "35002": 20.0, "2A004": 30.0, "2A041": 51.0}


@pytest.mark.parametrize(
    ("section", "xs", "ys"),
    [
        ("b5_frequency_deprivation", FEDI, SQI),
        ("d1_coverage_deprivation", FEDI, STOPS),
        ("d2_coverage_unemployment", _share(UNEMPLOYED, ACTIVE), TRIPS),
        ("d3_coverage_car", _share(NO_CAR, MAIN_RESIDENCES), TRIPS),
        ("d4_coverage_elderly", _share(ELDERLY, POPULATION), TRIPS),
        ("d5_coverage_income", [22000, 19500.5, 24000, None, 21000, 20000, 26000], TRIPS),
        ("d9b_employment_access", _share(EMPLOYED, WORKING_AGE), TRIPS),
        ("f3_ethnic_access", _share(IMMIGRANTS, POPULATION), STOPS),
    ],
)
def test_iris_correlations_match_hand_pairs(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence], section: str, xs: list, ys: list
) -> None:
    db, evidence = prepared
    assert not evidence.blocked
    n, r = _pearson(xs, ys)
    payload = _payload(db, section)
    assert payload["n"] == n
    assert payload["r"] == pytest.approx(r, abs=1e-12)
    t = r * sqrt((n - 2) / (1 - r * r))
    assert payload["p_value"] == pytest.approx(2 * stats.t.sf(abs(t), n - 2), abs=1e-12)
    assert "unavailable" not in payload


def test_expected_pair_counts_reflect_missing_and_suppressed_inputs(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    # F-EDI missing on one IRIS; zero active residents; Filosofi 's'.
    expected = {
        "d1_coverage_deprivation": 6, "d2_coverage_unemployment": 6,
        "d5_coverage_income": 6, "d9e_barriers_access": 4, "d4_coverage_elderly": 7,
    }
    assert {section: _payload(db, section)["n"] for section in expected} == expected


def test_social_housing_sub_statistics(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    n, r = _pearson(_share(HLM, MAIN_RESIDENCES), TRIPS)
    social = _payload(db, "d9e_barriers_access")["social_housing"]
    assert (social["n"], social["r"]) == (n, pytest.approx(r, abs=1e-12))


def test_barriers_counts_unlocated_arrondissement_equipment(tmp_path: Path) -> None:
    raw = _raw(tmp_path)
    archive_path = raw / "fr1_bpe_counts_2025.zip"
    with ZipFile(archive_path) as archive:
        member = archive.namelist()[0]
        contents = archive.read(member).decode()
    with ZipFile(archive_path, "w") as archive:
        archive.writestr(
            member, contents + "751170101;D307;2\n75117_IND;D307;3\n75056_IND;D307;1\n"
            "132010101;D307;1\n13201_IND;D307;6\n",
        )
    with duckdb.connect() as db:
        _service(db)
        db.execute("""
            INSERT INTO area_service VALUES
                ('bus', '751170101', '75056', 'ile-de-france', 'urban', 100, 0, 1, 0.2, 40, 20),
                ('bus', '751180101', '75056', 'ile-de-france', 'urban', 100, 0, 1, 0.3, 40, 30),
                ('bus', '132010101', '13055', 'provence-alpes-cote-d-azur', 'urban',
                    100, 0, 1, 0.3, 40, 30),
                ('bus', '132020101', '13055', 'provence-alpes-cote-d-azur', 'urban',
                    100, 0, 1, 0.4, 40, 40)
        """)
        prepare(db, tmp_path, SecondEvidence())
        pairs = db.execute("""
            SELECT key, xv, yv FROM corr_pairs WHERE section_id = 'd9e_barriers_access'
            AND mode = 'bus' AND scope_region = 'all' AND scope_type = 'all'
        """).fetchall()
        payload = _payload(db, "d9e_barriers_access")
    counts = BPE | {"75056": 6, "13055": 7}
    trips = COMMUNE_TRIPS | {"75056": 0.25, "13055": 0.35}
    assert {key: (x, y) for key, x, y in pairs} == {c: (counts[c], trips[c]) for c in counts}
    n, r = _pearson(list(counts.values()), [trips[code] for code in counts])
    assert (payload["n"], payload["r"]) == (n, pytest.approx(r, abs=1e-12))


def test_commune_correlations_use_whole_commune_service_and_stable_codes(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    # 2A041 absorbed 2A099 on 2024-01-01, after the APL code vintage.
    communes = ("35001", "35002", "2A004")
    n, r = _pearson([APL[c] for c in communes], [COMMUNE_TRIPS[c] for c in communes])
    health = _payload(db, "d9a_health_access")
    assert (health["n"], health["r"]) == (n, pytest.approx(r, abs=1e-12))

    # 2A004 has an unpublished category; the 2024 merger is outside 2025-2026.
    communes = ("35001", "35002", "2A041")
    rates = [1000 * (sum(CRIME[c][1]) / CRIME[c][0]) for c in communes]
    n, r = _pearson(rates, [COMMUNE_SQI[c] for c in communes])
    crime = _payload(db, "d9c_crime_access")
    assert (crime["n"], crime["r"]) == (n, pytest.approx(r, abs=1e-12))

    # In all mode, 35001 has an IRIS without SQI, so it has no commune SQI.
    crime = _payload(db, "d9c_crime_access", mode="all")
    assert (crime["n"], crime["r"]) == (2, None)
    assert crime["unavailable"]["r"]


def test_health_and_crime_resolve_published_arrondissements_independently(tmp_path: Path) -> None:
    raw = _raw(tmp_path)
    _workbook(raw / "fr1_apl.xlsx", "APL 2024", [
        ("Code commune INSEE", "APL aux médecins généralistes"),
        ("75056", 2), ("75101", 5), ("75103", ""), ("13201", 4),
    ])
    pd.DataFrame(
        [
            (2025, category, "Infraction", code, 1000, count, status)
            for code, count, status in (
                ("75056", 2, "diff"), ("75101", 3, "ndiff"), ("75102", 4, "diff"),
                ("13201", 5, "diff"),
            )
            for category in correlations.CRIME_CATEGORIES
        ],
        columns=["annee", "indicateur", "unite_de_compte", "CODGEO_2026",
                 "insee_pop", "nombre", "est_diffuse"],
    ).to_parquet(raw / "fr1_crime_2025.parquet")
    with duckdb.connect() as db:
        _service(db)
        db.execute("""
            INSERT INTO area_service VALUES
                ('bus', '751010101', '75056', 'ile-de-france', 'urban', 100, 0, 1, 1, 20, 100),
                ('bus', '751010102', '75056', 'ile-de-france', 'rural', 300, 0, 1, 3, 40, 900),
                ('bus', '751020101', '75056', 'ile-de-france', 'urban', 100, 0, 1, 2, 50, 200),
                ('bus', '751030101', '75056', 'ile-de-france', 'urban', 100, 0, 1, 4, 60, 400),
                ('bus', '751040101', '75056', 'ile-de-france', 'urban', 100, 0, 1, 5, 70, 500),
                ('bus', '693810101', '69123', 'auvergne-rhone-alpes', 'urban',
                    100, 0, 1, 1, 20, 100),
                ('bus', '132010101', '13055', 'provence-alpes-cote-d-azur', 'urban',
                    100, 0, 1, 2, 30, 200)
        """)
        prepare(db, tmp_path, SecondEvidence())
        pairs = db.execute("""
            SELECT section_id, key, xv, yv FROM corr_pairs
            WHERE mode = 'bus' AND scope_region = 'ile-de-france' AND scope_type = 'urban'
              AND section_id IN (?, ?)
        """, [correlations.D9A, correlations.D9C]).fetchall()
        assert len(pairs) == 4
        assert {(section, key): (x, y) for section, key, x, y in pairs} == {
            (correlations.D9A, "75101"): (5, 2.5),
            (correlations.D9A, "75056"): (2, 3),
            (correlations.D9C, "75102"): (12, 50),
            (correlations.D9C, "75056"): (6, pytest.approx(320 / 7)),
        }
        missing = db.execute("""
            SELECT period, local, code, value, reason FROM corr_commune_observations
            WHERE local IN ('75103', '75101', '69381') AND reason IS NOT NULL
            ORDER BY period, local
        """).fetchall()
        assert [(period, local, code, value) for period, local, code, value, _ in missing] == [
            ("apl", "69381", None, None), ("apl", "75103", "75103", None),
            ("crime", "69381", None, None), ("crime", "75101", "75101", None),
        ]
        marseille = db.execute("""
            SELECT period, code, value FROM corr_commune_observations WHERE local = '13201'
            ORDER BY period
        """).fetchall()
        assert marseille == [("apl", "13201", 4), ("crime", "13201", 15)]


def test_environment_follows_the_commune_crosswalk(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    # INERIS already uses 2024 codes, including 35002 after its 2023 change.
    sqi = COMMUNE_SQI.copy()
    n, r = _pearson([PM25[c] for c in sqi], list(sqi.values()))
    environment = _payload(db, "d9d_environment_access")
    assert environment["n_communes"] == n
    assert environment["r"] == pytest.approx(r, abs=1e-12)
    assert "p_value" not in environment

    # Only IRIS with SQI in scope enter the population weights.
    sqi["35001"] = (80 * 1000 + 60 * 500) / 1500
    n, r = _pearson([PM25[c] for c in sqi], list(sqi.values()))
    environment = _payload(db, "d9d_environment_access", mode="all")
    assert (environment["n_communes"], environment["r"]) == (n, pytest.approx(r, abs=1e-12))


def test_pm25_uses_2025_geography_and_keeps_60054(tmp_path: Path) -> None:
    raw = _raw(tmp_path)
    with (raw / "fr1_cog_movements_2025.csv").open("a") as movements:
        movements.write("32,2025-01-01,COM,35002,B,COM,35001,A\n")
        movements.write("32,2025-01-01,COM,35001,A,COM,35001,A\n")
        movements.write("21,2024-06-01,COM,2A004,C,COM,2A004,C\n")
    _area_weights(raw, "35001,3\n35002,1\n")
    # The later history is unnecessary for PM2.5. It may revise older movements.
    (raw / "fr1_cog_movements_2026.csv").unlink()
    folder = raw / "cog_movements"
    folder.mkdir()
    data = (raw / "fr1_cog_movements_2025.csv").read_bytes()
    (folder / "old.csv").write_bytes(data)
    (folder / "latest.json").write_text(json.dumps({
        "file": "old.csv", "year": 2024, "sha256": hashlib.sha256(data).hexdigest(),
    }))
    with duckdb.connect() as db:
        _service(db)
        db.execute("""
            INSERT INTO area_service VALUES
                ('bus', '600540000', '60054', 'hauts-de-france', 'rural', 100, 0, 1, 1, 40, 100)
        """)
        correlations._tables(db)
        evidence = SecondEvidence()
        correlations._pm25(db, tmp_path, raw, evidence)
        values = db.execute("""
            SELECT iris_code, commune, value FROM corr_pm25
            WHERE iris_code IN ('600540000', '350020000', '2A0040000') ORDER BY iris_code
        """).fetchall()
    assert values == [
        ("2A0040000", None, None), ("350020000", "35001", 8.75), ("600540000", "60054", 7.5),
    ]
    assert "data/raw/france/fr1_cog_movements_2025.csv" in evidence.inputs


def test_stability_windows_require_the_2026_release(tmp_path: Path) -> None:
    raw = _raw(tmp_path)
    (raw / "fr1_cog_movements_2026.csv").unlink()
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        assert _payload(db, "d9d_environment_access")["n_communes"] == 4
    assert set(evidence.blocked) == {
        "d9a_health_access:$.r", "d9a_health_access:$.n",
        "d9c_crime_access:$.r", "d9c_crime_access:$.n",
    }
    assert all("fr1_cog_movements_2026.csv" in reason for reason in evidence.blocked.values())


@pytest.mark.parametrize("effective_date", ["2025-01-01", "2027-01-01"])
def test_stability_windows_reject_mislabeled_cog_release(
    tmp_path: Path, effective_date: str,
) -> None:
    raw = _raw(tmp_path)
    required = raw / "fr1_cog_movements_2026.csv"
    if effective_date == "2025-01-01":
        required.write_bytes((raw / "fr1_cog_movements_2025.csv").read_bytes())
    else:
        required.write_text(required.read_text().replace("2026-01-01", effective_date))
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        assert _payload(db, "d9d_environment_access")["n_communes"] == 4
    assert set(evidence.blocked) == {
        "d9a_health_access:$.r", "d9a_health_access:$.n",
        "d9c_crime_access:$.r", "d9c_crime_access:$.n",
    }
    for reason in evidence.blocked.values():
        assert required.name in reason and "2026-01-01" in reason and effective_date in reason


def test_pm25_cog_release_validates_snapshot_contents(tmp_path: Path) -> None:
    raw = _raw(tmp_path)
    folder = raw / "cog_movements"
    folder.mkdir()
    path = folder / "mislabeled.csv"
    path.write_text((raw / "fr1_cog_movements_2026.csv").read_text())
    (folder / "latest.json").write_text(json.dumps({
        "file": path.name, "year": 2025, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }))
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
    assert set(evidence.blocked) == {
        "d9d_environment_access:$.r", "d9d_environment_access:$.n_communes",
        "d9d_environment_access:$.pm25_unavailable_reasons",
    }
    for reason in evidence.blocked.values():
        assert path.name in reason and "2025-01-01" in reason and "2026-01-01" in reason


def test_stability_windows_include_changes_on_2026_release_day(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    assert db.execute("""
        SELECT period, code FROM corr_affected
        WHERE code IN ('35077', '35078') ORDER BY period, code
    """).fetchall() == [("apl", "35077"), ("apl", "35078"), ("crime", "35077"), ("crime", "35078")]


def _merger_inputs(tmp_path: Path, absorbed_pm25: float | None) -> Path:
    raw = _raw(tmp_path)
    with (raw / "fr1_cog_movements_2025.csv").open("a") as movements:
        movements.write("32,2025-01-01,COM,01187,Haut Valromey,COM,01187,Haut Valromey\n")
        movements.write("32,2025-01-01,COM,01330,Ruffieu,COM,01187,Haut Valromey\n")
    folder = raw / "pm25"
    receipt = folder / "latest.json"
    source = json.loads(receipt.read_text())
    snapshot = folder / source["file"]
    with snapshot.open("a") as stream:
        stream.write("01187,2024-01-01,PM2.5,8\n")
        if absorbed_pm25 is not None:
            stream.write(f"01330,2024-01-01,PM2.5,{absorbed_pm25}\n")
    source["sha256"] = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    receipt.write_text(json.dumps(source))
    return raw


def _merger_service(db: duckdb.DuckDBPyConnection) -> None:
    _service(db)
    db.execute("""
        INSERT INTO area_service VALUES
            ('bus', '011870000', '01187', 'auvergne-rhone-alpes', 'rural',
             100, 0, 1, 1, 40, 100),
            ('bus', '013300000', '01330', 'auvergne-rhone-alpes', 'rural',
             100, 0, 1, 1, 60, 100)
    """)


def _area_weights(raw: Path, rows: str) -> Path:
    path = raw / "fr1_commune_areas_2024.csv"
    path.write_text(f"CODGEO,SUPERF\n{rows}")
    receipt = raw / "commune_areas/latest.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({
        "csv_file": path.name, "csv_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }))
    return path


@pytest.mark.parametrize(
    ("populations", "areas", "absorbed_pm25", "expected", "reason"),
    [
        ([("01187", 100), ("01330", 300)], "01187,3\n01330,1\n", 12, 11, None),
        ([("01187", 100)], "01187,3\n01330,1\n", 12, 9, None),
        (None, "01187,3\n01330,1\n", 12, 9, None),
        ([("01187", 100), ("01330", 0)], "01187,3\n01330,1\n", 12, 8, None),
        ([("01187", 0), ("01330", 0)], "01187,3\n01330,1\n", 12, 9, None),
        ([("01187", 100), ("01187", 200), ("01330", 300)], "01187,3\n01330,1\n", 12, 9, None),
        ([], "01330,1\n", 12, None,
         "Complete pre-merger population or area weights are unavailable."),
        ([("01187", 100), ("01330", 0)], "01187,3\n01330,1\n", None, None,
         "INERIS PM₂.₅ is missing at least one predecessor concentration."),
    ],
)
def test_pm25_merger_requires_complete_predecessor_inputs(
    tmp_path: Path, populations: list[tuple[str, int]] | None, areas: str,
    absorbed_pm25: float | None, expected: float | None, reason: str | None,
) -> None:
    raw = _merger_inputs(tmp_path, absorbed_pm25)
    if populations or populations is None:
        rows = (
            [("CODGEO", "PMUN21"), *populations]
            if populations is not None else [("CODGEO", "DENS7"), ("01187", 5)]
        )
        _workbook(
            raw / "grille_densite_7_niveaux_2024.xlsx", "Grille_Densite",
            [("",)] * 4 + rows,
        )
    _area_weights(raw, areas)
    with duckdb.connect() as db:
        _merger_service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        rows = db.execute("""
            SELECT iris_code, commune, value, reason FROM corr_pm25
            WHERE iris_code IN ('011870000', '013300000') ORDER BY iris_code
        """).fetchall()
        assert rows == [(iris, "01187", expected, reason) for iris in ("011870000", "013300000")]
        environment = _payload(db, correlations.D9D)
        assert environment["n_communes"] == (4 if expected is None else 5)
        assert environment["pm25_unavailable_reasons"] == ({reason: 2} if reason else {})
        if reason:
            scope = Scope("bus", "all", "all")
            metric = next(
                m for m in correlations.SECTION_METRICS
                if m.key == f"{correlations.D9D}:$.pm25_unavailable_reasons"
            )
            _publish(db, scope, correlations.D9D, {"pm25_unavailable_reasons": {reason: 2}})
            reference = query_section(db, metric.second, metric)
            actual = warehouse.section_observation(db, metric, scope)
            assert compare_section("a", metric, actual, reference, scope=scope).status == "PASS"
            db.execute(
                "UPDATE section_results SET stats = ?",
                [json.dumps({"pm25_unavailable_reasons": {}})],
            )
            actual = warehouse.section_observation(db, metric, scope)
            assert compare_section("a", metric, actual, reference, scope=scope).status == "FAIL"


def test_pm25_verifier_rejects_a_single_predecessor_reading(tmp_path: Path) -> None:
    raw = _merger_inputs(tmp_path, 12)
    _area_weights(raw, "01187,1\n01330,3\n")
    section = correlations.D9D
    metric = next(m for m in correlations.SECTION_METRICS if m.key == f"{section}:$.r")
    scope = Scope("bus", "all", "all")
    xs = [PM25[code] for code in COMMUNE_SQI]
    ys = [*COMMUNE_SQI.values(), 50]
    with duckdb.connect() as db:
        _merger_service(db)
        prepare(db, tmp_path, SecondEvidence())
        _, r = _pearson([*xs, 11], ys)
        _publish(db, scope, section, {"r": round(r, 4)})
        expected = query_section(db, metric.second, metric)
        actual = warehouse.section_observation(db, metric, scope)
        assert compare_section("a", metric, actual, expected, scope=scope).status == "PASS"
        for single_predecessor in (8, 12):
            _, r = _pearson([*xs, single_predecessor], ys)
            db.execute("UPDATE section_results SET stats = ?", [json.dumps({"r": round(r, 4)})])
            actual = warehouse.section_observation(db, metric, scope)
            assert compare_section("a", metric, actual, expected, scope=scope).status == "FAIL"


@pytest.mark.parametrize("integrity", ["tampered", "no receipt"])
def test_pm25_verifier_blocks_unverified_area_weights(tmp_path: Path, integrity: str) -> None:
    raw = _merger_inputs(tmp_path, 12)
    area_csv = _area_weights(raw, "01187,3\n01330,1\n")
    if integrity == "tampered":
        area_csv.write_text("CODGEO,SUPERF\n01187,1\n01330,3\n")
    else:
        (raw / "commune_areas/latest.json").unlink()
    with duckdb.connect() as db:
        _merger_service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        assert db.execute("SELECT count(*) FROM corr_pm25").fetchone() == (0,)
    assert set(evidence.blocked) == {
        f"{correlations.D9D}:$.{field}" for field in ("r", "n_communes", "pm25_unavailable_reasons")
    }
    for reason in evidence.blocked.values():
        assert ("SHA-256" if integrity == "tampered" else "latest.json") in reason


@pytest.mark.parametrize(
    ("section", "field", "published"),
    [
        ("d1_coverage_deprivation", "n", {"r": None, "n": 0}),
        ("d9d_environment_access", "n_communes", {"r": None, "n_communes": 0}),
        ("d9e_barriers_access", "social_housing.n", {"social_housing": {"r": None, "n": 0}}),
    ],
)
def test_empty_scope_published_counts_match_reference_zero(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
    section: str, field: str, published: dict,
) -> None:
    db, _ = prepared
    scope = Scope("bus", "normandie", "all")
    metric = next(m for m in correlations.SECTION_METRICS if m.key == f"{section}:$.{field}")
    _publish(db, scope, section, published)
    expected = query_section(db, metric.second, metric)
    assert expected.present and expected.value == 0
    actual = warehouse.section_observation(db, metric, scope)
    assert compare_section("a", metric, actual, expected, scope=scope).status == "PASS"
    db.execute("UPDATE section_results SET stats = json_merge_patch(stats, ?)", [json.dumps(
        {"social_housing": {"n": None}} if field == "social_housing.n" else {field: None}
    )])
    actual = warehouse.section_observation(db, metric, scope)
    assert compare_section("a", metric, actual, expected, scope=scope).status == "FAIL"


@pytest.mark.parametrize(
    ("section", "field", "scope", "published", "without_field_reason"),
    [
        (
            "d9d_environment_access", "$.r", Scope("bus", "all", "rural"),
            {"r": None, "unavailable": {"r": "At least three matched communes required."}},
            {"r": None, "reason": "At least three matched communes required."},
        ),
        (
            "d9e_barriers_access", "$.social_housing.r", Scope("bus", "corse", "urban"),
            {"social_housing": {"r": None, "unavailable": {"r": "Too few HLM pairs."}}},
            {"social_housing": {"r": None}, "unavailable": {"r": "Too few HLM pairs."}},
        ),
    ],
)
def test_two_pair_correlations_require_published_field_reasons(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
    section: str,
    field: str,
    scope: Scope,
    published: dict,
    without_field_reason: dict,
) -> None:
    db, _ = prepared
    metric = next(m for m in correlations.SECTION_METRICS if m.key == f"{section}:{field}")
    stats = _payload(db, section, scope.mode, scope.region, scope.urban_rural)
    if field == "$.r":
        assert stats["n_communes"] == 2
    else:
        assert stats["social_housing"]["n"] == 2
    for name in ("mode", "region", "urban_rural"):
        db.execute(f"SET VARIABLE verify_{name} = ?", [getattr(scope, name)])
    expected = query_section(db, metric.second, metric)
    db.execute("""
        CREATE TABLE section_results (
            mode VARCHAR, region VARCHAR, urban_rural VARCHAR, section_id VARCHAR, stats JSON
        )
    """)
    db.execute(
        "INSERT INTO section_results VALUES (?, ?, ?, ?, NULL)",
        [scope.mode, scope.region, scope.urban_rural, section],
    )
    warehouse.prepare_sections(db)
    for payload, status in ((published, "PASS"), (without_field_reason, "FAIL")):
        db.execute("UPDATE section_results SET stats = ?", [json.dumps(payload)])
        actual = warehouse.section_observation(db, metric, scope)
        assert compare_section("a", metric, actual, expected, scope=scope).status == status


def test_harness_prepares_area_before_correlations_when_discovered_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _raw(tmp_path)

    def prepare_area(db: duckdb.DuckDBPyConnection, *_: object) -> None:
        _service(db)

    monkeypatch.setattr(second, "metric_modules", lambda: iter((correlations, area)))
    monkeypatch.setattr(area, "prepare", prepare_area)
    with duckdb.connect() as db:
        evidence = second.prepare(db, "france", tmp_path)
        assert not {m.key for m in correlations.SECTION_METRICS} & evidence.blocked.keys()
        assert _payload(db, "d1_coverage_deprivation")["n"] == 6


def test_scopes_filter_iris_and_communes(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    n, r = _pearson(_share(ELDERLY[:3], POPULATION[:3]), TRIPS[:3])
    urban = _payload(db, "d4_coverage_elderly", region="bretagne", ur="urban")
    assert (urban["n"], urban["r"]) == (n, pytest.approx(r, abs=1e-12))

    # Two Corse IRIS have F-EDI: too few for r, and the reason is explicit.
    corse = _payload(db, "d1_coverage_deprivation", region="corse")
    assert (corse["n"], corse["r"], corse["p_value"]) == (2, None, None)
    assert corse["unavailable"]["r"] and corse["unavailable"]["p_value"]

    assert _payload(db, "d9a_health_access", region="bretagne")["n"] == 2
    empty = _payload(db, "f3_ethnic_access", region="normandie")
    assert (empty["n"], empty["r"]) == (0, None)


def test_section_metric_query_reads_value_and_reason(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    metrics = {metric.key: metric for metric in correlations.SECTION_METRICS}
    for name, value in (("mode", "bus"), ("region", "corse"), ("urban_rural", "all")):
        db.execute(f"SET VARIABLE verify_{name} = '{value}'")
    observed = query_section(db, metrics["d1_coverage_deprivation:$.r"].second,
                             metrics["d1_coverage_deprivation:$.r"])  # fmt: skip
    assert observed.present and observed.value is None and observed.reason
    social = metrics["d9e_barriers_access:$.social_housing.n"]
    # All three Corse IRIS have an HLM share and trips per capita.
    assert query_section(db, social.second, social).value == 3


def test_metric_declarations() -> None:
    keys = {metric.key for metric in correlations.SECTION_METRICS}
    assert len(keys) == len(correlations.SECTION_METRICS)
    for section in ("b5_frequency_deprivation", "d1_coverage_deprivation", "f3_ethnic_access"):
        assert {f"{section}:$.r", f"{section}:$.p_value", f"{section}:$.n"} <= keys
    assert "d9d_environment_access:$.n_communes" in keys
    assert "d9a_health_access:$.p_value" not in keys


def test_missing_source_blocks_only_its_sections(tmp_path: Path) -> None:
    raw = _raw(tmp_path)
    (raw / "fr1_apl.xlsx").unlink()
    (raw / "fr1_housing_2023_melodi.zip").unlink()
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        sections = {key.split(":")[0] for key in evidence.blocked}
        assert sections == {"d9a_health_access", "d3_coverage_car", "d9e_barriers_access"}
        assert set(evidence.blocked) >= {
            "d9e_barriers_access:$.social_housing.r",
            "d9e_barriers_access:$.social_housing.n",
        }
        assert "d9e_barriers_access:$.r" not in evidence.blocked
        assert all("DREES APL" in evidence.blocked[k] for k in evidence.blocked if "d9a" in k)
        assert _payload(db, "d9e_barriers_access")["n"] == 4


def test_duplicate_census_cells_block_the_theme(tmp_path: Path) -> None:
    raw = _raw(tmp_path)
    path = raw / "fr1_population_2023_melodi.zip"
    with ZipFile(path) as archive:
        member = next(name for name in archive.namelist() if not name.startswith("meta_"))
        text = archive.read(member).decode()
    with ZipFile(path, "w") as archive:
        archive.writestr(member, text + text.splitlines()[1] + "\n")
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
    assert "duplicate" in evidence.blocked["d4_coverage_elderly:$.r"]
    assert "f3_ethnic_access:$.n" in evidence.blocked


def test_missing_area_service_is_reported(tmp_path: Path) -> None:
    _raw(tmp_path)
    with duckdb.connect() as db, pytest.raises(ValueError, match="area_service"):
        prepare(db, tmp_path, SecondEvidence())


@pytest.mark.parametrize(("r", "n"), [(0.0, 10), (0.5, 10), (-0.83, 5), (0.2, 3), (0.999, 1000)])
def test_p_value_is_the_two_sided_t_test(r: float, n: int) -> None:
    t = r * sqrt((n - 2) / (1 - r * r))
    assert p_value(r, n) == pytest.approx(2 * stats.t.sf(abs(t), n - 2), rel=1e-9, abs=1e-15)


def test_p_value_edges() -> None:
    assert p_value(1.0, 5) == 0.0
    assert p_value(-1.0, 5) == 0.0
    assert p_value(0.5, 2) is None


def test_successors_follow_whole_mergers_and_block_other_changes() -> None:
    day = date(2024, 1, 1)
    events = [
        (date(2023, 3, 1), "10", "COM", "A", "COM", "A"),  # rename keeps the code
        (date(2023, 6, 1), "21", "COM", "B", "COM", "B"),  # territorial change
        (day, "32", "COM", "C", "COM", "D"),
        (day, "32", "COM", "D", "COM", "D"),
        (date(2024, 6, 1), "32", "COM", "D", "COM", "E"),  # chained merger
        (date(2024, 6, 1), "32", "COM", "E", "COM", "E"),
        (day, "34", "COMD", "F", "COM", "G"),  # retired subdivision
    ]
    successors = commune_successors(events)
    assert successors == {"B": None, "C": "E", "D": "E", "E": "E", "F": None}
    assert "A" not in successors


def test_successors_drop_a_merger_into_a_blocked_commune() -> None:
    day = date(2023, 6, 1)
    events = [
        (day, "32", "COM", "C", "COM", "D"),
        (day, "21", "COM", "D", "COM", "D"),
    ]
    assert commune_successors(events) == {"C": None, "D": None}


def test_merger_lineage_follows_original_communes_through_new_codes() -> None:
    first_day, second_day = date(2024, 7, 1), date(2025, 1, 1)
    successors, lineage = correlations._commune_lineage([
        (first_day, "32", "COM", "01001", "COM", "01010"),
        (first_day, "32", "COM", "01002", "COM", "01010"),
        (second_day, "32", "COM", "01010", "COM", "01020"),
        (second_day, "32", "COM", "01003", "COM", "01020"),
    ])
    assert set(successors.values()) == {"01020"}
    assert lineage["01020"] == {"01001", "01002", "01003"}


@pytest.mark.requires_data
def test_real_raw_readers() -> None:
    root = Path(__file__).resolve().parents[3]
    raw = root / "data/raw/france"
    needed = ("fr1_apl.xlsx", "fr1_crime_2025.parquet", "fr1_population_2023_melodi.zip")
    if not all((raw / name).is_file() for name in needed):
        pytest.skip("France raw inputs are not present")
    with duckdb.connect() as db:
        correlations._tables(db)
        correlations._apl(db, raw / "fr1_apl.xlsx")
        correlations._crime(db, raw / "fr1_crime_2025.parquet")
        _, totals, measures, _ = correlations.CENSUS["population"]
        with TemporaryDirectory() as scratch:
            correlations._census(
                db, raw / "fr1_population_2023_melodi.zip", totals, measures, Path(scratch)
            )
        apl = db.execute("SELECT count(*), count(gp_apl) FROM corr_apl").fetchone()
        crime = db.execute("SELECT count(*), count(crime_per_1k) FROM corr_crime").fetchone()
        (population,) = db.execute(
            "SELECT sum(value) FROM corr_census WHERE measure = 'population'"
        ).fetchone()
        evidence = SecondEvidence()
        crosswalk, _ = correlations._pm25_crosswalk(db, root, raw, evidence, 2024)
    assert apl[0] > 30_000 and apl[1] > 30_000
    assert crime[0] > 30_000 and crime[1] > 1_000
    # RP 2023 IRIS file covers France including the overseas departments.
    assert 64e6 < population < 70e6
    assert crosswalk.get("60054", "60054") == "60054"
