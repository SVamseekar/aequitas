"""Method C reads GP APL and SSMSI crime for ML rows from the raw published files."""

from datetime import date
from pathlib import Path
from zipfile import ZipFile

import duckdb
import pytest

from aequitas.verify.france.commune_rates import CommuneRates
from aequitas.verify.samples import RawSample, SourceRow, _check_ml_rates

CRIMES = (
    "Vols avec armes",
    "Vols violents sans arme",
    "Destructions et dégradations volontaires",
)


def _xlsx(path: Path, rows: list[tuple[object, ...]]) -> None:
    def cell(column: int, row: int, value: object) -> str:
        ref = f"{'ABC'[column]}{row}"
        if isinstance(value, str):
            return f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>'
        return f'<c r="{ref}"><v>{value}</v></c>'

    body = "".join(
        f'<row r="{n}">{"".join(cell(i, n, v) for i, v in enumerate(values))}</row>'
        for n, values in enumerate(rows, 1)
    )
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with ZipFile(path, "w") as book:
        book.writestr("xl/workbook.xml", (
            f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets>'
            '<sheet name="APL 2024" sheetId="1" r:id="r1"/></sheets></workbook>'
        ))
        book.writestr("xl/_rels/workbook.xml.rels", (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="r1" Target="worksheets/sheet1.xml" Type="worksheet"/>'
            "</Relationships>"
        ))
        book.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{ns}"><sheetData>{body}</sheetData></worksheet>',
        )


@pytest.fixture
def raw_root(tmp_path: Path) -> Path:
    raw = tmp_path / "data/raw/france"
    raw.mkdir(parents=True)
    (raw / "fr1_cog_2025.csv").write_text(
        '"TYPECOM","COM"\n"COM","75056"\n"ARM","75109"\n"COM","06088"\n"COMD","99999"\n'
        '"COM","01001"\n',
        encoding="utf-8",
    )
    _xlsx(raw / "fr1_apl.xlsx", [
        ("Code commune INSEE", "APL aux médecins généralistes"),
        ("75056", 9.0), ("75109", 4.5), ("06088", 4.861), ("01001", 1.9),
    ])
    rows = [
        (code, name, count, population, flag)
        for code, population, counts, flag in (
            ("75109", 1000, (1, 2, 3), "diff"),
            ("75056", 9000, (90, 90, 90), "diff"),
            ("06088", 2000, (10, 20, 30), "diff"),
            ("01001", 800, (1, 1, 1), "ndiff"),
        )
        for name, count in zip(CRIMES, counts, strict=True)
    ]
    db = duckdb.connect()
    db.execute(
        "CREATE TABLE c (CODGEO_2026 VARCHAR, indicateur VARCHAR, nombre INT, insee_pop INT, "
        "est_diffuse VARCHAR, annee INT, unite_de_compte VARCHAR)"
    )
    db.executemany("INSERT INTO c VALUES (?, ?, ?, ?, ?, 2025, 'Infraction')", rows)
    db.execute(f"COPY c TO '{raw / 'fr1_crime_2025.parquet'}'")
    for year in (2025, 2026):
        (raw / f"fr1_cog_movements_{year}.csv").write_text(
            "MOD,DATE_EFF,TYPECOM_AV,COM_AV,TYPECOM_AP,COM_AP\n"
            f"10,{year}-01-01,COM,12345,COM,12345\n",
            encoding="utf-8",
        )
    return tmp_path


def test_arrondissement_iris_reads_arrondissement_rows(raw_root: Path) -> None:
    rates = CommuneRates(raw_root)
    assert rates.value("751093404", "gp_apl") == (4.5, None)
    assert rates.value("751093404", "crime_per_1k") == (6.0, None)
    assert rates.value("060880101", "crime_per_1k") == (30.0, None)


@pytest.mark.parametrize(("iris", "field", "reason"), [
    ("999990101", "gp_apl", "not a commune or arrondissement in fr1_cog_2025.csv"),
    ("010010000", "crime_per_1k", "does not publish all three offence counts"),
])
def test_uncovered_rows_give_a_reason(
    raw_root: Path, iris: str, field: str, reason: str,
) -> None:
    value, why = CommuneRates(raw_root).value(iris, field)
    assert value is None
    assert reason in why


def test_merged_commune_is_not_comparable(raw_root: Path) -> None:
    (raw_root / "data/raw/france/fr1_cog_movements_2026.csv").write_text(
        "MOD,DATE_EFF,TYPECOM_AV,COM_AV,TYPECOM_AP,COM_AP\n32,2026-01-01,COM,06999,COM,06088\n",
        encoding="utf-8",
    )
    value, why = CommuneRates(raw_root).value("060880101", "gp_apl")
    assert value is None
    assert "movement" in why


def test_missing_raw_file_gives_a_reason(tmp_path: Path) -> None:
    value, why = CommuneRates(tmp_path).value("060880101", "gp_apl")
    assert value is None
    assert "fr1_cog_2025.csv" in why


def _sample(iris: str, gp_apl: float, crime: float) -> RawSample:
    return RawSample(
        country="france", kind="ml", sample_id=iris, row_key=iris,
        reference_weekday=date(2026, 12, 8), selected_for="fixture", reviewed_by="Reviewer",
        reviewed_on=date(2026, 12, 9),
        source_rows=[SourceRow(file="raw.csv", key="0", sha256="0" * 64, fields=["gp_apl"])],
        expected={"gp_apl": gp_apl, "crime_per_1k": crime}, arithmetic={},
    )


def test_ml_rates_compare_warehouse_and_worksheet_with_raw(raw_root: Path) -> None:
    db = duckdb.connect()
    db.execute(
        "CREATE TABLE iris_service_by_mode AS SELECT 'bus' AS mode, '060880101' AS iris_code, "
        "4.861 AS gp_apl, 31.0 AS crime_per_1k"
    )
    checks = _check_ml_rates(db, _sample("060880101", 4.861, 30.0), CommuneRates(raw_root))
    assert {c.metric.rsplit(":", 1)[1]: c.status for c in checks} == {
        "gp_apl": "PASS", "crime_per_1k": "FAIL",
    }
    wrong = _check_ml_rates(db, _sample("060880101", 4.0, 31.0), CommuneRates(raw_root))
    assert [c.status for c in wrong] == ["FAIL", "FAIL"]
