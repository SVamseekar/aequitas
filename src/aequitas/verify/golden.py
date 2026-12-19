"""Versioned regression baselines for national scalars and area-keyed series."""

import json
from pathlib import Path

import duckdb

from aequitas.verify.compare import Check, compare, number, query
from aequitas.verify.registry import METRICS, Value

VERSION = 1


def snapshot(db: duckdb.DuckDBPyConnection, country: str, built_at: str | None) -> dict:
    return {
        "schema_version": VERSION,
        "country": country,
        "warehouse_built_at": built_at,
        "metrics": {
            key: {
                "tolerance": metric.tolerance,
                "value": query(db, metric.warehouse_query, keyed=metric.grain == "area"),
            }
            for key, metric in METRICS.items()
        },
    }


def _values(raw: object) -> Value:
    if isinstance(raw, dict):
        return {k: number(v) for k, v in raw.items()}
    return number(raw)


def check_golden(
    db: duckdb.DuckDBPyConnection,
    root: Path,
    country: str,
) -> list[Check]:
    path = root / "tests/golden" / f"{country}.json"
    try:
        golden = json.loads(path.read_text(encoding="utf-8"))
        if golden["schema_version"] != VERSION or golden["country"] != country:
            raise ValueError("golden version or country mismatch")
        entries = golden["metrics"]
        if entries.keys() != METRICS.keys():
            raise ValueError("golden metrics differ from the registry")
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        return [Check("d", "golden_snapshot", "FAIL", detail=str(exc).splitlines()[0])]
    checks = []
    for key, metric in METRICS.items():
        try:
            entry = entries[key]
            if number(entry["tolerance"]) != metric.tolerance:
                raise ValueError("golden tolerance differs from the registry")
            actual = query(db, metric.warehouse_query, keyed=metric.grain == "area")
            checks.append(compare("d", key, metric, actual, _values(entry["value"])))
        except (duckdb.Error, ValueError, KeyError, TypeError) as exc:
            checks.append(
                Check("d", key, "FAIL", tolerance=metric.tolerance, detail=str(exc).splitlines()[0])
            )
    return checks
