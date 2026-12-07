"""Read a declared query and compare values using explicit absolute tolerances."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from math import isclose, isfinite
from typing import Any, Literal

import duckdb

from aequitas.verify.registry import Metric, Number, Scope, SectionMetric, Value

type JSONValue = Number | bool | str | list[JSONValue] | dict[str, JSONValue]

VERIFIED_NULL = "PASS (verified null)"


@dataclass(frozen=True)
class Check:
    method: str
    metric: str
    status: Literal["PASS", "PASS (verified null)", "FAIL", "TODO", "UNVERIFIED"]
    actual: Number = None
    expected: Number = None
    tolerance: float = 0.0
    detail: str | None = None
    compared_areas: int | None = None
    mismatched_areas: int | None = None
    examples: list[dict[str, Any]] = field(default_factory=list)
    scope: Scope | None = None

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        if self.scope is None:
            del result["scope"]
        return result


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


@dataclass(frozen=True)
class SectionObservation:
    value: JSONValue
    reason: str | None = None
    present: bool = True
    unverified: str | None = None
    row_present: bool = True
    verified_null: tuple[str, ...] = ()
    pending_null: tuple[str, ...] = ()


_SENTENCE_END = re.compile(r"(?<=\.)\s+(?=[A-Z])")


def _reason_sentences(reason: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_END.split(reason.strip()) if part.strip()]


# Named sentence sets a verifier proved from its own inputs; payloads cite them
# as ``set:<key>`` instead of repeating hundreds of sentences per field. The key
# embeds a content hash, so a set registered for one prepared input can never
# change the meaning of payloads prepared from another.
_PROOF_SETS: dict[str, frozenset[str]] = {}
_CONTROL = ("re:", "set:")


def register_proof_set(name: str, sentences: tuple[str, ...]) -> str:
    """Register an immutable sentence set; return its ``set:`` proof entry."""
    content = frozenset(sentences)
    encoded = json.dumps(sorted(content), ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode()).hexdigest()[:16]
    key = f"{name}@{digest}"
    _PROOF_SETS.setdefault(key, content)
    return f"set:{key}"


class _Matcher:
    """Whole literal reasons, single-sentence literals, ``re:`` and ``set:`` entries.

    A multi-sentence literal matches only as a whole published reason: its
    fragments never prove anything alone.
    """

    def __init__(self, entries: tuple[str, ...]) -> None:
        self.whole: set[str] = set()
        self.sentences: set[str] = set()
        self.patterns: list[re.Pattern[str]] = []
        for entry in entries:
            if entry.startswith("re:"):
                self.patterns.append(re.compile(entry[3:]))
            elif entry.startswith("set:"):
                if entry[4:] not in _PROOF_SETS:
                    raise ValueError(f"unregistered null proof set {entry[4:]!r}")
                self.sentences |= _PROOF_SETS[entry[4:]]
            else:
                text = entry.strip()
                self.whole.add(text)
                if len(_reason_sentences(text)) == 1:
                    self.sentences.add(text)

    def sentence(self, text: str) -> bool:
        if text.startswith(_CONTROL):
            return False
        return text in self.sentences or any(p.fullmatch(text) for p in self.patterns)


def null_reason_status(
    reason: str | None, proven: tuple[str, ...], pending: tuple[str, ...] = (),
) -> tuple[str, list[str]]:
    """Classify a published null reason against independently proven absences.

    ``proven`` when the whole reason equals a proven literal, or every sentence
    of it names an absence the verifier proved; ``pending`` when the rest name
    inputs it has not yet recomputed; otherwise ``unmatched`` with the
    offending sentences. Proof control entries are never published reasons.
    """
    text = (reason or "").strip()
    if not text or text.startswith(_CONTROL):
        return "unmatched", [text] if text else []
    is_proven, is_pending = _Matcher(proven), _Matcher(pending)
    if text in is_proven.whole:
        return "proven", []
    if text in is_pending.whole:
        return "pending", [text]
    parts = _reason_sentences(text)
    unmatched = [
        part for part in parts if not is_proven.sentence(part) and not is_pending.sentence(part)
    ]
    if unmatched:
        return "unmatched", unmatched
    waiting = [part for part in parts if not is_proven.sentence(part)]
    return ("pending", waiting) if waiting else ("proven", [])


class ChartDataMetric(SectionMetric):
    """Read the published JSON path from chart_data; `second` still returns one JSON object."""


def _finite_json_float(token: str) -> float:
    value = float(token)
    if not isfinite(value):
        raise ValueError(f"non-finite section value: {token}")
    return value


def query_section(
    db: duckdb.DuckDBPyConnection,
    sql: str,
    metric: SectionMetric,
    parameters: list[str] | None = None,
) -> SectionObservation:
    """Extract a field, its unavailability reason and any independent null proof."""
    field = re.search(r'(?:\."[^"]+"|\.[^.\[\]"]+)$', metric.json_path)
    prefix = metric.json_path[: field.start()] if field else None
    reason_path = f"{prefix}.unavailable{field[0]}" if field else None
    unverified_path = f"{prefix}.unverified{field[0]}" if field else None
    proof_path = f"{prefix}.verified_null{field[0]}" if field else None
    pending_path = f"{prefix}.pending_null{field[0]}" if field else None
    rows = db.execute(
        f"""SELECT payload IS NOT NULL, json_extract(payload, ?), json_extract(payload, ?),
                   json_extract(payload, ?), json_extract(payload, ?), json_extract(payload, ?)
            FROM ({sql.strip().removesuffix(";")}) AS scoped(payload)""",
        [
            metric.json_path, reason_path, unverified_path, proof_path, pending_path,
            *(parameters or []),
        ],
    ).fetchmany(2)
    if len(rows) > 1:
        raise ValueError("section query returned more than one row for the scope")
    if not rows or not rows[0][0]:
        return SectionObservation(None, present=False, row_present=False)
    if rows[0][1] is None:  # SQL NULL means missing. JSON null is the string "null".
        return SectionObservation(None, present=False, row_present=True)
    _, raw_value, raw_reason, raw_unverified, raw_proof, raw_pending = rows[0]
    if not isinstance(raw_value, str):
        raise ValueError("section JSON path must select a single value")
    value = json.loads(raw_value, parse_float=_finite_json_float, parse_constant=_finite_json_float)
    reason = json.loads(raw_reason) if raw_reason is not None else None
    unverified = json.loads(raw_unverified) if raw_unverified is not None else None
    proof = json.loads(raw_proof) if raw_proof is not None else []
    pending = json.loads(raw_pending) if raw_pending is not None else []
    for name, entries in (("verified_null", proof), ("pending_null", pending)):
        if not isinstance(entries, list) or any(
            not isinstance(r, str) or not r.strip() for r in entries
        ):
            raise ValueError(f"{name}[field] must list the applicable dependency reasons")
    if pending and not proof:
        raise ValueError("pending_null[field] requires a verified_null proof")
    return SectionObservation(
        value,
        reason if isinstance(reason, str) else None,
        unverified=unverified if isinstance(unverified, str) and unverified.strip() else None,
        verified_null=tuple(proof),
        pending_null=tuple(pending),
    )


def _matches_json(actual: JSONValue, expected: JSONValue, tolerance: float) -> bool:
    if type(actual) in (int, float) and type(expected) in (int, float):
        return close(actual, expected, tolerance)
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _matches_json(lhs, rhs, tolerance) for lhs, rhs in zip(actual, expected, strict=True)
        )
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _matches_json(actual[key], expected[key], tolerance) for key in actual
        )
    return type(actual) is type(expected) and actual == expected


def _has_null(value: JSONValue) -> bool:
    if value is None:
        return True
    if isinstance(value, list):
        return any(_has_null(item) for item in value)
    if isinstance(value, dict):
        return any(_has_null(item) for item in value.values())
    return False


def _members(values: JSONValue) -> set[tuple[bool, str | int | float]]:
    if not isinstance(values, list):
        raise ValueError("set comparison requires an array of non-null scalar IDs")
    members = set()
    for value in values:
        if not isinstance(value, (str, int, float)):
            raise ValueError("set comparison requires an array of non-null scalar IDs")
        members.add((isinstance(value, bool), value))
    return members


def _is_matrix(values: JSONValue) -> bool:
    return (
        isinstance(values, list)
        and all(
            isinstance(row, list) and all(type(cell) in (int, float, type(None)) for cell in row)
            for row in values
        )
        and len({len(row) for row in values}) <= 1
    )


def _scores(value: JSONValue) -> dict[str, float]:
    if not isinstance(value, (list, dict)):
        raise ValueError("rank comparison requires named feature scores")
    if isinstance(value, list):
        if not all(isinstance(row, dict) for row in value):
            raise ValueError("rank comparison requires named feature scores")
        items = [(row.get("name"), row.get("importance")) for row in value]
    else:
        items = list(value.items())
    scores = {}
    for name, score in items:
        if not isinstance(name, str) or not name or name in scores:
            raise ValueError("rank comparison requires unique feature names")
        if not isinstance(score, (float, int)) or isinstance(score, bool):
            raise ValueError("rank comparison requires numeric feature scores")
        scores[name] = score
    return scores


def _spearman(actual: JSONValue, expected: JSONValue) -> float:
    from scipy.stats import spearmanr

    lhs, rhs = _scores(actual), _scores(expected)
    if len(lhs) < 2 or lhs.keys() != rhs.keys():
        raise ValueError("rank comparison requires the same two or more feature names")
    if len(set(lhs.values())) < 2 or len(set(rhs.values())) < 2:
        raise ValueError("rank correlation is undefined for constant feature scores")
    return float(spearmanr(list(lhs.values()), [rhs[name] for name in lhs]).statistic)


def _validate_value_shape(kind: str, value: JSONValue) -> None:
    if kind == "number" and (type(value) not in (int, float) or not isfinite(value)):
        raise ValueError("numeric comparison requires finite numeric values")
    if kind == "list" and not isinstance(value, list):
        raise ValueError("list comparison requires ordered arrays")
    if kind == "matrix" and not _is_matrix(value):
        raise ValueError("matrix comparison requires rectangular numeric arrays")
    if kind == "map" and not isinstance(value, dict):
        raise ValueError("map comparison requires JSON objects")
    if kind == "scalar" and isinstance(value, (dict, list)):
        raise ValueError("scalar comparison requires scalar values")
    if kind == "set":
        _members(value)
    if kind == "rank":
        _scores(value)


def compare_section(
    method: str,
    metric: SectionMetric,
    actual: SectionObservation,
    expected: SectionObservation,
    *,
    scope: Scope | None = None,
) -> Check:
    lhs, rhs = actual.value, expected.value
    examples = []
    detail = None
    actual_number = lhs if type(lhs) in (float, int) else None
    expected_number = rhs if type(rhs) in (float, int) else None
    try:
        if not actual.row_present or not expected.row_present:
            missing = [
                name
                for name, item in (("warehouse", actual), ("reference", expected))
                if not item.row_present
            ]
            raise ValueError(f"missing section row on {' and '.join(missing)}")
        if not actual.present and not expected.present and metric.optional:
            return Check(
                method,
                metric.key,
                "PASS",
                tolerance=metric.tolerance,
                detail="Optional field omitted on both sides where undefined",
                scope=scope,
            )
        if not actual.present or not expected.present:
            missing = [
                name
                for name, item in (("warehouse", actual), ("reference", expected))
                if not item.present
            ]
            raise ValueError(f"missing section field on {' and '.join(missing)}")
        if expected.verified_null:
            examples.append({
                "actual": lhs, "expected": rhs,
                "actual_reason": actual.reason, "expected_reason": expected.reason,
            })
            if rhs is not None or expected.unverified or not (expected.reason or "").strip():
                raise ValueError("invalid independent null proof")
            if lhs is not None:
                raise ValueError(
                    f"Warehouse publishes a value despite missing input: {expected.reason}"
                )
            status, sentences = null_reason_status(
                actual.reason, expected.verified_null, expected.pending_null,
            )
            if status == "unmatched":
                raise ValueError(
                    f"Warehouse reason does not match missing input: {expected.reason}"
                    + (f" Unproven: {' | '.join(sentences)}" if sentences else "")
                )
            if status == "pending":
                return Check(
                    method, metric.key, "UNVERIFIED", tolerance=metric.tolerance,
                    detail="Reason names inputs not yet recomputed independently: "
                    + " | ".join(sentences),
                    examples=examples, scope=scope,
                )
            return Check(
                method, metric.key, VERIFIED_NULL, tolerance=metric.tolerance,
                detail=expected.reason, examples=examples, scope=scope,
            )
        actual_explained = bool((actual.reason or "").strip())
        expected_explained = bool((expected.reason or "").strip())
        if (lhs is None and not actual_explained) or (rhs is None and not expected_explained):
            examples.append({"actual_reason": actual.reason, "expected_reason": expected.reason})
            raise ValueError(
                "Null agreement requires explicit nulls with unavailable[field] on both sides"
            )
        if (_has_null(lhs) and not actual_explained) or (
            _has_null(rhs) and not expected_explained
        ):
            examples.append({"actual_reason": actual.reason, "expected_reason": expected.reason})
            raise ValueError("Null entries require unavailable[field] on both sides")
        if expected.unverified:
            if lhs is not None:
                _validate_value_shape(metric.compare, lhs)
            return Check(
                method,
                metric.key,
                "UNVERIFIED",
                actual_number,
                None,
                metric.tolerance,
                detail=expected.unverified,
                scope=scope,
            )
        if lhs is None or rhs is None:
            matches = lhs is rhs and actual_explained and expected_explained
            examples.append({"actual_reason": actual.reason, "expected_reason": expected.reason})
            detail = (
                "Both values are explicitly unavailable"
                if matches
                else "Null agreement requires explicit nulls with unavailable[field] on both sides"
            )
        elif metric.compare == "rank":
            actual_number, expected_number = _spearman(lhs, rhs), metric.tolerance
            matches = actual_number >= expected_number or isclose(
                actual_number, expected_number, rel_tol=0, abs_tol=1e-15
            )
            detail = "Spearman correlation versus minimum threshold"
        elif metric.compare == "set":
            matches = _members(lhs) == _members(rhs)
        else:
            _validate_value_shape(metric.compare, lhs)
            _validate_value_shape(metric.compare, rhs)
            matches = _matches_json(lhs, rhs, metric.tolerance)
            # A null list row or matrix cell is explained by the field reason (H6).
            if matches and _has_null(lhs) and not (actual_explained and expected_explained):
                matches = False
                detail = "Null entries require unavailable[field] on both sides"
                examples.append(
                    {"actual_reason": actual.reason, "expected_reason": expected.reason}
                )
    except ValueError as exc:
        matches, detail = False, str(exc)
    if not matches and detail is None:
        detail = f"{metric.compare} values differ"
        if actual_number is None or expected_number is None:
            examples.append({"actual": lhs, "expected": rhs})
    return Check(
        method,
        metric.key,
        "PASS" if matches else "FAIL",
        actual_number,
        expected_number,
        metric.tolerance,
        detail=detail,
        examples=examples,
        scope=scope,
    )
