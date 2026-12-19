"""Fixture coverage for the France section verification extension points."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest
from click.testing import CliRunner

from aequitas.verify import compare, registry, warehouse
from aequitas.verify.cli import main


def _sections(db: duckdb.DuckDBPyConnection, *, legacy: bool = False) -> None:
    mode = "" if legacy else ", mode VARCHAR"
    db.execute(f"""
        CREATE TABLE section_results (
            region VARCHAR, urban_rural VARCHAR, section_id VARCHAR, stats JSON {mode}
        )
    """)


@pytest.mark.parametrize("legacy", [False, True])
def test_warehouse_sections_preserves_keys_and_json_values(legacy: bool) -> None:
    with duckdb.connect() as db:
        _sections(db, legacy=legacy)
        mode = "" if legacy else ", 'bus'"
        db.execute(f"""
            INSERT INTO section_results VALUES
            ('corse', 'rural', 'j2_bcr', '{{"bcr":null,"costs":[0,42]}}' {mode})
        """)
        warehouse.prepare_sections(db)
        assert db.execute("SELECT * FROM warehouse_sections ORDER BY key").fetchall() == [
            ("bus", "corse", "rural", "j2_bcr", "bcr", "null"),
            ("bus", "corse", "rural", "j2_bcr", "costs", "[0,42]"),
        ]


def test_d7_matrix_compares_stats_coverage_by_cell_not_chart() -> None:
    # The matrix sits in stats.coverage_by_cell; chart_data has England's chart shape.
    metric = next(
        m
        for m in registry.section_metrics("france")
        if m.key == "d7_deprivation_urban_rural:$.coverage_by_cell.values"
    )
    assert not isinstance(metric, compare.ChartDataMetric)
    scope = registry.Scope("bus", "corse", "rural")
    with duckdb.connect() as db:
        db.execute("""
            CREATE TABLE section_results (region VARCHAR, urban_rural VARCHAR,
                section_id VARCHAR, stats JSON, chart_data JSON);
            INSERT INTO section_results VALUES ('corse', 'rural',
                'd7_deprivation_urban_rural',
                '{"coverage_by_cell":{"values":[[null,0]],
                  "unavailable":{"values":"No urban IRIS in decile 1"}}}',
                '{"type":"heatmap","title":"t","x_label":"x","y_label":"y","data":[]}');
        """)
        warehouse.prepare_sections(db)
        actual = warehouse.section_observation(db, metric, scope)
        assert actual.present and actual.value == [[None, 0]]
        expected = compare.query_section(
            db,
            """SELECT '{"coverage_by_cell":{"values":[[null,0]],
                "unavailable":{"values":"Empty cell"}}}'::JSON""",
            metric,
        )
        assert compare.compare_section("a", metric, actual, expected).status == "PASS"


def test_chart_metric_is_missing_in_legacy_stats_only_warehouse() -> None:
    scope = registry.Scope("bus", "all", "all")
    with duckdb.connect() as db:
        _sections(db, legacy=True)
        db.execute("INSERT INTO section_results VALUES ('all', 'all', 'fixture', '{\"value\":0}')")
        warehouse.prepare_sections(db)
        metric = compare.ChartDataMetric("fixture", "$.value", "")
        assert warehouse.section_observation(db, metric, scope).present is False


