"""Aequitas pipeline CLI.

Usage::

    aequitas ingest      — Stage 1: Load and filter raw data sources
    aequitas process     — Stage 2: Spatial joins, dedup, demographics, geometry, SQI
    aequitas analytics   — Stage 3: Equity, ML, accessibility, economic, policy
    aequitas intelligence — Stage 4: InsightEngine narratives
    aequitas warehouse   — Stage 5: Build DuckDB from Parquet + narratives
    aequitas validate    — Stage 6: Ground truth validation gates
    aequitas run         — Run all stages end-to-end
    aequitas reach       — r5py 15/30/45 destination counts (after process)
    aequitas studio      — apply a StudioPatch (walk-to-stop; r5py if present)
    aequitas ops         — collect GTFS-RT / SIRI snapshot → data/ops/{country}/latest.json
    aequitas refresh     — Unattended NaPTAN+BODS download + rebuild
    aequitas schedule-refresh — Install monthly macOS launchd job
    aequitas data pull|push|status — sync local data dir with AEQUITAS_DATA_REMOTE
"""

import click
from loguru import logger


@click.group()
def main() -> None:
    """Aequitas data pipeline — raw government data to DuckDB warehouse."""


@main.command()
@click.option("--country", default="england", help="england | ireland | netherlands | france")
def ingest(country: str) -> None:
    """Stage 1: Load and filter raw data sources."""
    if country == "ireland":
        from aequitas.ireland.pipeline import run_ireland_pack
        run_ireland_pack()
        return
    if country == "netherlands":
        from aequitas.netherlands.pipeline import run_netherlands_pack
        run_netherlands_pack()
        return
    if country == "france":
        from aequitas.france.pipeline import run_france_pack
        run_france_pack()
        return
    from aequitas.pipeline._stages import run_ingestion
    run_ingestion()


@main.command()
@click.option("--country", default="england", help="england | ireland")
def process(country: str) -> None:
    """Stage 2: Spatial joins, dedup, demographics, route geometry, service quality."""
    if country == "ireland":
        from aequitas.ireland.pipeline import run_ireland_pack
        run_ireland_pack()
        return
    if country == "netherlands":
        from aequitas.netherlands.pipeline import run_netherlands_pack
        run_netherlands_pack()
        return
    if country == "france":
        from aequitas.france.pipeline import run_france_pack
        run_france_pack()
        return
    from aequitas.pipeline._stages import run_processing
    run_processing()


@main.command()
def analytics() -> None:
    """Stage 3: Equity, ML, accessibility, economic appraisal, policy synthesis."""
    from aequitas.pipeline._stages import run_analytics
    run_analytics()


@main.command()
def intelligence() -> None:
    """Stage 4: Run InsightEngine — generate evidence-gated narratives."""
    from aequitas.pipeline._stages import run_intelligence
    run_intelligence()


@main.command()
@click.option("--country", default="england", help="england | ireland")
def warehouse(country: str) -> None:
    """Stage 5: Build DuckDB warehouse from processed Parquet + narratives."""
    if country == "ireland":
        from aequitas.ireland.pipeline import run_ireland_pack
        run_ireland_pack(skip_download=True)
        return
    from aequitas.pipeline._stages import run_warehouse
    run_warehouse()


@main.command()
def validate() -> None:
    """Stage 6: Run ground truth validation gates against Phase 0 locked values."""
    from aequitas.pipeline._stages import run_validation
    run_validation()


@main.command()
@click.option("--country", default="england", help="england | ireland")
def rag(country: str) -> None:
    """Build FAISS index for RAG chatbot (England or Ireland narratives)."""
    from aequitas.pipeline._stages import run_rag_index
    run_rag_index(country=country)


@main.command()
@click.option("--force", is_flag=True, help="Recompute even if cache is newer than GTFS+PBF.")
@click.option("--region", default=None, help="ITL1 code batch (e.g. E12000005 West Midlands).")
@click.option("--country", default="england", help="england | ireland | netherlands | france")
def reach(force: bool, region: str | None, country: str) -> None:
    """Precompute 15/30/45-minute destination counts with r5py + R5 (Java)."""
    from aequitas.pipeline._stages import run_reach

    run_reach(force=force, region=region, country=country)


