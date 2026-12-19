"""scripts/fr_depth_slice.py: read-only input loading, region cut, scratch write and check."""

import hashlib
import importlib.util
import json
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from aequitas.verify.depth import FAIL, PASS, Contract, check_depth, load_contract

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fr_depth_slice.py"
_spec = importlib.util.spec_from_file_location("fr_depth_slice", SCRIPT)
assert _spec and _spec.loader
fds = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fds)


def _warehouse(path: Path) -> None:
    areas = pd.DataFrame(
        {
            "iris_code": ["2A0040000", "2B0330000", "751010101"],
            "region": ["corse", "corse", "ile-de-france"],
            "population": [100, 200, 300],
        }
    )
    service = pd.concat([areas.assign(mode=m) for m in ("bus", "all")], ignore_index=True)
    routes = pd.DataFrame(
        {
            "route_id": ["r1", "r2", "r1", "r2"],
            "primary_region": ["Corse", "Île-de-France"] * 2,
            "mode": ["bus", "bus", "all", "all"],
        }
    )
    reach = pd.DataFrame(
        {"iris_code": ["2A0040000", "751010101"], "region": ["corse", "ile-de-france"]}
    )
    aoms = pd.DataFrame({"aom_id": ["a", "b"], "region": ["Corse", "Île-de-France"]})
    with duckdb.connect(str(path)) as conn:
        for name, frame in {
            "iris_service_by_mode": service,
            "route_geometries": routes,
            "route_trip_frequency": routes,
            "route_urban_rural": routes,
            "reach_france": reach,
            "aom_governance": aoms,
            "commune_crime": pd.DataFrame({"com": ["2A004"]}),
        }.items():
            conn.register("frame", frame)
            conn.execute(f"CREATE TABLE {name} AS SELECT * FROM frame")
            conn.unregister("frame")
        conn.execute("CREATE TABLE metadata (key VARCHAR, value VARCHAR)")
        conn.executemany(
            "INSERT INTO metadata VALUES (?, ?)",
            [("built_at", "2026-12-08"), ("reach_sources", json.dumps({"2sfca": "x"}))],
        )


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_load_cuts_inputs_to_the_region_and_leaves_the_warehouse_unchanged(tmp_path: Path) -> None:
    db = tmp_path / "wh.duckdb"
    _warehouse(db)
    before = _digest(db)
    inputs = fds.load_slice_inputs(db, "corse")
    assert _digest(db) == before
    assert set(inputs.areas) == {"bus", "all"}
    assert len(inputs.full_areas["bus"]) == 3
    for mode, areas in inputs.areas.items():
        assert areas["iris_code"].tolist() == ["2A0040000", "2B0330000"]
        assert "mode" not in areas
        extra = inputs.extras[mode]
        assert extra["reach"]["iris_code"].tolist() == ["2A0040000"]
        assert extra["aoms"]["aom_id"].tolist() == ["a"]
        assert extra["access_source"] == {"2sfca": "x"}
        assert extra["crime"]["com"].tolist() == ["2A004"]
        assert "health" not in extra
        network = extra["network"]
        assert network.route_geometries["route_id"].tolist() == ["r1"]
        assert "mode" not in network.route_urban_rural
    assert inputs.built_at == "2026-12-08"


def test_load_opens_the_warehouse_read_only(tmp_path: Path) -> None:
    db = tmp_path / "wh.duckdb"
    _warehouse(db)
    with duckdb.connect(str(db), read_only=True):
        fds.load_slice_inputs(db, "corse")  # a writer would conflict with this reader


def test_unknown_region_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown France region"):
        fds.load_slice_inputs(tmp_path / "missing.duckdb", "atlantis")


def test_scratch_path_never_targets_the_installed_warehouse(tmp_path: Path) -> None:
    assert fds.scratch_path("corse").parent == fds.SCRATCH.resolve()
    assert fds.scratch_path("corse", tmp_path / "x.duckdb") == (tmp_path / "x.duckdb").resolve()
    with pytest.raises(ValueError, match="refusing"):
        fds.scratch_path("corse", fds.WAREHOUSE)
    with pytest.raises(ValueError, match="refusing"):
        fds.write_scratch(fds.WAREHOUSE, {}, {})


def test_region_contract_checks_all_and_the_region_only() -> None:
    contract = fds.region_contract("corse", load_contract())
    for sid in contract.sections:
        assert {region for _, region, _ in contract.scopes_for(sid, "france")} == {"all", "corse"}
    assert contract.countries["france"].terms == load_contract().countries["france"].terms


def _tiny_contract() -> Contract:
    return Contract.model_validate(
        {
            "countries": {"france": {"regions": ["corse"], "terms": ["IRIS"]}},
            "sections": {
                "s1": {
                    "stats": ["value"],
                    "chart": {"type": "bar", "keys": ["data"]},
                    "scopes": {"regions": "country", "area_types": ["all"], "modes": ["bus"]},
                }
            },
        }
    )


def _row(region: str, stats: dict) -> dict:
    return {
        "region": region,
        "urban_rural": "all",
        "section_id": "s1",
        "stats": stats,
        "chart_data": {"type": "bar", "data": [1]},
        "narrative": "Corse IRIS coverage.",
    }


def test_scratch_round_trip_passes_and_carries_the_slice_label(tmp_path: Path) -> None:
    out = tmp_path / "scratch" / "fr.duckdb"
    rows = {"bus": [_row("corse", {"value": 1.0}), _row("all", {"value": 1.0})]}
    fds.write_scratch(out, rows, {"slice_region": "corse", "slice_note": "slice"})
    with duckdb.connect(str(out), read_only=True) as conn:
        report = check_depth(conn, "france", _tiny_contract())
        meta = dict(conn.execute("SELECT key, value FROM metadata").fetchall())
    assert report["summary"][PASS] == 1
    assert fds.exit_code(report) == 0
    assert meta["slice_region"] == "corse"
    assert fds.summarise(report)[-1].startswith("france slice: 1 PASS / 0 REASONED-NULL / 0 FAIL")


def test_fail_section_exits_1_and_lists_problems(tmp_path: Path) -> None:
    out = tmp_path / "fr.duckdb"
    rows = {"bus": [_row("corse", {"value": None}), _row("all", {"value": 1.0})]}
    fds.write_scratch(out, rows, {})
    with duckdb.connect(str(out), read_only=True) as conn:
        report = check_depth(conn, "france", _tiny_contract())
    assert report["summary"][FAIL] == 1
    assert fds.exit_code(report) == 1
    lines = fds.summarise(report)
    assert lines[0].startswith("FAIL")
    assert "bus/corse/all: value is null without a field-level reason" in lines[1]
