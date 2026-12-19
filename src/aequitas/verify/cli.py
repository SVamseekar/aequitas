"""Expose verification alongside the existing pipeline commands."""

import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import click
import duckdb

from aequitas.pipeline.cli import main
from aequitas.verify import depth, warehouse
from aequitas.verify.compare import VERIFIED_NULL
from aequitas.verify.golden import snapshot
from aequitas.verify.registry import Number
from aequitas.verify.run import built_at, verify
from aequitas.verify.samples import generate


def _json(path: Path, value: dict, root: Path, *, golden: bool = False) -> None:
    path = path.resolve()
    if path.is_relative_to((root / "data").resolve()) or ".duckdb" in path.name.lower():
        raise click.BadParameter("choose a JSON output path outside data/ and warehouse files")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as scratch:
        staged = Path(scratch.name)
        try:
            if golden:
                # Keep area series easy to diff while avoiding deeply indented records.
                json.dump(value, scratch, indent=2, sort_keys=True, allow_nan=False)
            else:
                json.dump(value, scratch, indent=2, allow_nan=False)
            scratch.write("\n")
            scratch.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def _fmt(value: Number) -> str:
    return "null" if value is None else format(value, ".10g")


def _depth(country: str, root: Path, json_path: Path | None) -> None:
    """England depth contract check; exits 1 on any FAIL or a bad rulings file, and
    depth.EXIT_AWAITING_RULING (3) on a REASONED-NULL awaiting ruling."""
    contract = depth.load_contract()
    try:
        rulings = depth.load_rulings(root, country, contract)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    try:
        with warehouse.open_warehouse(root, country) as db:
            report = depth.check_depth(db, country, contract)
    except (duckdb.Error, OSError) as exc:
        report = depth.failed_report(country, contract, str(exc).splitlines()[0])
    depth.apply_rulings(report, rulings, root)
    report["generated_at"] = datetime.now(UTC).isoformat()
    destination = root / "docs/verify/reports" / (
        f"{country}-depth-{report['generated_at'][:10]}.json"
    )
    if json_path is not None and json_path.resolve() != destination.resolve():
        _json(json_path, report, root)
    _json(destination, report, root)
    width = max(len("Section"), *(len(r["section_id"]) for r in report["sections"]))
    click.echo(f"{'Section':<{width}} {'Status':<13} {'Nulls':>5}  Detail")
    for row in report["sections"]:
        problems = row["problems"]
        detail = f"{problems[0]} (+{len(problems) - 1} more)" if len(problems) > 1 else (
            problems[0] if problems else row.get("ruling", "")
        )
        click.echo(
            f"{row['section_id']:<{width}} {row['status']:<13} {row['reasoned_nulls']:>5}  "
            f"{detail}".rstrip()
        )
    counts = report["summary"]
    click.echo(
        f"depth  {counts[depth.PASS]} PASS / {counts[depth.REASONED_NULL]} REASONED-NULL / "
        f"{counts[depth.FAIL]} FAIL; reasoned nulls {report['reasoned_nulls']}"
    )
    click.echo(f"Report  {destination.relative_to(root)}")
    if counts[depth.FAIL]:
        raise click.exceptions.Exit(1)
    if report["awaiting_ruling"]:
        click.echo(
            f"awaiting ruling  {', '.join(report['awaiting_ruling'])} "
            f"(add to {depth.rulings_path(root, country).relative_to(root)}; "
            f"format in {depth.RULINGS_DIR / 'README.md'})"
        )
        raise click.exceptions.Exit(depth.EXIT_AWAITING_RULING)


@main.command("verify")
@click.argument("country", type=click.Choice(warehouse.COUNTRIES))
@click.option(
    "--method",
    type=click.Choice(("a", "b", "c", "d", "all", "depth")),
    default="all",
    show_default=True,
)
@click.option("--json", "json_path", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--update-golden", is_flag=True, help="Explicitly replace the regression baseline.")
@click.option("--generate-samples", is_flag=True, help="Generate the five hand-audit templates.")
@click.option(
    "--root",
    type=click.Path(file_okay=False, path_type=Path),
    default=".",
    show_default=True,
    help="Repository root containing data/ and docs/.",
)
def verify_command(
    country: str,
    method: str,
    json_path: Path | None,
    update_golden: bool,
    generate_samples: bool,
    root: Path,
) -> None:
    """Verify national metrics via independent SQL, official data, hand audits and snapshots."""
    root = root.resolve()
    if method == "depth":
        if update_golden or generate_samples:
            raise click.UsageError("--method depth only checks section_results")
        _depth(country, root, json_path)
        return
    if update_golden or generate_samples:
        if json_path is not None:
            raise click.UsageError("--json applies to a verification run")
        try:
            with warehouse.open_warehouse(root, country) as db:
                warehouse.prepare(db, country)
                if update_golden:
                    destination = root / "tests/golden" / f"{country}.json"
                    _json(destination, snapshot(db, country, built_at(db)), root, golden=True)
                    click.echo(f"Updated {destination.relative_to(root)}")
                if generate_samples:
                    for path in generate(db, root, country):
                        click.echo(str(path.relative_to(root)))
        except (duckdb.Error, ValueError, OSError) as exc:
            raise click.ClickException(str(exc)) from exc
        return

    report = verify(country, root, method)
    destination = root / "docs/verify/reports" / f"{country}-{report['generated_at'][:10]}.json"
    if json_path is not None and json_path.resolve() != destination.resolve():
        _json(json_path, report, root)
    _json(destination, report, root)
    width = max(len("Metric"), *(len(r["metric"]) for r in report["checks"]))
    status_width = max(len("Status"), *(len(r["status"]) for r in report["checks"]))
    click.echo(
        f"{'Method':<6} {'Metric':<{width}} {'Status':<{status_width}} "
        f"{'Warehouse':>14} {'Reference':>14}  Evidence"
    )
    for row in report["checks"]:
        detail = row["detail"] or ""
        if row["mismatched_areas"] is not None:
            detail = f"{row['mismatched_areas']}/{row['compared_areas']} area mismatches"
        click.echo(
            f"{row['method']:<6} {row['metric']:<{width}} {row['status']:<{status_width}} "
            f"{_fmt(row['actual']):>14} {_fmt(row['expected']):>14}  {detail}".rstrip()
        )
    for selected, counts in report["summary"].items():
        click.echo(
            f"{selected}  {counts['PASS']} PASS / {counts[VERIFIED_NULL]} {VERIFIED_NULL} / "
            f"{counts['FAIL']} FAIL / "
            f"{counts['TODO']} TODO / {counts['UNVERIFIED']} UNVERIFIED"
        )
    click.echo(f"Report  {destination.relative_to(root)}")
    if any(counts["FAIL"] for counts in report["summary"].values()):
        raise click.exceptions.Exit(1)


if __name__ == "__main__":
    main()
