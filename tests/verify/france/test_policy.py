"""Hand-built France A-POLICY fixtures: appraisal closed form, scopes, AOM tiers and H6 nulls."""

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZipFile

import duckdb
import numpy as np
import pandas as pd
import pytest

from aequitas.verify import warehouse
from aequitas.verify.compare import SectionObservation, compare_section, query_section
from aequitas.verify.france import policy
from aequitas.verify.france.policy import (
    G5,
    J1,
    J2,
    J3,
    PS5,
    SCENARIO_SECTIONS,
    governance_tier,
    prepare,
    weighted_median,
)
from aequitas.verify.registry import Scope, section_metrics
from aequitas.verify.second import SecondEvidence

REPO = Path(__file__).resolve().parents[3]

# Cited france.yaml values, written out so a misread parameter fails the test.
VOT, GDP, VOT_EXPONENT, WAIT = 8.4, 0.012, 0.7, 1.5
ELASTICITY = {"low": 0.10, "central": 0.38, "high": 0.74}
OPEX, OPEX_GROWTH = {"low": 6, "high": 2}, 0
CPI = {2015: 100.0, 2022: 112.01, 2023: 117.47}
CARBON, CARBON_GROWTH = 256.0, 0.032
CAR_FACTOR, CAR_OPERATING_FACTOR, BUS_FACTOR = 0.256, 0.2142, 0.122
AIR_CAR, AIR_BUS, NOISE = 1.3, 8.3, 2.02
DISCOUNT, MCPF = 0.034, 1.2
# ADEME fixture factors in kgCO2e per passenger-km.
ADEME_BUS, ADEME_CAR = 0.122, 0.2

# iris, région, urban/rural, population, decile, evening calls, trips per capita, covered
IRIS = [
    ("350010001", "bretagne", "urban", 1000, 1, 0, 2.0, True),
    ("350010002", "bretagne", "urban", 500, 5, 10, 4.0, True),
    ("350020000", "bretagne", "rural", 300, 1, 0, 0.1, False),
    ("350030000", "bretagne", "rural", 200, 10, None, None, None),
    ("2A0040000", "corse", "rural", 400, None, 0, 0.5, True),
    ("751010101", "ile-de-france", "urban", 2000, 2, 50, 0.2, True),
    ("751010102", "ile-de-france", "urban", 1500, 1, 0, 0.3, False),
    ("2A0050000", "corse", "urban", 100, 3, 5, 3.0, True),
]
ELDERLY_SHARE = [10, 20, 30, 40, 25, 5, 15, 35]
COMMUNE_AOM = [
    ("35001", "200000001"),
    ("35002", "200000002"),
    ("35003", "200000005"),
    ("2A004", "200000004"),
    ("2A005", "200000004"),
    ("75101", "200000003"),
    ("35001", "200000002"),  # Listed twice: the first listed AOM is kept.
]
AOMS = [
    ("200000001", "Rennes Métropole", "53", "Métropole", "2"),
    ("200000002", "CA du Pays de Saint-Malo", "53", "Communauté d'agglomération", "1,5"),
    ("200000003", "Île-de-France Mobilités", "11", "Etablissement public local", "2,95"),
    ("200000004", "CC de Corse", "94", "Communauté de communes", ""),
    ("200000005", "Syndicat mixte des mobilités", "", "Syndicat mixte", "0,5"),
    ("99", "Not a SIREN", "53", "Métropole", "1"),
]

BASE = {"source_title": "Fixture study", "url": "https://example.org/study", "table_page": "p. 1",
        "country": "france", "mode": "bus", "forecasts": {}}  # fmt: skip
PS1 = {
    **BASE,
    "scenario": "ps1", "region": "all", "urban_rural": "all", "opening_year": 2026,
    "price_year": 2022, "years": 2, "capital_cost": 1000.0, "residual_value": 100.0,
    "public_contract": True, "geography_class": "urban",
    "annual": {
        "baseline_passengers": 1000.0, "frequency_before": 2.0, "frequency_after": 4.0,
        "frequency_scales_service_km": True, "random_arrivals": True,
        "additional_vehicle_km": 500.0, "bus_energy_per_vehicle_km": 0.4,
        "bus_energy_kgco2e_per_unit": 3.0, "displaced_car_share": 0.1,
        "displaced_car_trip_km": 10.0, "displaced_car_occupancy": 1.25, "bus_trip_km": 5.0,
        "local_fare_per_trip": 1.0, "public_tax_loss": 0.0, "net_other_external_benefits": 0.0,
        "external_real_value_factor": 1.0, "later_capital_cost": 0.0,
        "fr_noise_segments": [
            {"road": "communal", "density": "urban", "basis": "marginal",
             "capacity_share": 0.5, "vl_km_saved": 100, "pl_km_saved": -5},
        ],
    },
}  # fmt: skip
PS2 = {
    **BASE,
    "scenario": "ps2", "region": "all", "urban_rural": "all", "opening_year": 2026,
    "price_year": 2015, "years": 1, "capital_cost": 500.0, "residual_value": 0.0,
    "public_contract": True, "externalities_assessed_locally": True,
    "annual": {
        "baseline_passengers": 100.0, "intervention_passengers": 150.0, "time_saved_hours": 0.1,
        "local_operating_cost": 1000.0, "local_fare_per_trip": 2.0, "public_tax_loss": 10.0,
        "net_tonnes_saved": 0.0, "net_other_external_benefits": 0.0,
    },
}  # fmt: skip
# No INSEE CPI level for 2010 in france.yaml.
UNPRICED = {**PS1, "region": "bretagne", "price_year": 2010}


def _ods(path: Path, sheets: dict[str, list[tuple[str, ...]]]) -> None:
    def cell(value: str) -> str:
        if not value:
            return "<table:table-cell/>"
        paragraphs = "".join(f"<text:p>{escape(part)}</text:p>" for part in value.split("\n"))
        return f"<table:table-cell>{paragraphs}</table:table-cell>"

    # Each row ends with a run of repeated empty cells, as LibreOffice writes them.
    padding = '<table:table-cell table:number-columns-repeated="16384"/>'
    tables = "".join(
        f'<table:table table:name="{name}">'
        + "".join(
            f"<table:table-row>{''.join(map(cell, row))}{padding}</table:table-row>"
            for row in rows
        )
        + "</table:table>"
        for name, rows in sheets.items()
    )
    content = (
        '<?xml version="1.0" encoding="UTF-8"?><office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        f"<office:body><office:spreadsheet>{tables}</office:spreadsheet></office:body>"
        "</office:document-content>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet")
        archive.writestr("content.xml", content)


def _aom_ods(path: Path) -> None:
    _ods(
        path,
        {
            "Notice": [("Base nationale des AOM",)],
            "RT_2026_AOM": [
                ("Base RT 2026",),
                ("N° SIREN\nAOM", "Nom de l’AOM", "Code INSEE Région",
                 "Forme juridique\nDe l’AOM", "VM_Taux_max"),
                *AOMS,
            ],
            "RT_2026_composition_communale": [
                ("N° INSEE", "N° SIRENAOM"),
                *COMMUNE_AOM,
            ],
        },
    )  # fmt: skip


def _raw(root: Path, *, ademe: bool = True, aom: bool = True) -> None:
    target = root / policy.PARAMETERS
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text((REPO / policy.PARAMETERS).read_text(encoding="utf-8"), encoding="utf-8")
    if ademe:
        folder = root / policy.ADEME_FOLDER
        folder.mkdir(parents=True)
        rows = [
            {"Identifiant_de_l'élément": element, "Statut_de_l'élément": "Valide générique",
             "Unité_français": unit, "Total_poste_non_décomposé": value}
            for element, unit, value in (
                ("43739", "kgCO2e/passager.km", ADEME_BUS),
                ("43807", "kgCO2e/passager.km", ADEME_CAR),
                ("43791", "kgCO2e/km", CAR_FACTOR),
                ("27999", "kgCO2e/passager.km", 0.147),
            )
        ]  # fmt: skip
        snapshot = folder / "snapshot.json"
        snapshot.write_text(json.dumps({"total": 4, "results": rows}), encoding="utf-8")
        digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        (folder / "latest.json").write_text(json.dumps({"file": snapshot.name, "sha256": digest}))
    if aom:
        _aom_ods(root / policy.AOM_FILE)
    schemes = root / policy.SCHEMES
    schemes.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        ("appraisal_input", s["region"], s["urban_rural"], "bus", s["scenario"], json.dumps(s),
         s["opening_year"], None)
        for s in (PS1, PS2, UNPRICED)
    ]  # fmt: skip
    rows.append(("section", "all", "all", "bus", "j1_economic_value", '{"x":1}', 2026, None))
    pd.DataFrame(
        rows, columns=[
            "record_type", "region", "urban_rural", "mode", "section_id", "stats_json",
            "opening_year", "value",
        ],
    ).to_parquet(schemes, index=False)  # fmt: skip


def _add_screens(
    root: Path, *rows: tuple[str, str, dict, float | None], mode: str = "bus",
) -> None:
    path = root / policy.SCHEMES
    screens = pd.DataFrame([
        ("section", region, "all", mode, section, json.dumps(screen), 2027, value)
        for region, section, screen, value in rows
    ], columns=[
        "record_type", "region", "urban_rural", "mode", "section_id", "stats_json",
        "opening_year", "value",
    ])  # fmt: skip
    pd.concat([pd.read_parquet(path), screens], ignore_index=True).to_parquet(path, index=False)


def _service(db: duckdb.DuckDBPyConnection, *, census: bool = True) -> None:
    db.execute(
        "CREATE TEMP TABLE area_service (mode VARCHAR, iris_code VARCHAR, region VARCHAR, "
        "urban_rural VARCHAR, population DOUBLE, decile INTEGER, evening DOUBLE, "
        "trips_per_capita DOUBLE, covered BOOLEAN, commune VARCHAR)"
    )
    rows = [(mode, *row, row[0][:5]) for mode in ("bus", "all") for row in IRIS]
    db.executemany("INSERT INTO area_service VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    if census:
        db.execute(
            "CREATE TEMP TABLE corr_census (iris_code VARCHAR, measure VARCHAR, value DOUBLE)"
        )
        cells = []
        for (code, *_rest), share in zip(IRIS, ELDERLY_SHARE, strict=True):
            cells += [(code, "population", 1000.0), (code, "elderly", 10.0 * share)]
        db.executemany("INSERT INTO corr_census VALUES (?, ?, ?)", cells)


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
    region: str = "all",
    ur: str = "all",
    mode: str = "bus",
) -> dict:
    (text,) = db.execute(
        "SELECT payload FROM policy_section_stats WHERE section_id = ? AND mode = ? "
        "AND region = ? AND urban_rural = ?",
        [section, mode, region, ur],
    ).fetchone()
    return json.loads(text)


def _scope(db: duckdb.DuckDBPyConnection, region: str, ur: str = "all", mode: str = "bus") -> None:
    for name, value in (("mode", mode), ("region", region), ("urban_rural", ur)):
        db.execute(f"SET VARIABLE verify_{name} = '{value}'")


def _warehouse_stats(
    db: duckdb.DuckDBPyConnection, section: str, scope: Scope, stats: dict,
) -> None:
    db.execute("""
        CREATE TABLE section_results (
            mode VARCHAR, region VARCHAR, urban_rural VARCHAR, section_id VARCHAR, stats JSON
        )
    """)
    db.execute(
        "INSERT INTO section_results VALUES (?, ?, ?, ?, ?)",
        [scope.mode, scope.region, scope.urban_rural, section, json.dumps(stats)],
    )
    warehouse.prepare_sections(db)


# --------------------------------------------------------------------------- oracle


def _rebase(value: float, base: int) -> float:
    return value * CPI[2022] / CPI[base]


def _ps1_year(year: int, case: str) -> dict[str, float | None]:
    """One appraisal year of the PS1 fixture, from the cited formulas."""
    t = year - 2026 + 1
    assert t < 10  # TRL593 short-run band
    trips = 1000 * (4 / 2 - 1) * ELASTICITY[case]
    hours = WAIT * 0.5 * (1 / 2 - 1 / 4)
    vot = _rebase(VOT * (1 + GDP) ** ((year - 2015) * VOT_EXPONENT), 2015)
    car_km = trips * 0.1 * 10 / 1.25
    tonnes = (car_km * CAR_OPERATING_FACTOR - 500.0 * 1.2) / 1000
    price = CARBON * (1 + CARBON_GROWTH) ** (year - 2025) * CPI[2022] / CPI[2023]
    noise = (100 * NOISE - 5 * 20.2) * 1.015 ** (year - 2015) / 1000
    external = _rebase((AIR_CAR * car_km - AIR_BUS * 500) / 100 + noise, 2015)
    rate = OPEX.get(case)
    operating = None
    if rate is not None:
        operating = _rebase(rate * 500 * (1 + OPEX_GROWTH) ** (year - 2015), 2015)
    return {
        "additional_trips": trips, "hours_saved_per_trip": hours, "vot": vot,
        "time_benefit": (1000 + trips / 2) * hours * vot, "net_tonnes_saved": tonnes,
        "carbon_benefit": tonnes * price, "external_benefit": external,
        "operating_cost": operating, "fare_revenue": trips * 1.0,
    }  # fmt: skip


def _ps1_case(case: str) -> dict[str, float | None]:
    first = _ps1_year(2026, case)
    benefits, costs, funding = 0.0, 1000.0 * MCPF, 1000.0
    factor = 1.0
    for year in (2026, 2027):
        flows = _ps1_year(year, case)
        factor /= 1 + DISCOUNT
        annual = flows["time_benefit"] + flows["carbon_benefit"] + flows["external_benefit"]
        benefits += annual * factor
        if flows["operating_cost"] is None:
            costs = funding = None
            continue
        net = flows["operating_cost"] - flows["fare_revenue"] + 0.0
        if costs is not None:
            costs += (flows["operating_cost"] + (MCPF - 1) * net) * factor
            funding += net * factor
    pv_costs = None if costs is None else costs - 100.0 * factor
    npv = None if pv_costs is None else benefits - pv_costs
    bcr = None if npv is None else 1 + npv / funding
    return {**first, "pv_benefits": benefits, "pv_costs": pv_costs, "npv": npv, "bcr": bcr,
            "pv_net_public_expenditure": funding}  # fmt: skip


