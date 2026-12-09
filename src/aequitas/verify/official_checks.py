"""Check the warehouse against cited local extracts and published references."""

from pathlib import Path

import duckdb
import yaml
from pydantic import BaseModel, Field, HttpUrl, model_validator

from aequitas.verify.compare import Check, close, number
from aequitas.verify.france.pan_stops import METRO_BBOX, StopExpectation, classify

OFFICIAL = Path(__file__).with_name("official")


class Reference(BaseModel, extra="forbid"):
    metric: str
    source_url: HttpUrl
    publication: str
    year: int = Field(ge=1900, le=2200)
    tolerance: float = Field(ge=0, allow_inf_nan=False)
    region: str | None = None
    decile: int | None = Field(default=None, ge=0, le=10)
    status: str | None = None
    value: float | None = Field(default=None, allow_inf_nan=False)
    local_evidence: str | None = None
    reason: str | None = None
    by_resource: dict[int, StopExpectation] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_evidence(self) -> "Reference":
        if (self.metric == "decile_count") != (self.decile is not None):
            raise ValueError("decile_count requires a decile (0 for unranked)")
        if self.by_resource is not None and self.value != sum(
            c.reference_date for c in self.by_resource.values()
        ):
            raise ValueError("value must equal the sum of by_resource reference_date counts")
        if self.status == "TODO" and self.value is None and self.reason:
            return self
        if self.status is None and self.value is not None and self.local_evidence:
            return self
        raise ValueError("supply either a confirmed value and local evidence or a sourced TODO")


def references(country: str) -> list[Reference]:
    raw = yaml.safe_load((OFFICIAL / f"{country}.yaml").read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError("expected a nonempty list of official references")
    refs = [Reference.model_validate(item) for item in raw]
    keys = {(ref.metric, ref.region, ref.decile) for ref in refs}
    if len(keys) != len(refs):
        raise ValueError("duplicate official metric and filter")
    return refs


def _observations(
    db: duckdb.DuckDBPyConnection,
    country: str,
    ref: Reference,
) -> list[tuple[str, int | float | None, str | None]]:
    key = ref.metric
    if key in {"area_count", "total_population"}:
        expr = "count(*)" if key == "area_count" else "sum(population)"
        value = db.execute(
            f"""
            SELECT {expr} FROM warehouse_areas WHERE (? IS NULL OR region = ?)
        """,
            [ref.region, ref.region],
        ).fetchone()[0]
        return [(f"{key}[{ref.region}]" if ref.region else key, number(value), None)]
    if key == "decile_share":
        rows = db.execute("""
            WITH counted AS (
                SELECT decile, count(*) AS areas FROM warehouse_areas
                WHERE decile BETWEEN 1 AND 10 GROUP BY decile
            )
            SELECT 'decile_share[' || d || ']',
                   coalesce(areas, 0) / nullif(sum(areas) OVER (), 0)
            FROM range(1, 11) r(d) LEFT JOIN counted ON r.d = counted.decile ORDER BY r.d
        """).fetchall()
        return [(name, number(value), None) for name, value in rows]
    if key == "decile_count":
        value = db.execute(
            """
            SELECT count(*) FROM warehouse_areas
            WHERE CASE WHEN decile BETWEEN 1 AND 10 THEN decile ELSE 0 END = ?
            """,
            [ref.decile],
        ).fetchone()[0]
        return [(f"decile_count[{ref.decile or 'unranked'}]", number(value), None)]
    if key == "national_stop_count" and country in {"england", "ireland"}:
        table = "stops" if country == "england" else "naptan_stops"
        row = db.execute(f"SELECT count(DISTINCT stop_id) FROM {table}").fetchone()
        return [(key, number(row[0]), None)]
    if key == "national_stop_count" and country == "france":
        return [_france_stop_count(db, ref)]
    raise ValueError(f"no warehouse observation for official {key}")


def _france_stop_count(
    db: duckdb.DuckDBPyConnection, ref: Reference
) -> tuple[str, int | float | None, str | None]:
    """Bus stop IDs "<NAP resource>:<feed stop_id>" per scoped resource, same bbox as expected."""
    if not ref.by_resource:
        raise ValueError("france national_stop_count needs by_resource from the PAN export")
    west, south, east, north = METRO_BBOX
    counted = dict(
        db.execute(
            """
            SELECT split_part(stop_id, ':', 1) AS resource, count(DISTINCT stop_id)
            FROM nap_stops_by_mode
            WHERE mode = 'bus' AND stop_lat BETWEEN ? AND ? AND stop_lon BETWEEN ? AND ?
              AND split_part(stop_id, ':', 1) IN (SELECT unnest(?::VARCHAR[]))
            GROUP BY 1
            """,
            [south, north, west, east, [str(r) for r in ref.by_resource]],
        ).fetchall()
    )
    found = {int(rid): int(n) for rid, n in counted.items()}
    notes = [
        note
        for rid, expected in sorted(ref.by_resource.items())
        if (note := classify(rid, expected, found.get(rid, 0))) is not None
    ]
    key = f"national_stop_count[{len(ref.by_resource)} resources]"
    return key, sum(found.values()), "; ".join(notes) or None


def check_official(
    db: duckdb.DuckDBPyConnection,
    country: str,
) -> tuple[list[Check], list[dict]]:
    checks = []
    refs = references(country)
    for ref in refs:
        citation = f"{ref.publication} ({ref.year}) — {ref.source_url}"
        if ref.status == "TODO":
            checks.append(
                Check(
                    "b",
                    ref.metric,
                    "TODO",
                    tolerance=ref.tolerance,
                    detail=f"{ref.reason} {citation}",
                )
            )
            continue
        try:
            rows = _observations(db, country, ref)
        except (duckdb.Error, ValueError) as exc:
            checks.append(
                Check(
                    "b",
                    ref.metric,
                    "FAIL",
                    expected=ref.value,
                    tolerance=ref.tolerance,
                    detail=str(exc).splitlines()[0],
                )
            )
            continue
        for key, value, note in rows:
            checks.append(
                Check(
                    "b",
                    key,
                    "PASS" if close(value, ref.value, ref.tolerance) else "FAIL",
                    value,
                    ref.value,
                    ref.tolerance,
                    f"{citation}. Per resource: {note}" if note else citation,
                )
            )
    return checks, [r.model_dump(mode="json") for r in refs]
