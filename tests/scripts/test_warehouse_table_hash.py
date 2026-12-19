"""The manifest compares physical table contents and canonical section JSON."""

import json
from pathlib import Path
from subprocess import run
from sys import executable

import duckdb

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "warehouse_table_hash.py"


def _fixture(path: Path, *, reverse: bool) -> None:
    rows = [(1, None), (1, None), (2, 'a,"b'), (1, "null")]
    stats = '{"z": [2, 1], "a": {"q": 1, "b": 2}}'
    if reverse:
        rows.reverse()
        stats = '{"a":{"b":2,"q":1},"z":[2,1]}'
    with duckdb.connect(str(path)) as db:
        db.execute('CREATE SCHEMA "local schema"')
        db.execute('CREATE TABLE "local schema"."raw table" (id INT, text VARCHAR)')
        db.executemany('INSERT INTO "local schema"."raw table" VALUES (?, ?)', rows)
        db.execute("CREATE TABLE section_results (id INT, stats JSON, chart_data JSON)")
        db.execute("INSERT INTO section_results VALUES (1, ?, NULL)", [stats])
        db.execute("CREATE TABLE metadata (key VARCHAR, value VARCHAR)")
        db.execute("INSERT INTO metadata VALUES ('built_at', ?), ('mode', 'bus')", [str(reverse)])
        db.execute("CREATE TABLE json_values AS SELECT NULL::JSON AS item")
        db.execute("CREATE VIEW ignored_view AS SELECT * FROM metadata")


def _hashes(path: Path) -> dict:
    output = run([executable, str(SCRIPT), str(path)], check=True, capture_output=True)
    return json.loads(output.stdout)


def test_table_hash_ignores_row_and_json_key_order_but_detects_changes(tmp_path: Path) -> None:
    left, right = tmp_path / "left.duckdb", tmp_path / "right.duckdb"
    _fixture(left, reverse=False)
    _fixture(right, reverse=True)
    expected = _hashes(left)
    assert expected == _hashes(right)
    assert set(expected["main"]) == {"json_values", "metadata", "section_results"}
    assert expected["local schema"]["raw table"]["row_count"] == 4
    with duckdb.connect(str(right)) as db:
        db.execute('INSERT INTO "local schema"."raw table" VALUES (1, NULL)')
        db.execute("""UPDATE section_results SET stats = '{"a":{"b":2,"q":1},"z":[1,2]}'""")
        db.execute(
            "ALTER TABLE metadata ALTER COLUMN value SET DATA TYPE JSON USING to_json(value)"
        )
        db.execute("UPDATE json_values SET item = 'null'::JSON")
    changed = _hashes(right)
    assert (
        expected["local schema"]["raw table"]["sha256"]
        != (changed["local schema"]["raw table"]["sha256"])
    )
    for table in ("section_results", "metadata", "json_values"):
        assert expected["main"][table]["sha256"] != changed["main"][table]["sha256"]


def test_every_json_column_ignores_key_order(tmp_path: Path) -> None:
    paths = []
    for name, doc in (
        ("left", '{"b": 1, "a": {"y": 2, "x": 3}}'),
        ("right", '{"a":{"x":3,"y":2},"b":1}'),
    ):
        path = tmp_path / f"{name}.duckdb"
        with duckdb.connect(str(path)) as db:
            db.execute("CREATE TABLE docs (id INT, doc JSON)")
            db.execute("INSERT INTO docs VALUES (1, ?), (2, NULL), (3, 'null')", [doc])
        paths.append(path)
    assert _hashes(paths[0]) == _hashes(paths[1])
    with duckdb.connect(str(paths[1])) as db:
        db.execute("UPDATE docs SET doc = NULL WHERE id = 3")
    assert _hashes(paths[0]) != _hashes(paths[1])


def _float_fixture(path: Path, value: float, stats: str) -> None:
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE fit (id INT, label VARCHAR, r2 DOUBLE)")
        db.execute("INSERT INTO fit VALUES (1, 'bus', ?), (2, 'all', 0.5)", [value])
        db.execute("CREATE TABLE section_results (id INT, stats JSON)")
        db.execute("INSERT INTO section_results VALUES (1, ?)", [stats])


def _compare(*args: object) -> tuple[int, dict | None]:
    output = run([executable, str(SCRIPT), *map(str, args)], capture_output=True)
    return output.returncode, json.loads(output.stdout) if output.returncode < 2 else None


