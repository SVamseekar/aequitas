"""England depth contract check (docs/plan/specs/depth-contract.md).

Reads `section_results` only and checks shape, never values: every contract section x
scope has a row, every contract stats field is present (a value, or null with a
field-level reason), chart_data has the contract keys or an empty_reason, and the
narrative exists without another country's terms.

Known limits (a shape check cannot see them; methods A-D and the hand audit must):
- A 0 with no reason passes. 0 is caught as a stand-in for null only when the field also
  carries a reason. A bare `{"bcr": 0}` written because the scheme cost is missing looks
  like a real zero here.
- Any non-empty value passes; whether it is right is not checked.

A REASONED-NULL section signs off only with a user ruling in
docs/verify/rulings/<country>-depth.yaml (format: docs/verify/rulings/README.md).
"""

import json
import math
import re
from datetime import date
from functools import cached_property
from itertools import product
from pathlib import Path
from typing import Any, Literal

import duckdb
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from aequitas.intelligence.section_registry import SECTION_REGISTRY

CONTRACT_PATH = Path(__file__).with_name("depth_contract.yaml")
PASS, REASONED_NULL, FAIL = "PASS", "REASONED-NULL", "FAIL"
STATUSES = (PASS, REASONED_NULL, FAIL)
ScopeKey = tuple[str, str, str]  # (mode, region, urban_rural)


