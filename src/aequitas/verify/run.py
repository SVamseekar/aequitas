"""Run verification methods and assemble a report without writing to data/."""

from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from aequitas.validation.report import count_statuses
from aequitas.verify import second, warehouse
from aequitas.verify.compare import (
    VERIFIED_NULL,
    Check,
    compare,
    compare_section,
    observation,
    query,
    query_section,
)
from aequitas.verify.golden import check_golden
from aequitas.verify.official_checks import check_official
from aequitas.verify.registry import FRANCE_SCOPES, METRICS, SectionMetric, section_metrics
from aequitas.verify.samples import check_samples


def _section_results(
    actual: duckdb.DuckDBPyConnection,
    reference: duckdb.DuckDBPyConnection,
    metrics: tuple[SectionMetric, ...],
    blocked: dict[str, str],
) -> list[Check]:
    checks = []
    for scope in FRANCE_SCOPES:
        applicable = [metric for metric in metrics if scope in metric.scopes]
        if not applicable:
            continue
        reference.execute("SET VARIABLE verify_mode = ?", [scope.mode])
        reference.execute("SET VARIABLE verify_region = ?", [scope.region])
        reference.execute("SET VARIABLE verify_urban_rural = ?", [scope.urban_rural])
        for metric in applicable:
            try:
                if metric.key in blocked:
                    raise ValueError(blocked[metric.key])
                lhs = warehouse.section_observation(actual, metric, scope)
                rhs = query_section(reference, metric.second, metric)
                checks.append(compare_section("a", metric, lhs, rhs, scope=scope))
            except (duckdb.Error, ValueError) as exc:
                checks.append(
                    Check(
                        "a",
                        metric.key,
                        "FAIL",
                        tolerance=metric.tolerance,
                        detail=str(exc).splitlines()[0],
                        scope=scope,
                    )
                )
    return checks


def _second_results(
    actual: duckdb.DuckDBPyConnection,
    country: str,
    root: Path,
) -> tuple[list[Check], dict]:
    checks = []
    metrics = section_metrics(country)
    with (
        TemporaryDirectory(prefix="aequitas-verify-spill-") as scratch,
        closing(duckdb.connect(config=warehouse.connection_config(scratch))) as reference,
    ):
        try:
            evidence = second.prepare(reference, country, root)
        except (duckdb.Error, ValueError, OSError) as exc:
            message = str(exc).splitlines()[0]
            return (
                [
                    Check("a", key, "FAIL", tolerance=m.tolerance, detail=message)
                    for key, m in METRICS.items()
                ],
                {"error": message},
            )
        for key, metric in METRICS.items():
            try:
                blocked = evidence.blocked.get(key)
                if blocked:
                    # Preserve available observations even when there is no
                    # independent evidence for comparison.
                    value = observation(actual, metric)
                    checks.append(
                        Check(
                            "a",
                            key,
                            "FAIL",
                            actual=value,
                            tolerance=metric.tolerance,
                            detail=blocked,
                        )
                    )
                    continue
                keyed = metric.grain == "area"
                lhs = query(actual, metric.warehouse_query, keyed=keyed)
                rhs = query(reference, metric.second_query, keyed=keyed)
                checks.append(compare("a", key, metric, lhs, rhs))
            except (duckdb.Error, ValueError) as exc:
                checks.append(
                    Check(
                        "a",
                        key,
                        "FAIL",
                        tolerance=metric.tolerance,
                        detail=str(exc).splitlines()[0],
                    )
                )
        if metrics:
            checks.extend(_section_results(actual, reference, metrics, evidence.blocked))
    return checks, asdict(evidence)


def built_at(db: duckdb.DuckDBPyConnection) -> str | None:
    try:
        found = db.execute("SELECT value FROM metadata WHERE key = 'built_at'").fetchone()
    except duckdb.CatalogException:
        return None
    return found[0] if found else None


def verify(country: str, root: Path, method: str) -> dict:
    methods = list("abcd") if method == "all" else [method]
    if any(m not in "abcd" or len(m) != 1 for m in methods):
        raise ValueError(f"unknown verification method {method!r}")
    path = warehouse.warehouse_path(root, country)
    checks: list[Check] = []
    evidence: dict = {"warehouse": str(path.relative_to(root)), "warehouse_built_at": None}
    try:
        with warehouse.open_warehouse(root, country) as actual:
            warehouse.prepare(actual, country)
            evidence["warehouse_built_at"] = built_at(actual)
            for token in methods:
                try:
                    if token == "a":
                        rows, evidence["second_implementation"] = _second_results(
                            actual, country, root
                        )
                    elif token == "b":
                        rows, evidence["official_sources"] = check_official(actual, country)
                    elif token == "c":
                        rows = check_samples(actual, root, country)
                    else:
                        rows = check_golden(actual, root, country)
                    checks.extend(rows)
                except (duckdb.Error, OSError, ValueError) as exc:
                    checks.append(Check(token, "method", "FAIL", detail=str(exc).splitlines()[0]))
    except (duckdb.Error, OSError, ValueError) as exc:
        checks.extend(
            Check(m, "warehouse", "FAIL", detail=str(exc).splitlines()[0]) for m in methods
        )
    rows = [c.to_dict() for c in checks]
    report = {
        "schema_version": 1,
        "country": country,
        "scope": {
            "region": "all",
            "urban_rural": "all",
            "network": "tfi_all" if country == "ireland" else "bus",
        },
        "generated_at": datetime.now(UTC).isoformat(),
        "methods": methods,
        "summary": {
            m: count_statuses(
                [r for r in rows if r["method"] == m],
                ("PASS", VERIFIED_NULL, "FAIL", "TODO", "UNVERIFIED"),
            )
            for m in methods
        },
        "checks": rows,
        "evidence": evidence,
    }
    if country == "france":
        report["scopes"] = [asdict(scope) for scope in FRANCE_SCOPES]
    return report
