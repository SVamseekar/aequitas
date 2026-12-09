"""Depth contract check: synthetic section_results only, never a real warehouse."""

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest
from click.testing import CliRunner, Result

from aequitas.intelligence.section_registry import SECTION_REGISTRY
from aequitas.verify import depth
from aequitas.verify.depth import (
    FAIL,
    PASS,
    REASONED_NULL,
    Contract,
    check_depth,
    load_contract,
)

COUNTRIES = ("england", "ireland", "netherlands", "france")


# --- the contract file -------------------------------------------------------


@pytest.fixture(scope="module")
def contract() -> Contract:
    return load_contract()


def test_contract_file_is_non_empty() -> None:
    assert depth.CONTRACT_PATH.stat().st_size > 0


def test_contract_covers_every_registry_section(contract: Contract) -> None:
    assert set(contract.sections) == set(SECTION_REGISTRY)
    assert len(contract.sections) == 55


def test_every_section_lists_stats_chart_and_scopes(contract: Contract) -> None:
    for sid, entry in contract.sections.items():
        assert entry.stats, sid
        assert len(set(entry.stats)) == len(entry.stats), sid
        assert entry.chart.type == SECTION_REGISTRY[sid].chart_type, sid
        assert "type" in entry.chart.keys, sid
        assert len(entry.chart.keys) >= 2, sid
        assert entry.scopes.regions and entry.scopes.area_types and entry.scopes.modes, sid


def test_scopes_are_regions_by_area_type_by_mode(contract: Contract) -> None:
    for entry in contract.sections.values():
        assert set(entry.scopes.area_types) == {"all", "urban", "rural"}
        assert set(entry.scopes.modes) == {"bus", "all"}


def test_one_field_name_for_all_countries(contract: Contract) -> None:
    raw = depth.read_contract_yaml()
    for sid, entry in raw["sections"].items():
        assert not set(entry) & set(COUNTRIES), sid
        assert {"stats", "chart", "scopes"} <= set(entry) <= {"stats", "chart", "scopes", "region"}
        assert not set(entry.get("region") or {}) & set(COUNTRIES), sid
    for entry in contract.sections.values():
        for field in entry.stats:
            assert not field.endswith(("_eur", "_gbp")), field


def test_contract_includes_spec_and_build_plan_fields(contract: Contract) -> None:
    s = contract.sections
    assert {"gini", "palma", "concentration_index", "lorenz"} <= set(s["a4_coverage_equity"].stats)
    assert {"r", "p_value", "n_observations"} <= set(s["b5_frequency_deprivation"].stats)
    a3 = set(s["a3_walking_distance"].stats)
    assert {"pct_covered", "pop_zero_access", "n_zero_access"} <= a3
    assert {"n_below", "pct_below", "mean_gap", "total_annual_cost_m"} <= set(
        s["a7_investment_gap"].stats
    )
    assert {"r2", "y_true", "y_pred"} <= set(s["g3_coverage_model"].stats)
    for sid in ("a8_coverage_prediction", "d8_feature_importance", "g4_shap"):
        assert {"r2", "top_feature"} <= set(s[sid].stats), sid
    assert {"annual_benefit", "n_trips", "vot"} <= set(s["j1_economic_value"].stats)
    assert {"bcr", "pv_benefits", "pv_costs"} <= set(s["j2_bcr"].stats)
    assert {"co2_saving_tonnes", "carbon_price"} <= set(s["j3_carbon"].stats)
    for sid in ("ps1_freq_restoration", "ps2_evening_extension", "ps3_drt_rural", "ps4_franchise"):
        assert {"scenario.population_affected", "appraisal.bcr"} <= set(s[sid].stats), sid


def test_every_country_has_regions_and_terms(contract: Contract) -> None:
    assert set(contract.countries) == set(COUNTRIES)
    assert len(contract.countries["england"].regions) == 9
    assert len(contract.countries["france"].regions) == 13
    assert len(contract.countries["netherlands"].regions) == 12
    assert len(contract.countries["ireland"].regions) == 26
    for country in contract.countries.values():
        assert country.terms


def test_scope_grid_size(contract: Contract) -> None:
    scopes = contract.scopes_for("a1_route_density", "france")
    assert len(scopes) == 2 * 14 * 3
    assert ("bus", "all", "all") in scopes


# --- the check on synthetic tables --------------------------------------------

