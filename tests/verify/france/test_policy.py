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
VOT, GDP, VOT_EXPONENT, WAIT = 10.9, 0.012, 0.7, 1.5
ELASTICITY = {"low": 0.10, "central": 0.38, "high": 0.74}
OPEX, OPEX_GROWTH = {"low": 6, "high": 2}, 0.013
CPI = {2015: 100.0, 2022: 112.01, 2023: 117.47}
CARBON, CARBON_GROWTH = 256.0, 0.032
CAR_FACTOR, BUS_FACTOR = 0.256, 0.122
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
        "additional_vehicle_km": 500.0, "displaced_car_share": 0.1,
        "displaced_car_trip_km": 10.0, "displaced_car_occupancy": 1.25, "bus_trip_km": 5.0,
        "local_fare_per_trip": 1.0, "public_tax_loss": 0.0, "net_other_external_benefits": 0.0,
        "external_real_value_factor": 1.0, "later_capital_cost": 0.0,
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
             "Unité_français": "kgCO2e/passager.km", "Total_poste_non_décomposé": value}
            for element, value in (("43739", ADEME_BUS), ("43807", ADEME_CAR), ("27999", 0.147))
        ]  # fmt: skip
        snapshot = folder / "snapshot.json"
        snapshot.write_text(json.dumps({"total": 3, "results": rows}), encoding="utf-8")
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