@pytest.mark.parametrize(
    ("kind", "tolerance", "actual", "expected", "status"),
    [
        ("scalar", 0.1, 1.05, 1, "PASS"),
        ("scalar", 0, "benchmark", "benchmark", "PASS"),
        ("scalar", 100, 1, True, "FAIL"),
        ("scalar", 10, 0, None, "FAIL"),
        ("list", 0.1, [{"id": "A", "value": 1}], [{"value": 1.05, "id": "A"}], "PASS"),
        ("list", 0, ["A", "B"], ["B", "A"], "FAIL"),
        ("list", 0, ["A"], ["A", "B"], "FAIL"),
        ("set", 0, ["A", "A", "B"], ["B", "A"], "PASS"),
        ("set", 0, ["A"], ["B"], "FAIL"),
        ("set", 0, [True], [1], "FAIL"),
        # A null cell needs an unavailable[field] reason on both sides.
        ("matrix", 0.1, [[1, None], [2, 0]], [[1.05, None], [2, 0]], "FAIL"),
        ("list", 0, [{"id": "A", "value": None}], [{"id": "A", "value": None}], "FAIL"),
        ("matrix", 0.1, [[1, None]], [[1, 0]], "FAIL"),
        ("matrix", 0, [[1, 2]], [[1], [2]], "FAIL"),
        ("matrix", 0, [[1], [2, 3]], [[1], [2, 3]], "FAIL"),
        ("rank", 1, {"a": 1, "b": 1, "c": 2}, {"c": 20, "a": 10, "b": 10}, "PASS"),
        ("rank", 0.9, {"a": 1, "b": 2, "c": 3}, {"a": 1, "b": 3, "c": 2}, "FAIL"),
        ("rank", 0.5, {"a": 1, "b": 2, "c": 3}, {"a": 1, "b": 3, "c": 2}, "PASS"),
        ("rank", 0, {"a": 1, "b": 1}, {"a": 2, "b": 3}, "FAIL"),
        ("rank", 0, {"a": 1, "b": 2}, {"a": 1, "c": 2}, "FAIL"),
        (
            "rank",
            1,
            [{"name": "a", "importance": 4}, {"name": "b", "importance": 2}],
            {"b": 10, "a": 20},
            "PASS",
        ),
    ],
)
def test_section_comparison(
    kind: registry.CompareKind,
    tolerance: float,
    actual: compare.JSONValue,
    expected: compare.JSONValue,
    status: str,
) -> None:
    metric = registry.SectionMetric("fixture", "$.result", "", tolerance, compare=kind)
    check = compare.compare_section(
        "a", metric, compare.SectionObservation(actual), compare.SectionObservation(expected)
    )
    assert check.status == status
    assert "scope" not in compare.Check("a", "legacy", "PASS").to_dict()


@pytest.mark.parametrize(
    ("kind", "actual", "expected", "reasons", "status"),
    [
        ("matrix", [[1, None]], [[1, None]], ("No rural IRIS", "Empty cell"), "PASS"),
        ("matrix", [[1, None]], [[1, None]], ("No rural IRIS", None), "FAIL"),
        ("matrix", [[1, None]], [[1, 0]], ("No rural IRIS", "Empty cell"), "FAIL"),
        ("list", [{"v": None}], [{"v": None}], ("No value", "No value"), "PASS"),
        ("list", [{"v": 1}], [{"v": 1}], (None, None), "PASS"),
    ],
)
def test_nested_nulls_require_field_reasons_on_both_sides(
    kind: registry.CompareKind,
    actual: compare.JSONValue,
    expected: compare.JSONValue,
    reasons: tuple[str | None, str | None],
    status: str,
) -> None:
    metric = registry.SectionMetric("fixture", "$.result", "", 0, compare=kind)
    check = compare.compare_section(
        "a",
        metric,
        compare.SectionObservation(actual, reasons[0]),
        compare.SectionObservation(expected, reasons[1]),
    )
    assert check.status == status


def test_module_without_declarations_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from aequitas.verify import france

    (tmp_path / "v0_misspelled.py").write_text("SECTION_METRIC = ()\n", encoding="utf-8")
    (tmp_path / "v0_listed_helper.py").write_text('"""Helper."""\n', encoding="utf-8")
    monkeypatch.setattr(france, "__path__", [str(tmp_path)])
    monkeypatch.setattr(france, "HELPER_MODULES", frozenset({"v0_listed_helper"}))
    with caplog.at_level("WARNING", logger=france.__name__):
        assert list(france.metric_modules()) == []
    assert "v0_misspelled" in caplog.text
    assert "v0_listed_helper" not in caplog.text