TINY_YAML = """
countries:
  france:
    regions: [bretagne]
    terms: [IRIS, "€"]
  england:
    regions: [E12000001]
    terms: [LSOA, "£"]
sections:
  s1:
    stats: [gini, scenario.bcr]
    chart: {type: horizontal_bar, keys: [type, data]}
    scopes: {regions: country, area_types: [all], modes: [bus]}
  s2:
    stats: [r]
    chart: {type: kpi_tiles, keys: [type, tiles]}
    scopes: {regions: [all], area_types: [all], modes: [bus, all]}
"""


@pytest.fixture
def tiny(tmp_path: Path) -> Contract:
    path = tmp_path / "contract.yaml"
    path.write_text(TINY_YAML)
    return load_contract(path, validate_registry=False)


def _db(rows: list[dict[str, Any]], *, with_mode: bool = True) -> duckdb.DuckDBPyConnection:
    db = duckdb.connect()
    mode = "mode VARCHAR," if with_mode else ""
    db.execute(
        f"CREATE TABLE section_results (region VARCHAR, urban_rural VARCHAR, "
        f"section_id VARCHAR, {mode} stats JSON, chart_data JSON, narrative VARCHAR)"
    )
    for r in rows:
        values = [r["region"], r.get("urban_rural", "all"), r["section_id"]]
        if with_mode:
            values.append(r.get("mode", "bus"))
        values += [
            None if r.get("stats") is None else json.dumps(r["stats"]),
            None if r.get("chart") is None else json.dumps(r["chart"]),
            r.get("narrative", "Coverage is uneven across IRIS areas (€)."),
        ]
        db.execute(
            f"INSERT INTO section_results VALUES ({', '.join('?' * len(values))})", values
        )
    return db


S1_STATS = {"gini": 0.3, "scenario": {"bcr": 1.2}}
S1_CHART = {"type": "horizontal_bar", "data": [{"label": "x", "value": 1}]}
S2_STATS = {"r": 0.4}
S2_CHART = {"type": "kpi_tiles", "tiles": [{"label": "x", "value": 1}]}


