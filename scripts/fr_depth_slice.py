"""Fast Mac loop for France depth work (task FR-D0).

Rebuild France ``section_results`` for one region from the installed warehouse inputs,
write them to a scratch DuckDB under ``data/scratch/`` and run the depth check on that
region's scopes.

Inputs come from ``data/aequitas_france.duckdb`` opened read-only: the per-mode IRIS
service table, route tables, reach, AOM governance, commune health and crime, and the
reach, PM2.5 and carbon source records in ``metadata``. Scheme screens come from
``data/processed/france/schemes.parquet`` and the ADEME carbon factors from the raw
snapshot, both through the production loaders. Sections are computed by the production
``precompute_france``; nothing here reimplements a section.

The slice keeps only the chosen region's IRIS, routes, reach rows and AOMs. The national
scope (region ``all``) is therefore computed from that region alone; the scratch file
labels it as a slice in its ``metadata`` table. It is not a national figure.

Usage: uv run python scripts/fr_depth_slice.py --region corse
Exit 0 when no section FAILs for the region's scopes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from time import perf_counter
from typing import Any

import duckdb
import pandas as pd
from loguru import logger

from aequitas.france.constants import FR_MODES, REGION_NAME_BY_SLUG
from aequitas.france.network import NetworkTables
from aequitas.verify.depth import FAIL, PASS, REASONED_NULL, Contract, check_depth, load_contract

ROOT = Path(__file__).resolve().parents[1]
WAREHOUSE = ROOT / "data" / "aequitas_france.duckdb"
SCRATCH = ROOT / "data" / "scratch"
ROUTE_TABLES = ("route_geometries", "route_trip_frequency", "route_urban_rural")
COMMUNE_TABLES = {"health": "commune_health_apl", "crime": "commune_crime"}
SLICE_NOTE = (
    "Slice build: rows for region 'all' are computed from {name} only, not from "
    "metropolitan France. Use for depth shape checks, never as national figures."
)


class SliceInputs:
    """Warehouse inputs per mode, full (for scheme pins) and cut to one region."""

    def __init__(
        self,
        full_areas: dict[str, pd.DataFrame],
        areas: dict[str, pd.DataFrame],
        extras: dict[str, dict[str, Any]],
        built_at: str | None,
    ) -> None:
        self.full_areas = full_areas
        self.areas = areas
        self.extras = extras
        self.built_at = built_at


def _table(conn: duckdb.DuckDBPyConnection, name: str) -> pd.DataFrame | None:
    exists = conn.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [name]
    ).fetchone()
    if not exists or not exists[0]:
        return None
    return conn.execute(f'SELECT * FROM "{name}"').df()


def _metadata_json(meta: dict[str, str], key: str) -> dict[str, Any] | None:
    value = meta.get(key)
    return json.loads(value) if value else None


def load_slice_inputs(warehouse: Path, region: str) -> SliceInputs:
    """Read the warehouse read-only and cut every per-area input to ``region``."""
    if region not in REGION_NAME_BY_SLUG:
        raise ValueError(f"unknown France region {region!r}")
    name = REGION_NAME_BY_SLUG[region]
    with duckdb.connect(str(warehouse), read_only=True) as conn:
        service = _table(conn, "iris_service_by_mode")
        if service is None:
            raise ValueError(f"{warehouse} has no iris_service_by_mode table")
        meta = dict(conn.execute("SELECT key, value FROM metadata").fetchall())
        routes = {t: _table(conn, t) for t in ROUTE_TABLES}
        reach = _table(conn, "reach_france")
        aoms = _table(conn, "aom_governance")
        commune = {k: _table(conn, t) for k, t in COMMUNE_TABLES.items()}

    full_areas = {
        mode: service.loc[service["mode"].eq(mode)].drop(columns="mode").reset_index(drop=True)
        for mode in FR_MODES
        if service["mode"].eq(mode).any()
    }
    areas = {
        mode: frame.loc[frame["region"].eq(region)].reset_index(drop=True)
        for mode, frame in full_areas.items()
    }
    shared: dict[str, Any] = {
        "access_source": _metadata_json(meta, "reach_sources") or {},
        "pm25_source": _metadata_json(meta, "pm25_source"),
    }
    if reach is not None:
        shared["reach"] = reach.loc[reach["region"].eq(region)].reset_index(drop=True)
    if aoms is not None:
        shared["aoms"] = aoms.loc[aoms["region"].eq(name)].reset_index(drop=True)
    shared.update({k: v for k, v in commune.items() if v is not None})

    extras: dict[str, dict[str, Any]] = {}
    for mode in areas:
        extra = dict(shared)
        if all(frame is not None for frame in routes.values()):
            cut = {
                t: frame.loc[frame["mode"].eq(mode) & frame["primary_region"].eq(name)]
                .drop(columns="mode")
                .reset_index(drop=True)
                for t, frame in routes.items()
                if frame is not None
            }
            extra["network"] = NetworkTables(**cut, extras={})
        extras[mode] = extra
    return SliceInputs(full_areas, areas, extras, meta.get("built_at"))


def attach_production_extras(inputs: SliceInputs, processed: Path, raw: Path) -> str:
    """Add scheme screens and carbon factors through the production loaders.

    Returns a one-line note on whether the scheme screens loaded.
    """
    from aequitas.france.pipeline import _attach_environment_sources
    from aequitas.france.schemes import load_france_scheme_data

    try:
        scheme_data = load_france_scheme_data(processed, areas_by_mode=inputs.full_areas)
        note = "scheme screens loaded"
    except ValueError as exc:
        # A stale schemes.parquet stops a production build. The slice still runs so the
        # depth shape can be checked; the scheme sections carry their not-built reasons.
        logger.warning("Scheme screens not loaded: {}", str(exc).splitlines()[0])
        scheme_data = {}
        note = f"scheme screens not loaded: {str(exc).splitlines()[0]}"
    for extra in inputs.extras.values():
        extra.update(scheme_data)
    _attach_environment_sources(raw, inputs.areas, inputs.extras)
    return note


def compute_rows(inputs: SliceInputs, region: str) -> dict[str, list[dict[str, Any]]]:
    """Run production precompute per mode; keep the region's rows and the slice 'all' rows."""
    from aequitas.france.sections import precompute_france

    keep = {region, "all"}
    rows_by_mode = {}
    for mode, areas in inputs.areas.items():
        started = perf_counter()
        rows = precompute_france(areas, {**inputs.extras[mode], "mode": mode})
        rows_by_mode[mode] = [row for row in rows if row["region"] in keep]
        logger.info("{} rows for {} in {:.1f} s", mode, region, perf_counter() - started)
    return rows_by_mode