# --------------------------------------------------------------------------- appraisal


@pytest.mark.parametrize("case", ["low", "central", "high"])
def test_appraisal_matches_closed_form_oracle(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence], case: str
) -> None:
    db, evidence = prepared
    assert not evidence.blocked
    expected = _ps1_case(case)
    result = _payload(db, J2)["sensitivity"][case]
    for field, value in expected.items():
        if value is None:
            assert result[field] is None and result["unavailable"][field], field
        else:
            assert result[field] == pytest.approx(value, rel=1e-12, abs=1e-9), field


def test_operating_cost_range_is_a_low_high_pair_without_a_centre(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    sensitivity = _payload(db, J2)["sensitivity"]
    low, high = sensitivity["low"]["operating_cost"], sensitivity["high"]["operating_cost"]
    # Cerema €2-6 per vehicle-km: the low-BCR case takes the upper bound.
    assert low == pytest.approx(3 * high, rel=1e-12)
    assert sensitivity["low"]["bcr"] < sensitivity["high"]["bcr"]
    central = _payload(db, J2)
    assert central["bcr"] is None and central["unavailable"]["bcr"]
    assert central["investment_m"] is None and central["unavailable"]["investment_m"]


def test_headline_sections_reuse_the_ps1_appraisal(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    central = _ps1_case("central")
    j1 = _payload(db, J1)
    assert j1["annual_benefit"] == pytest.approx(central["time_benefit"], rel=1e-12)
    assert j1["sensitivity"]["high"]["time_benefit"] == pytest.approx(
        _ps1_case("high")["time_benefit"], rel=1e-12
    )
    assert _payload(db, G5) == _payload(db, SCENARIO_SECTIONS["ps1"])
    scenario = _payload(db, SCENARIO_SECTIONS["ps1"])["scenario"]
    assert scenario["annual_time_benefit"] == pytest.approx(central["time_benefit"], rel=1e-12)
    assert scenario["co2_value"] == pytest.approx(central["carbon_benefit"], rel=1e-12)


def test_price_year_conversion_and_cited_local_cost(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    k = CPI[2022] / CPI[2015]
    factor = 1 / (1 + DISCOUNT)
    vot = _rebase(VOT * (1 + GDP) ** (11 * VOT_EXPONENT), 2015)
    gross, fares, tax = 1000 * k, 50 * 2 * k, 10 * k
    net = gross - fares + tax
    pv_benefits = (100 + 50 / 2) * 0.1 * vot * factor
    pv_costs = 500 * k * MCPF + (gross + (MCPF - 1) * net) * factor
    public = 500 * k + net * factor
    payload = _payload(db, SCENARIO_SECTIONS["ps2"])
    appraisal, scenario = payload["appraisal"], payload["scenario"]
    assert appraisal["pv_costs"] == pytest.approx(pv_costs, rel=1e-12)
    assert appraisal["pv_benefits"] == pytest.approx(pv_benefits, rel=1e-12)
    # A cited local cost applies to every case, so the central BCR exists.
    assert scenario["bcr"] == pytest.approx(1 + (pv_benefits - pv_costs) / public, rel=1e-12)
    assert scenario["estimated_annual_cost_m"] == pytest.approx(gross / 1e6, rel=1e-12)
    assert appraisal["carbon_benefit"] == 0.0


def test_unconvertible_price_year_is_null_with_reason(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    j1 = _payload(db, J1, region="bretagne")
    # Physical quantities and national reference values (DGITM VoT) stay available.
    assert j1["additional_trips"] == pytest.approx(380.0)
    assert j1["hours_saved_per_trip"] == pytest.approx(0.1875)
    assert j1["annual_benefit"] > 0
    # Local-price-year money fields become null with CPI reasons.
    j2 = _payload(db, J2, region="bretagne")
    for field in ("fare_revenue", "external_benefit", "public_tax_loss",
                  "pv_benefits", "pv_costs", "npv", "bcr", "investment_m"):
        assert j2[field] is None
        assert "CPI" in j2["unavailable"][field]
    for case in ("low", "high"):
        assert j2["sensitivity"][case]["operating_cost"] > 0
        assert "CPI" in j2["sensitivity"][case]["unavailable"]["pv_costs"]


def test_missing_scheme_gives_null_money_with_reasons(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    j2 = _payload(db, J2, region="corse")
    for field in ("bcr", "pv_costs", "pv_benefits", "npv", "investment_m"):
        assert j2[field] is None and j2["unavailable"][field], field
    scenario = _payload(db, SCENARIO_SECTIONS["ps3"], region="corse")["scenario"]
    for field in ("estimated_annual_cost_m", "annual_time_benefit", "co2_value", "bcr"):
        assert scenario[field] is None and scenario["unavailable"][field], field
    a7 = _payload(db, "a7_investment_gap", region="corse")
    assert a7["total_annual_cost_m"] is None and a7["unavailable"]["total_annual_cost_m"]


def test_a7_checks_weekday_cost_bounds_and_service_gap(tmp_path: Path) -> None:
    _raw(tmp_path)
    a7 = {
        "weekday_departure_gap": 260.0, "target_trips_per_capita": 0.3,
        "additional_vehicle_runs": 50, "route_km": 2.0, "additional_vehicle_km": 100.0,
        "covered_additional_vehicle_km": 80.0,
        "opex_low_eur": 999.0, "opex_high_eur": 999.0,
        "covered_opex_low_eur": 999.0, "covered_opex_high_eur": 999.0,
    }  # fmt: skip
    _add_screens(tmp_path, ("all", "a7", a7, None))
    section = "a7_investment_gap"
    metrics = {m.json_path: m for m in section_metrics("france") if m.section_id == section}
    with duckdb.connect() as db:
        _service(db)
        db.execute("""
            CREATE TEMP TABLE area_section_stats AS
            SELECT 'bus' AS mode, 'all' AS region, 'all' AS urban_rural,
                   'a7_investment_gap' AS section_id, '{"target": 999}'::JSON AS stats
        """)
        prepare(db, tmp_path, SecondEvidence())
        scope = Scope("bus", "all", "all")
        _scope(db, "all")
        published = {
            "opex_low_eur": None, "opex_high_eur": None,
            "covered_opex_low_eur": 999.0, "covered_opex_high_eur": 999.0,
            "target": 0.3, "gap_trips": None, "partial_observed_weekday_departure_gap": 260.0,
            "n_iris": 8, "n_lsoas": 8, "n_iris_scored": 7, "n_iris_null_tpc": 1, "n_below": 2,
            "people_gap": 2300.0, "pct_below": 200 / 7, "mean_gap": 0.15, "price_year": 2022,
            "chart_rows": [
                {"label": "Île-de-France", "value": 200.0}, {"label": "Bretagne", "value": 60.0},
                {"label": "Corse", "value": 0.0},
            ],
            "unit": "weekday departures per person", "currency": "EUR", "insufficient_data": False,
            "total_annual_cost_m": None,
            "unavailable": {
                "total_annual_cost_m": "Some IRIS in scope have unknown weekday service.",
                "gap_trips": "Some IRIS in scope have unknown weekday service or population.",
                "opex_low_eur": "Some IRIS in scope have unknown weekday service or population.",
                "opex_high_eur": "Some IRIS in scope have unknown weekday service or population.",
            },
        }  # fmt: skip
        _warehouse_stats(db, section, scope, published)
        for field in published:
            if field == "unavailable":
                continue
            assert f"$.{field}" in metrics
            metric = metrics[f"$.{field}"]
            expected = query_section(db, metric.second, metric)
            actual = warehouse.section_observation(db, metric, scope)
            expected_status = (
                "UNVERIFIED" if field in ("covered_opex_low_eur", "covered_opex_high_eur")
                else "PASS"
            )
            assert compare_section("a", metric, actual, expected).status == expected_status, field
        metric = metrics["$.partial_observed_weekday_departure_gap"]
        db.execute(
            "UPDATE section_results SET stats = ?",
            [json.dumps({**published, "partial_observed_weekday_departure_gap": 261.0})],
        )
        actual = warehouse.section_observation(db, metric, scope)
        assert compare_section(
            "a", metric, actual, query_section(db, metric.second, metric),
        ).status == "FAIL"
        all_bus = _payload(db, section, "all")
        assert all_bus["partial_observed_weekday_departure_gap"] == pytest.approx(260.0)
        bretagne = _payload(db, section, "bretagne")
        assert bretagne["opex_low_eur"] is None and bretagne["unavailable"]["opex_low_eur"]
        assert bretagne["gap_trips"] is None and bretagne["unavailable"]["gap_trips"]
        assert bretagne["partial_observed_weekday_departure_gap"] == pytest.approx(60.0)
        assert bretagne["unverified"]["covered_opex_high_eur"] == policy.NO_A7_INDEPENDENT_KM
        corse = _payload(db, section, "corse")
        assert (
            corse["gap_trips"], corse["opex_low_eur"], corse["opex_high_eur"],
            corse["covered_opex_low_eur"], corse["covered_opex_high_eur"],
        ) == (0, 0, 0, 0, 0)
        assert "partial_observed_weekday_departure_gap" not in corse
        assert corse["mean_gap"] is None and corse["unavailable"]["mean_gap"]
        assert _payload(db, section, mode="all")["unverified"]["covered_opex_low_eur"]


def test_a7_target_is_computed_per_mode(tmp_path: Path) -> None:
    _raw(tmp_path)
    _add_screens(tmp_path, ("all", "a7", {"additional_vehicle_km": None}, None), mode="bus")
    _add_screens(tmp_path, ("all", "a7", {"additional_vehicle_km": None}, None), mode="all")
    with duckdb.connect() as db:
        _service(db)
        # Raise all-mode trips_per_capita on the weighted median IRIS above the bus median (0.3).
        db.execute(
            "UPDATE area_service SET trips_per_capita = 0.6 "
            "WHERE mode = 'all' AND iris_code = '751010101'"
        )
        db.execute(
            "UPDATE area_service SET trips_per_capita = 0.8 "
            "WHERE mode = 'all' AND iris_code = '751010102'"
        )
        db.execute("""
            CREATE TEMP TABLE area_section_stats AS
            SELECT 'all' AS mode, 'all' AS region, 'all' AS urban_rural,
                   'a7_investment_gap' AS section_id, '{"target": 999}'::JSON AS stats
        """)
        prepare(db, tmp_path, SecondEvidence())
        bus_a7 = _payload(db, "a7_investment_gap", mode="bus")
        all_a7 = _payload(db, "a7_investment_gap", mode="all")
        assert bus_a7["target"] == pytest.approx(0.3)
        # All-mode weights: 300 (0.1), 400 (0.5), 2000 (0.6), 1500 (0.8), 1000 (2), 100 (3), 500 (4)
        # Total = 5800, half = 2900 -> cumulative hits 4200 at 0.8.
        assert all_a7["target"] == pytest.approx(0.8)
        assert all_a7["n_below"] == 3
        assert all_a7["people_gap"] == pytest.approx(300 + 400 + 2000)
        assert all_a7["partial_observed_weekday_departure_gap"] == pytest.approx(
            300 * 0.7 + 400 * 0.3 + 2000 * 0.2
        )
        (updated_target,) = db.execute(
            "SELECT json_extract(stats, '$.target')::DOUBLE FROM area_section_stats "
            "WHERE mode = 'all' AND region = 'all' AND urban_rural = 'all'"
        ).fetchone()
        assert updated_target == pytest.approx(0.8)


def test_a7_gap_contract_distinguishes_zero_pop_from_unknown_service_or_pop(
    tmp_path: Path,
) -> None:
    _raw(tmp_path)
    _add_screens(
        tmp_path,
        ("all", "a7", {"additional_vehicle_km": None}, None),
        ("corse", "a7", {"additional_vehicle_km": None}, None),
    )
    section = "a7_investment_gap"
    metrics = {m.json_path: m for m in section_metrics("france") if m.section_id == section}
    with duckdb.connect() as db:
        _service(db)
        db.execute("""
            CREATE TEMP TABLE area_section_stats AS
            SELECT 'bus' AS mode, 'all' AS region, 'all' AS urban_rural,
                   'a7_investment_gap' AS section_id, '{"gap_trips": 999}'::JSON AS stats
        """)
        # Add one zero-population IRIS in corse and one unknown-population IRIS in bretagne.
        db.executemany(
            "INSERT INTO area_service VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("bus", "2A0060000", "corse", "rural", 0.0, 5, None, None, False, "2A006"),
                ("bus", "350040000", "bretagne", "urban", None, 4, None, None, False, "35004"),
            ],
        )
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)

        # Corse has 1 zero-population IRIS and 0 unknown IRIS: full-scope gap_trips is finite.
        corse = _payload(db, section, "corse")
        assert corse["n_iris"] == 3
        assert corse["n_iris_scored"] == 2
        assert corse["n_iris_null_tpc"] == 1
        assert corse["gap_trips"] == pytest.approx(0.0)
        assert "partial_observed_weekday_departure_gap" not in corse

        # National bus has 9 scored, 1 zero-population, and 2 unknown (1 missing pop + 1 null tpc).
        national = _payload(db, section, "all")
        assert national["n_iris"] == 10
        assert national["n_iris_scored"] == 7
        assert national["n_iris_null_tpc"] == 3
        assert national["n_scored"] == 7
        assert national["n_unscored"] == 3
        assert national["gap_trips"] is None
        assert national["unavailable"]["gap_trips"]
        assert national["partial_observed_weekday_departure_gap"] == pytest.approx(260.0)
        assert any("7 scored, 1 zero-population, 2 unknown-population/service" in n
                   for n in evidence.notes)

        _scope(db, "all")
        scope = Scope("bus", "all", "all")
        gap_metric = metrics["$.gap_trips"]
        partial_metric = metrics["$.partial_observed_weekday_departure_gap"]
        _warehouse_stats(
            db, section, scope,
            {
                "gap_trips": None,
                "partial_observed_weekday_departure_gap": 260.0,
                "unavailable": {"gap_trips": "Incomplete IRIS."},
            },
        )
        assert compare_section(
            "a", gap_metric, warehouse.section_observation(db, gap_metric, scope),
            query_section(db, gap_metric.second, gap_metric),
        ).status == "PASS"
        assert compare_section(
            "a", partial_metric, warehouse.section_observation(db, partial_metric, scope),
            query_section(db, partial_metric.second, partial_metric),
        ).status == "PASS"
        db.execute(
            "UPDATE section_results SET stats = "
            "'{\"gap_trips\": 260.0, \"partial_observed_weekday_departure_gap\": 261.0}'"
        )
        assert compare_section(
            "a", gap_metric, warehouse.section_observation(db, gap_metric, scope),
            query_section(db, gap_metric.second, gap_metric),
        ).status == "FAIL"
        assert compare_section(
            "a", partial_metric, warehouse.section_observation(db, partial_metric, scope),
            query_section(db, partial_metric.second, partial_metric),
        ).status == "FAIL"


def test_a7_ignores_production_section_kilometres_and_marks_unverified(tmp_path: Path) -> None:
    _raw(tmp_path)
    pdl_tram_km = 1819.766882420578
    pdl_all = {
        "additional_vehicle_km": pdl_tram_km,
        "covered_additional_vehicle_km": pdl_tram_km,
        "costs_by_mode": {"tram": {"partial_vehicle_km": pdl_tram_km}},
    }
    nat_bus = {
        "additional_vehicle_km": 100.0,
        "covered_additional_vehicle_km": 100.0,
        "costs_by_mode": {"bus": {"partial_vehicle_km": 100.0}},
    }
    _add_screens(tmp_path, ("ile-de-france", "a7", pdl_all, None), mode="all")
    _add_screens(tmp_path, ("all", "a7", nat_bus, None), mode="bus")
    metrics = {m.json_path: m for m in section_metrics("france") if m.section_id == policy.A7}
    with duckdb.connect() as db:
        _service(db)
        prepare(db, tmp_path, SecondEvidence())
        idf_all = _payload(db, policy.A7, "ile-de-france", mode="all")
        assert idf_all["covered_opex_low_eur"] is None
        assert idf_all["opex_low_eur"] is None
        assert idf_all["unverified"]["covered_opex_low_eur"] == policy.NO_A7_INDEPENDENT_KM
        assert idf_all["unverified"]["opex_low_eur"] == policy.NO_A7_INDEPENDENT_KM

        scope = Scope("all", "ile-de-france", "all")
        _scope(db, "ile-de-france", mode="all")
        _warehouse_stats(
            db,
            policy.A7,
            scope,
            {
                "covered_opex_low_eur": 13249.09,
                "covered_opex_high_eur": 19364.05,
                "opex_low_eur": None,
                "unavailable": {"opex_low_eur": "Missing."},
            },
        )
        for field in ("covered_opex_low_eur", "covered_opex_high_eur", "opex_low_eur"):
            metric = metrics[f"$.{field}"]
            actual = warehouse.section_observation(db, metric, scope)
            expected = query_section(db, metric.second, metric)
            check = compare_section("a", metric, actual, expected, scope=scope)
            assert check.status == "UNVERIFIED", field
            assert check.detail == policy.NO_A7_INDEPENDENT_KM


def test_reviewed_appraisal_supersedes_only_its_exact_scheme(tmp_path: Path) -> None:
    _raw(tmp_path)
    reviewed = {
        **PS1, "annual": {**PS1["annual"], "baseline_passengers": 2000.0},
    }
    (tmp_path / policy.REVIEWED).write_text(json.dumps([reviewed]), encoding="utf-8")
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        assert not evidence.blocked
        assert _payload(db, J1)["additional_trips"] == pytest.approx(760.0)
        assert _payload(db, G5)["scenario"]["annual_additional_trips"] == pytest.approx(760.0)
        assert _payload(db, PS5)["rows"][0]["annual_additional_trips"] == pytest.approx(760.0)
        assert _payload(db, SCENARIO_SECTIONS["ps2"])["appraisal"]["additional_trips"] == 50.0
        bretagne = _payload(db, J1, "bretagne")
        assert bretagne["additional_trips"] == pytest.approx(380.0)
        assert "CPI" in bretagne["unavailable"]["pv_benefits"]
        assert _payload(db, J1, mode="all")["additional_trips"] is None


def test_scenario_aliases_never_reuse_published_screen_fallbacks(tmp_path: Path) -> None:
    _raw(tmp_path)
    reviewed = {**PS1, "annual": {}}
    (tmp_path / policy.REVIEWED).write_text(json.dumps([reviewed]), encoding="utf-8")
    _add_screens(
        tmp_path,
        ("all", "ps1", {"additional_trips": 99.0}, None),
        ("all", "j3", {}, 10.0),
        ("corse", "ps1", {"additional_trips": 72.0}, None),
        ("corse", "j3", {}, -0.2),
    )
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        assert not evidence.blocked
        for region in ("all", "corse"):
            scenario = _payload(db, G5, region)["scenario"]
            for field in ("annual_additional_trips", "co2_saving_t_yr"):
                assert scenario[field] is None and scenario["unavailable"][field]
            assert _payload(db, PS5, region)["rows"][0] == scenario


# --------------------------------------------------------------------------- j3


def test_carbon_uses_vehicle_km_factors_and_quinet_value(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    j3 = _payload(db, J3)
    additional = 1000 * 1 * ELASTICITY["central"]
    trips = additional * 0.1
    car_km = trips * 10 / 1.25
    tonnes = (car_km * CAR_OPERATING_FACTOR - 500.0 * 1.2) / 1000
    price = CARBON * (1 + CARBON_GROWTH) * CPI[2022] / CPI[2023]
    assert j3["modal_shift_trips"] == pytest.approx(trips, rel=1e-12)
    assert j3["co2_saving_tonnes"] == pytest.approx(tonnes, rel=1e-12)
    assert j3["carbon_price"] == pytest.approx(price, rel=1e-12)
    assert j3["co2_value_k"] == pytest.approx(tonnes * price / 1000, rel=1e-12)

    missing = _payload(db, J3, region="corse")
    for field in ("co2_saving_tonnes", "co2_value_k", "modal_shift_trips", "carbon_price"):
        assert missing[field] is None
        assert missing["unavailable"][field]
        assert field in missing.get("verified_null", {}) or field == "carbon_price"
    assert missing["carbon_sensitivity"]["quinet_2019"]["unverified"]["carbon_price"]
    assert missing["carbon_sensitivity"]["quinet_2019"]["verified_null"]["co2_value_k"]


# --------------------------------------------------------------------------- scopes


def test_scenario_populations_follow_scope_rules(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared

    def population(scenario: str, region: str = "all", ur: str = "all") -> dict:
        return _payload(db, SCENARIO_SECTIONS[scenario], region, ur)["scenario"]

    assert population("ps1")["population_affected"] == 1000 + 300 + 1500
    assert population("ps2")["population_affected"] == 1000 + 300 + 400 + 1500
    threshold = float(np.percentile(ELDERLY_SHARE, 75))
    rural = sum(row[3] for row, share in zip(IRIS, ELDERLY_SHARE, strict=True)
                if row[2] == "rural" and share > threshold)  # fmt: skip
    assert population("ps3")["population_affected"] == rural == 200
    assert population("ps1", "corse")["population_affected"] == 0
    corse_rural = population("ps1", "corse", "rural")
    assert corse_rural["population_affected"] is None
    assert corse_rural["unavailable"]["population_affected"] == policy.NO_RANKS
    empty = population("ps2", "normandie")
    assert empty["population_affected"] is None and empty["unavailable"]["population_affected"]


def test_ps4_ranks_aom_deficits_against_weighted_median_without_idfm(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    weights = np.array([row[3] for row in IRIS if row[6] is not None], dtype=float)
    values = np.array([row[6] for row in IRIS if row[6] is not None], dtype=float)
    assert weighted_median(values, weights) == 0.3
    # Only the Saint-Malo agglomeration and IDFM fall below 0.3; IDFM is excluded.
    for region in ("all", "corse"):
        scenario = _payload(db, SCENARIO_SECTIONS["ps4"], region)["scenario"]
        assert scenario["aom_ids"] == ["200000002"]
        assert scenario["population_affected"] == 300


def test_ps4_uses_parent_commune_for_arrondissement_membership(tmp_path: Path) -> None:
    _raw(tmp_path)
    with duckdb.connect() as db:
        _service(db)
        # Model an arrondissement whose Cerema membership uses its parent commune.
        db.execute("UPDATE area_service SET iris_code = '132010101' WHERE commune = '35002'")
        prepare(db, tmp_path, SecondEvidence())
        scenario = _payload(db, SCENARIO_SECTIONS["ps4"])["scenario"]
        assert scenario["aom_ids"] == ["200000002"]
        assert scenario["population_affected"] == 300


def test_weighted_median_averages_an_exact_half_split() -> None:
    assert weighted_median(np.array([1.0, 3.0]), np.array([5.0, 5.0])) == 2.0
    assert weighted_median(np.array([np.nan, 2.0]), np.array([1.0, 0.0])) is None


def test_ps5_rows_equal_the_scenario_sections(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    for region in ("all", "bretagne", "corse"):
        rows = _payload(db, PS5, region)["rows"]
        assert [row["id"] for row in rows] == list(SCENARIO_SECTIONS)
        for row, section in zip(rows, SCENARIO_SECTIONS.values(), strict=True):
            assert row == _payload(db, section, region)["scenario"]


# --------------------------------------------------------------------------- AOM


def test_governance_tier_rule_table() -> None:
    for form, expected in {
        "METRO": 1, "CU": 1, "CA": 2, "CC": 3, "Commune": 3, "PETR": 3,
        "POLEM": 3, "Syndicat SRU": 3, "Établissement Public": None,
    }.items():
        assert governance_tier(form) == expected
    assert governance_tier("Métropole") == 1
    assert governance_tier("Communauté urbaine") == 1
    assert governance_tier("Etablissement public", "Île-de-France Mobilités") == 1
    assert governance_tier("Communauté d'agglomération") == 2
    assert governance_tier("Communauté de communes") == 3
    assert governance_tier("Syndicat mixte") == 3
    assert governance_tier("Région") == 3
    assert governance_tier("Pôle d'équilibre territorial") is None


def test_readiness_ranking_and_tier_counts(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    tier = {1: 100.0, 2: 200 / 3, 3: 100 / 3}
    scores = {
        "rennes": np.mean([tier[1], 75.0, 100.0]),
        "saint-malo": np.mean([tier[2], 50.0, 0.0]),
        "idfm": np.mean([tier[1], 100.0, 2000 / 3500 * 100]),
        "corse": np.mean([tier[3], 100.0]),
        "syndicat": np.mean([tier[3], 25.0]),
    }
    regions = {
        "Bretagne": np.mean([scores["rennes"], scores["saint-malo"], scores["syndicat"]]),
        "Corse": scores["corse"],
        "Île-de-France": scores["idfm"],
    }
    bsa1 = _payload(db, "bsa1_franchising_readiness")
    assert bsa1["n_aom_scored"] == 5
    assert bsa1["best"] == {"name": "Île-de-France", "value": pytest.approx(scores["idfm"])}
    assert bsa1["worst"] == {"name": "Bretagne", "value": pytest.approx(regions["Bretagne"])}
    assert bsa1["national_avg"] == pytest.approx(np.mean(list(regions.values())))
    corse = _payload(db, "bsa1_franchising_readiness", "corse")
    assert corse["value"] == pytest.approx(scores["corse"]) and "best" not in corse

    bsa3 = _payload(db, "bsa3_tier_distribution")
    counts = {key: bsa3[key] for key in ("n_total", "n_tier1", "n_tier2", "n_tier3")}
    assert counts == {"n_total": 5, "n_tier1": 2, "n_tier2": 1, "n_tier3": 2}
    assert bsa3["n_unclassified"] == 0
    assert bsa3["top_score"] == pytest.approx(scores["rennes"])
    bretagne = _payload(db, "bsa3_tier_distribution", "bretagne", "rural")
    assert (bretagne["n_total"], bretagne["n_tier1"], bretagne["n_tier3"]) == (3, 1, 1)


# --------------------------------------------------------------------------- harness


@pytest.mark.parametrize(
    ("actual", "status"),
    [
        (SectionObservation(None, "Needs a reviewed scheme appraisal for this filter."),
         "PASS (verified null)"),
        (SectionObservation(None, "Needs incremental service quantity and a matching operating "
                                  "rate or documented contract cost."), "PASS (verified null)"),
        (SectionObservation(1.2), "FAIL"),
        (SectionObservation(None, "Needs scoped passenger demand."), "FAIL"),
        (SectionObservation(None), "FAIL"),
    ],
)
def test_absent_exact_scope_appraisal_requires_matching_field_reason(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
    actual: SectionObservation, status: str,
) -> None:
    db, _ = prepared
    metric = next(m for m in policy.SECTION_METRICS
                  if m.key == "ps3_drt_rural:$.scenario.estimated_annual_cost_m")
    _scope(db, "corse")
    expected = query_section(db, metric.second, metric)
    check = compare_section("a", metric, actual, expected)
    assert check.status == status
    assert check.expected is None
    assert check.examples


def test_reviewed_appraisal_uses_arithmetic_and_explains_uncomputed_fields(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    metrics = {m.key: m for m in policy.SECTION_METRICS}
    _scope(db, "all")
    pair = metrics["j2_bcr:$.sensitivity.low.bcr"]
    expected = query_section(db, pair.second, pair)
    value = _ps1_case("low")["bcr"]
    assert compare_section("a", pair, SectionObservation(value), expected).status == "PASS"
    assert compare_section("a", pair, SectionObservation(value + 1), expected).status == "FAIL"

    central = metrics["j2_bcr:$.bcr"]
    expected = query_section(db, central.second, central)
    check = compare_section(
        "a", central, SectionObservation(None, "Cerema bounds have no central estimate."), expected,
    )
    assert check.status == "UNVERIFIED"
    assert check.detail == "Needs complete benefits, costs and positive net public expenditure."


def test_missing_appraisal_inventory_cannot_prove_absence(tmp_path: Path) -> None:
    _raw(tmp_path)
    (tmp_path / policy.SCHEMES).unlink()
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
    assert "schemes.parquet" in evidence.blocked["j2_bcr:$.bcr"]


def test_metric_declarations() -> None:
    keys = [metric.key for metric in policy.SECTION_METRICS]
    assert len(keys) == len(set(keys))
    # Every money range is declared as a low/high pair.
    for key in keys:
        if ".sensitivity.low." in key:
            assert key.replace(".low.", ".high.") in keys
    sections = {key.split(":")[0] for key in keys}
    assert sections == {
        "a7_investment_gap", G5, J1, J2, J3, "bsa1_franchising_readiness",
        "bsa3_tier_distribution", *SCENARIO_SECTIONS.values(), PS5,
    }  # fmt: skip
    assert "ps4_franchise:$.scenario.aom_ids" in keys
    assert "j3_carbon:$.factors_g_per_pkm.bus" not in keys
    assert "j3_carbon:$.factors_g_per_pkm.car" not in keys
    assert len(section_metrics("france")) >= len(keys)


def test_direct_fiscal_noise_and_named_checks(tmp_path: Path) -> None:
    _raw(tmp_path)
    study = {
        **PS1, "opening_year": 2030, "years": 1,
        "fr_tcu_network_size": "intermediate", "fr_tcu_tier": "a",
        "fr_tcsp_network": "with_tcsp",
        "annual": {
            **PS1["annual"], "net_tonnes_saved": 2, "carbon_price": 400, "public_tax_loss": None,
            "fr_noise_segments": [
                {"road": "motorway", "density": "dense", "basis": "marginal",
                 "capacity_share": 0.81, "vl_km_saved": 3000, "pl_km_saved": -1500},
                {"road": "communal", "density": "urban", "basis": "mean",
                 "capacity_share": 0.8, "vl_km_saved": 1000, "pl_km_saved": 0},
            ],
            "fr_fuel_tax_basis": "ame",
            "fr_fuel_quantities_saved": [{"fuel": "electricity", "quantity_saved": 1000}],
            "fr_general_vat_base_change_ht": 10, "fr_pt_vat_base_change_ht": 20,
            "fr_electricity_fixed_base_change_ht": 30, "fr_electricity_usage_base_change_ht": 40,
            "fr_household_transport_spend_change_ttc": 50, "fr_other_tax_receipts_change": 6,
        },
    }
    (tmp_path / policy.REVIEWED).write_text(json.dumps([study]), encoding="utf-8")
    noise = ((3 * 0.54 * 0.7 - 1.5 * 2.1 * 1.3) + 33.7) * 1.015 ** 15 * 1.1201
    tax = (22.5 + 30) * 1.1201 - (10 * 0.2 + 20 * 0.1 + 70 * 0.2) + 50 * 0.137 / 1.137 - 6
    central_benefits = _ps1_year(2027, "central")
    hours, trips = central_benefits["hours_saved_per_trip"], central_benefits["additional_trips"]
    time = (1000 + trips / 2) * hours * _rebase(8.4 * 1.012 ** (15 * 0.7), 2015)
    air = _rebase((AIR_CAR * trips * 0.8 - AIR_BUS * 500) / 100, 2015)
    annual_benefits = time + air + noise + 800
    expected = {
        "noise_benefit": noise, "public_tax_loss": tax,
        "parameter_sensitivity.quinet_2019_carbon.carbon_benefit": 2 * 246 * 1.1201,
        "parameter_sensitivity.igedd_vot.vot": 10.9 * 1.012 ** (8 * 0.7),
        "parameter_sensitivity.dgitm_discount_non_systemic.pv_benefits": annual_benefits / 1.04,
        "parameter_sensitivity.dgitm_discount_elementary_systemic.pv_benefits":
            annual_benefits / 1.045,
        "parameter_sensitivity.dgitm_discount_parameterised.pv_benefits": annual_benefits / 1.047,
        "parameter_sensitivity.cour_des_comptes_elasticity_low.additional_trips": 300,
        "parameter_sensitivity.cour_des_comptes_elasticity_high.additional_trips": 700,
        "parameter_sensitivity.cerema_growth_cost_low.operating_cost":
            500 * 2 * 1.1201 * 1.019 ** 15,
        "parameter_sensitivity.cerema_growth_cost_high.operating_cost":
            500 * 6 * 1.1201 * 1.019 ** 15,
        "parameter_sensitivity.tcu_opex_2022.operating_cost": 500 * 5.06415022176142,
        "parameter_sensitivity.tcu_charges_2019.operating_cost_including_depreciation":
            500 * 4.52 * 112.01 / 104.23,
    }
    with duckdb.connect() as db:
        _service(db)
        prepare(db, tmp_path, SecondEvidence())
        _scope(db, "all")
        metrics = {metric.key: metric for metric in policy.SECTION_METRICS}
        for field, value in expected.items():
            for section, prefix in ((J2, ""), (SCENARIO_SECTIONS["ps1"], "appraisal.")):
                metric = metrics[f"{section}:$.{prefix}{field}"]
                reference = query_section(db, metric.second, metric)
                assert reference.value == pytest.approx(value), field
                assert compare_section(
                    "a", metric, SectionObservation(value + 10), reference,
                ).status == "FAIL", field


def _cited() -> dict:
    return policy._parameters(REPO / policy.PARAMETERS)


# FR-03c inputs. A provincial ps1 record with no local fare, residual value or bus factor.
BENCHMARKED = {
    **{key: value for key, value in PS1.items() if key != "residual_value"},
    "region": "bretagne", "fr_asset_type": "electric_new",
    "annual": {
        key: value for key, value in PS1["annual"].items()
        if key not in {
            "local_fare_per_trip", "bus_energy_per_vehicle_km", "bus_energy_kgco2e_per_unit",
        }
    },
}  # fmt: skip
FARE_2022, THERMAL_FACTOR = 0.522, 1.135
# Fixture car-km: 380 added trips x 0.1 car share x 10 km / 1.25 occupancy.
CAR_TONNES = 380 * 0.1 * 10 / 1.25 * CAR_OPERATING_FACTOR / 1000


def test_provincial_fare_benchmark_is_cpi_rebased() -> None:
    p = _cited()
    assert policy.appraise(BENCHMARKED, p)["fare_revenue"] == pytest.approx(380 * FARE_2022)
    later = policy.appraise(BENCHMARKED, {**p, "price_year": 2023})
    assert later["fare_revenue"] == pytest.approx(380 * FARE_2022 * CPI[2023] / CPI[2022])
    local = {**BENCHMARKED, "annual": {**BENCHMARKED["annual"], "local_fare_per_trip": 2.0}}
    assert policy.appraise(local, p)["fare_revenue"] == pytest.approx(760.0)


@pytest.mark.parametrize(
    "excluded",
    [
        {"region": "ile-de-france"},
        {"ile_de_france": True},
        {"fr_interurban_mode": "coach"},
        {"mode": "rail"},
    ],
)
def test_fare_benchmark_excludes_idf_interurban_and_non_bus_schemes(excluded: dict) -> None:
    result = policy.appraise({**BENCHMARKED, **excluded}, _cited())
    assert result["fare_revenue"] is None and result["unavailable"]["fare_revenue"]


@pytest.mark.parametrize("scenario", ["ps1", "ps2", "ps3", "ps4"])
def test_fare_benchmark_and_residual_apply_to_every_provincial_bus_scenario(
    scenario: str,
) -> None:
    p = _cited()
    # ps3 and ps4 have no Cerema opex bounds, so the record cites its own operating cost.
    annual = {**BENCHMARKED["annual"], "local_operating_cost": 300.0}
    study = {**BENCHMARKED, "scenario": scenario, "annual": annual}
    got = policy.appraise(study, p)
    assert got["fare_revenue"] == pytest.approx(380 * FARE_2022)
    base = policy.appraise({**study, "residual_value": 0.0}, p)
    rate = p["rural_discount"]["1"] if scenario == "ps3" else DISCOUNT
    residual = 1000.0 * (1 - 2 / 20) / (1 + rate) ** 2
    for case in ("low", "high"):
        assert got["sensitivity"][case]["pv_costs"] == pytest.approx(
            base["sensitivity"][case]["pv_costs"] - residual,
        )


def test_residual_is_on_capital_before_optimism_bias() -> None:
    p = _cited()
    risk_adjusted = {**BENCHMARKED, "capital_risk_adjusted": True}
    plain = policy.appraise(BENCHMARKED, p)["sensitivity"]["low"]["pv_costs"]
    zero = policy.appraise({**BENCHMARKED, "residual_value": 0.0}, p)["sensitivity"]["low"]
    adjusted = policy.appraise(risk_adjusted, p)["sensitivity"]["low"]["pv_costs"]
    zero_adjusted = policy.appraise(
        {**risk_adjusted, "residual_value": 0.0}, p,
    )["sensitivity"]["low"]["pv_costs"]
    # The residual deducted is the same with or without the capital uplift.
    assert zero["pv_costs"] - plain == pytest.approx(zero_adjusted - adjusted)


@pytest.mark.parametrize(("asset", "life"), [("electric_new", 20), ("diesel", 15), ("gnv", 15)])
def test_straight_line_residual_is_socio_economic_only(asset: str, life: int) -> None:
    p = _cited()
    study = {**BENCHMARKED, "fr_asset_type": asset}
    derived = policy.appraise(study, p)
    none = policy.appraise({**study, "residual_value": 0.0}, p)
    discounted = 1000.0 * (1 - 2 / life) / (1 + DISCOUNT) ** 2
    for case in ("low", "high"):
        got, base = derived["sensitivity"][case], none["sensitivity"][case]
        assert got["pv_costs"] == pytest.approx(base["pv_costs"] - discounted)
        assert got["pv_net_public_expenditure"] == base["pv_net_public_expenditure"]


def test_residual_is_zero_past_the_life_and_null_without_an_asset_type() -> None:
    p = _cited()
    spent = {**BENCHMARKED, "years": 20}
    low = policy.appraise(spent, p)["sensitivity"]["low"]
    without = policy.appraise({**spent, "residual_value": 0.0}, p)["sensitivity"]["low"]
    assert low["pv_costs"] == pytest.approx(without["pv_costs"])
    unknown = {key: value for key, value in BENCHMARKED.items() if key != "fr_asset_type"}
    low = policy.appraise(unknown, p)["sensitivity"]["low"]
    assert low["pv_costs"] is None and low["unavailable"]["pv_costs"]


def test_thermal_bus_factor_and_agglomeration_sensitivity() -> None:
    p = _cited()
    study = {**BENCHMARKED, "fr_asset_type": "diesel", "forecasts": {}}
    result = policy.appraise(study, p)
    assert result["net_tonnes_saved"] == pytest.approx(CAR_TONNES - 500 * THERMAL_FACTOR / 1000)
    j3 = policy._carbon_stats(study, result, p, mode="bus")
    assert j3["co2_saving_tonnes"] == pytest.approx(result["net_tonnes_saved"])
    sensitivity = j3["bus_factor_sensitivity"]
    assert sensitivity["gross_bus_tonnes_low"] == pytest.approx(500 * 1.384 / 1000)
    assert sensitivity["gross_bus_tonnes_high"] == pytest.approx(500 * 1.599 / 1000)
    assert sensitivity["unavailable"] == {}


def test_thermal_bus_factor_never_covers_electric_or_cited_fleets() -> None:
    p = _cited()
    electric = policy.appraise(BENCHMARKED, p)
    assert electric["net_tonnes_saved"] is None and electric["unavailable"]["net_tonnes_saved"]
    study = {**BENCHMARKED, "fr_asset_type": "diesel"}
    cited = {**study, "annual": {**study["annual"], "bus_kgco2e_per_vehicle_km": 2.0}}
    result = policy.appraise(cited, p)
    assert result["net_tonnes_saved"] == pytest.approx(CAR_TONNES - 1.0)
    # The range is gross bus tonnes at the Guide CO2 bounds, whatever factor the record cites.
    gross = policy._carbon_stats(cited, result, p, mode="bus")["bus_factor_sensitivity"]
    assert gross["gross_bus_tonnes_high"] == pytest.approx(500 * 1.599 / 1000)


def test_bus_factor_sensitivity_is_null_with_reason_without_vehicle_km() -> None:
    p = _cited()
    annual = {
        k: v for k, v in BENCHMARKED["annual"].items()
        if k not in {"additional_vehicle_km", "frequency_scales_service_km"}
    }
    study = {**BENCHMARKED, "fr_asset_type": "diesel", "forecasts": {}, "annual": annual}
    j3 = policy._carbon_stats(study, policy.appraise(study, p), p, mode="bus")
    gross = j3["bus_factor_sensitivity"]
    for field in ("gross_bus_tonnes_low", "gross_bus_tonnes_high"):
        assert gross[field] is None and gross["unavailable"][field]
        assert field not in gross["unverified"]  # A reviewed scheme stays strict.
    none = policy._carbon_stats(None, policy.appraise(None, p), p, mode="bus")
    gross = none["bus_factor_sensitivity"]
    assert gross["gross_bus_tonnes_low"] is None and gross["unavailable"]["gross_bus_tonnes_high"]
    assert {m.json_path for m in policy.SECTION_METRICS} >= {
        "$.bus_factor_sensitivity.gross_bus_tonnes_low",
        "$.bus_factor_sensitivity.gross_bus_tonnes_high",
    }


@pytest.mark.parametrize("mode", ["all", None])
def test_bus_factor_block_is_expected_in_bus_mode_only(mode: str | None) -> None:
    p = _cited()
    study = {**BENCHMARKED, "fr_asset_type": "diesel", "forecasts": {}}
    for scheme in (study, None):
        j3 = policy._carbon_stats(scheme, policy.appraise(scheme, p), p, mode=mode)
        assert "bus_factor_sensitivity" not in j3


@pytest.mark.parametrize(
    ("mode", "published", "status"),
    [
        ("bus", '{"bus_factor_sensitivity": {"gross_bus_tonnes_low": 12.5}}', "UNVERIFIED"),
        ("all", "{}", "PASS"),
        ("all", '{"bus_factor_sensitivity": {"gross_bus_tonnes_low": 12.5}}', "FAIL"),
        ("bus", "{}", "FAIL"),
    ],
)
def test_bus_factor_status_without_a_reviewed_scheme(
    mode: str, published: str, status: str,
) -> None:
    p = _cited()
    metric = next(
        m for m in policy.SECTION_METRICS
        if m.json_path == "$.bus_factor_sensitivity.gross_bus_tonnes_low"
    )
    reference = policy._carbon_stats(
        None, policy.appraise(None, p), p, mode=mode, inventory_checked=True,
    )
    with duckdb.connect() as db:
        actual = query_section(db, "SELECT ?::JSON", metric, [published])
        expected = query_section(db, "SELECT ?::JSON", metric, [json.dumps(reference)])
    check = compare_section("a", metric, actual, expected)
    assert check.status == status
    if status == "UNVERIFIED":
        assert check.detail == policy.GROSS_BUS_SCREENED


def test_verifier_carbon_plateau_and_valuation_year() -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    for year in (2060, 2061, 2070):
        assert policy._quinet_2025_price(year, 2022, p) == pytest.approx(_rebase(771.3, 2023))
        assert policy._quinet_2019_price(year, 2022, p) == pytest.approx(_rebase(1184.0, 2015))
    assert policy._quinet_2019_price(2024, 2022, p) == pytest.approx(
        _rebase(53 + (246 - 53) * 6 / 12, 2015),
    )
    assert policy._quinet_2019_price(2045, 2022, p) == pytest.approx(
        _rebase(491 * 1.045 ** 5, 2015),
    )
    scheme_2030 = {
        **PS1, "opening_year": 2030, "price_year": 2022, "years": 1, "forecasts": {},
        "annual": {"net_tonnes_saved": 2.0},
    }
    stats = policy._carbon_stats(scheme_2030, {}, p, None)
    assert stats["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] == pytest.approx(
        2 * 246 * 1.1201 / 1000,
    )

    # 2027 valuation publishes Quinet 2025 central price (€259.97/t in 2022 euros).
    scheme_2027 = {**scheme_2030, "opening_year": 2027}
    stats_2027 = policy._carbon_stats(scheme_2027, {}, p, None)
    assert round(stats_2027["carbon_price"], 2) == 259.97

    # 2024 appraisal with 2 tonnes values Quinet 2019 (€334.91 in 2022 prices) while keeping central
    # Quinet 2025 fields null.
    scheme_2024 = {**scheme_2030, "opening_year": 2024}
    stats_2024 = policy._carbon_stats(scheme_2024, {}, p, None)
    q19_2024_price = _rebase(149.5, 2015)
    assert stats_2024["carbon_price"] is None and stats_2024["unavailable"]["carbon_price"]
    assert stats_2024["co2_value_k"] is None and stats_2024["unavailable"]["co2_value_k"]
    assert stats_2024["carbon_sensitivity"]["quinet_2019"]["carbon_price"] == pytest.approx(
        q19_2024_price,
    )
    assert stats_2024["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] == pytest.approx(
        2.0 * q19_2024_price / 1000, abs=1e-5,
    )
    assert round(stats_2024["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] * 1000, 2) == 334.91
    # Reviewed 2024: the verifier's own tariff table proves the missing central
    # price, and the exhibit's monetary wording for a value missing only its price.
    assert policy.QUINET_2025_BEFORE in stats_2024["verified_null"]["carbon_price"]
    assert policy.NO_CARBON_VALUE in stats_2024["verified_null"]["co2_value_k"]
    assert "co2_value_k" not in stats_2024["unverified"]

    # Unreviewed j3 (scheme is None) uses the screen's opening/valuation year and marks
    # uncomputed emissions/values unverified until the raw inventory has been checked.
    unreviewed_none = policy._carbon_stats(None, {}, p, None)
    assert unreviewed_none["co2_saving_tonnes"] is None
    assert unreviewed_none["unverified"]["co2_saving_tonnes"]
    assert unreviewed_none["modal_shift_trips"] is None
    assert unreviewed_none["unverified"]["modal_shift_trips"]
    assert unreviewed_none["co2_value_k"] is None and unreviewed_none["unverified"]["co2_value_k"]
    assert unreviewed_none["carbon_price"] is None and unreviewed_none["unverified"]["carbon_price"]
    assert unreviewed_none["carbon_sensitivity"]["quinet_2019"]["unverified"]["carbon_price"]

    unreviewed_2027 = policy._carbon_stats(
        None, {}, p, screen={"opening_year": 2027, "price_year": 2022},
    )
    assert round(unreviewed_2027["carbon_price"], 2) == 259.97
    assert "carbon_price" not in unreviewed_2027["unverified"]
    assert unreviewed_2027["carbon_sensitivity"]["quinet_2019"]["carbon_price"] == pytest.approx(
        _rebase(53 + (246 - 53) * 9 / 12, 2015),
    )
    assert unreviewed_2027["unverified"]["co2_saving_tonnes"]
    assert unreviewed_2027["carbon_sensitivity"]["quinet_2019"]["unverified"]["co2_value_k"]

    unreviewed_2024 = policy._carbon_stats(
        None, {}, p, screen={"opening_year": 2024, "price_year": 2022},
    )
    assert unreviewed_2024["carbon_price"] is None
    assert unreviewed_2024["unavailable"]["carbon_price"]
    assert "carbon_price" not in unreviewed_2024["unverified"]
    assert round(unreviewed_2024["carbon_sensitivity"]["quinet_2019"]["carbon_price"], 2) == 167.45
    # The verifier's own tables prove the missing tariff, so the reason is checked.
    assert unreviewed_2024["verified_null"]["carbon_price"] == (
        unreviewed_2024["unavailable"]["carbon_price"],
        policy.SCREEN_PRICE_FALLBACK,
        policy.QUINET_2025_BEFORE,
    )


def test_unreviewed_j3_screen_2027_and_2024_via_prepare(tmp_path: Path) -> None:
    _raw(tmp_path)
    _add_screens(tmp_path, ("all", "j3", {
        "carbon_valuation_year": 2027, "hypothetical_modal_transfer_percent": 10.0,
        "car_trips_replaced": 25.0,
    }, None))
    # Add a 2024 j3 screen for corse and a float 2022.0 price_year column (stored Parquet schema).
    path = tmp_path / policy.SCHEMES
    corse_row = pd.DataFrame(
        [("section", "corse", "all", "bus", "j3", "{}", 2024, None)],
        columns=[
            "record_type", "region", "urban_rural", "mode", "section_id", "stats_json",
            "opening_year", "value",
        ],
    )
    df = pd.concat([pd.read_parquet(path), corse_row], ignore_index=True)
    df["price_year"] = np.where(df["record_type"] == "section", 2022.0, np.nan)
    # Remove reviewed PS1 for all so j3 is unreviewed in both scopes.
    df = df[~((df["record_type"] == "appraisal_input") & (df["region"] == "all"))]
    df.to_parquet(path, index=False)

    p = policy._parameters(REPO / policy.PARAMETERS)
    assert policy._rebase(100.0, 2023.0, 2022.0, p["indices"]) == pytest.approx(
        100.0 * CPI[2022] / CPI[2023]
    )

    metrics = {m.key: m for m in policy.SECTION_METRICS}
    with duckdb.connect() as db:
        _service(db)
        prepare(db, tmp_path, SecondEvidence())
        all_j3 = _payload(db, J3, "all")
        assert round(all_j3["carbon_price"], 2) == 259.97
        assert all_j3["verified_null"]["co2_saving_tonnes"]
        assert all_j3["modal_shift_trips"] is None and all_j3["verified_null"]["modal_shift_trips"]

        corse_j3 = _payload(db, J3, "corse")
        assert corse_j3["carbon_price"] is None and corse_j3["unavailable"]["carbon_price"]
        assert "carbon_price" not in corse_j3["unverified"]
        assert round(corse_j3["carbon_sensitivity"]["quinet_2019"]["carbon_price"], 2) == 167.45

        _scope(db, "corse")
        cp_metric = metrics["j3_carbon:$.carbon_price"]
        tonnes_metric = metrics["j3_carbon:$.co2_saving_tonnes"]
        expected_cp = query_section(db, cp_metric.second, cp_metric)
        expected_tonnes = query_section(db, tonnes_metric.second, tonnes_metric)
        assert compare_section(
            "a", cp_metric, SectionObservation(None, "No 2024 price."), expected_cp,
        ).status == "FAIL"
        assert compare_section(
            "a", cp_metric,
            SectionObservation(None, "The opening year precedes the Quinet 2025 trajectory."),
            expected_cp,
        ).status == "PASS (verified null)"
        assert compare_section(
            "a", cp_metric, SectionObservation(244.10), expected_cp,
        ).status == "FAIL"
        assert compare_section(
            "a", tonnes_metric, SectionObservation(None, "No study."), expected_tonnes,
        ).status == "FAIL"
        assert compare_section(
            "a", tonnes_metric,
            SectionObservation(
                None, "Needs scope-matched published car-diversion evidence for the added service "
                      "and cohort.",
            ),
            expected_tonnes,
        ).status == "PASS (verified null)"
        assert compare_section(
            "a", tonnes_metric, SectionObservation(0.0), expected_tonnes,
        ).status == "FAIL"


def test_j3_emissions_balance_uses_vehicle_km_basis_per_dgitm_iv6() -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    # DGITM IV.6 §2: diverted car veh-km * 0.2142 kg/veh-km minus added bus veh-km * factor.
    # Review case: 1,000 avoided car-km * 0.2142 - 250 added bus-km (500 * (3/2 - 1)) * 1.24
    # = (214.2 - 310.0) / 1000 = -0.0958 tCO2e.
    cited_bus_factor = {
        "kg_co2e_per_vehicle_km": 1.24,
        "source_title": "ADEME Base Carbone v23.6 B7 ID 43013",
        "url": "https://data.ademe.fr/datasets/base-carboner",
        "table_page": "B7 ID 43013",
    }
    review_study = {
        **PS1, "opening_year": 2027, "years": 1, "forecasts": {},
        "annual": {
            "removed_car_km": 1000.0,
            "service_km_before": 500.0, "frequency_before": 2.0, "frequency_after": 3.0,
            "frequency_scales_service_km": True,
            "fr_bus_emission_factor": cited_bus_factor,
        },
    }
    review_appraisal = policy.appraise(review_study, p)
    review_j3 = policy._carbon_stats(review_study, review_appraisal, p)
    assert review_appraisal["net_tonnes_saved"] == pytest.approx(-0.0958)
    assert review_j3["co2_saving_tonnes"] == pytest.approx(-0.0958)

    # Uncited fr_bus_emission_factor is rejected (null + reason).
    uncited_study = {
        **review_study,
        "annual": {
            **review_study["annual"],
            "fr_bus_emission_factor": {"kg_co2e_per_vehicle_km": 1.24},
        },
    }
    uncited_res = policy.appraise(uncited_study, p)
    assert uncited_res["net_tonnes_saved"] is None
    assert "IV.6" in uncited_res["unavailable"]["net_tonnes_saved"]

    # 5 diverted cars * 10 km / 1.25 occ = 40 car veh-km (* 0.2142 = 8.568 kgCO2e);
    # 10 added bus veh-km * 0.8568 kgCO2e/veh-km = 8.568 kgCO2e -> 0.0 t saved.
    study = {
        **PS1, "opening_year": 2024, "years": 1, "forecasts": {},
        "annual": {
            "baseline_passengers": 100.0, "intervention_passengers": 120.0,
            "displaced_car_share": 0.25, "displaced_car_trip_km": 10.0,
            "displaced_car_occupancy": 1.25, "additional_vehicle_km": 10.0,
            "bus_energy_per_vehicle_km": 0.4, "bus_energy_kgco2e_per_unit": 2.142,
        },
    }
    appraisal = policy.appraise(study, p)
    j3 = policy._carbon_stats(study, appraisal, p)
    assert j3["modal_shift_trips"] == pytest.approx(5.0)
    assert j3["co2_saving_tonnes"] == pytest.approx(0.0)
    assert j3["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] == pytest.approx(0.0)

    # With no cited factor a thermal fleet takes the FR-03c 1.135 kgCO2e per vehicle-km. An
    # electric fleet has none: null with a reason, even when passenger-km fields exist.
    pkm_only = {
        **study,
        "annual": {
            "baseline_passengers": 100.0, "intervention_passengers": 120.0,
            "displaced_car_share": 0.25, "displaced_car_trip_km": 10.0,
            "displaced_car_occupancy": 1.25, "additional_vehicle_km": 10.0, "bus_trip_km": 5.0,
        },
    }
    thermal = policy.appraise(pkm_only, p)
    assert thermal["net_tonnes_saved"] == pytest.approx((40 * 0.2142 - 10 * 1.135) / 1000)
    pkm_only = {**pkm_only, "fr_asset_type": "electric_new"}
    pkm_appraisal = policy.appraise(pkm_only, p)
    pkm_j3 = policy._carbon_stats(pkm_only, pkm_appraisal, p)
    assert pkm_appraisal["net_tonnes_saved"] is None
    assert pkm_j3["co2_saving_tonnes"] is None
    assert "IV.6" in pkm_j3["unavailable"]["co2_saving_tonnes"]


def test_statutory_fuel_vat_after_ticpe_and_constant_rate_rules() -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    base_annual = {
        **PS2["annual"], "public_tax_loss": None, "fr_fuel_tax_basis": "statutory",
        "fr_general_vat_base_change_ht": 0, "fr_pt_vat_base_change_ht": 0,
        "fr_electricity_fixed_base_change_ht": 0, "fr_electricity_usage_base_change_ht": 0,
        "fr_household_transport_spend_change_ttc": 0, "fr_other_tax_receipts_change": 0,
    }
    # V.8 pp. 1, 15–16: statutory duty only (VAT belongs in fr_general_vat_base_change_ht).
    study_2018_held = {
        **PS2, "price_year": 2022, "opening_year": 2022, "years": 1, "forecasts": {},
        "fr_fuel_tax_evaluation_year": 2018,
        "annual": {
            **base_annual,
            "fr_fuel_quantities_saved": [{"fuel": "petrol", "quantity_saved": 100}],
        },
    }
    res_2018_held = policy.appraise(study_2018_held, p)
    assert res_2018_held["public_tax_loss"] == pytest.approx(100 * 0.6829 * 112.01 / 103.09)

    # H2: undocumented evaluation year (e.g. 2020 or 2022 with no override) -> null + reason.
    for missing_eval_year in (2020, 2022):
        study_undoc = {
            **PS2, "price_year": 2022, "opening_year": 2022, "years": 1, "forecasts": {},
            "fr_fuel_tax_evaluation_year": missing_eval_year,
            "annual": {
                **base_annual,
                "fr_fuel_quantities_saved": [{"fuel": "petrol", "quantity_saved": 100}],
            },
        }
        res_undoc = policy.appraise(study_undoc, p)
        assert res_undoc["public_tax_loss"] is None
        assert f"petrol fuel-tax rate for {missing_eval_year}" in (
            res_undoc["unavailable"]["public_tax_loss"]
        )

    # HIGH NEW: 100 L diesel 2023 IDF with supplied VAT base (duty already in VAT base) = €90.74.
    vat_base_2022 = -100 * (1.0 + 0.6264) * 112.01 / 117.47
    study_2023_vat = {
        **PS2, "price_year": 2022, "opening_year": 2023, "years": 1, "forecasts": {},
        "annual": {
            **base_annual,
            "fr_general_vat_base_change_ht": vat_base_2022,
            "fr_fuel_quantities_saved": [{"fuel": "diesel", "zone": "idf", "quantity_saved": 100}],
        },
    }
    res_2023_vat = policy.appraise(study_2023_vat, p)
    assert round(res_2023_vat["public_tax_loss"], 2) == 90.74

    # Statutory tax: evaluation_duty_per_unit overrides statutory (€61.98);
    # duty_per_unit is ignored.
    study_eval = {
        **PS2, "price_year": 2022, "opening_year": 2031, "years": 1, "forecasts": {},
        "fr_fuel_tax_evaluation_year": 2018,
        "annual": {
            **base_annual,
            "fr_fuel_quantities_saved": [{"fuel": "diesel", "quantity_saved": 100}],
        },
    }
    assert policy.appraise(study_eval, p)["public_tax_loss"] == pytest.approx(
        100 * 0.5940 * 112.01 / 103.09,
    )
    study_override = {
        **PS2, "price_year": 2022, "opening_year": 2031, "years": 1, "forecasts": {},
        "fr_fuel_tax_evaluation_year": 2023,
        "annual": {
            **base_annual,
            "fr_fuel_quantities_saved": [
                {
                    "fuel": "diesel",
                    "zone": "idf",
                    "quantity_saved": 100,
                    "evaluation_duty_per_unit": 0.65,
                },
            ],
        },
    }
    res_override = policy.appraise(study_override, p)
    assert round(res_override["public_tax_loss"], 2) == 61.98
    assert res_override["public_tax_loss"] == pytest.approx(100 * 0.65 * 112.01 / 117.47)

    # Undated statutory override (no fr_fuel_tax_evaluation_year) -> null + reason.
    undated_override = {
        **study_override,
        "opening_year": 2023,
    }
    undated_override.pop("fr_fuel_tax_evaluation_year")
    res_undated_override = policy.appraise(undated_override, p)
    assert res_undated_override["public_tax_loss"] is None
    assert "fiscal evaluation year for diesel in 2023" in (
        res_undated_override["unavailable"]["public_tax_loss"]
    )

    study_wrong_override = {
        **study_override,
        "annual": {
            **base_annual,
            "fr_fuel_quantities_saved": [
                {"fuel": "diesel", "zone": "idf", "quantity_saved": 100, "duty_per_unit": 0.65},
            ],
        },
    }
    assert round(policy.appraise(study_wrong_override, p)["public_tax_loss"], 2) == 59.73

    # V.8 p. 1 & p. 16: 2024 statutory diesel held constant in 2026;
    # HGV stays at 2018 rate when eval=2018.
    study_2026_diesel = {
        **PS2, "price_year": 2022, "opening_year": 2026, "years": 1, "forecasts": {},
        "fr_fuel_tax_evaluation_year": 2024,
        "annual": {
            **base_annual,
            "fr_fuel_quantities_saved": [
                {"fuel": "diesel", "zone": "other", "quantity_saved": 100},
            ],
        },
    }
    assert policy.appraise(study_2026_diesel, p)["public_tax_loss"] == pytest.approx(
        100 * (60.75 / 100) * 112.01 / 119.82,
    )
    study_2026_hgv = {
        **study_2026_diesel,
        "fr_fuel_tax_evaluation_year": 2018,
        "annual": {
            **base_annual,
            "fr_fuel_quantities_saved": [{"fuel": "hgv_after_refund", "quantity_saved": 50}],
        },
    }
    assert policy.appraise(study_2026_hgv, p)["public_tax_loss"] == pytest.approx(
        50 * 0.4319 * 112.01 / 103.09,
    )

    # Missing zone in 2024 statutory diesel -> null with reason.
    missing_zone = {
        **study_2026_diesel,
        "annual": {
            **base_annual,
            "fr_fuel_quantities_saved": [{"fuel": "diesel", "quantity_saved": 10}],
        },
    }
    res_missing = policy.appraise(missing_zone, p)
    assert res_missing["public_tax_loss"] is None
    assert "diesel fuel-tax rate for 2024" in res_missing["unavailable"]["public_tax_loss"]


@pytest.mark.parametrize("years", [15, 20])
def test_ams_non_anchor_uses_held_evaluation_rate_with_vat_after_ticpe(years: int) -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    # H2: 10 L AMS petrol 2031 with 2018 evaluation year and 0.8 EUR pre-duty price -> €10.64.
    study = {
        **PS2, "price_year": 2022, "opening_year": 2030, "years": years, "forecasts": {},
        "fr_fuel_tax_evaluation_year": 2018,
        "annual": {
            **PS2["annual"], "public_tax_loss": None, "fr_fuel_tax_basis": "ams",
            "fr_fuel_quantities_saved": [
                {"fuel": "petrol", "quantity_saved": 10, "pre_duty_price_per_unit": 0.8},
            ],
            "fr_general_vat_base_change_ht": 0, "fr_pt_vat_base_change_ht": 0,
            "fr_electricity_fixed_base_change_ht": 0, "fr_electricity_usage_base_change_ht": 0,
            "fr_household_transport_spend_change_ttc": 0, "fr_other_tax_receipts_change": 0,
        },
    }
    result = policy.appraise(study, p)
    anchor_2030 = 10 * (1.02 + 0.39) * 1.1201
    held_2031 = 10 * (0.6829 + 0.20 * (0.8 + 0.6829)) * 112.01 / 103.09
    assert round(held_2031, 2) == 10.64
    assert result["public_tax_loss"] == pytest.approx(anchor_2030)
    assert result["bcr"] is not None
    # Verify year 2031 directly as a 1-year study.
    study_2031 = {**study, "opening_year": 2031, "years": 1}
    assert policy.appraise(study_2031, p)["public_tax_loss"] == pytest.approx(held_2031)

    # Missing pre-duty price in 2031 -> null with reason.
    missing_pre_duty = {
        **study_2031,
        "annual": {
            **study["annual"],
            "fr_fuel_quantities_saved": [{"fuel": "petrol", "quantity_saved": 10}],
        },
    }
    res_missing = policy.appraise(missing_pre_duty, p)
    assert res_missing["public_tax_loss"] is None
    assert "2031 pre-duty petrol price in 2018 euros for VAT" in (
        res_missing["unavailable"]["public_tax_loss"]
    )

    # H2: 2020 eval year with no reviewed duty -> null + reason (no 2018 fallback).
    undoc_2020 = {**study_2031, "fr_fuel_tax_evaluation_year": 2020}
    res_2020 = policy.appraise(undoc_2020, p)
    assert res_2020["public_tax_loss"] is None
    assert "petrol fuel-tax rate for 2020" in res_2020["unavailable"]["public_tax_loss"]


def test_verify_registry_has_no_production_imports() -> None:
    registry_text = (REPO / "src/aequitas/verify/registry.py").read_text(encoding="utf-8")
    assert "aequitas.france" not in registry_text
    assert "aequitas.analytics" not in registry_text


@pytest.mark.parametrize("years", [15, 20])
def test_ame_constant_professional_diesel_populates_non_anchor_years(years: int) -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    study = {
        **PS2, "price_year": 2022, "opening_year": 2030, "years": years, "forecasts": {},
        "annual": {
            **PS2["annual"], "public_tax_loss": None, "fr_fuel_tax_basis": "ame",
            "fr_fuel_quantities_saved": [{"fuel": "professional_diesel", "quantity_saved": 10}],
            "fr_general_vat_base_change_ht": 0, "fr_pt_vat_base_change_ht": 0,
            "fr_electricity_fixed_base_change_ht": 0, "fr_electricity_usage_base_change_ht": 0,
            "fr_household_transport_spend_change_ttc": 0, "fr_other_tax_receipts_change": 0,
        },
    }
    result = policy.appraise(study, p)
    assert result["public_tax_loss"] == pytest.approx(10 * 0.43 * 1.1201)
    assert result["bcr"] is not None


def test_electricity_subscription_vat_transition_requires_split_even_at_zero_net() -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    base_annual = {
        **PS2["annual"], "public_tax_loss": None, "fr_fuel_tax_basis": "ame",
        "fr_fuel_quantities_saved": [],
        "fr_general_vat_base_change_ht": 0, "fr_pt_vat_base_change_ht": 0,
        "fr_electricity_fixed_base_change_ht": 0, "fr_electricity_usage_base_change_ht": 0,
        "fr_household_transport_spend_change_ttc": 0, "fr_other_tax_receipts_change": 0,
    }
    missing_split = {
        **PS2, "price_year": 2022, "opening_year": 2025, "years": 1, "forecasts": {},
        "annual": base_annual,
    }
    res_missing = policy.appraise(missing_split, p)
    assert res_missing["public_tax_loss"] is None
    assert "reduced-rate subscription base" in res_missing["unavailable"]["public_tax_loss"]
    assert res_missing["bcr"] is None

    # A €100 shift from 5.5% to 20% leaves net subscription base 0 and lowers tax_loss by €14.50.
    offset_split = {
        **missing_split,
        "annual": {**base_annual, "fr_electricity_fixed_reduced_base_change_ht": -100},
    }
    res_offset = policy.appraise(offset_split, p)
    assert res_offset["public_tax_loss"] == pytest.approx(-14.50)

    # Pre-2025 uses 5.5% when split omitted; post-2025 uses 20% without needing split.
    pre = policy.appraise({
        **PS2, "price_year": 2022, "opening_year": 2024, "years": 1, "forecasts": {},
        "annual": {**base_annual, "fr_electricity_fixed_base_change_ht": 100},
    }, p)
    post = policy.appraise({
        **PS2, "price_year": 2022, "opening_year": 2026, "years": 1, "forecasts": {},
        "annual": {**base_annual, "fr_electricity_fixed_base_change_ht": 100},
    }, p)
    assert pre["public_tax_loss"] == pytest.approx(-5.5)
    assert post["public_tax_loss"] == pytest.approx(-20.0)

    # After 2025, an unavailable/unconvertible reduced-rate split must not null the tax result.
    post_unavail_split = policy.appraise({
        **PS2, "price_year": 2022, "opening_year": 2026, "years": 1, "forecasts": {},
        "annual": {
            **base_annual,
            "fr_electricity_fixed_reduced_base_change_ht": None,
            "fr_unavailable_money": {
                "fr_electricity_fixed_reduced_base_change_ht": "No INSEE CPI conversion.",
            },
        },
    }, p)
    assert post_unavail_split["public_tax_loss"] == pytest.approx(0.0)
    assert post_unavail_split["bcr"] is not None


@pytest.mark.parametrize(
    ("mode", "distance", "expected_2015"),
    [
        ("car", 15, 8.4),
        ("car", 50, 0.096 * 50 + 6.5),
        ("car", 80, 14.1),
        ("car", 200, 0.006 * 200 + 13.6),
        ("car", 500, 16.2),
        ("coach", 200, -0.020 * 200 + 20.5),
    ],
)
def test_igedd_sensitivity_retains_dgitm_interurban_distance_bands(
    mode: str, distance: float, expected_2015: float,
) -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    study = {
        **PS2, "price_year": 2022, "opening_year": 2026, "years": 1, "forecasts": {},
        "fr_interurban_mode": mode,
        "annual": {**PS2["annual"], "fr_interurban_distance_km": distance},
    }
    expected = _rebase(expected_2015 * 1.012 ** (11 * 0.7), 2015)
    res = policy.appraise(study, p)
    assert res["vot"] == pytest.approx(expected)
    assert res["parameter_sensitivity"]["igedd_vot"]["vot"] == pytest.approx(expected)


def test_noise_dense_traffic_rules_and_horizon_limits() -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    study = {
        **PS1, "opening_year": 2025, "years": 1, "forecasts": {},
        "annual": {
            **PS1["annual"],
            "fr_noise_segments": [
                {"road": "national_departmental", "density": "urban", "basis": "marginal",
                 "urban_road": True, "capacity_share": 0.9,
                 "vl_km_saved": 1000, "pl_km_saved": 1000},
                {"road": "national_departmental", "density": "interurban", "basis": "marginal",
                 "urban_road": False, "capacity_share": 0.8, "vl_km_saved": 1000, "pl_km_saved": 0},
            ],
        },
    }
    # Urban dense (>0.8): 0.36*0.9 + 2.6*1.1; Interurban at 0.8 (not >0.8): 0.13*1.0
    expected_2015 = (0.36 * 0.9 + 2.6 * 1.1 + 0.13) * 1.015 ** 10
    assert policy.appraise(study, p)["noise_benefit"] == pytest.approx(_rebase(expected_2015, 2015))

    # Mean basis above 80% capacity has no published multiplier -> null with reason.
    bad_mean = {
        **study,
        "annual": {
            **study["annual"],
            "fr_noise_segments": [
                {"road": "communal", "density": "urban", "basis": "mean",
                 "urban_road": True, "capacity_share": 0.85, "vl_km_saved": 100, "pl_km_saved": 0},
            ],
        },
    }
    res_bad = policy.appraise(bad_mean, p)
    assert res_bad["noise_benefit"] is None and res_bad["unavailable"]["noise_benefit"]


def test_partial_reviewed_j3_does_not_leak_screen_carbon_value() -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    partial_study = {
        **PS1, "opening_year": 2040, "years": 1, "forecasts": {}, "annual": {},
    }
    appraisal = policy.appraise(partial_study, p)
    j3 = policy._carbon_stats(partial_study, appraisal, p, {"bus": 122.0, "car": 200.0})
    assert j3["carbon_price"] == pytest.approx(256.0 * 1.032 ** 15 * 112.01 / 117.47)
    assert j3["carbon_sensitivity"]["quinet_2019"]["carbon_price"] == pytest.approx(491.0 * 1.1201)
    assert j3["co2_saving_tonnes"] is None and j3["unavailable"]["co2_saving_tonnes"]
    assert j3["co2_value_k"] is None and j3["unavailable"]["co2_value_k"]
    assert j3["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] is None
    assert j3["carbon_sensitivity"]["quinet_2019"]["unavailable"]["co2_value_k"]


@pytest.mark.parametrize("tier", ["idf", "a_plus"])
def test_verifier_excludes_multimodal_tcu_cost_rates_from_bus_sensitivity(tier: str) -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    study = {**PS1, "forecasts": {}, "fr_tcu_tier": tier}
    results = policy.appraise(study, p)["parameter_sensitivity"]
    for name in ("tcu_opex_2022", "tcu_charges_2019"):
        field = policy.NAMED_CHECKS[name]
        assert results[name][field] is None and results[name]["unavailable"][field]


@pytest.mark.parametrize("years", [15, 20])
def test_verifier_explains_annual_tax_gaps(years: int) -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    study = {
        **PS2, "price_year": 2022, "opening_year": 2030, "years": years, "forecasts": {},
        "annual": {
            **PS2["annual"], "public_tax_loss": None, "fr_fuel_tax_basis": "ams",
            "fr_fuel_quantities_saved": [{"fuel": "diesel", "quantity_saved": 10}],
            "fr_general_vat_base_change_ht": 0, "fr_pt_vat_base_change_ht": 0,
            "fr_electricity_fixed_base_change_ht": 0, "fr_electricity_usage_base_change_ht": 0,
            "fr_household_transport_spend_change_ttc": 0, "fr_other_tax_receipts_change": 0,
        },
    }
    result = policy.appraise(study, p)
    assert result["public_tax_loss"] == pytest.approx(10 * (1.09 + 0.40) * 1.1201)
    assert result["pv_benefits"] is not None
    assert result["bcr"] is None
    assert "fiscal evaluation year for diesel in 2031" in result["unavailable"]["bcr"]


@pytest.mark.parametrize(
    ("alias", "value"),
    [
        ("annual_additional_trips", 380.0),
        ("co2_saving_t_yr", (380 * 0.1 * 10 / 1.25 * CAR_OPERATING_FACTOR - 500 * 1.2) / 1000),
    ],
)
def test_scenario_checks_cover_additional_trips_and_carbon_aliases(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence], alias: str, value: float,
) -> None:
    db, _ = prepared
    metrics = {m.key: m for m in policy.SECTION_METRICS}
    locations = [
        (section, f"$.scenario.{alias}") for section in (G5, *SCENARIO_SECTIONS.values())
    ] + [(PS5, f"$.rows[{i}].{alias}") for i in range(4)]
    for section, path in locations:
        assert f"{section}:{path}" in metrics
        metric = metrics[f"{section}:{path}"]
        _scope(db, "corse")
        expected = query_section(db, metric.second, metric)
        assert (
            expected.present and expected.value is None and expected.reason
        )
        explained = SectionObservation(None, "Needs a reviewed scheme appraisal for this filter.")
        assert compare_section("a", metric, explained, expected).status == "PASS (verified null)"
        assert compare_section("a", metric, SectionObservation(1.0), expected).status == "FAIL"
    _scope(db, "all")
    metric = metrics[f"{G5}:$.scenario.{alias}"]
    expected = query_section(db, metric.second, metric)
    assert compare_section("a", metric, SectionObservation(value), expected).status == "PASS"
    assert compare_section("a", metric, SectionObservation(value + 1), expected).status == "FAIL"


def test_region_with_aoms_but_no_readiness_scores_accepts_explained_null(tmp_path: Path) -> None:
    _raw(tmp_path)
    scope = Scope("bus", "corse", "all")
    metric = next(
        m for m in policy.SECTION_METRICS if m.key == "bsa3_tier_distribution:$.top_score"
    )
    with duckdb.connect() as db:
        _service(db)
        # Corsica's one AOM has governance tier but no VM rate or coverage observations.
        db.execute("UPDATE area_service SET covered = NULL WHERE region = 'corse'")
        prepare(db, tmp_path, SecondEvidence())
        _scope(db, "corse")
        assert _payload(db, metric.section_id, "corse")["n_total"] == 1
        expected = query_section(db, metric.second, metric)
        published = {
            "top_score": None, "unavailable": {"top_score": "No score could be calculated."},
        }
        _warehouse_stats(db, metric.section_id, scope, published)
        actual = warehouse.section_observation(db, metric, scope)
        assert compare_section("a", metric, actual, expected, scope=scope).status == "PASS"
        db.execute("""UPDATE section_results SET stats = '{"top_score":null}'""")
        actual = warehouse.section_observation(db, metric, scope)
        assert compare_section("a", metric, actual, expected, scope=scope).status == "FAIL"


def test_missing_sources_block_only_their_metrics(tmp_path: Path) -> None:
    _raw(tmp_path, ademe=False, aom=False)
    with duckdb.connect() as db:
        _service(db, census=False)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        blocked = set(evidence.blocked)
    sections = {key.split(":")[0] for key in blocked}
    assert sections == {
        J3, "bsa1_franchising_readiness", "bsa3_tier_distribution", "ps3_drt_rural",
        "ps4_franchise", PS5,
    }  # fmt: skip
    assert "j3_carbon:$.carbon_price" not in blocked
    assert {"ps3_drt_rural:$.scenario.population_affected", "ps4_franchise:$.scenario.aom_ids",
            "ps5_scenario_comparison:$.rows[2].population_affected",
            "ps5_scenario_comparison:$.rows[3].population_affected"} <= blocked  # fmt: skip
    assert "ps4_franchise:$.scenario.bcr" not in blocked
    assert "ps1_freq_restoration:$.scenario.population_affected" not in blocked


def test_requires_area_service(tmp_path: Path) -> None:
    _raw(tmp_path)
    with duckdb.connect() as db, pytest.raises(ValueError, match="area_service"):
        prepare(db, tmp_path, SecondEvidence())


def test_a7_computes_gap_and_subtotal_without_production_screen(tmp_path: Path) -> None:
    _raw(tmp_path)
    with duckdb.connect() as db:
        _service(db)
        evidence = SecondEvidence()
        prepare(db, tmp_path, evidence)
        all_scope = _payload(db, policy.A7, "all")
        corse = _payload(db, policy.A7, "corse")
        assert all_scope["gap_trips"] is None
        assert all_scope["partial_observed_weekday_departure_gap"] is not None
        assert all_scope["target"] is not None
        assert all_scope["n_iris_null_tpc"] == 1
        assert len(all_scope["chart_rows"]) > 0
        assert all_scope["opex_low_eur"] is None
        assert all_scope["unavailable"]["opex_low_eur"] == policy.NO_A7_INCOMPLETE
        assert corse["gap_trips"] is not None
        assert "partial_observed_weekday_departure_gap" not in corse

        metric = next(
            m for m in section_metrics("france")
            if m.section_id == policy.A7
            and m.json_path == "$.partial_observed_weekday_departure_gap"
        )
        assert metric.optional is True
        scope = Scope("bus", "all", "all")
        _scope(db, "all")
        expected = query_section(db, metric.second, metric)
        _warehouse_stats(db, metric.section_id, scope, all_scope)
        actual = warehouse.section_observation(db, metric, scope)
        assert compare_section("a", metric, actual, expected, scope=scope).status == "PASS"

        drifted = {**all_scope, "partial_observed_weekday_departure_gap": 100.0}
        db.execute("UPDATE section_results SET stats = ?", [json.dumps(drifted)])
        actual_drift = warehouse.section_observation(db, metric, scope)
        assert compare_section("a", metric, actual_drift, expected, scope=scope).status == "FAIL"

        # Complete scope (corse): both sides omitting the optional subtotal is a PASS.
        corse_scope = Scope("bus", "corse", "all")
        _scope(db, "corse")
        corse_expected = query_section(db, metric.second, metric)
        assert not corse_expected.present
        db.execute(
            "INSERT INTO section_results VALUES (?, ?, ?, ?, ?)",
            [
                corse_scope.mode,
                corse_scope.region,
                corse_scope.urban_rural,
                metric.section_id,
                json.dumps(corse),
            ],
        )
        corse_actual = warehouse.section_observation(db, metric, corse_scope)
        assert not corse_actual.present
        assert compare_section(
            "a", metric, corse_actual, corse_expected, scope=corse_scope,
        ).status == "PASS"

        # One-sided emission on a complete scope still fails.
        db.execute(
            "UPDATE section_results SET stats = ? WHERE region = 'corse'",
            [json.dumps({**corse, "partial_observed_weekday_departure_gap": 0.0})],
        )
        assert compare_section(
            "a",
            metric,
            warehouse.section_observation(db, metric, corse_scope),
            corse_expected,
            scope=corse_scope,
        ).status == "FAIL"


def test_missing_cpi_preserves_physicals_and_never_substitutes_carbon(tmp_path: Path) -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    raw_study = {
        **PS1,
        "opening_year": 2027,
        "price_year": 2010,
        "years": 1,
        "forecasts": {},
        "fr_tcu_network_size": "intermediate",
        "fr_tcu_tier": "a",
        "fr_tcsp_network": "with_tcsp",
        "annual": {
            **PS1["annual"],
            "local_operating_cost": 500.0,
            "carbon_price": 300.0,
            "net_tonnes_saved": 2.0,
        },
    }
    res = policy.appraise(raw_study, p)
    assert res["additional_trips"] == pytest.approx(380.0)
    assert res["hours_saved_per_trip"] == pytest.approx(0.1875)
    assert res["net_tonnes_saved"] == pytest.approx(2.0)
    assert res["vot"] > 0 and res["time_benefit"] > 0
    assert res["parameter_sensitivity"]["cour_des_comptes_elasticity_low"]["additional_trips"] == (
        pytest.approx(300.0)
    )
    assert res["parameter_sensitivity"]["quinet_2019_carbon"]["carbon_benefit"] > 0
    for field in (
        "operating_cost", "carbon_benefit", "fare_revenue", "pv_benefits", "pv_costs", "bcr",
    ):
        assert res[field] is None and "INSEE CPI" in res["unavailable"][field], field
    for case in ("low", "high"):
        assert res["sensitivity"][case]["operating_cost"] is None
        assert "INSEE CPI" in res["sensitivity"][case]["unavailable"]["operating_cost"]
    for name in ("cerema_growth_cost_low", "cerema_growth_cost_high", "tcu_opex_2022"):
        assert res["parameter_sensitivity"][name]["operating_cost"] is None
        assert "INSEE CPI" in res["parameter_sensitivity"][name]["unavailable"]["operating_cost"]

    j3_raw = policy._carbon_stats(raw_study, res, p)
    assert j3_raw["co2_saving_tonnes"] == pytest.approx(2.0)
    assert j3_raw["modal_shift_trips"] == pytest.approx(38.0)
    assert j3_raw["carbon_price"] is None and "INSEE CPI" in j3_raw["unavailable"]["carbon_price"]
    assert j3_raw["co2_value_k"] is None and "INSEE CPI" in j3_raw["unavailable"]["co2_value_k"]
    assert j3_raw["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] > 0

    # Normalized embedded input (price_year already 2022, money nulled with fr_unavailable_money)
    # must still preserve physical quantities and never fall back to the national carbon price.
    cpi_reason = "No INSEE CPI conversion from 2010 to 2022 for France appraisal."
    embedded = {
        **raw_study,
        "price_year": 2022,
        "capital_cost": None,
        "residual_value": None,
        "fr_unavailable_money": {"capital_cost": cpi_reason, "residual_value": cpi_reason},
        "annual": {
            **raw_study["annual"],
            "local_operating_cost": None,
            "local_fare_per_trip": None,
            "carbon_price": None,
            "fr_unavailable_money": {
                "local_operating_cost": cpi_reason,
                "local_fare_per_trip": cpi_reason,
                "carbon_price": cpi_reason,
            },
        },
    }
    _raw(tmp_path)
    path = tmp_path / policy.SCHEMES
    df = pd.read_parquet(path)
    df = df[~((df["record_type"] == "appraisal_input") & (df["region"] == "all"))]
    row = pd.DataFrame(
        [("appraisal_input", "all", "all", "bus", "ps1", json.dumps(embedded), 2027, None)],
        columns=df.columns,
    )
    pd.concat([df, row], ignore_index=True).to_parquet(path, index=False)
    with duckdb.connect() as db:
        _service(db)
        prepare(db, tmp_path, SecondEvidence())
        j3 = _payload(db, J3, "all")
        assert j3["co2_saving_tonnes"] == pytest.approx(2.0)
        assert j3["modal_shift_trips"] == pytest.approx(38.0)
        assert j3["carbon_price"] is None and j3["unavailable"]["carbon_price"] == cpi_reason
        assert j3["co2_value_k"] is None and j3["unavailable"]["co2_value_k"] == cpi_reason
        assert j3["carbon_sensitivity"]["quinet_2019"]["co2_value_k"] > 0
        j2 = _payload(db, J2, "all")
        assert j2["sensitivity"]["low"]["operating_cost"] is None
        assert j2["sensitivity"]["low"]["unavailable"]["operating_cost"] == cpi_reason


def test_vot_holds_2070_level_through_2140_and_nulls_beyond_2140() -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)
    base_study = {
        **PS2,
        "price_year": 2022,
        "years": 1,
        "forecasts": {},
        "annual": {**PS2["annual"], "net_tonnes_saved": 0.0},
    }
    dgitm_2070 = _rebase(8.4 * (1 + GDP) ** ((2070 - 2015) * VOT_EXPONENT), 2015)
    igedd_2070 = 10.9 * (1 + GDP) ** ((2070 - 2022) * VOT_EXPONENT)
    for year in (2070, 2071, 2140):
        res = policy.appraise({**base_study, "opening_year": year}, p)
        assert res["vot"] == pytest.approx(dgitm_2070)
        assert res["parameter_sensitivity"]["igedd_vot"]["vot"] == pytest.approx(igedd_2070)
        assert res["bcr"] is not None

    crossing = policy.appraise({**base_study, "opening_year": 2140, "years": 2}, p)
    assert crossing["vot"] == pytest.approx(dgitm_2070)
    assert crossing["time_benefit"] == pytest.approx(12.5 * dgitm_2070)
    assert crossing["pv_costs"] is not None
    for field in ("pv_benefits", "npv", "bcr"):
        assert crossing[field] is None and "2141" in crossing["unavailable"][field]

    after = policy.appraise({**base_study, "opening_year": 2141}, p)
    assert after["hours_saved_per_trip"] == pytest.approx(0.1)
    assert after["parameter_sensitivity"]["igedd_vot"]["vot"] is None
    assert "DGITM V.1" in after["parameter_sensitivity"]["igedd_vot"]["unavailable"]["vot"]
    for field in ("vot", "time_benefit", "pv_benefits", "npv", "bcr"):
        assert after[field] is None
        assert "DGITM V.1" in after["unavailable"][field]
        assert "2141" in after["unavailable"][field]


def test_a7_incomplete_no_scored_iris_emits_explained_null_subtotal_and_zero_gap_costs(
    tmp_path: Path,
) -> None:
    _raw(tmp_path)
    metric_sub = next(
        m for m in section_metrics("france")
        if m.section_id == policy.A7 and m.json_path == "$.partial_observed_weekday_departure_gap"
    )
    metric_cov_low = next(
        m for m in section_metrics("france")
        if m.section_id == policy.A7 and m.json_path == "$.covered_opex_low_eur"
    )
    metric_cov_high = next(
        m for m in section_metrics("france")
        if m.section_id == policy.A7 and m.json_path == "$.covered_opex_high_eur"
    )
    with duckdb.connect() as db:
        _service(db)
        # Bretagne rural has 1 scored (tpc=0.1) and 1 unknown IRIS; clear tpc on the scored one
        # so bretagne/rural has incomplete coverage and zero scored IRIS.
        db.execute(
            "UPDATE area_service SET trips_per_capita = NULL "
            "WHERE mode = 'bus' AND iris_code = '350020000'"
        )
        prepare(db, tmp_path, SecondEvidence())

        bzh_rural = _payload(db, policy.A7, "bretagne", "rural")
        assert "partial_observed_weekday_departure_gap" in bzh_rural
        assert bzh_rural["partial_observed_weekday_departure_gap"] is None
        assert bzh_rural["unavailable"]["partial_observed_weekday_departure_gap"]
        assert bzh_rural["covered_opex_low_eur"] is None
        assert bzh_rural["unavailable"]["covered_opex_low_eur"]

        scope_bzh = Scope("bus", "bretagne", "rural")
        _scope(db, "bretagne", "rural")
        expected_sub = query_section(db, metric_sub.second, metric_sub)
        assert expected_sub.present and expected_sub.value is None and expected_sub.reason
        _warehouse_stats(
            db, policy.A7, scope_bzh,
            {
                "partial_observed_weekday_departure_gap": None,
                "unavailable": {"partial_observed_weekday_departure_gap": "No scored IRIS."},
            },
        )
        assert compare_section(
            "a", metric_sub, warehouse.section_observation(db, metric_sub, scope_bzh),
            expected_sub, scope=scope_bzh,
        ).status == "PASS"
        db.execute(
            "UPDATE section_results SET stats = '{}' WHERE region = 'bretagne' "
            "AND urban_rural = 'rural'"
        )
        assert compare_section(
            "a", metric_sub, warehouse.section_observation(db, metric_sub, scope_bzh),
            expected_sub, scope=scope_bzh,
        ).status == "FAIL"

        # Complete zero-gap scope (corse): both full and covered opex are 0.0 (not null/unverified).
        corse = _payload(db, policy.A7, "corse")
        assert corse["gap_trips"] == 0.0
        assert corse["opex_low_eur"] == 0.0 and corse["opex_high_eur"] == 0.0
        assert corse["covered_opex_low_eur"] == 0.0 and corse["covered_opex_high_eur"] == 0.0
        assert not corse.get("unverified")

        scope_corse = Scope("bus", "corse", "all")
        _scope(db, "corse")
        db.execute(
            "INSERT INTO section_results VALUES (?, ?, ?, ?, ?)",
            [
                "bus", "corse", "all", policy.A7,
                json.dumps({"covered_opex_low_eur": 0.0, "covered_opex_high_eur": 0.0}),
            ],
        )
        for m in (metric_cov_low, metric_cov_high):
            assert compare_section(
                "a", m, warehouse.section_observation(db, m, scope_corse),
                query_section(db, m.second, m), scope=scope_corse,
            ).status == "PASS"
        db.execute(
            "UPDATE section_results SET stats = ? WHERE region = 'corse' AND urban_rural = 'all'",
            [json.dumps({
                "covered_opex_low_eur": None,
                "covered_opex_high_eur": None,
                "unavailable": {
                    "covered_opex_low_eur": "Zero gap.",
                    "covered_opex_high_eur": "Zero gap.",
                },
            })],
        )
        for m in (metric_cov_low, metric_cov_high):
            assert compare_section(
                "a", m, warehouse.section_observation(db, m, scope_corse),
                query_section(db, m.second, m), scope=scope_corse,
            ).status == "FAIL"


def test_r8_regressions_type_later_capital_zero_pkm_and_a7_rules(tmp_path: Path) -> None:
    p = policy._parameters(REPO / policy.PARAMETERS)

    # (1) Real policy j3 metric fails (never UNVERIFIED) on string/boolean values.
    metrics = {m.key: m for m in policy.SECTION_METRICS}
    j3_tonnes = metrics["j3_carbon:$.co2_saving_tonnes"]
    expected_unverified = SectionObservation(None, "No reviewed scheme.", unverified="No source.")
    for bad in ("0.0", "bad", True, False):
        check = compare_section("a", j3_tonnes, SectionObservation(bad), expected_unverified)
        assert check.status == "FAIL", bad

    # (2) Explicit null later_capital_cost nulls pv_costs, pv_net_public_expenditure, npv, bcr.
    null_later_cap = {
        **PS2,
        "years": 2,
        "forecasts": {
            2026: {**PS2["annual"], "later_capital_cost": 0.0},
            2027: {**PS2["annual"], "later_capital_cost": None},
        },
    }
    res_later = policy.appraise(null_later_cap, p)
    for field in ("pv_costs", "pv_net_public_expenditure", "npv", "bcr"):
        assert res_later[field] is None and res_later["unavailable"][field], field

    # (3) Zero avoided car passenger-km with no occupancy input yields 0 t saved (not null).
    zero_pkm_zero_bus = {
        **PS1, "opening_year": 2027, "years": 1, "forecasts": {},
        "annual": {
            "removed_car_passenger_km": 0.0,
            "additional_vehicle_km": 0.0,
        },
    }
    app_zero = policy.appraise(zero_pkm_zero_bus, p)
    j3_zero = policy._carbon_stats(zero_pkm_zero_bus, app_zero, p)
    assert app_zero["net_tonnes_saved"] == pytest.approx(0.0)
    assert j3_zero["co2_saving_tonnes"] == pytest.approx(0.0)

    zero_pkm_with_bus = {
        **PS1, "opening_year": 2027, "years": 1, "forecasts": {},
        "annual": {
            "baseline_passengers": 100.0, "intervention_passengers": 120.0,
            "displaced_car_share": 0.0, "displaced_car_trip_km": 10.0,
            "additional_vehicle_km": 100.0,
            "fr_bus_emission_factor": {
                "kg_co2e_per_vehicle_km": 1.24,
                "source_title": "ADEME Base Carbone",
                "url": "https://data.ademe.fr/datasets/base-carboner",
                "table_page": "B7",
            },
        },
    }
    app_bus = policy.appraise(zero_pkm_with_bus, p)
    j3_bus = policy._carbon_stats(zero_pkm_with_bus, app_bus, p)
    assert app_bus["net_tonnes_saved"] == pytest.approx(-0.124)
    assert j3_bus["co2_saving_tonnes"] == pytest.approx(-0.124)

    # (5) A7 rules:
    # - zero national target + incomplete -> explained null subtotal for bus & all-mode
    # - zero-population-only scope -> all costs null + reason
    # - incomplete + zero observed gap -> covered costs 0, full-scope costs null + reason
    # - complete zero-gap -> 0 for both
    _raw(tmp_path)
    cost_fields = ("opex_low_eur", "opex_high_eur", "covered_opex_low_eur", "covered_opex_high_eur")
    with duckdb.connect() as db:
        _service(db)
        # Zero-population-only scope in normandie + incomplete zero-observed-gap in occitanie
        db.executemany(
            "INSERT INTO area_service VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (mode, f"760010000_{mode}", "normandie", "rural", 0.0, 1, 0, None, False, "76001")
                for mode in ("bus", "all")
            ] + [
                (mode, f"310010001_{mode}", "occitanie", "urban", 500.0, 2, 10, 5.0, True, "31001")
                for mode in ("bus", "all")
            ] + [
                (
                    mode, f"310010002_{mode}", "occitanie", "urban",
                    200.0, 2, None, None, None, "31001",
                )
                for mode in ("bus", "all")
            ],
        )
        prepare(db, tmp_path, SecondEvidence())
        # Zero-pop only scope (normandie): costs null + reason
        zero_pop = _payload(db, policy.A7, "normandie")
        for field in cost_fields:
            assert zero_pop[field] is None and zero_pop["unavailable"][field], field
        # Incomplete with scored IRIS and zero observed gap (occitanie): bus & all-mode match
        for mode in ("bus", "all"):
            occ = _payload(db, policy.A7, "occitanie", mode=mode)
            assert occ["partial_observed_weekday_departure_gap"] == pytest.approx(0.0)
            assert occ["covered_opex_low_eur"] == pytest.approx(0.0)
            assert occ["covered_opex_high_eur"] == pytest.approx(0.0)
            assert occ["opex_low_eur"] is None and occ["unavailable"]["opex_low_eur"]
            assert occ["opex_high_eur"] is None and occ["unavailable"]["opex_high_eur"]
            # Complete zero-gap (corse): 0 for both, subtotal omitted
            corse = _payload(db, policy.A7, "corse", mode=mode)
            assert "partial_observed_weekday_departure_gap" not in corse
            for field in cost_fields:
                assert corse[field] == pytest.approx(0.0)

        # Zero national target with incomplete coverage -> explained null subtotal (bus & all)
        db.execute(
            "UPDATE area_service SET trips_per_capita = 0.0 WHERE trips_per_capita IS NOT NULL"
        )
        prepare(db, tmp_path, SecondEvidence())
        for mode in ("bus", "all"):
            nat = _payload(db, policy.A7, "all", mode=mode)
            assert nat["target"] == pytest.approx(0.0)
            assert "partial_observed_weekday_departure_gap" in nat
            assert nat["partial_observed_weekday_departure_gap"] is None
            assert nat["unavailable"]["partial_observed_weekday_departure_gap"]
            for field in cost_fields:
                assert nat[field] is None and nat["unavailable"][field], (mode, field)


# --------------------------------------------------------------------------- real data


@pytest.mark.requires_data
def test_real_ademe_snapshot_and_cerema_base() -> None:
    evidence = SecondEvidence()
    factors = policy._ademe(REPO, evidence)
    assert factors["bus"] == pytest.approx(122.0)
    assert factors["car"] > factors["bus"]
    path = REPO / policy.AOM_FILE
    communes = policy._membership(path)
    assert len(communes) > 30_000
    iris = pd.DataFrame({"iris_code": [], "region": [], "aom_id": []}, dtype=object)
    aoms = policy._aom_table(path, iris)
    assert len(aoms) > 100
    assert set(aoms["governance_tier"].dropna()) == {1, 2, 3}
    assert aoms["region"].notna().all()
    assert aoms["aom_name"].map(policy._is_idfm).sum() >= 1
