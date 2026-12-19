"""Print a read-only, row-order-independent SHA-256 manifest for a DuckDB warehouse,
or compare two warehouses.

Usage:
    uv run python scripts/warehouse_table_hash.py path/to/warehouse.duckdb
    uv run python scripts/warehouse_table_hash.py left.duckdb right.duckdb [--tolerance 1e-12]

The generated build timestamp in metadata is excluded. Object keys in every JSON
column (and in section_results.stats/chart_data) are canonicalized recursively.
Array order, duplicate rows and float values are significant. Compare manifests
from the same DuckDB version.

With two warehouses the script prints {"equal", "tolerance", "differences"} and
exits 0 when they match, 1 when they differ. The default comparison is exact.
``--tolerance REL`` is opt-in: a table whose hash differs is then compared row by
row, and two numbers match when |a - b| <= REL * max(|a|, |b|, 1). Rows are first
grouped on their exact (non-float, non-JSON) columns, then paired one-to-one within
each group, so near-equal rows cannot swap partners. Integers, strings, nulls,
keys and row counts must still match exactly.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

import duckdb

_ALIAS = "__warehouse_hash_row"


def _identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _rows(cursor: duckdb.DuckDBPyConnection) -> Iterator[tuple]:
    while batch := cursor.fetchmany(8192):
        yield from batch


def _columns(db: duckdb.DuckDBPyConnection, schema: str, table: str) -> list[tuple]:
    return db.execute(
        """
        SELECT column_name, data_type, is_nullable, column_default
        FROM duckdb_columns()
        WHERE database_name = current_database() AND schema_name = ? AND table_name = ?
        ORDER BY column_index
        """,
        [schema, table],
    ).fetchall()


def _source(schema: str, table: str, columns: list[tuple]) -> tuple[str, str, set[str]]:
    """SELECT source, row alias and JSON-text columns for one table."""
    names = {name.casefold() for name, *_ in columns}
    alias = _ALIAS
    while alias in names:
        alias += "_"
    qualified = f"{_identifier(schema)}.{_identifier(table)}"
    source = qualified
    if table == "metadata" and any(col[:2] == ("key", "VARCHAR") for col in columns):
        source = f"""(SELECT * FROM {qualified} WHERE "key" IS DISTINCT FROM 'built_at')"""
    sections = {
        name
        for name, *_ in columns
        if table == "section_results" and name.casefold() in {"stats", "chart_data"}
    }
    json_columns = {name for name, data_type, *_ in columns if data_type == "JSON"} | sections
    if json_columns:
        # Keep a SQL NULL distinct from the JSON document "null".
        cast = ", ".join(
            f"CAST({column} AS VARCHAR) AS {column}"
            for column in map(_identifier, sorted(json_columns))
        )
        source = f"(SELECT * REPLACE ({cast}) FROM {source})"
    return source, alias, json_columns


def _table_hash(
    db: duckdb.DuckDBPyConnection, schema: str, table: str, columns: list[tuple]
) -> dict[str, int | str]:
    source, alias, json_columns = _source(schema, table, columns)
    if json_columns:
        cursor = db.execute(f"SELECT to_json({alias}) FROM {source} AS {alias}")
        hashes = []
        for (encoded,) in _rows(cursor):
            row = json.loads(encoded)
            for name in json_columns:
                if row[name] is not None:
                    row[name] = _canonical(json.loads(row[name])).decode()
            hashes.append(sha256(_canonical(row)).digest())
        digests = iter(sorted(hashes))
    else:
        cursor = db.execute(f"SELECT sha256(to_json({alias})) FROM {source} AS {alias} ORDER BY 1")
        digests = (bytes.fromhex(value) for (value,) in _rows(cursor))

    digest = sha256(sha256(_canonical(columns)).digest())
    count = 0
    for row_digest in digests:
        digest.update(row_digest)
        count += 1
    return {"row_count": count, "sha256": digest.hexdigest()}


def _tables(db: duckdb.DuckDBPyConnection) -> list[tuple[str, str]]:
    return db.execute(
        """
        SELECT schema_name, table_name
        FROM duckdb_tables()
        WHERE database_name = current_database() AND NOT internal AND NOT temporary
        ORDER BY schema_name, table_name
        """
    ).fetchall()


def warehouse_table_hashes(path: Path) -> dict[str, dict[str, dict[str, int | str]]]:
    manifest: dict[str, dict[str, dict[str, int | str]]] = {}
    with duckdb.connect(str(path), read_only=True, config={"threads": 2}) as db:
        for schema, table in _tables(db):
            columns = _columns(db, schema, table)
            manifest.setdefault(schema, {})[table] = _table_hash(db, schema, table, columns)
    return manifest


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _skeleton(value: object) -> object:
    """The value with every number blanked, so near-equal rows sort next to each other."""
    if _is_number(value):
        return "#"
    if isinstance(value, dict):
        return {key: _skeleton(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_skeleton(item) for item in value]
    return value


def _numbers(value: object) -> Iterator[tuple[int, float]]:
    if _is_number(value):
        number = float(value)
        yield (1, 0.0) if math.isnan(number) else (0, number)
    elif isinstance(value, dict):
        for key in sorted(value):
            yield from _numbers(value[key])
    elif isinstance(value, list):
        for item in value:
            yield from _numbers(item)


def _order(row: dict) -> tuple[bytes, tuple[tuple[int, float], ...]]:
    return _canonical(_skeleton(row)), tuple(_numbers(row))


def _close(left: object, right: object, tolerance: float) -> bool:
    if _is_number(left) and _is_number(right):
        if isinstance(left, int) and isinstance(right, int):
            return left == right
        a, b = float(left), float(right)
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        if not (math.isfinite(a) and math.isfinite(b)):
            return a == b
        return abs(a - b) <= tolerance * max(abs(a), abs(b), 1.0)
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _close(left[key], right[key], tolerance) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _close(a, b, tolerance) for a, b in zip(left, right, strict=True)
        )
    return type(left) is type(right) and left == right


# Column types whose values may differ within the tolerance. Values in every
# other column (integers, strings, booleans, dates) are matched exactly.
_INEXACT_TYPES = ("DOUBLE", "FLOAT", "REAL", "DECIMAL", "NUMERIC")


def _decoded_rows(db: duckdb.DuckDBPyConnection, schema: str, table: str) -> dict[bytes, list]:
    """Rows grouped by their exact columns, with float and JSON values blanked in the key."""
    columns = _columns(db, schema, table)
    source, alias, json_columns = _source(schema, table, columns)
    inexact = set(json_columns) | {
        name
        for name, data_type, *_ in columns
        if any(kind in data_type.upper() for kind in _INEXACT_TYPES)
    }
    groups: dict[bytes, list] = {}
    for (encoded,) in _rows(db.execute(f"SELECT to_json({alias}) FROM {source} AS {alias}")):
        row = json.loads(encoded)
        for name in json_columns:
            if row[name] is not None:
                # Wrap the document so a JSON "null" stays distinct from SQL NULL.
                row[name] = {"json": json.loads(row[name])}
        key = _canonical(
            {name: _skeleton(value) if name in inexact else value for name, value in row.items()}
        )
        groups.setdefault(key, []).append(row)
    return groups


def _paired(left: list, right: list, tolerance: float) -> str | None:
    """None when every left row pairs one-to-one with a right row within tolerance."""
    left, right = sorted(left, key=_order), sorted(right, key=_order)
    pairs = [i if _close(a, b, tolerance) else -1 for i, (a, b) in enumerate(zip(left, right, strict=True))]
    if -1 not in pairs:
        return None

    # A matching row must be close on its first numeric value too. Sort that
    # coordinate separately so large groups of distinct values have small windows.
    # The full row comparison still decides which edges are valid.
    first_left = [next(_numbers(row), None) for row in left]
    first_right = [next(_numbers(row), None) for row in right]
    ordered = sorted((key, j) for j, key in enumerate(first_right) if key is not None)
    keys = [key for key, _ in ordered]
    without_numbers = [j for j, key in enumerate(first_right) if key is None]

    def window(i: int) -> Iterator[int]:
        key = first_left[i]
        if key is None:
            yield from without_numbers
            return
        tag, value = key
        low = high = key
        if tolerance < 1 and not tag and math.isfinite(value):
            # If |a-b| <= t * max(|a|, |b|, 1), then |a-b| is also at most
            # t * max(|a|, 1) / (1-t). Round the window outward.
            delta = tolerance * max(abs(value), 1.0) / (1 - tolerance)
            low = (0, math.nextafter(value - delta, -math.inf))
            high = (0, math.nextafter(value + delta, math.inf))
        elif tolerance >= 1 and not tag and math.isfinite(value):
            low, high = (0, -math.inf), (0, math.inf)
        for index in range(bisect_left(keys, low), bisect_right(keys, high)):
            yield ordered[index][1]

    owner = pairs.copy()

    def augment(start: int) -> bool:
        # Follow an alternating path to a free right row and reassign its
        # partners. Iteration keeps large ambiguous groups off the call stack.
        queue = deque([start])
        previous: dict[int, int] = {}
        while queue:
            i = queue.popleft()
            for j in window(i):
                if j in previous or not _close(left[i], right[j], tolerance):
                    continue
                previous[j] = i
                if owner[j] >= 0:
                    queue.append(owner[j])
                    continue
                while j >= 0:
                    i = previous[j]
                    owner[j], pairs[i], j = i, j, pairs[i]
                return True
        return False

    unpaired = sum(1 for i, partner in enumerate(pairs) if partner < 0 and not augment(i))
    return f"{unpaired} rows differ beyond tolerance" if unpaired else None


def _tolerant_difference(
    left: Path, right: Path, schema: str, table: str, tolerance: float
) -> str | None:
    with (
        duckdb.connect(str(left), read_only=True, config={"threads": 2}) as left_db,
        duckdb.connect(str(right), read_only=True, config={"threads": 2}) as right_db,
    ):
        if _columns(left_db, schema, table) != _columns(right_db, schema, table):
            return "columns differ"
        left_groups = _decoded_rows(left_db, schema, table)
        right_groups = _decoded_rows(right_db, schema, table)
    n_left = sum(map(len, left_groups.values()))
    n_right = sum(map(len, right_groups.values()))
    if n_left != n_right:
        return f"row count differs: {n_left} vs {n_right}"
    unmatched = sum(
        abs(len(left_groups.get(key, [])) - len(right_groups.get(key, [])))
        for key in left_groups.keys() | right_groups.keys()
    )
    if unmatched:
        return f"{unmatched} rows differ in exact (non-float) columns"
    for key in sorted(left_groups):
        if reason := _paired(left_groups[key], right_groups[key], tolerance):
            return reason
    return None


def compare_warehouses(left: Path, right: Path, tolerance: float = 0.0) -> dict[str, str]:
    """Tables that differ, keyed "schema.table". Exact unless ``tolerance`` is positive."""
    left_manifest = warehouse_table_hashes(left)
    right_manifest = warehouse_table_hashes(right)
    names = sorted(
        {(schema, table) for schema, tables in left_manifest.items() for table in tables}
        | {(schema, table) for schema, tables in right_manifest.items() for table in tables}
    )
    differences = {}
    for schema, table in names:
        name = f"{schema}.{table}"
        a = left_manifest.get(schema, {}).get(table)
        b = right_manifest.get(schema, {}).get(table)
        if a is None or b is None:
            differences[name] = "missing from " + ("left" if a is None else "right")
        elif a != b:
            if tolerance <= 0:
                differences[name] = "content differs"
            elif reason := _tolerant_difference(left, right, schema, table, tolerance):
                differences[name] = reason
    return differences


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("warehouse", type=Path)
    parser.add_argument("other", type=Path, nargs="?", help="second warehouse to compare")
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.0,
        help="relative float tolerance for a comparison (default 0: exact)",
    )
    args = parser.parse_args()
    if not args.tolerance >= 0:
        parser.error("--tolerance must be zero or positive")
    if args.other is None:
        if args.tolerance:
            parser.error("--tolerance needs a second warehouse to compare against")
        json.dump(warehouse_table_hashes(args.warehouse), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return
    differences = compare_warehouses(args.warehouse, args.other, args.tolerance)
    report = {"equal": not differences, "tolerance": args.tolerance, "differences": differences}
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    sys.exit(1 if differences else 0)


if __name__ == "__main__":
    main()
