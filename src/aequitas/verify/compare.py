"""Read a declared query and compare values using explicit absolute tolerances."""

from dataclasses import asdict, dataclass, field
from decimal import Decimal
from math import isfinite
from typing import Any, Literal

import duckdb

from aequitas.verify.registry import Metric, Number, Value


@dataclass(frozen=True)
class Check:
    method: str
    metric: str
    status: Literal["PASS", "FAIL", "TODO"]
    actual: Number = None
    expected: Number = None
    tolerance: float = 0.0
    detail: str | None = None
    compared_areas: int | None = None
    mismatched_areas: int | None = None
    examples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def number(value: object) -> Number:
    if value is None or type(value) is int:
        return value
    if isinstance(value, (float, Decimal)) and isfinite(value):
        return float(value)
    raise ValueError(f"expected a finite number or null, got {value!r}")


def query(db: duckdb.DuckDBPyConnection, sql: str, *, keyed: bool = False) -> Value:
    rows = db.execute(sql).fetchall()
    if not keyed:
        if len(rows) != 1 or len(rows[0]) != 1:
            raise ValueError("national query must return exactly one row with one value")
        return number(rows[0][0])
    amounts: dict[str, Number] = {}
    for key, value in rows:
        if not isinstance(key, str) or not key or key in amounts:
            raise ValueError(f"missing or duplicate area ID: {key!r}")
        amounts[key] = number(value)
    if not amounts:
        raise ValueError("area metric has no observations")
    return amounts


def close(actual: Number, expected: Number, tolerance: float) -> bool:
    if actual is None or expected is None:
        return actual is expected
    return abs(actual - expected) <= tolerance


def _summary(values: dict[str, Number], metric: Metric) -> Number:
    usable = [value for value in values.values() if value is not None]
    if not usable:
        return None
    return sum(usable) if metric.summary == "sum" else sum(usable) / len(usable)


def compare(method: str, key: str, metric: Metric, actual: Value, expected: Value) -> Check:
    if isinstance(actual, dict) and isinstance(expected, dict):
        ids = actual.keys() | expected.keys()
        differences = [
            area
            for area in sorted(ids)
            if area not in actual
            or area not in expected
            or not close(actual[area], expected[area], metric.tolerance)
        ]
        examples = [
            {
                "area_id": area,
                "actual": actual.get(area),
                "expected": expected.get(area),
                "actual_present": area in actual,
                "expected_present": area in expected,
            }
            for area in differences[:5]
        ]
        return Check(
            method,
            key,
            "FAIL" if differences else "PASS",
            _summary(actual, metric),
            _summary(expected, metric),
            metric.tolerance,
            compared_areas=len(ids),
            mismatched_areas=len(differences),
            examples=examples,
        )
    if isinstance(actual, dict) or isinstance(expected, dict):
        raise ValueError("warehouse and reference queries returned different grains")
    return Check(
        method,
        key,
        "PASS" if close(actual, expected, metric.tolerance) else "FAIL",
        actual,
        expected,
        metric.tolerance,
    )


def observation(db: duckdb.DuckDBPyConnection, metric: Metric) -> Number:
    """Return the report summary for an unmatched warehouse observation."""
    value = query(db, metric.warehouse_query, keyed=metric.grain == "area")
    return _summary(value, metric) if isinstance(value, dict) else value