@pytest.mark.parametrize(
    ("actual", "expected", "status"),
    [
        (
            {"scenario": {"bcr": None, "unavailable": {"bcr": "No capital estimate"}}},
            {"scenario": {"bcr": None, "unavailable": {"bcr": "Capital absent in input"}}},
            "PASS",
        ),
        (
            {"scenario": {"bcr": None, "unavailable": {"bcr": "No cost"}}},
            {"scenario": {"bcr": None, "unavailable": {"bcr": "  "}}},
            "FAIL",
        ),
        (
            {"scenario": {"bcr": None, "unavailable": {"bcr": "No cost"}}},
            {"scenario": {"bcr": None, "reason": "Generic absence"}},
            "FAIL",
        ),
        (
            {"scenario": {"bcr": None, "unavailable": {"cost": "No cost"}}},
            {"scenario": {"bcr": None, "unavailable": {"bcr": "No cost"}}},
            "FAIL",
        ),
        (
            {"scenario": {"unavailable": {"bcr": "No cost"}}},
            {"scenario": {"bcr": None, "unavailable": {"bcr": "No cost"}}},
            "FAIL",
        ),
    ],
)
def test_null_requires_an_explicit_field_and_reason_on_both_sides(
    actual: dict, expected: dict, status: str
) -> None:
    metric = registry.SectionMetric("ps1_freq_restoration", "$.scenario.bcr", "", 0)
    with duckdb.connect() as db:
        observation = compare.query_section(db, "SELECT ?::JSON", metric, [json.dumps(actual)])
        reference = compare.query_section(db, "SELECT ?::JSON", metric, [json.dumps(expected)])
    check = compare.compare_section("a", metric, observation, reference)
    assert check.status == status
    assert check.detail


def test_unverified_reference_never_passes_on_null_or_fails_on_number() -> None:
    metric = registry.SectionMetric("j3_carbon", "$.co2_saving_tonnes", "", 0)
    reference_payload = {
        "co2_saving_tonnes": None,
        "unavailable": {"co2_saving_tonnes": "No reviewed scheme."},
        "unverified": {"co2_saving_tonnes": "No independent calculation."},
    }
    with duckdb.connect() as db:
        reference = compare.query_section(
            db, "SELECT ?::JSON", metric, [json.dumps(reference_payload)],
        )
        for actual_payload in (
            {"co2_saving_tonnes": None, "unavailable": {"co2_saving_tonnes": "No scheme."}},
            {"co2_saving_tonnes": 12.5},
        ):
            actual = compare.query_section(
                db, "SELECT ?::JSON", metric, [json.dumps(actual_payload)],
            )
            check = compare.compare_section("a", metric, actual, reference)
            assert check.status == "UNVERIFIED"
            assert check.detail == "No independent calculation."

        # Missing required fields/rows and unexplained nulls must still FAIL.
        for bad_payload in (
            {},
            {"co2_saving_tonnes": None},
            {"co2_saving_tonnes": None, "unavailable": {"co2_saving_tonnes": "  "}},
        ):
            bad_actual = compare.query_section(
                db, "SELECT ?::JSON", metric, [json.dumps(bad_payload)],
            )
            assert compare.compare_section("a", metric, bad_actual, reference).status == "FAIL"

        missing_row = compare.SectionObservation(None, present=False)
        assert compare.compare_section("a", metric, missing_row, reference).status == "FAIL"

        # Non-numeric values (string, boolean) in a numeric metric FAIL even when UNVERIFIED.
        numeric_metric = registry.SectionMetric(
            "j3_carbon", "$.co2_saving_tonnes", "", 0, compare="number",
        )
        for bad_value in ("12.5", "unavailable", True, False, [], {}):
            bad_typed = compare.query_section(
                db,
                "SELECT ?::JSON",
                numeric_metric,
                [json.dumps({"co2_saving_tonnes": bad_value})],
            )
            check = compare.compare_section("a", numeric_metric, bad_typed, reference)
            assert check.status == "FAIL", f"expected FAIL for {bad_value!r}, got {check.status}"
        good_num = compare.query_section(
            db, "SELECT ?::JSON", numeric_metric, [json.dumps({"co2_saving_tonnes": 12.5})],
        )
        assert (
            compare.compare_section("a", numeric_metric, good_num, reference).status
            == "UNVERIFIED"
        )


