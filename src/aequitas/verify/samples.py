"""Generate deterministic hand-audit templates and read signed calculations."""

import re
from datetime import date
from pathlib import Path
from statistics import median

import duckdb
import yaml
from pydantic import BaseModel, Field

from aequitas.verify.compare import Check, close, number
from aequitas.verify.registry import METRICS

INPUTS = (
    "area_id",
    "country_region",
    "population",
    "deprivation",
    "deprivation_rank",
    "decile",
    "stop_count",
    "nearest_stop_m",
    "covered",
    "weekday",
    "evening",
    "evening_served",
    "quality",
)
SAMPLE_TOLERANCES = {
    "population_within_400m": 0.01,
    "weekday_trips": 0,
    "evening_trips": 0,
    "weekday_trips_per_person": 1e-8,
    "stops_per_1000": 1e-8,
    "area_score": 0.05,
    "regional_score": 0.05,
}
FENCE = re.compile(r"^\x60\x60\x60yaml\s*\n(.*?)^\x60\x60\x60\s*$", re.MULTILINE | re.DOTALL)


class Sample(BaseModel, extra="forbid"):
    country: str
    area_id: str
    selected_for: str
    inputs: dict[str, object]
    reviewed_by: str | None = None
    reviewed_on: date | None = None
    arithmetic: dict[str, str] = Field(default_factory=dict)
    expected: dict[str, object] = Field(default_factory=dict)


def _rows(db: duckdb.DuckDBPyConnection) -> list[dict]:
    rows = db.execute("""
        SELECT area_id, region, population, deprivation, deprivation_rank, decile, stop_count,
               nearest_stop_m, covered, weekday, evening, evening_served, quality
        FROM warehouse_areas ORDER BY area_id
    """).fetchall()
    return [dict(zip(INPUTS, row, strict=True)) for row in rows]


def _sample_values(db: duckdb.DuckDBPyConnection, inputs: dict) -> dict:
    result = db.execute(
        """
        SELECT CASE WHEN ? THEN ? WHEN NOT ? THEN 0 END,
               ?::DOUBLE / nullif(?, 0), 1000 * ?::DOUBLE / nullif(?, 0),
               (SELECT 100 * sum(w * v) / nullif(sum(w), 0)
                FROM (VALUES (0.40, ?::DOUBLE), (0.25, ?::DOUBLE), (0.20, ?::DOUBLE))
                terms(w, v) WHERE v IS NOT NULL)
    """,
        [
            inputs["covered"],
            inputs["population"],
            inputs["covered"],
            inputs["weekday"],
            inputs["population"],
            inputs["stop_count"],
            inputs["population"],
            inputs["covered"],
            inputs["evening_served"],
            inputs["quality"],
        ],
    ).fetchone()
    return dict(
        zip(
            SAMPLE_TOLERANCES,
            (
                result[0],
                inputs["weekday"],
                inputs["evening"],
                *result[1:],
                inputs.get("regional_score"),
            ),
            strict=True,
        )
    )


def _local_score(row: dict) -> float | None:
    terms = [(0.40, row["covered"]), (0.25, row["evening_served"]), (0.20, row["quality"])]
    present = [(weight, value) for weight, value in terms if value is not None]
    return (
        (
            100
            * sum(weight * value for weight, value in present)
            / sum(weight for weight, _ in present)
        )
        if present
        else None
    )


def _attach_regional_terms(
    db: duckdb.DuckDBPyConnection,
    rows: list[dict],
) -> None:
    from aequitas.api.services.score import _REGION_NAMES, score_for_filter

    region_codes = {name: code for code, name in _REGION_NAMES.items() if code.startswith("E120")}
    regional = {name: score_for_filter(db, code, mode="bus") for name, code in region_codes.items()}
    for row in rows:
        score = regional.get(row["country_region"])
        if score:
            row["regional_score"] = score.to_dict()["score"]
            row["regional_score_terms"] = {part.id: part.value for part in score.components}


def _selected(db: duckdb.DuckDBPyConnection, country: str) -> list[tuple[str, dict]]:
    rows = _rows(db)
    scores = {row["area_id"]: _local_score(row) for row in rows}
    score_basis = "area composite with available local terms"
    if not any(score is not None for score in scores.values()):
        # Legacy England only stores score inputs at regional/national grain.
        _attach_regional_terms(db, rows)
        scores = {row["area_id"]: row.get("regional_score") for row in rows}
        score_basis = "published regional score, area chosen as representative"
    scored = [row for row in rows if scores[row["area_id"]] is not None]
    ranked = [
        row
        for row in rows
        if row["deprivation"] is not None and row["decile"] is not None and 1 <= row["decile"] <= 10
    ]
    lower_is_more = country in {"ireland", "netherlands"}
    if len(scored) < 3 or len(ranked) < 2:
        raise ValueError("insufficient warehouse observations for the five sample selectors")
    midpoint = median(scores[r["area_id"]] for r in scored)

    def deprivation(row: dict) -> float:
        if row["deprivation_rank"] is not None:
            return row["deprivation_rank"]
        return row["deprivation"] * (1 if lower_is_more else -1)

    selectors = (
        (f"minimum score ({score_basis})", scored, lambda r: scores[r["area_id"]]),
        (f"maximum score ({score_basis})", scored, lambda r: -scores[r["area_id"]]),
        (f"median score ({score_basis})", scored, lambda r: abs(scores[r["area_id"]] - midpoint)),
        ("most deprived", ranked, deprivation),
        ("least deprived", ranked, lambda r: -deprivation(r)),
    )
    seen: set[str] = set()
    selected = []
    for label, candidates, order in selectors:
        row = min(
            (r for r in candidates if r["area_id"] not in seen),
            key=lambda r: (order(r), r["area_id"]),
        )
        seen.add(row["area_id"])
        selected.append((label, {**row, "selection_score": scores[row["area_id"]]}))
    return selected