def test_compare_is_exact_by_default_and_tolerance_is_opt_in(tmp_path: Path) -> None:
    base, near, far = (tmp_path / f"{name}.duckdb" for name in ("base", "near", "far"))
    _float_fixture(base, 0.3, '{"shap": [0.3, 1], "n": 4}')
    _float_fixture(near, 0.1 + 0.2, json.dumps({"n": 4, "shap": [0.1 + 0.2, 1]}))
    _float_fixture(far, 0.3 + 1e-9, '{"shap": [0.3, 1], "n": 4}')

    assert _compare(base, base)[0] == 0
    code, report = _compare(base, near)
    assert code == 1
    assert set(report["differences"]) == {"main.fit", "main.section_results"}
    assert _compare(base, near, "--tolerance", "1e-12") == (
        0,
        {"equal": True, "tolerance": 1e-12, "differences": {}},
    )
    code, report = _compare(base, far, "--tolerance", "1e-12")
    assert code == 1 and list(report["differences"]) == ["main.fit"]

    # Tolerance never hides a non-numeric change.
    with duckdb.connect(str(near)) as db:
        db.execute("UPDATE fit SET label = 'tram' WHERE id = 2")
    code, report = _compare(base, near, "--tolerance", "1e-12")
    assert code == 1 and list(report["differences"]) == ["main.fit"]

    # A tolerance needs a second warehouse to compare against.
    assert _compare(base, "--tolerance", "1e-12")[0] == 2


def _pairs_fixture(path: Path, rows: list[tuple]) -> None:
    with duckdb.connect(str(path)) as db:
        # The float column sorts before the integer key in each row's JSON.
        db.execute("CREATE TABLE keyed (a DOUBLE, z INT)")
        db.executemany("INSERT INTO keyed VALUES (?, ?)", [row[:2] for row in rows])
        db.execute("CREATE TABLE floats (a DOUBLE, b DOUBLE)")
        db.executemany("INSERT INTO floats VALUES (?, ?)", [row[2:] for row in rows])


def test_tolerant_compare_matches_near_equal_rows_that_sort_in_swapped_order(
    tmp_path: Path,
) -> None:
    low, high = 0.3, 0.1 + 0.2
    left, right, changed = (tmp_path / f"{name}.duckdb" for name in ("left", "right", "changed"))
    # Each left row has a near-equal right row, but sorting by value pairs them crosswise.
    _pairs_fixture(left, [(low, 2, low, 5.0), (high, 1, high, 3.0)])
    _pairs_fixture(right, [(high, 2, high, 5.0), (low, 1, low, 3.0)])
    _pairs_fixture(changed, [(high, 2, high, 5.0), (low, 3, low, 3.5)])

    assert _compare(left, right)[0] == 1
    assert _compare(left, right, "--tolerance", "1e-12") == (
        0,
        {"equal": True, "tolerance": 1e-12, "differences": {}},
    )
    code, report = _compare(left, changed, "--tolerance", "1e-12")
    assert code == 1 and set(report["differences"]) == {"main.keyed", "main.floats"}


def test_large_tolerance_group_matches_swapped_rows_one_to_one(tmp_path: Path) -> None:
    left, right, changed = (tmp_path / f"{name}.duckdb" for name in ("left", "right", "changed"))
    low, high = 0.3, 0.1 + 0.2
    # Initially sorted pairs leave one row unmatched. The correct match needs
    # to move the already-paired 1.5e-12 row from 0.8e-12 to 2e-12.
    for path, swapped in (
        (left, [(low, 0.0), (high, 1.5e-12)]),
        (right, [(high, 0.8e-12), (low, 2e-12)]),
        (changed, [(high, 2e-12), (low, 2e-12)]),
    ):
        with duckdb.connect(str(path)) as db:
            db.execute("CREATE TABLE floats AS SELECT i::DOUBLE AS a, 0.0::DOUBLE AS b FROM range(1, 5001) t(i)")
            db.executemany("INSERT INTO floats VALUES (?, ?)", swapped)
    assert _compare(left, right, "--tolerance", "1e-12")[0] == 0
    code, report = _compare(left, changed, "--tolerance", "1e-12")
    assert code == 1 and list(report["differences"]) == ["main.floats"]