@main.command()
@click.option("--patch", "patch_path", default=None, help="Path to a StudioPatch JSON file.")
@click.option("--force", is_flag=True, help="Rebuild even if this patch hash is cached.")
def studio(patch_path: str | None, force: bool) -> None:
    """Apply a StudioPatch. Walk-to-stop without r5py; frequency needs Java 17 + PBF."""
    from aequitas.pipeline._stages import run_studio

    run_studio(patch_path=patch_path, force=force)


@main.command()
@click.option("--skip-download", is_flag=True)
def ireland(skip_download: bool) -> None:
    """Build the Republic of Ireland pack (TFI × HP 2022 × CSO SA)."""
    from aequitas.ireland.pipeline import run_ireland_pack
    from aequitas.ireland.bands import write_ireland_bands

    dest = run_ireland_pack(skip_download=skip_download)
    write_ireland_bands()
    logger.info("Ireland pack ready: {}", dest)


@main.command()
@click.option("--skip-download", is_flag=True)
def netherlands(skip_download: bool) -> None:
    """Build the Netherlands pack (OVapi × SES-WOA × CBS buurt). Never touches EN/IE warehouses."""
    from aequitas.netherlands.bands import write_netherlands_bands
    from aequitas.netherlands.pipeline import run_netherlands_pack

    dest = run_netherlands_pack(skip_download=skip_download)
    write_netherlands_bands()
    logger.info("Netherlands pack ready: {}", dest)


@main.command()
@click.option("--skip-download", is_flag=True)
def france(skip_download: bool) -> None:
    """Build the France pack (NAP × F-EDI × IRIS). Never touches EN/IE/NL warehouses."""
    from aequitas.france.bands import write_france_bands
    from aequitas.france.pipeline import run_france_pack

    dest = run_france_pack(skip_download=skip_download)
    write_france_bands()
    logger.info("France pack written: {}", dest)


@main.command()
@click.option("--country", default="england", help="england | ireland | netherlands | france")
@click.option("--skip-probe", is_flag=True, help="Do not hit official URLs (local extracts only).")
def destinations(country: str, skip_probe: bool) -> None:
    """Ingest official jobs / GP / school points into country-keyed Parquets.

    Writes data/processed/{country}/destinations_{jobs,gp,school}.parquet.
    A 404 is an omit — never copy England BRES/NHS/GIAS onto IE/NL/FR.
    """
    from aequitas.core.config import PipelineConfig
    from aequitas.ingestion.destinations import ingest_country_destinations

    cfg = PipelineConfig()
    report = ingest_country_destinations(
        country=country,
        processed_dir=cfg.processed_dir,
        raw_dir=cfg.raw_dir,
        audit_dir=cfg.audit_dir,
        probe=not skip_probe,
    )
    logger.info("Destinations {}: written={} omits={}", country, list(report.written), len(report.omits))
    for omit in report.omits:
        logger.warning("{}", omit.reason)


@main.command()
@click.option("--country", default="england", help="england | ireland | netherlands | france")
def ops(country: str) -> None:
    """Collect a GTFS-RT / SIRI snapshot and write data/ops/{country}/latest.json.

    Does not write into static DuckDB warehouses. Without BODS_API_KEY / NTA_API_KEY
    those portals stay honest-empty (except public URLs that already 200).
    """
    from aequitas.ops.collect import run_ops

    dest = run_ops(country)
    logger.info("Ops rollup: {}", dest)