def _full(patch_s1_bretagne: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Every contract scope of the tiny contract; optionally patch the s1/bretagne row."""
    rows = [
        {"region": region, "section_id": "s1", "stats": S1_STATS, "chart": S1_CHART}
        for region in ("all", "bretagne")
    ] + [
        {"region": "all", "section_id": "s2", "mode": mode, "stats": S2_STATS, "chart": S2_CHART}
        for mode in ("bus", "all")
    ]
    if patch_s1_bretagne:
        rows[1] = {**rows[1], **patch_s1_bretagne}
    return rows


def _status(report: dict, sid: str) -> str:
    return next(r["status"] for r in report["sections"] if r["section_id"] == sid)


def _row(report: dict, sid: str) -> dict:
    return next(r for r in report["sections"] if r["section_id"] == sid)


def test_complete_table_passes(tiny: Contract) -> None:
    report = check_depth(_db(_full()), "france", tiny)
    assert _status(report, "s1") == PASS
    assert _status(report, "s2") == PASS
    assert report["reasoned_nulls"] == 0
    assert report["summary"] == {PASS: 2, REASONED_NULL: 0, FAIL: 0}


def test_missing_row_fails(tiny: Contract) -> None:
    rows = [r for r in _full() if not (r["section_id"] == "s1" and r["region"] == "bretagne")]
    report = check_depth(_db(rows), "france", tiny)
    assert _status(report, "s1") == FAIL
    assert any("missing row" in p for p in _row(report, "s1")["problems"])


def test_missing_mode_all_row_fails(tiny: Contract) -> None:
    rows = [r for r in _full() if r.get("mode") != "all"]
    report = check_depth(_db(rows), "france", tiny)
    assert _status(report, "s2") == FAIL


def test_table_without_mode_column_counts_as_bus_only(tiny: Contract) -> None:
    rows = [r for r in _full() if r.get("mode") != "all"]
    report = check_depth(_db(rows, with_mode=False), "france", tiny)
    assert _status(report, "s1") == PASS
    assert _status(report, "s2") == FAIL


def test_omit_row_fails(tiny: Contract) -> None:
    rows = _full(patch_s1_bretagne={"stats": {**S1_STATS, "omit": True}})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL
    rows = _full(patch_s1_bretagne={"stats": None})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL


def test_missing_field_fails(tiny: Contract) -> None:
    rows = _full(patch_s1_bretagne={"stats": {"gini": 0.3, "scenario": {}}})
    report = check_depth(_db(rows), "france", tiny)
    assert _status(report, "s1") == FAIL
    assert any("scenario.bcr" in p for p in _row(report, "s1")["problems"])


def test_null_without_reason_fails(tiny: Contract) -> None:
    rows = _full(patch_s1_bretagne={"stats": {"gini": None, "scenario": {"bcr": 1.0}}})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL


def test_null_with_empty_reason_fails(tiny: Contract) -> None:
    stats = {"gini": None, "gini_reason": "  ", "scenario": {"bcr": 1.0}}
    rows = _full(patch_s1_bretagne={"stats": stats})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL


@pytest.mark.parametrize(
    "stats",
    [
        {"gini": None, "unavailable": {"gini": "Source not published."}, "scenario": {"bcr": 1}},
        {"gini": None, "gini_reason": "Source not published.", "scenario": {"bcr": 1}},
        {"gini": 0.2, "scenario": {"bcr": None, "unavailable": {"bcr": "No scheme cost."}}},
        {"gini": 0.2, "scenario": {"bcr": None, "bcr_reason": "No scheme cost."}},
        {"gini": 0.2, "scenario": None, "scenario_reason": "No scheme."},
    ],
)
def test_null_with_field_reason_is_reasoned_null(tiny: Contract, stats: dict) -> None:
    report = check_depth(_db(_full(patch_s1_bretagne={"stats": stats})), "france", tiny)
    assert _status(report, "s1") == REASONED_NULL
    assert _row(report, "s1")["reasoned_nulls"] == 1
    assert report["reasoned_nulls"] == 1
    assert report["summary"][REASONED_NULL] == 1


def test_zero_standing_in_for_null_fails(tiny: Contract) -> None:
    stats = {"gini": 0, "unavailable": {"gini": "Source not published."}, "scenario": {"bcr": 1}}
    report = check_depth(_db(_full(patch_s1_bretagne={"stats": stats})), "france", tiny)
    assert _status(report, "s1") == FAIL
    assert any("0" in p and "gini" in p for p in _row(report, "s1")["problems"])


def test_section_level_reason_is_not_field_level(tiny: Contract) -> None:
    stats = {"gini": None, "reason": "Not enough data.", "scenario": {"bcr": 1}}
    report = check_depth(_db(_full(patch_s1_bretagne={"stats": stats})), "france", tiny)
    assert _status(report, "s1") == FAIL


def test_chart_missing_key_fails(tiny: Contract) -> None:
    rows = _full(patch_s1_bretagne={"chart": {"type": "horizontal_bar"}})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL
    rows = _full(patch_s1_bretagne={"chart": None})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL


def test_chart_wrong_type_fails(tiny: Contract) -> None:
    rows = _full(patch_s1_bretagne={"chart": {"type": "gauge", "data": []}})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL


def test_chart_empty_reason_is_reasoned_null(tiny: Contract) -> None:
    rows = _full(patch_s1_bretagne={"chart": {"empty_reason": "No observed values."}})
    report = check_depth(_db(rows), "france", tiny)
    assert _status(report, "s1") == REASONED_NULL
    assert report["reasoned_nulls"] == 1


def test_chart_blank_empty_reason_fails(tiny: Contract) -> None:
    rows = _full(patch_s1_bretagne={"chart": {"empty_reason": ""}})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL


@pytest.mark.parametrize("narrative", [None, "", "   "])
def test_missing_narrative_fails(tiny: Contract, narrative: str | None) -> None:
    rows = _full(patch_s1_bretagne={"narrative": narrative})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL


@pytest.mark.parametrize("text", ["Share of LSOAs covered.", "Cost is £4m.", "lsoa share"])
def test_other_country_terms_fail(tiny: Contract, text: str) -> None:
    rows = _full(patch_s1_bretagne={"narrative": text})
    report = check_depth(_db(rows), "france", tiny)
    assert _status(report, "s1") == FAIL
    assert any("england" in p for p in _row(report, "s1")["problems"])


def test_own_terms_and_word_boundaries_pass(tiny: Contract) -> None:
    # "IRIS" is France's own; "lsoas" inside another word must not match.
    rows = _full(patch_s1_bretagne={"narrative": "IRIS cover, €2m; also 'clsoax'."})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == PASS


def test_extra_rows_and_fields_are_ignored(tiny: Contract) -> None:
    rows = _full() + [
        {"region": "elsewhere", "section_id": "s1", "stats": {}, "chart": {}},
        {"region": "all", "section_id": "zz", "stats": {}, "chart": {}},
    ]
    rows[0] = {**rows[0], "stats": {**S1_STATS, "extra": 1}}
    report = check_depth(_db(rows), "france", tiny)
    assert report["summary"][FAIL] == 0


def test_missing_table_fails_every_section(tiny: Contract) -> None:
    report = check_depth(duckdb.connect(), "france", tiny)
    assert report["summary"][FAIL] == 2


def test_fail_beats_reasoned_null(tiny: Contract) -> None:
    stats = {"gini": None, "gini_reason": "Not published.", "scenario": {"bcr": None}}
    report = check_depth(_db(_full(patch_s1_bretagne={"stats": stats})), "france", tiny)
    assert _status(report, "s1") == FAIL


# --- the CLI ------------------------------------------------------------------


def _value(path: str) -> dict:
    head, _, rest = path.partition(".")
    return {head: _value(rest) if rest else 1}


def _merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(out.get(k), dict) and isinstance(v, dict) else v
    return out


def _warehouse(root: Path, contract: Contract, *, drop: str | None = None) -> None:
    (root / "data").mkdir()
    db = duckdb.connect(str(root / "data" / "aequitas_france.duckdb"))
    db.execute(
        "CREATE TABLE section_results (region VARCHAR, urban_rural VARCHAR, section_id VARCHAR, "
        "mode VARCHAR, stats JSON, chart_data JSON, narrative VARCHAR)"
    )
    rows = []
    for sid, entry in contract.sections.items():
        if sid == drop:
            continue
        for mode, region, area in contract.scopes_for(sid, "france"):
            shape = entry.shape(region)
            stats: dict = {}
            for field in shape.stats:
                stats = _merge(stats, _value(field))
            chart = {key: 1 for key in shape.chart.keys} | {"type": shape.chart.type}
            rows.append(
                (region, area, sid, mode, json.dumps(stats), json.dumps(chart), "IRIS text.")
            )
    db.executemany("INSERT INTO section_results VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    db.close()


def test_cli_depth_exits_zero_on_full_contract(tmp_path: Path, contract: Contract) -> None:
    from aequitas.verify.cli import main

    _warehouse(tmp_path, contract)
    out = tmp_path / "out" / "depth.json"
    result = CliRunner().invoke(
        main, ["verify", "france", "--method", "depth", "--root", str(tmp_path), "--json", str(out)]
    )
    assert result.exit_code == 0, result.output
    assert "a4_coverage_equity" in result.output
    assert "55 PASS / 0 REASONED-NULL / 0 FAIL" in result.output
    assert "reasoned nulls 0" in result.output
    assert json.loads(out.read_text())["summary"][PASS] == 55


def test_cli_depth_exits_non_zero_on_fail(tmp_path: Path, contract: Contract) -> None:
    from aequitas.verify.cli import main

    _warehouse(tmp_path, contract, drop="j2_bcr")
    result = CliRunner().invoke(
        main, ["verify", "france", "--method", "depth", "--root", str(tmp_path)]
    )
    assert result.exit_code == 1, result.output
    assert "j2_bcr" in result.output and "FAIL" in result.output


# --- FR-07 round 1 findings -----------------------------------------------------


# Finding 1: an empty list, empty string, empty object or NaN is not a value.
@pytest.mark.parametrize("gini", [[], "", "  ", {}, float("nan")])
def test_empty_value_without_reason_fails(tiny: Contract, gini: object) -> None:
    stats = {"gini": gini, "scenario": {"bcr": 1.0}}
    report = check_depth(_db(_full(patch_s1_bretagne={"stats": stats})), "france", tiny)
    assert _status(report, "s1") == FAIL
    assert any("gini" in p and "empty" in p for p in _row(report, "s1")["problems"])


def test_empty_value_with_reason_is_reasoned_null(tiny: Contract) -> None:
    stats = {"gini": [], "gini_reason": "Source not published.", "scenario": {"bcr": 1.0}}
    report = check_depth(_db(_full(patch_s1_bretagne={"stats": stats})), "france", tiny)
    assert _status(report, "s1") == REASONED_NULL


# Finding 2: two rows for one section x scope fail, whichever comes first.
@pytest.mark.parametrize("bad_first", [True, False])
def test_duplicate_scope_rows_fail(tiny: Contract, bad_first: bool) -> None:
    bad = {
        "region": "bretagne",
        "section_id": "s1",
        "stats": {"gini": None, "scenario": {"bcr": 1}},
        "chart": S1_CHART,
    }
    rows = [bad, *_full()] if bad_first else [*_full(), bad]
    report = check_depth(_db(rows), "france", tiny)
    assert _status(report, "s1") == FAIL
    assert any("duplicate" in p for p in _row(report, "s1")["problems"])


# Finding 5: a null parent block with a reason counts once, not once per child.
NESTED_YAML = """
countries:
  france: {regions: [bretagne], terms: [IRIS]}
sections:
  s1:
    stats: [gini, scenario.bcr, scenario.population_affected, scenario.cost]
    chart: {type: horizontal_bar, keys: [type, data]}
    scopes: {regions: [all], area_types: [all], modes: [bus]}
"""


@pytest.fixture
def nested(tmp_path: Path) -> Contract:
    path = tmp_path / "nested.yaml"
    path.write_text(NESTED_YAML)
    return load_contract(path, validate_registry=False)


def _one(stats: dict) -> duckdb.DuckDBPyConnection:
    return _db([{"region": "all", "section_id": "s1", "stats": stats, "chart": S1_CHART}])


def test_null_parent_block_counts_once(nested: Contract) -> None:
    stats = {"gini": 0.2, "scenario": None, "scenario_reason": "No scheme."}
    report = check_depth(_one(stats), "france", nested)
    assert _status(report, "s1") == REASONED_NULL
    assert report["reasoned_nulls"] == 1


# Finding 7: more than one child field under a parent.
def test_nested_children_each_checked(nested: Contract) -> None:
    full = {"gini": 0.2, "scenario": {"bcr": 1.1, "population_affected": 10, "cost": 5}}
    assert _status(check_depth(_one(full), "france", nested), "s1") == PASS
    two = {
        "gini": 0.2,
        "scenario": {
            "bcr": None,
            "bcr_reason": "No cost.",
            "population_affected": None,
            "population_affected_reason": "No population grid.",
            "cost": 5,
        },
    }
    report = check_depth(_one(two), "france", nested)
    assert _status(report, "s1") == REASONED_NULL
    assert report["reasoned_nulls"] == 2
    missing = {"gini": 0.2, "scenario": {"bcr": 1.1, "cost": 5}}
    report = check_depth(_one(missing), "france", nested)
    assert any("scenario.population_affected missing" in p for p in _row(report, "s1")["problems"])


# Finding 6: another attached database's section_results is not read.
def test_attached_database_columns_are_ignored(tiny: Contract) -> None:
    rows = [r for r in _full() if r.get("mode") != "all"]
    db = _db(rows, with_mode=False)
    db.execute("ATTACH ':memory:' AS other")
    db.execute("CREATE TABLE other.section_results (mode VARCHAR, section_id VARCHAR)")
    report = check_depth(db, "france", tiny)
    assert _status(report, "s1") == PASS


# Finding 7: the omit_reason spelling.
def test_omit_reason_row_fails(tiny: Contract) -> None:
    rows = _full(patch_s1_bretagne={"stats": {**S1_STATS, "omit_reason": "Too few stops."}})
    assert _status(check_depth(_db(rows), "france", tiny), "s1") == FAIL


# Finding 3: a REASONED-NULL section needs a user ruling with a search trail.
def _null_warehouse(root: Path, contract: Contract) -> None:
    """Full contract, except j2_bcr's first stats field is a reasoned null everywhere."""
    _warehouse(root, contract)
    field = contract.sections["j2_bcr"].stats[0]
    assert "." not in field
    db = duckdb.connect(str(root / "data" / "aequitas_france.duckdb"))
    (raw,) = db.execute(
        "SELECT DISTINCT stats::VARCHAR FROM section_results WHERE section_id = 'j2_bcr'"
    ).fetchone()
    stats = json.loads(raw) | {field: None, f"{field}_reason": "No scheme cost."}
    db.execute(
        "UPDATE section_results SET stats = ? WHERE section_id = 'j2_bcr'", [json.dumps(stats)]
    )
    db.close()


def _run(root: Path) -> Result:
    from aequitas.verify.cli import main

    return CliRunner().invoke(main, ["verify", "france", "--method", "depth", "--root", str(root)])


def _nulls(contract: Contract) -> int:
    return len(contract.scopes_for("j2_bcr", "france"))


def _null_field(contract: Contract) -> str:
    return contract.sections["j2_bcr"].stats[0]


def _ruling(
    root: Path,
    *,
    section: str = "j2_bcr",
    nulls: int | None = None,
    fields: list[str] | None = None,
    ruling: str = "Accept: no published scheme cost.",
    trail: bool = True,
    trail_path: str = "docs/research/j2-trail.md",
) -> None:
    if trail:
        (root / "docs/research").mkdir(parents=True, exist_ok=True)
        (root / "docs/research/j2-trail.md").write_text("Searched X, Y and Z.")
    (root / "docs/verify/rulings").mkdir(parents=True, exist_ok=True)
    body = {
        "country": "france",
        "rulings": {
            section: {
                "search_trail": trail_path,
                "reasoned_nulls": nulls,
                "null_fields": fields if fields is not None else [],
                "ruling": ruling,
                "ruled_on": "2026-12-09",
            }
        },
    }
    (root / "docs/verify/rulings/france-depth.yaml").write_text(json.dumps(body))


def _full_ruling(root: Path, contract: Contract, **change: object) -> None:
    base: dict[str, Any] = {"nulls": _nulls(contract), "fields": [_null_field(contract)]}
    _ruling(root, **(base | change))


def test_cli_reasoned_null_without_ruling_exits_awaiting(
    tmp_path: Path, contract: Contract
) -> None:
    _null_warehouse(tmp_path, contract)
    result = _run(tmp_path)
    assert result.exit_code == depth.EXIT_AWAITING_RULING, result.output
    assert "awaiting ruling" in result.output and "j2_bcr" in result.output


def test_cli_reasoned_null_with_ruling_exits_zero(tmp_path: Path, contract: Contract) -> None:
    _null_warehouse(tmp_path, contract)
    _full_ruling(tmp_path, contract)
    result = _run(tmp_path)
    assert result.exit_code == 0, result.output
    assert "54 PASS / 1 REASONED-NULL / 0 FAIL" in result.output


@pytest.mark.parametrize(
    "change",
    [
        {"trail": False},
        {"ruling": "  "},
        {"nulls": 1},
        {"section": "j1_economic_value"},
        {"fields": []},
        {"fields": ["other_field"]},
    ],
    ids=[
        "no-trail-file",
        "blank-ruling",
        "other-null-count",
        "other-section",
        "no-fields",
        "other-fields",
    ],
)
def test_cli_incomplete_ruling_exits_awaiting(
    tmp_path: Path, contract: Contract, change: dict[str, Any]
) -> None:
    _null_warehouse(tmp_path, contract)
    _full_ruling(tmp_path, contract, **change)
    result = _run(tmp_path)
    assert result.exit_code == depth.EXIT_AWAITING_RULING, result.output
    assert "awaiting ruling" in result.output


# FR-07 round 2, finding 1: the awaiting code differs from click's usage-error code.
def test_awaiting_exit_code_is_not_a_usage_error(tmp_path: Path) -> None:
    from aequitas.verify.cli import main

    usage = CliRunner().invoke(main, ["verify", "france", "--method", "depth", "--no-such"])
    assert usage.exit_code == 2, usage.output
    assert depth.EXIT_AWAITING_RULING not in (0, 1, 2)


# Round 2, finding 2: a search trail outside the repo is not accepted.
@pytest.mark.parametrize("outside", ["../notes.md", "docs/../../notes.md"])
def test_search_trail_outside_repo_awaits(
    tmp_path: Path, contract: Contract, outside: str
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / "notes.md").write_text("Searched X.")
    _null_warehouse(root, contract)
    _full_ruling(root, contract, trail_path=outside)
    result = _run(root)
    assert result.exit_code == depth.EXIT_AWAITING_RULING, result.output
    assert "not a file under the repo" in result.output


# Round 2, finding 3: a ruling covers named null fields, not just a count.
def test_report_lists_null_fields(tmp_path: Path, contract: Contract) -> None:
    _null_warehouse(tmp_path, contract)
    _full_ruling(tmp_path, contract)
    out = tmp_path / "out" / "depth.json"
    from aequitas.verify.cli import main

    CliRunner().invoke(
        main, ["verify", "france", "--method", "depth", "--root", str(tmp_path), "--json", str(out)]
    )
    row = next(r for r in json.loads(out.read_text())["sections"] if r["section_id"] == "j2_bcr")
    assert row["null_fields"] == [_null_field(contract)]


def test_same_count_other_field_awaits(tmp_path: Path, contract: Contract) -> None:
    """Swap which field is null, keep the count: the old ruling no longer holds."""
    _null_warehouse(tmp_path, contract)
    _full_ruling(tmp_path, contract, fields=["some_other_field"])
    result = _run(tmp_path)
    assert result.exit_code == depth.EXIT_AWAITING_RULING, result.output
    assert "some_other_field" in result.output or "null fields" in result.output


def test_null_fields_chart_and_parent_paths(nested: Contract) -> None:
    stats = {"gini": 0.2, "scenario": None, "scenario_reason": "No scheme."}
    report = check_depth(_one(stats), "france", nested)
    assert _row(report, "s1")["null_fields"] == ["scenario"]
    chart = {"type": "horizontal_bar", "empty_reason": "No data."}
    full = {"gini": 0.2, "scenario": {"bcr": 1.1, "population_affected": 10, "cost": 5}}
    db = _db([{"region": "all", "section_id": "s1", "stats": full, "chart": chart}])
    assert _row(check_depth(db, "france", nested), "s1")["null_fields"] == ["chart_data"]


# Round 2, finding 4: a ruling under an unknown section ID is an error naming it.
def test_unknown_section_ruling_is_an_error(tmp_path: Path, contract: Contract) -> None:
    _null_warehouse(tmp_path, contract)
    _full_ruling(tmp_path, contract, section="j2_bcrr")
    result = _run(tmp_path)
    assert result.exit_code == 1, result.output
    assert "j2_bcrr" in result.output and "france-depth.yaml" in result.output


def test_cli_fail_still_exits_one_with_reasoned_nulls(tmp_path: Path, contract: Contract) -> None:
    _null_warehouse(tmp_path, contract)
    db = duckdb.connect(str(tmp_path / "data" / "aequitas_france.duckdb"))
    db.execute("DELETE FROM section_results WHERE section_id = 'a4_coverage_equity'")
    db.close()
    assert _run(tmp_path).exit_code == 1


def test_cli_malformed_ruling_file_is_an_error(tmp_path: Path, contract: Contract) -> None:
    _null_warehouse(tmp_path, contract)
    (tmp_path / "docs/verify/rulings").mkdir(parents=True)
    (tmp_path / "docs/verify/rulings/france-depth.yaml").write_text(
        "country: france\nrulings:\n  j2_bcr: yes\n"
    )
    result = _run(tmp_path)
    assert result.exit_code not in (0, depth.EXIT_AWAITING_RULING), result.output
    assert "france-depth.yaml" in result.output


# Finding 7: the missing-warehouse path.
def test_cli_missing_warehouse_fails(tmp_path: Path) -> None:
    result = _run(tmp_path)
    assert result.exit_code == 1, result.output
    assert "55 FAIL" in result.output


# --- PAR-02: scope-dependent shapes from England's design --------------------

RANKING = (
    "a1_route_density",
    "a2_stop_density",
    "b1_frequency",
    "f6_equitable_regions",
    "j4_investment_priority",
    "bsa1_franchising_readiness",
)
SINGLE_REGION = {
    "region_name",
    "value",
    "national_avg",
    "vs_national_pct",
    "unit",
    "higher_is_better",
}
# Fields England's builders compute at region == "all" only (evidence in the spec).
NATIONAL_ONLY = {
    **{sid: {"best", "worst"} for sid in RANKING},
    "a3_walking_distance": {"worst_region"},
    "a5_service_deserts": {"largest_region", "largest_region_count"},
    "c7_network_topology": {"densest_corridor", "densest_count"},
}
REGION_KPI = {*RANKING, "c3_operator_hhi", "c7_network_topology", "j3_carbon"}


def test_ranking_sections_use_the_single_region_shape(contract: Contract) -> None:
    for sid in RANKING:
        national, region = contract.sections[sid].shape("all"), contract.sections[sid].shape("x")
        assert {"best", "worst"} <= set(national.stats), sid
        assert national.chart.type == "horizontal_bar", sid
        assert set(region.stats) == SINGLE_REGION, sid
        assert region.chart.type == "kpi_tiles" and "tiles" in region.chart.keys, sid


def test_region_scope_drops_only_englands_national_only_fields(contract: Contract) -> None:
    for sid, entry in contract.sections.items():
        dropped = set(entry.shape("all").stats) - set(entry.shape("x").stats)
        assert dropped == NATIONAL_ONLY.get(sid, set()), sid


def test_region_chart_type_follows_england(contract: Contract) -> None:
    for sid, entry in contract.sections.items():
        expected = "kpi_tiles" if sid in REGION_KPI else entry.chart.type
        assert entry.shape("x").chart.type == expected, sid
        assert entry.shape("all").chart == entry.chart, sid


def test_chart_keys_match_englands_chart_builders(contract: Contract) -> None:
    for sid, entry in contract.sections.items():
        for region in ("all", "x"):
            chart = entry.shape(region).chart
            if chart.type in {"grouped_bar", "stacked_bar"}:
                assert {"categories", "series"} <= set(chart.keys), sid
                assert "data" not in chart.keys, sid
            if chart.type == "gauge":
                assert {"bands", "markers"} <= set(chart.keys), sid
                assert "value" not in chart.keys, sid


OVERRIDE_YAML = """
countries:
  france:
    regions: [bretagne]
    terms: [IRIS]
sections:
  r1:
    stats: [best, worst, unit]
    chart: {type: horizontal_bar, keys: [type, data]}
    scopes: {regions: country, area_types: [all], modes: [bus]}
    region:
      stats: [region_name, value, unit]
      chart: {type: kpi_tiles, keys: [type, tiles]}
"""
NATIONAL = {
    "stats": {"best": 1, "worst": 2, "unit": "u"},
    "chart": {"type": "horizontal_bar", "data": [1]},
}
REGIONAL = {
    "stats": {"region_name": "B", "value": 1, "unit": "u"},
    "chart": {"type": "kpi_tiles", "tiles": [1]},
}


@pytest.fixture
def override(tmp_path: Path) -> Contract:
    path = tmp_path / "contract.yaml"
    path.write_text(OVERRIDE_YAML)
    return load_contract(path, validate_registry=False)


def _r1(all_row: dict, region_row: dict) -> duckdb.DuckDBPyConnection:
    return _db(
        [
            {"region": "all", "section_id": "r1", **all_row},
            {"region": "bretagne", "section_id": "r1", **region_row},
        ]
    )


def test_region_override_passes_with_each_scopes_shape(override: Contract) -> None:
    report = check_depth(_r1(NATIONAL, REGIONAL), "france", override)
    assert _status(report, "r1") == PASS, _row(report, "r1")["problems"]


def test_region_row_in_national_shape_fails(override: Contract) -> None:
    problems = _row(check_depth(_r1(NATIONAL, NATIONAL), "france", override), "r1")["problems"]
    assert "bus/bretagne/all: region_name missing" in problems
    assert any("bus/bretagne/all: chart type 'horizontal_bar'" in p for p in problems)
    assert not any(p.startswith("bus/all/") for p in problems)


def test_national_row_in_region_shape_fails(override: Contract) -> None:
    problems = _row(check_depth(_r1(REGIONAL, REGIONAL), "france", override), "r1")["problems"]
    assert "bus/all/all: best missing" in problems
    assert not any(p.startswith("bus/bretagne/") for p in problems)


def test_region_override_inherits_what_it_does_not_set(tmp_path: Path) -> None:
    path = tmp_path / "contract.yaml"
    path.write_text(
        OVERRIDE_YAML.replace("      chart: {type: kpi_tiles, keys: [type, tiles]}\n", "")
    )
    entry = load_contract(path, validate_registry=False).sections["r1"]
    assert entry.shape("bretagne").chart == entry.chart
    assert entry.shape("bretagne").stats == ("region_name", "value", "unit")


def test_empty_region_override_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "contract.yaml"
    head = OVERRIDE_YAML.split("    region:")[0]
    path.write_text(head + "    region: {}\n")
    with pytest.raises(ValueError):
        load_contract(path, validate_registry=False)