def generate(db: duckdb.DuckDBPyConnection, root: Path, country: str) -> list[Path]:
    destination = root / "docs/verify/samples" / country
    destination.mkdir(parents=True, exist_ok=True)
    paths = []
    for label, inputs in _selected(db, country):
        area = inputs["area_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", area):
            raise ValueError(f"invalid area ID for filename: {area!r}")
        path = destination / f"{area}.md"
        if not path.exists():
            sample = Sample(country=country, area_id=area, selected_for=label, inputs=inputs)
            body = yaml.safe_dump(sample.model_dump(), sort_keys=False, allow_unicode=True)
            path.write_text(
                f"# {area}\n\n"
                f"Selected for {label}. Inputs are from the current warehouse.\n\n"
                "Fill in the reviewer and YYYY-MM-DD date. For every recorded value, "
                "write the arithmetic or source tally under the same metric key. "
                "Use a YAML null only for an explicitly reviewed unavailable value.\n\n"
                "- Population within 400 m is population when covered and zero when uncovered. "
                "Use nearest-stop distance to check coverage where available.\n"
                "- Divide weekday trips by population for trips per person. "
                "Multiply stop count by 1,000 and divide by population for stops per 1,000.\n"
                "- Check weekday and evening trip tallies with the area's source timetable.\n"
                "- For area score, multiply coverage, evening service and weekday quality "
                "by 0.40, 0.25 and 0.20. Divide by the weights of observed terms and multiply "
                "by 100. England's legacy samples have only regional score terms.\n"
                "- Where regional terms are present, multiply the deprivation-service term "
                "by 0.15 and use the three other design weights above. The deprivation term "
                "already represents 1 minus absolute r. Record this as `regional_score`.\n"
                "- To record a national calculation, use `national.<registry metric>` "
                "with its separate inputs and arithmetic.\n\n"
                f"```yaml\n{body}```\n",
                encoding="utf-8",
            )
        paths.append(path)
    return paths


def load(path: Path) -> Sample:
    blocks = FENCE.findall(path.read_text(encoding="utf-8"))
    if len(blocks) != 1:
        raise ValueError("sample must contain one YAML block")
    sample = Sample.model_validate(yaml.safe_load(blocks[0]))
    if sample.area_id != path.stem:
        raise ValueError("sample area ID must match its filename")
    return sample


def check_samples(
    db: duckdb.DuckDBPyConnection,
    root: Path,
    country: str,
) -> list[Check]:
    folder = root / "docs/verify/samples" / country
    paths = sorted(folder.glob("*.md"))
    if len(paths) != 5:
        return [
            Check("c", "hand_samples", "FAIL", detail=f"expected 5 samples, found {len(paths)}")
        ]
    inputs = _rows(db)
    if country == "england":
        _attach_regional_terms(db, inputs)
    rows = {row["area_id"]: row for row in inputs}
    checks: list[Check] = []
    for path in paths:
        area = path.stem
        try:
            sample = load(path)
            if sample.country != country or area not in rows:
                raise ValueError("sample country or area does not match the warehouse")
            current = rows[area]
            changed = [
                key
                for key in current
                if key not in sample.inputs or sample.inputs[key] != current[key]
            ]
            if changed:
                raise ValueError(f"recorded inputs differ from warehouse: {', '.join(changed)}")
            if not (
                sample.expected or sample.reviewed_by or sample.reviewed_on or sample.arithmetic
            ):
                checks.append(
                    Check("c", area, "TODO", detail="awaiting hand arithmetic and reviewer")
                )
                continue
            if not sample.reviewed_by or not sample.reviewed_by.strip() or not sample.reviewed_on:
                raise ValueError("record who reviewed the arithmetic and when")
            if not sample.expected or sample.expected.keys() != sample.arithmetic.keys():
                raise ValueError("every expected value needs corresponding arithmetic")
            actual = _sample_values(db, current)
            recorded = []
            for key, value in sample.expected.items():
                if not sample.arithmetic[key].strip():
                    raise ValueError(f"missing arithmetic for {key}")
                if key.startswith("national."):
                    metric = METRICS[key.removeprefix("national.")]
                    if metric.grain != "national":
                        raise ValueError(f"{key} needs an area observation")
                    observed = db.execute(metric.warehouse_query).fetchone()[0]
                    tolerance = metric.tolerance
                else:
                    observed, tolerance = actual[key], SAMPLE_TOLERANCES[key]
                observed, expected = number(observed), number(value)
                recorded.append(
                    Check(
                        "c",
                        f"{area}:{key}",
                        "PASS" if close(observed, expected, tolerance) else "FAIL",
                        observed,
                        expected,
                        tolerance,
                        f"Reviewed by {sample.reviewed_by} on {sample.reviewed_on}",
                    )
                )
            checks.extend(recorded)
        except (OSError, ValueError, KeyError, duckdb.Error, yaml.YAMLError) as exc:
            checks.append(Check("c", area, "FAIL", detail=str(exc).splitlines()[0]))
    return checks