class Chart(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    type: str
    keys: tuple[str, ...] = Field(min_length=1)


class Scopes(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    regions: Literal["country"] | tuple[str, ...]
    area_types: tuple[str, ...] = Field(min_length=1)
    modes: tuple[str, ...] = Field(min_length=1)


class Shape(BaseModel):
    """The stats fields and chart one scope must carry."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    stats: tuple[str, ...] = Field(min_length=1)
    chart: Chart


class RegionOverride(BaseModel):
    """England's single-region shape, where it differs from the region == "all" shape.

    Unset parts inherit from the section. It must set at least one part.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    stats: tuple[str, ...] | None = Field(default=None, min_length=1)
    chart: Chart | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> "RegionOverride":
        if self.stats is None and self.chart is None:
            raise ValueError("region override sets neither stats nor chart")
        return self


class SectionContract(BaseModel):
    """`stats` and `chart` are the region == "all" shape; `region` overrides every other region."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    stats: tuple[str, ...] = Field(min_length=1)
    chart: Chart
    scopes: Scopes
    region: RegionOverride | None = None

    def shape(self, region: str) -> Shape:
        override = self.region if region != "all" else None
        return Shape(
            stats=override.stats if override and override.stats else self.stats,
            chart=override.chart if override and override.chart else self.chart,
        )


class CountryContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    regions: tuple[str, ...] = Field(min_length=1)
    terms: tuple[str, ...] = Field(min_length=1)


class Contract(BaseModel):
    """The parsed contract. Top-level YAML anchors (x-*, scope_grid) are ignored."""

    model_config = ConfigDict(extra="ignore", frozen=True)
    countries: dict[str, CountryContract]
    sections: dict[str, SectionContract]

    def scopes_for(self, section_id: str, country: str) -> list[ScopeKey]:
        scopes = self.sections[section_id].scopes
        regions = (
            ("all", *self.countries[country].regions)
            if scopes.regions == "country"
            else scopes.regions
        )
        return list(product(scopes.modes, regions, scopes.area_types))

    @cached_property
    def _foreign(self) -> dict[str, re.Pattern[str] | None]:
        patterns: dict[str, re.Pattern[str] | None] = {}
        for country, entry in self.countries.items():
            own = {term.casefold() for term in entry.terms}
            foreign = {
                other: [_term(t) for t in other_entry.terms if t.casefold() not in own]
                for other, other_entry in self.countries.items()
                if other != country
            }
            parts = [f"(?P<{other}>{'|'.join(terms)})" for other, terms in foreign.items() if terms]
            patterns[country] = re.compile("|".join(parts), re.IGNORECASE) if parts else None
        return patterns

    def foreign_term(self, country: str, text: str) -> tuple[str, str] | None:
        """Return (other country, matched text) for the first foreign term in text."""
        pattern = self._foreign.get(country)
        found = pattern.search(text) if pattern else None
        if found is None:
            return None
        other = next(name for name, value in found.groupdict().items() if value is not None)
        return other, found.group(0)


def _term(term: str) -> str:
    """Match a term as a word (an optional plural "s" allowed); symbols match anywhere."""
    body = re.escape(term)
    lead = r"(?<!\w)" if re.match(r"\w", term) else ""
    tail = r"s?(?!\w)" if re.search(r"\w$", term) else ""
    return f"{lead}{body}{tail}"


def read_contract_yaml(path: Path = CONTRACT_PATH) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    if not isinstance(raw, dict):
        raise ValueError(f"depth contract {path} is not a mapping")
    return raw


def load_contract(path: Path = CONTRACT_PATH, *, validate_registry: bool = True) -> Contract:
    contract = Contract.model_validate(read_contract_yaml(path))
    if validate_registry:
        missing = set(SECTION_REGISTRY) - set(contract.sections)
        extra = set(contract.sections) - set(SECTION_REGISTRY)
        if missing or extra:
            raise ValueError(
                f"depth contract sections differ from SECTION_REGISTRY: "
                f"missing {sorted(missing)}, extra {sorted(extra)}"
            )
        for sid, entry in contract.sections.items():
            if entry.chart.type != SECTION_REGISTRY[sid].chart_type:
                raise ValueError(
                    f"{sid}: contract chart {entry.chart.type!r} is not registry "
                    f"{SECTION_REGISTRY[sid].chart_type!r}"
                )
    for sid, entry in contract.sections.items():
        if entry.scopes.regions == "country":
            continue
        if not entry.scopes.regions:
            raise ValueError(f"{sid}: scopes.regions is empty")
    return contract


# --- reading section_results ---------------------------------------------------

Row = tuple[Any, Any, str | None]  # (stats, chart_data, narrative)


def _parse(value: object) -> object:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _rows(db: duckdb.DuckDBPyConnection) -> dict[tuple[str, str, str, str], list[Row]]:
    """Every row per section x scope; more than one is a duplicate the caller fails."""
    columns = {
        name
        for (name,) in db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'section_results' "
            "AND table_catalog = current_database() AND table_schema = current_schema()"
        ).fetchall()
    }
    if not columns:
        raise ValueError("missing table section_results")
    # A table without a mode column holds bus rows only.
    mode = "mode" if "mode" in columns else "'bus'"
    chart = "chart_data" if "chart_data" in columns else "NULL"
    narrative = "narrative" if "narrative" in columns else "NULL"
    found: dict[tuple[str, str, str, str], list[Row]] = {}
    for sid, m, region, area, stats, chart_data, text in db.execute(
        f"SELECT section_id, {mode}, region, urban_rural, stats::VARCHAR, "
        f"{chart}::VARCHAR, {narrative} FROM section_results"
    ).fetchall():
        found.setdefault((sid, m, region, area), []).append(
            (_parse(stats), _parse(chart_data), text)
        )
    return found


# --- rules 2-4 -------------------------------------------------------------------


def _blank(value: object) -> bool:
    return not isinstance(value, str) or not value.strip()


def _empty(value: object) -> bool:
    """An empty list, object or string, or NaN, holds no value: it counts as a null."""
    if isinstance(value, list | dict):
        return not value
    if isinstance(value, str):
        return not value.strip()
    return isinstance(value, float) and math.isnan(value)


def _reason(block: dict[str, Any], leaf: str) -> str | None:
    unavailable = block.get("unavailable")
    candidates = [
        unavailable.get(leaf) if isinstance(unavailable, dict) else None,
        block.get(f"{leaf}_reason"),
    ]
    return next((c for c in candidates if not _blank(c)), None)


def _field(stats: dict[str, Any], path: str) -> tuple[str, str | None]:
    """Classify one contract field: ("value"|"reasoned"|"problem", detail).

    For "reasoned" the detail is the path of the null, which may be a parent block.
    """
    block: Any = stats
    parts = path.split(".")
    for depth, leaf in enumerate(parts):
        if not isinstance(block, dict):
            return "problem", f"{path} has no object at {'.'.join(parts[:depth])}"
        if leaf not in block:
            return "problem", f"{path} missing"
        value = block[leaf]
        here = ".".join(parts[: depth + 1])
        top = stats.get("unavailable")
        reason = _reason(block, leaf) or (
            top.get(here) if isinstance(top, dict) and not _blank(top.get(here)) else None
        )
        leaf_or_reasoned = depth == len(parts) - 1 or reason is not None
        if value is None or (_empty(value) and leaf_or_reasoned):
            if reason is None:
                kind = "null" if value is None else "empty"
                return "problem", f"{here} is {kind} without a field-level reason"
            return "reasoned", here
        is_number = isinstance(value, int | float) and not isinstance(value, bool)
        if reason is not None and is_number and value == 0:
            return "problem", f"{here} is 0 standing in for null"
        block = value
    return "value", None


CHART_NULL = "chart_data"  # the null path for chart_data carrying an empty_reason


def _check_row(
    contract: Contract, country: str, entry: Shape, row: Row
) -> tuple[list[str], set[str]]:
    """Problems, and the reasoned-null paths in this row (a null parent block counts once)."""
    stats, chart, narrative = row
    problems: list[str] = []
    reasoned: set[str] = set()
    if not isinstance(stats, dict):
        problems.append("stats missing")
    elif stats.get("omit") or "omit_reason" in stats:
        problems.append("omit row")
    else:
        for path in entry.stats:
            kind, detail = _field(stats, path)
            if kind == "reasoned" and detail:
                reasoned.add(detail)
            elif kind == "problem" and detail:
                problems.append(detail)

    if not isinstance(chart, dict):
        problems.append("chart_data missing")
    else:
        if "type" in chart and chart["type"] != entry.chart.type:
            problems.append(f"chart type {chart['type']!r} is not {entry.chart.type!r}")
        absent = [key for key in entry.chart.keys if key not in chart]
        if absent:
            if _blank(chart.get("empty_reason")):
                problems.append(f"chart_data missing keys {absent} without empty_reason")
            else:
                reasoned.add(CHART_NULL)

    if _blank(narrative):
        problems.append("narrative missing")
    else:
        hit = contract.foreign_term(country, str(narrative))
        if hit:
            problems.append(f"narrative uses {hit[0]} term {hit[1]!r}")
    return problems, reasoned


# --- rule 5 ----------------------------------------------------------------------


def _report(country: str, sections: list[dict[str, Any]]) -> dict[str, Any]:
    summary = {status: 0 for status in STATUSES}
    for row in sections:
        summary[row["status"]] += 1
    return {
        "country": country,
        "contract": CONTRACT_PATH.name,
        "summary": summary,
        "reasoned_nulls": sum(row["reasoned_nulls"] for row in sections),
        "sections": sections,
    }


def failed_report(country: str, contract: Contract, message: str) -> dict[str, Any]:
    return _report(
        country,
        [
            {
                "section_id": sid,
                "status": FAIL,
                "reasoned_nulls": 0,
                "null_fields": [],
                "problems": [message],
            }
            for sid in contract.sections
        ],
    )


def check_depth(
    db: duckdb.DuckDBPyConnection, country: str, contract: Contract | None = None
) -> dict[str, Any]:
    """One report row per section: PASS, FAIL or REASONED-NULL, plus a reasoned-null count."""
    contract = contract or load_contract()
    if country not in contract.countries:
        raise ValueError(f"depth contract has no country {country!r}")
    try:
        rows = _rows(db)
    except (duckdb.Error, ValueError) as exc:
        return failed_report(country, contract, str(exc).splitlines()[0])

    sections = []
    for sid, entry in contract.sections.items():
        problems: list[str] = []
        nulls = 0
        null_fields: set[str] = set()
        for mode, region, area in contract.scopes_for(sid, country):
            label = f"{mode}/{region}/{area}"
            found_rows = rows.get((sid, mode, region, area), [])
            if not found_rows:
                problems.append(f"{label}: missing row")
                continue
            if len(found_rows) > 1:
                problems.append(f"{label}: {len(found_rows)} duplicate rows")
                continue
            found, paths = _check_row(contract, country, entry.shape(region), found_rows[0])
            problems += [f"{label}: {p}" for p in found]
            nulls += len(paths)
            null_fields |= paths
        status = FAIL if problems else REASONED_NULL if nulls else PASS
        sections.append(
            {
                "section_id": sid,
                "status": status,
                "reasoned_nulls": nulls,
                "null_fields": sorted(null_fields),
                "problems": problems,
            }
        )
    return _report(country, sections)


# --- user rulings on reasoned nulls (rule 5) ------------------------------------

RULINGS_DIR = Path("docs/verify/rulings")
ACCEPTED = "accepted"
# Exit code for "no FAIL, but a REASONED-NULL section awaits a ruling". Not 2: click uses 2
# for usage errors, and a broken command must not read as a ruling gap.
EXIT_AWAITING_RULING = 3


class Ruling(BaseModel):
    """One section's ruling. Blank text parses here and is reported as awaiting."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    search_trail: str
    reasoned_nulls: int
    null_fields: tuple[str, ...]
    ruling: str
    ruled_on: date


class Rulings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    country: str
    rulings: dict[str, Ruling] = Field(default_factory=dict)


def rulings_path(root: Path, country: str) -> Path:
    return root / RULINGS_DIR / f"{country}-depth.yaml"


def load_rulings(root: Path, country: str, contract: Contract | None = None) -> Rulings:
    """No file means no rulings. A malformed file, or a ruling for a section ID the contract
    does not have, raises ValueError naming the file."""
    path = rulings_path(root, country)
    if not path.exists():
        return Rulings(country=country)
    try:
        with path.open(encoding="utf-8") as handle:
            rulings = Rulings.model_validate(yaml.safe_load(handle))
    except (yaml.YAMLError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if rulings.country != country:
        raise ValueError(f"{path}: country is {rulings.country!r}, not {country!r}")
    if contract is not None:
        unknown = sorted(set(rulings.rulings) - set(contract.sections))
        if unknown:
            raise ValueError(f"{path}: unknown section IDs {unknown}")
    return rulings


def _trail_in_repo(trail: str, root: Path) -> bool:
    if not trail or Path(trail).is_absolute():
        return False
    repo = root.resolve()
    path = (repo / trail).resolve()
    return path.is_relative_to(repo) and path.is_file()


def _ruling_gap(row: dict[str, Any], ruling: Ruling | None, root: Path) -> str | None:
    """Why a REASONED-NULL section is not yet signed off, or None if it is."""
    if ruling is None:
        return "no ruling"
    if not _trail_in_repo(ruling.search_trail.strip(), root):
        return f"search trail {ruling.search_trail!r} is not a file under the repo"
    if not ruling.ruling.strip():
        return "ruling is blank"
    if ruling.reasoned_nulls != row["reasoned_nulls"]:
        return (
            f"ruled on {ruling.reasoned_nulls} reasoned nulls, report has {row['reasoned_nulls']}"
        )
    ruled, found = set(ruling.null_fields), set(row["null_fields"])
    if ruled != found:
        return (
            f"null fields differ: not ruled {sorted(found - ruled)}, "
            f"no longer null {sorted(ruled - found)}"
        )
    return None


def apply_rulings(report: dict[str, Any], rulings: Rulings, root: Path) -> None:
    """Mark each REASONED-NULL section accepted or awaiting; list the awaiting ones."""
    awaiting = []
    for row in report["sections"]:
        if row["status"] != REASONED_NULL:
            continue
        gap = _ruling_gap(row, rulings.rulings.get(row["section_id"]), root)
        row["ruling"] = ACCEPTED if gap is None else f"awaiting ruling: {gap}"
        if gap is not None:
            awaiting.append(row["section_id"])
    report["awaiting_ruling"] = awaiting