def scratch_path(region: str, out: Path | None = None) -> Path:
    path = (out or SCRATCH / f"fr_depth_{region}.duckdb").resolve()
    if path == WAREHOUSE.resolve():
        raise ValueError("refusing to write the installed France warehouse")
    return path


def write_scratch(
    path: Path, rows_by_mode: dict[str, list[dict[str, Any]]], meta: dict[str, str]
) -> Path:
    """Write section_results and a metadata table to a fresh scratch DuckDB."""
    from aequitas.france.warehouse import _write_rows

    if path.resolve() == WAREHOUSE.resolve():
        raise ValueError("refusing to write the installed France warehouse")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)
    with duckdb.connect(str(tmp)) as conn:
        conn.execute(
            """
            CREATE TABLE section_results (
                region VARCHAR, urban_rural VARCHAR, section_id VARCHAR, mode VARCHAR,
                stats JSON, chart_data JSON, narrative VARCHAR,
                PRIMARY KEY (region, urban_rural, section_id, mode)
            )
            """
        )
        _write_rows(conn, rows_by_mode)
        conn.execute("CREATE TABLE metadata (key VARCHAR PRIMARY KEY, value VARCHAR)")
        if meta:
            conn.executemany("INSERT INTO metadata VALUES (?, ?)", list(meta.items()))
        conn.execute("CHECKPOINT")
    tmp.replace(path)
    return path


def region_contract(region: str, contract: Contract | None = None) -> Contract:
    """The France contract narrowed to 'all' plus one region."""
    contract = contract or load_contract()
    france = contract.countries["france"].model_copy(update={"regions": (region,)})
    return Contract(
        countries={**contract.countries, "france": france}, sections=contract.sections
    )


def summarise(report: dict[str, Any], *, verbose: bool = False, limit: int = 3) -> list[str]:
    lines = []
    for row in report["sections"]:
        line = f"{row['status']:<13} {row['section_id']}"
        if row["reasoned_nulls"]:
            line += f"  ({row['reasoned_nulls']} reasoned nulls)"
        lines.append(line)
        shown = row["problems"] if verbose else row["problems"][:limit]
        lines += [f"    - {p}" for p in shown]
        if len(row["problems"]) > len(shown):
            lines.append(f"    ... {len(row['problems']) - len(shown)} more")
    s = report["summary"]
    lines.append(
        f"france slice: {s[PASS]} PASS / {s[REASONED_NULL]} REASONED-NULL / {s[FAIL]} FAIL "
        f"({report['reasoned_nulls']} reasoned nulls)"
    )
    return lines


def exit_code(report: dict[str, Any]) -> int:
    return 1 if report["summary"][FAIL] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--region", required=True, choices=sorted(REGION_NAME_BY_SLUG))
    parser.add_argument("--warehouse", type=Path, default=WAREHOUSE)
    parser.add_argument("--processed", type=Path, default=ROOT / "data" / "processed")
    parser.add_argument("--raw", type=Path, default=ROOT / "data" / "raw")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--verbose", action="store_true", help="print every problem")
    args = parser.parse_args(argv)

    started = perf_counter()
    out = scratch_path(args.region, args.out)
    inputs = load_slice_inputs(args.warehouse, args.region)
    scheme_note = attach_production_extras(inputs, args.processed, args.raw)
    rows_by_mode = compute_rows(inputs, args.region)
    name = REGION_NAME_BY_SLUG[args.region]
    write_scratch(
        out,
        rows_by_mode,
        {
            "country": "france",
            "slice_region": args.region,
            "slice_note": SLICE_NOTE.format(name=name),
            "source_warehouse": str(args.warehouse),
            "source_built_at": inputs.built_at or "",
            "n_iris": str(len(next(iter(inputs.areas.values())))),
            "scheme_screens": scheme_note,
        },
    )
    with duckdb.connect(str(out), read_only=True) as conn:
        report = check_depth(conn, "france", region_contract(args.region))
    for line in summarise(report, verbose=args.verbose):
        print(line)
    print(f"scratch {out} | {scheme_note} | wall {perf_counter() - started:.1f} s")
    return exit_code(report)


if __name__ == "__main__":
    sys.exit(main())
