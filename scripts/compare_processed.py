"""Compare every Parquet table and JSON sidecar in two processing output directories."""

import argparse
import json
from pathlib import Path

import duckdb
import pyarrow.parquet as pq


def compare(before: Path, after: Path) -> None:
    def inventory(root: Path) -> set[Path]:
        return {p.relative_to(root) for p in root.rglob("*") if p.is_file()}

    files = inventory(before)
    differences = files ^ inventory(after)
    if differences or not any(p.suffix == ".parquet" for p in files):
        raise ValueError(f"Missing tables or unmatched files: {sorted(differences)}")
    with duckdb.connect() as db:
        for name in sorted(files):
            left, right = before / name, after / name
            if name.suffix == ".parquet":
                if not pq.read_schema(left).equals(pq.read_schema(right), check_metadata=True):
                    raise ValueError(f"{name}: schema or provenance differs")
                db.read_parquet(str(left)).create_view("original", replace=True)
                db.read_parquet(str(right)).create_view("updated", replace=True)
                counts = db.execute("""
                    SELECT (SELECT count(*) FROM original), (SELECT count(*) FROM updated),
                           (SELECT count(*) FROM (FROM original EXCEPT ALL FROM updated)),
                           (SELECT count(*) FROM (FROM updated EXCEPT ALL FROM original))
                """).fetchone()
                old, new, removed, added = counts
                if removed or added:
                    raise ValueError(f"{name}: {old}/{new} rows, {removed} removed, {added} added")
                print(f"{name}: {old}/{new} rows identical")
            elif name.suffix == ".json":
                if json.loads(left.read_bytes()) != json.loads(right.read_bytes()):
                    raise ValueError(f"{name}: JSON differs")
                print(f"{name}: identical")
            elif left.read_bytes() != right.read_bytes():
                raise ValueError(f"{name}: contents differ")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    compare(args.before, args.after)