@main.command("run")
def run_all() -> None:
    """Run all pipeline stages end-to-end."""
    from aequitas.pipeline._stages import (
        run_ingestion,
        run_processing,
        run_analytics,
        run_reach,
        run_intelligence,
        run_warehouse,
        run_validation,
        run_rag_index,
    )

    stages = [
        ("ingest", run_ingestion),
        ("process", run_processing),
        ("analytics", run_analytics),
        ("reach", run_reach),
        ("intelligence", run_intelligence),
        ("warehouse", run_warehouse),
        ("validate", run_validation),
        ("rag_index", run_rag_index),
    ]

    from aequitas.core.timing import run_timings

    with run_timings("england"):
        for name, fn in stages:
            logger.info("=== Stage: {} ===", name)
            fn()
            logger.info("=== {} complete ===", name)

    logger.info("Pipeline complete. Warehouse: data/aequitas.duckdb")


@main.command()
@click.option("--skip-download", is_flag=True, help="Rebuild from files already in data/raw/")
@click.option(
    "--force",
    is_flag=True,
    help="Ignore the 25-day freshness skip (still uses a lock so two runs cannot overlap).",
)
@click.option("--country", default="england", help="england | ireland")
def refresh(skip_download: bool, force: bool, country: str) -> None:
    """Download latest network (BODS or TFI), write a dated pack, swap current if sanity passes."""
    from aequitas.pipeline.refresh import run_refresh

    code = run_refresh(
        skip_download=skip_download,
        min_interval_days=0 if force else 25,
        country=country,
    )
    if code != 0:
        raise SystemExit(code)


@main.command("schedule-refresh")
def schedule_refresh() -> None:
    """Install a monthly launchd job (1st of month, 02:00) on this Mac."""
    from aequitas.core.config import PipelineConfig
    from aequitas.pipeline.refresh import install_schedule

    path = install_schedule(PipelineConfig().project_root)
    logger.info("Scheduled. Leave this Mac powered on overnight on the 1st. Plist: {}", path)


@main.group()
def data() -> None:
    """Sync the local data dir with the remote store (AEQUITAS_DATA_REMOTE)."""


_PROFILE_HELP = "app (what the API reads) | raw | all"


def _patterns(profile: str, paths: tuple[str, ...]) -> tuple[str, ...]:
    from aequitas.core.datastore import profile_patterns

    return paths or profile_patterns(profile)


@data.command("pull")
@click.option("--profile", default="app", show_default=True, help=_PROFILE_HELP)
@click.option("--path", "paths", multiple=True, help="Glob relative to the data dir; repeatable.")
@click.option("--overwrite", is_flag=True, help="Re-fetch files that already exist locally.")
def data_pull(profile: str, paths: tuple[str, ...], overwrite: bool) -> None:
    """Fetch files from the remote into the local data dir."""
    from aequitas.core.datastore import data_dir, pull

    report = pull(_patterns(profile, paths), overwrite=overwrite)
    click.echo(f"pulled {len(report.transferred)} of {report.matched} files into {data_dir()}")


@data.command("push")
@click.option("--profile", default="app", show_default=True, help=_PROFILE_HELP)
@click.option("--path", "paths", multiple=True, help="Glob relative to the data dir; repeatable.")
@click.option("--message", default="data: sync from aequitas", show_default=True)
def data_push(profile: str, paths: tuple[str, ...], message: str) -> None:
    """Upload local files to the remote. Temp files, logs and chat state never leave."""
    from aequitas.core.datastore import push

    report = push(_patterns(profile, paths), message=message)
    click.echo(f"pushed {len(report.transferred)} files to {report.remote}")


@data.command("status")
@click.option("--profile", default="app", show_default=True, help=_PROFILE_HELP)
def data_status(profile: str) -> None:
    """Show the data dir, the remote, and which profile files are missing locally."""
    from aequitas.core.datastore import data_dir, get_remote, matches, profile_patterns

    root = data_dir()
    remote = get_remote()
    click.echo(f"data dir: {root}")
    click.echo(f"remote:   {remote.url if remote else '(none — local only)'}")
    if remote is None:
        return
    patterns = profile_patterns(profile)
    wanted = [rel for rel in remote.list_files() if matches(rel, patterns)]
    missing = [rel for rel in wanted if not (root / rel).is_file()]
    click.echo(f"profile {profile}: {len(wanted)} files on remote, {len(missing)} missing locally")
    for rel in missing[:20]:
        click.echo(f"  missing {rel}")
