"""Expose verification alongside the existing pipeline commands."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import click
import duckdb

from aequitas.pipeline.cli import main
from aequitas.verify import warehouse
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


@main.command("verify")
@click.argument("country", type=click.Choice(warehouse.COUNTRIES))
@click.option(
    "--method", type=click.Choice(("a", "b", "c", "d", "all")), default="all", show_default=True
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