def _add_screens(root: Path, *rows: tuple[str, str, dict, float | None]) -> None:
    path = root / policy.SCHEMES
    screens = pd.DataFrame([
        ("section", region, "all", "bus", section, json.dumps(screen), 2027, value)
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
    vot = VOT * (1 + GDP) ** ((year - 2022) * VOT_EXPONENT)
    car_km = trips * 0.1 * 10 / 1.25
    tonnes = (car_km * CAR_FACTOR - trips * 5 * BUS_FACTOR) / 1000
    price = CARBON * (1 + CARBON_GROWTH) ** (year - 2025) * CPI[2022] / CPI[2023]
    external = _rebase((AIR_CAR * car_km - AIR_BUS * 500) / 100 + car_km * NOISE / 1000, 2015)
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
    assert scenario["co2_value_eur"] == pytest.approx(central["carbon_benefit"], rel=1e-12)


def test_price_year_conversion_and_cited_local_cost(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    k = CPI[2022] / CPI[2015]
    factor = 1 / (1 + DISCOUNT)
    vot = VOT * (1 + GDP) ** (4 * VOT_EXPONENT)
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
    assert j1["annual_benefit"] is None
    assert "CPI" in j1["unavailable"]["annual_benefit"]
    for case in ("low", "high"):
        assert "CPI" in j1["sensitivity"][case]["unavailable"]["time_benefit"]


def test_missing_scheme_gives_null_money_with_reasons(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    j2 = _payload(db, J2, region="corse")
    for field in ("bcr", "pv_costs", "pv_benefits", "npv", "investment_m"):
        assert j2[field] is None and j2["unavailable"][field], field
    scenario = _payload(db, SCENARIO_SECTIONS["ps3"], region="corse")["scenario"]
    for field in ("estimated_annual_cost_m", "annual_time_benefit", "co2_value_eur", "bcr"):
        assert scenario[field] is None and scenario["unavailable"][field], field
    a7 = _payload(db, "a7_investment_gap", region="corse")
    assert a7["total_annual_cost_m"] is None and a7["unavailable"]["total_annual_cost_m"]


def test_a7_checks_weekday_cost_bounds_and_service_gap(tmp_path: Path) -> None:
    _raw(tmp_path)
    a7 = {
        "weekday_departure_gap": 260.0, "target_trips_per_capita": 0.3,
        "additional_vehicle_runs": 50, "route_km": 2.0, "additional_vehicle_km": 100.0,
        "covered_additional_vehicle_km": 80.0,
        # Quoted costs are outputs, so the reference must instead price the vehicle-km.
        "opex_low_eur": 999.0, "opex_high_eur": 999.0,
        "covered_opex_low_eur": 999.0, "covered_opex_high_eur": 999.0,
    }  # fmt: skip
    # Bretagne has a priced subtotal and insufficient distance evidence for a total.
    partial = {
        **a7, "weekday_departure_gap": 60.0, "additional_vehicle_km": None,
        "additional_vehicle_runs": None, "route_km": None, "covered_additional_vehicle_km": 20.0,
    }  # fmt: skip
    no_gap = {"weekday_departure_gap": 0.0, "additional_vehicle_km": 0.0}
    _add_screens(
        tmp_path, ("all", "a7", a7, None), ("bretagne", "a7", partial, None),
        ("corse", "a7", no_gap, 0.0),
    )
    rate = CPI[2022] / CPI[2015] * (1 + OPEX_GROWTH) ** 12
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
            "opex_low_eur": 100 * 2 * rate, "opex_high_eur": 100 * 6 * rate,
            "covered_opex_low_eur": 80 * 2 * rate, "covered_opex_high_eur": 80 * 6 * rate,
            "target": 0.3, "gap_trips": 260.0, "n_iris": 8, "n_lsoas": 8,
            "n_iris_scored": 7, "n_iris_null_tpc": 1, "n_below": 2, "people_gap": 2300.0,
            "pct_below": 200 / 7, "mean_gap": 0.15, "price_year": 2022,
            "chart_rows": [
                {"label": "Île-de-France", "value": 200.0}, {"label": "Bretagne", "value": 60.0},
                {"label": "Corse", "value": 0.0},
            ],
            "unit": "weekday departures per person", "currency": "EUR", "insufficient_data": False,
            "total_annual_cost_m": None,
            "unavailable": {"total_annual_cost_m": "Costs are per reference weekday."},
        }  # fmt: skip
        _warehouse_stats(db, section, scope, published)
        for field in published:
            if field == "unavailable":
                continue
            assert f"$.{field}" in metrics
            metric = metrics[f"$.{field}"]
            expected = query_section(db, metric.second, metric)
            actual = warehouse.section_observation(db, metric, scope)
            assert compare_section("a", metric, actual, expected).status == "PASS", field
        for field in (
            "opex_low_eur", "opex_high_eur", "covered_opex_low_eur", "covered_opex_high_eur",
        ):
            db.execute(
                "UPDATE section_results SET stats = ?",
                [json.dumps({**published, field: published[field] + 1})],
            )
            metric = metrics[f"$.{field}"]
            actual = warehouse.section_observation(db, metric, scope)
            assert compare_section(
                "a", metric, actual, query_section(db, metric.second, metric),
            ).status == "FAIL", field
        bretagne = _payload(db, section, "bretagne")
        assert bretagne["opex_low_eur"] is None and bretagne["unavailable"]["opex_low_eur"]
        assert bretagne["covered_opex_high_eur"] == pytest.approx(20 * 6 * rate)
        corse = _payload(db, section, "corse")
        assert (corse["gap_trips"], corse["opex_low_eur"], corse["opex_high_eur"]) == (0, 0, 0)
        assert corse["mean_gap"] is None and corse["unavailable"]["mean_gap"]
        assert _payload(db, section, mode="all")["covered_opex_low_eur"] is None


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
        assert bretagne["additional_trips"] is None
        assert "CPI" in bretagne["unavailable"]["additional_trips"]
        assert _payload(db, J1, mode="all")["additional_trips"] is None


def test_scenario_aliases_use_only_current_exact_scope_screen_values(tmp_path: Path) -> None:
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
        scenario = _payload(db, G5)["scenario"]
        for field in ("annual_additional_trips", "co2_saving_t_yr"):
            assert scenario[field] is None and scenario["unavailable"][field]
        corse = _payload(db, G5, "corse")["scenario"]
        assert corse["annual_additional_trips"] == 72.0
        assert corse["co2_saving_t_yr"] == -0.2
        assert _payload(db, PS5, "corse")["rows"][0] == corse


# --------------------------------------------------------------------------- j3


def test_carbon_uses_ademe_passenger_km_factors_and_quinet_value(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    j3 = _payload(db, J3)
    trips = 1000 * 1 * ELASTICITY["central"] * 0.1
    grams = ADEME_CAR * 1000 * 10 - ADEME_BUS * 1000 * 5
    price = CARBON * (1 + CARBON_GROWTH) * CPI[2022] / CPI[2023]
    assert j3["factors_g_per_pkm"] == {"bus": pytest.approx(122.0), "car": pytest.approx(200.0)}
    assert j3["modal_shift_trips"] == pytest.approx(trips, rel=1e-12)
    assert j3["co2_saving_tonnes"] == pytest.approx(trips * grams / 1e6, rel=1e-12)
    assert j3["carbon_price"] == pytest.approx(price, rel=1e-12)
    assert j3["co2_value_k"] == pytest.approx(trips * grams / 1e6 * price / 1000, rel=1e-12)

    missing = _payload(db, J3, region="corse")
    assert missing["carbon_price"] == CARBON
    for field in ("co2_saving_tonnes", "co2_value_k", "modal_shift_trips"):
        assert missing[field] is None and missing["unavailable"][field], field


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


def test_null_money_passes_only_with_reasons_on_both_sides(
    prepared: tuple[duckdb.DuckDBPyConnection, SecondEvidence],
) -> None:
    db, _ = prepared
    metrics = {metric.key: metric for metric in policy.SECTION_METRICS}
    metric = metrics["ps3_drt_rural:$.scenario.estimated_annual_cost_m"]
    _scope(db, "corse")
    expected = query_section(db, metric.second, metric)
    assert expected.present and expected.value is None and expected.reason
    explained = SectionObservation(None, "Cerema bounds have no central estimate.")
    assert compare_section("a", metric, explained, expected).status == "PASS"
    assert compare_section("a", metric, SectionObservation(None), expected).status == "FAIL"
    assert compare_section("a", metric, SectionObservation(1.0, None), expected).status == "FAIL"

    pair = metrics["j2_bcr:$.sensitivity.low.bcr"]
    _scope(db, "all")
    observed = query_section(db, pair.second, pair)
    assert observed.value == pytest.approx(_ps1_case("low")["bcr"], rel=1e-12)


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
    assert len(section_metrics("france")) >= len(keys)


@pytest.mark.parametrize(
    ("alias", "value"),
    [
        ("annual_additional_trips", 380.0),
        ("co2_saving_t_yr", 380 * (0.8 * 0.256 - 5 * 0.122) / 1000),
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
        assert expected.present and expected.value is None and expected.reason
        explained = SectionObservation(None, "No appraisal.")
        assert compare_section("a", metric, explained, expected).status == "PASS"
        assert compare_section("a", metric, SectionObservation(None), expected).status == "FAIL"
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