def test_verify_summary_and_cli_count_verified_nulls_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aequitas.verify import france

    modules = tmp_path / "modules"
    modules.mkdir()
    (modules / "v0_unverified.py").write_text(
        """
from aequitas.verify.registry import Scope, SectionMetric

SECTION_METRICS = (
    SectionMetric(
        "fixture_unverified", "$.x",
        "SELECT json_object('x', NULL, 'unavailable', json_object('x', 'No source'), "
        "'unverified', json_object('x', 'No independent calculation.'))",
        scopes=(Scope("bus", "all", "all"),),
    ),
    SectionMetric(
        "fixture_verified_null", "$.x",
        "SELECT json_object('x', NULL, 'unavailable', json_object('x', 'No scoped input'), "
        "'verified_null', json_object('x', ['No scoped input']))",
        scopes=(Scope("bus", "all", "all"),),
    ),
)

def prepare(db, root, evidence):
    pass
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(france, "__path__", [str(modules)])
    _france_fixture(tmp_path, with_processed=False)
    with duckdb.connect(str(warehouse.warehouse_path(tmp_path, "france"))) as db:
        db.execute(
            "INSERT INTO section_results VALUES "
            "('all', 'all', 'fixture_unverified', '{\"x\": 1}', 'bus'), "
            "('all', 'all', 'fixture_verified_null', "
            " '{\"x\": null, \"unavailable\": {\"x\": \"No scoped input\"}}', 'bus')"
        )
    report_path = tmp_path / "unverified-only.json"
    monkeypatch.setattr(
        "aequitas.verify.cli.verify",
        lambda country, root, method: {
            "schema_version": 1,
            "country": country,
            "generated_at": "2026-12-07T00:00:00+00:00",
            "methods": ["a"],
            "summary": {"a": {
                "PASS": 3, "PASS (verified null)": 4, "FAIL": 0, "TODO": 1, "UNVERIFIED": 2,
            }},
            "checks": [
                {
                    "method": "a",
                    "metric": "j3_carbon:$.co2_saving_tonnes",
                    "status": "UNVERIFIED",
                    "actual": 1.0,
                    "expected": None,
                    "detail": "No independent calculation.",
                    "mismatched_areas": None,
                }
            ],
        },
    )
    res_ok = CliRunner().invoke(
        main,
        ["verify", "france", "--root", str(tmp_path), "--method", "a", "--json", str(report_path)],
    )
    assert res_ok.exit_code == 0
    assert "3 PASS / 4 PASS (verified null) / 0 FAIL / 1 TODO / 2 UNVERIFIED" in res_ok.output
    assert json.loads(report_path.read_text(encoding="utf-8"))["summary"]["a"] == {
        "PASS": 3, "PASS (verified null)": 4, "FAIL": 0, "TODO": 1, "UNVERIFIED": 2,
    }

    # Verify real run.verify counts UNVERIFIED in JSON summary when raw inputs are missing.
    monkeypatch.undo()
    monkeypatch.setattr(france, "__path__", [str(modules)])
    fail_path = tmp_path / "with-failures.json"
    res_fail = CliRunner().invoke(
        main,
        ["verify", "france", "--root", str(tmp_path), "--method", "a", "--json", str(fail_path)],
    )
    assert res_fail.exit_code == 1
    assert isinstance(res_fail.exception, SystemExit), res_fail.exception
    summary = json.loads(fail_path.read_text(encoding="utf-8"))["summary"]["a"]
    assert summary["UNVERIFIED"] == 1 and summary["FAIL"] > 0
    assert summary["PASS (verified null)"] == 1
    assert f"{summary['UNVERIFIED']} UNVERIFIED" in res_fail.output


def test_optional_metric_passes_only_when_omitted_on_both_sides() -> None:
    optional_metric = registry.SectionMetric(
        "a7_investment_gap", "$.partial_observed_weekday_departure_gap", "", 1e-5, optional=True,
    )
    required_metric = registry.SectionMetric(
        "a7_investment_gap", "$.partial_observed_weekday_departure_gap", "", 1e-5, optional=False,
    )
    absent = compare.SectionObservation(None, present=False)
    present = compare.SectionObservation(42.0, present=True)
    missing_row = compare.SectionObservation(None, present=False, row_present=False)
    assert compare.compare_section("a", optional_metric, absent, absent).status == "PASS"
    assert compare.compare_section("a", optional_metric, absent, present).status == "FAIL"
    assert compare.compare_section("a", optional_metric, present, absent).status == "FAIL"
    assert compare.compare_section("a", optional_metric, present, present).status == "PASS"
    assert compare.compare_section("a", optional_metric, missing_row, absent).status == "FAIL"
    assert compare.compare_section("a", optional_metric, missing_row, missing_row).status == "FAIL"
    assert compare.compare_section("a", required_metric, absent, absent).status == "FAIL"

    with duckdb.connect() as db:
        _sections(db)
        db.execute(
            "INSERT INTO section_results VALUES "
            "('all', 'all', 'a7_investment_gap', '{\"target\":0.3}', 'bus')"
        )
        warehouse.prepare_sections(db)
        corse = registry.Scope("bus", "corse", "all")
        bus_all = registry.Scope("bus", "all", "all")
        assert warehouse.section_observation(db, optional_metric, corse).row_present is False
        assert warehouse.section_observation(db, optional_metric, bus_all).row_present is True
        assert compare.compare_section(
            "a",
            optional_metric,
            warehouse.section_observation(db, optional_metric, corse),
            absent,
        ).status == "FAIL"


def _france_fixture(root: Path, *, with_processed: bool) -> None:
    path = warehouse.warehouse_path(root, "france")
    path.parent.mkdir(parents=True)
    processed = root / "data/processed/france"
    processed.mkdir(parents=True)
    with duckdb.connect(str(path)) as db:
        _sections(db)
        db.execute("""
            CREATE TABLE lsoa_demographics AS
            SELECT 'A' AS iris_code, 'corse' AS region, 100 AS population,
                   1.0 AS fedi_score, 1 AS fedi_decile, 0 AS stop_count, 1000.0 AS nearest_stop_m,
                   false AS within_400m, 0 AS weekday_trips, 0 AS evening_trips,
                   true AS evening_isolated, 0 AS sqi, 42.0 AS lat, 9.0 AS lon
        """)
        if with_processed:
            db.execute(
                "COPY lsoa_demographics TO ? (FORMAT PARQUET)",
                [str(processed / "iris_table_bus.parquet")],
            )
        db.execute("""
            INSERT INTO section_results VALUES
              ('all', 'all', 'fixture_routes', '{"ranking":["B","A"]}', 'bus'),
              ('corse', 'rural', 'fixture_routes', '{"ranking":["A","B"]}', 'all')
        """)
        db.executemany(
            "INSERT INTO section_results VALUES (?, ?, 'fixture_scope', json_object('id', ?), ?)",
            [
                (
                    scope.region,
                    scope.urban_rural,
                    f"{scope.mode}/{scope.region}/{scope.urban_rural}",
                    scope.mode,
                )
                for scope in registry.FRANCE_SCOPES
            ],
        )


@pytest.mark.parametrize("with_processed", [False, True])
def test_discovery_prepares_section_metrics_and_reports_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_processed: bool
) -> None:
    from aequitas.verify import france

    modules = tmp_path / "modules"
    modules.mkdir()
    (modules / "v0_fixture_routes.py").write_text(
        """
from aequitas.verify.registry import Scope, SectionMetric

SECTION_METRICS = (
    SectionMetric("fixture_routes", "$.ranking",
        "SELECT stats FROM fixture_routes WHERE mode = getvariable('verify_mode') "
        "AND region = getvariable('verify_region') "
        "AND urban_rural = getvariable('verify_urban_rural')",
        0, compare="list", scopes=(Scope("bus", "all", "all"), Scope("all", "corse", "rural"),
                                  Scope("bus", "corse", "rural"))),
    SectionMetric("fixture_scope", "$.id",
        "SELECT json_object('id', concat_ws('/', getvariable('verify_mode'), "
        "getvariable('verify_region'), getvariable('verify_urban_rural')));"),
)

def prepare(db, root, evidence):
    db.execute('''
        CREATE TEMP TABLE fixture_routes AS SELECT * FROM (VALUES
        ('bus', 'all', 'all', '{"ranking":["B","A"]}'::JSON),
        ('all', 'corse', 'rural', '{"ranking":["B","A"]}'::JSON),
        ('bus', 'corse', 'rural', '{"ranking":["A","B"]}'::JSON)
        ) rows(mode, region, urban_rural, stats)
    ''')
    evidence.inputs.append(str(root / "fixture-routes"))
""",
        encoding="utf-8",
    )
    (modules / "v0_fixture_helper.py").write_text(
        '"""Module with no declarations."""\n', encoding="utf-8"
    )
    (modules / "v0_fixture_unavailable.py").write_text(
        """
from aequitas.verify.registry import Scope, SectionMetric

SECTION_METRICS = (
    SectionMetric("unavailable", "$.n", "", scopes=(Scope("bus", "all", "all"),)),
)

def prepare(db, root, evidence):
    raise FileNotFoundError("fixture has no raw input")
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(france, "__path__", [str(modules)])
    _france_fixture(tmp_path, with_processed=with_processed)

    metrics = registry.section_metrics("france")
    assert [metric.section_id for metric in metrics] == [
        "fixture_routes",
        "fixture_scope",
        "unavailable",
    ]
    assert registry.section_metrics("england") == ()

    destination = tmp_path / "report.json"
    result = CliRunner().invoke(
        main,
        ["verify", "france", "--root", str(tmp_path), "--method", "a", "--json", str(destination)],
    )
    assert result.exit_code == 1 and result.exception is not None
    assert "fixture_routes:$.ranking" in result.output
    report = json.loads(destination.read_text(encoding="utf-8"))
    scopes = [(scope["mode"], scope["region"], scope["urban_rural"]) for scope in report["scopes"]]
    assert len(scopes) == len(set(scopes)) == 84
    assert {mode for mode, _, _ in scopes} == {"bus", "all"}
    assert {region for _, region, _ in scopes} >= {"all", "corse", "ile-de-france"}
    assert len({region for _, region, _ in scopes}) == 14
    assert {urban_rural for _, _, urban_rural in scopes} == {"all", "urban", "rural"}

    checks = [row for row in report["checks"] if row["metric"] == "fixture_routes:$.ranking"]
    assert [(row["scope"], row["status"]) for row in checks] == [
        ({"mode": "bus", "region": "all", "urban_rural": "all"}, "PASS"),
        ({"mode": "bus", "region": "corse", "urban_rural": "rural"}, "FAIL"),
        ({"mode": "all", "region": "corse", "urban_rural": "rural"}, "FAIL"),
    ]
    assert "missing" in checks[1]["detail"].lower()
    evidence = report["evidence"]["second_implementation"]
    assert evidence["inputs"].count(str(tmp_path / "fixture-routes")) == 1
    failed = next(row for row in report["checks"] if row["metric"] == "unavailable:$.n")
    assert failed["status"] == "FAIL" and "fixture has no raw input" in failed["detail"]
    scoped = [row for row in report["checks"] if row["metric"] == "fixture_scope:$.id"]
    assert [row["scope"] for row in scoped] == report["scopes"]
    assert {row["status"] for row in scoped} == {"PASS"}
