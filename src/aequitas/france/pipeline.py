"""Assemble the metropolitan France pack from the FR-1 through FR-5 inputs."""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Sequence
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZipFile

import geopandas as gpd
import numpy as np
import pandas as pd
from loguru import logger

from aequitas.analytics.score import clip01, compute_score
from aequitas.core.config import PipelineConfig
from aequitas.core.datastore import data_dir
from aequitas.core.gtfs_calendar import NATIONAL_REFERENCE_DATES, reference_date_overrides
from aequitas.core.timing import StageTimer, run_timings
from aequitas.france import demographics as demo
from aequitas.france.constants import (
    COG_GEOGRAPHY_YEAR,
    FR_MODES,
    IGN_IRIS_EDITION,
    IGN_IRIS_PRODUCT,
    IRIS_POLYGONS_FILE,
    IRIS_TABLE_FILE,
    REGION_NAME_BY_SLUG,
    REGION_SLUG_BY_CODE,
    iris_text,
    region_from_insee_reg,
)
from aequitas.france.destinations import atomic_json
from aequitas.france.download import (
    download_fr1_sources,
    download_iris_origins,
    download_region_geojson,
    read_pinned_iris_polygons,
)
from aequitas.france.environment import load_pm25_by_iris
from aequitas.france.environment_download import (
    ADEME_BUS_ID,
    ADEME_CAR_ID,
    COG_DATASET,
    COG_DOWNLOAD,
    archive_cog,
    load_snapshot,
    parse_ademe,
    refresh_environment_sources,
)
from aequitas.france.feed_selection import CATALOGUE_NAME, FeedSelection, select_nap_feeds
from aequitas.france.nap_harvest import MANIFEST_NAME, harvest, sha256_file
from aequitas.france.network import (
    NAP_CACHE_TOMBSTONE_PREFIX,
    FrGeography,
    NetworkTables,
    build_network,
    load_commune_aom,
    load_nap_network,
    nap_build_lock,
    publish_nap_cache_entry,
    read_ods_sheet,
    read_route_tables,
    remove_nap_cache_entry,
    route_table_paths,
    write_route_tables,
)
from aequitas.france.policy import PolicyParameters
from aequitas.france.policy_sources import download_cerema_aom
from aequitas.france.process import (
    build_fr_areas,
    carpool_route_table,
    fedi_decile_from_score,
    feed_sha256,
    mark_cache_used,
    merge_nap_feeds,
    nap_cache_version,
    verify_weekday_bus_subset,
    write_processed,
)
from aequitas.france.reach import load_national_reach, regional_reach_paths, verify_sfca_snapshot
from aequitas.france.schemes import build as build_schemes
from aequitas.france.schemes import load_france_scheme_data, route_fallback_inputs
from aequitas.france.sections import _flag_counts, _pct
from aequitas.france.warehouse import build_france_warehouse, france_warehouse_path

_C = "france"
# Prefix of the schemes.py guard error that an in-kernel scheme rebuild may answer.
STALE_SCHEME_SERVICE = "Stale France scheme service snapshot"
_LEGACY_SMALL_AREAS = (
    f"IGN {IGN_IRIS_PRODUCT} {IGN_IRIS_EDITION} IRIS codes matched to INSEE RP 2023"
)


def _score_terms(df: pd.DataFrame) -> dict:
    def observed_population_share(flag: pd.Series) -> float | None:
        population = df["population"].where(flag.notna())
        denominator = population.sum(min_count=1)
        return (
            float(population[flag.eq(True)].sum() / denominator)
            if pd.notna(denominator) and denominator > 0
            else None
        )

    sqi = df["sqi"].mean()
    corr = df["fedi_score"].corr(df["stops_per_1k"]) if len(df) >= 3 else np.nan
    # England's evening term: unweighted share of observed areas, as b2 feeds every scope.
    isolated_pct = _pct(*_flag_counts(df, "evening_isolated"))
    return {
        "pop_within_400m": observed_population_share(df["within_400m"]),
        "evening_served": None if isolated_pct is None else 1.0 - isolated_pct / 100.0,
        "weekday_frequency": float(sqi) / 100 if pd.notna(sqi) else None,
        # Shared score (analytics.score.terms_from_section_stats): the gap term is 1 - |r|.
        "deprivation_service": 1.0 - clip01(abs(float(corr))) if pd.notna(corr) else None,
    }


def _load_iris_geography(raw: Path) -> tuple[gpd.GeoDataFrame, dict[str, Any]]:
    """Read the pinned IGN polygon snapshot shared by demographics and routing.

    The parquet bytes are hashed and read from one handle, then checked against the receipt
    that binds them to IGN CONTOURS-IRIS 2025-01-01, the IRIS geography of RP 2023.
    """
    polygons, receipt = read_pinned_iris_polygons(raw)
    cog = pd.read_csv(raw / f"fr1_cog_{COG_GEOGRAPHY_YEAR}.csv", dtype=str)
    provenance: dict[str, Any] = {
        "file": IRIS_POLYGONS_FILE,
        "url": receipt["url"],
        "sha256": receipt["parquet_sha256"],
        "archive_sha256": receipt["archive_sha256"],
        "cog_vintage": COG_GEOGRAPHY_YEAR,
        "vintage": receipt["edition"],
        "vintage_basis": (
            f"IGN {IGN_IRIS_PRODUCT} édition {receipt['edition']}, the IRIS geography "
            "of INSEE RP 2023."
        ),
        "url_basis": (
            f"Pinned IGN archive, SHA-256 {receipt['archive_sha256']}; the parquet "
            "SHA-256 is recorded in its receipt."
        ),
    }
    return demo.build_iris_geography(polygons, cog), provenance


def _load_demographics(
    raw: Path, processed: Path, geography: gpd.GeoDataFrame,
) -> tuple[pd.DataFrame, dict]:
    sources = {
        theme: demo.read_rp2023_census(raw, theme)
        for theme in ("population", "employment", "activity", "housing")
    }
    demo.require_census_grid(geography, sources["population"])
    sources.update(
        filosofi=demo.read_filosofi(raw / "fr1_filosofi_disposable_2021.zip"),
        fedi=demo.read_fedi(raw / "fr1_fedi_2021.xlsx"),
        bpe=demo.read_bpe_counts(raw / "fr1_bpe_counts_2025.zip", geography),
    )
    density = demo.read_density(raw / "fr1_density_2025.xlsx")
    areas, joins = demo.build_iris_table(
        geography.drop(columns="geometry"), sources, density=density
    )
    origin_columns = ["iris_code", "lat", "lon", "name", "origin_method", "origin_shift_m"]
    areas["region"] = areas["region"].map(
        {name: slug for slug, name in REGION_NAME_BY_SLUG.items()}
    )
    origins = pd.read_parquet(raw / "iris_centroids.parquet").reindex(columns=origin_columns)
    areas = areas.merge(origins, on="iris_code", how="left", validate="one_to_one")
    areas = demo.apply_processed_origins(areas, processed)
    health, crime = demo.load_commune_observations(raw, areas)
    return areas, {"health": health, "crime": crime, "demographic_joins": joins, "density": density}


def _load_aoms(
    raw: Path, areas: pd.DataFrame, cache: Path
) -> tuple[pd.DataFrame, pd.DataFrame | None]:
    ods = raw / "cerema_aom_2026" / "base-rt-2026.ods"
    download = raw / "cerema_aom_2026.bin"
    if download.is_file():
        ods = download
    if not ods.is_file():
        return areas, None
    membership = load_commune_aom(ods, cache)
    areas = areas.merge(membership, on="com", how="left", validate="many_to_one")
    aoms = read_ods_sheet(
        ods,
        "RT_2026_AOM",
        {
            "N° SIREN AOM": "aom_id",
            "Nom de l’AOM": "aom_name",
            "Code INSEE Region": "region_code",
            "Forme juridique De l’AOM": "forme_juridique",
            "VM_Taux_max": "vm_taux",
        },
    )
    aoms["aom_id"] = aoms["aom_id"].str.strip()
    aoms["region"] = aoms["region_code"].map(REGION_SLUG_BY_CODE).map(REGION_NAME_BY_SLUG)
    aoms["vm_taux"] = pd.to_numeric(aoms["vm_taux"].str.replace(",", "."), errors="coerce")
    metro = aoms["region"].notna() | aoms["aom_id"].isin(areas["aom_id"].dropna())
    aoms = aoms.loc[metro & aoms["aom_id"].str.fullmatch(r"\d{9}")].drop_duplicates("aom_id")
    for aom_id, group in areas.dropna(subset=["aom_id"]).groupby("aom_id"):
        regions = group["region"].dropna().unique()
        if len(regions) == 1:
            mask = aoms["aom_id"].eq(aom_id) & aoms["region"].isna()
            aoms.loc[mask, "region"] = REGION_NAME_BY_SLUG.get(regions[0])
    return areas, aoms


def _load_access(processed: Path) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Load a single routing vintage, with regional verification of national results."""
    national = processed / "reach_france.parquet"
    regional_paths = regional_reach_paths(processed)
    regional = {slug: pd.read_parquet(path) for slug, path in regional_paths.items()}
    candidate, reach_reason = load_national_reach(processed, regional)
    paths, frames = list(regional_paths.values()), list(regional.values())
    if candidate is not None:
        paths, frames = [national], [candidate]
    elif reach_reason:
        logger.warning("{} Directory: {}", reach_reason, processed)
    reach = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    scores = processed / "iris_2sfca.parquet"
    sfca = pd.read_parquet(scores) if scores.is_file() else pd.DataFrame()
    if not reach.empty:
        if "iris_code" not in reach:
            reach["iris_code"] = reach["lsoa"]
        reach = reach.set_index(["iris_code", "dest_type"], verify_integrity=True).reset_index()
        reach.loc[reach["reason"].notna(), ["t_15", "t_30", "t_45"]] = np.nan
        if sfca.empty and "sfca_score_norm" in reach:
            sfca = reach.reindex(
                columns=[
                    "iris_code",
                    "sfca_score",
                    "sfca_score_norm",
                    "sfca_reason",
                    "reference_date",
                ]
            )
            sfca = (
                sfca.drop_duplicates().set_index("iris_code", verify_integrity=True).reset_index()
            )
        elif not sfca.empty:
            # Regional routing checkpoints can predate a demand-only 2SFCA recompute.
            fields = ["sfca_score", "sfca_score_norm", "sfca_reason"]
            keys = ["iris_code", "reference_date"]
            reach = reach.drop(columns=fields, errors="ignore").merge(
                sfca.reindex(columns=[*keys, *fields]), on=keys, how="left", validate="many_to_one",
            )
            no_score = reach["sfca_score_norm"].isna() & reach["sfca_reason"].isna()
            reach.loc[no_score, "sfca_reason"] = "missing_matching_2sfca_snapshot"
    source = {
        "2sfca": scores.name if scores.is_file() else None,
        "2sfca_demand_sha256": sfca.attrs.get("demand_sha256"),
        "2sfca_population": demo.POPULATION_VINTAGE if sfca.attrs.get("demand_sha256") else None,
        "2sfca_reference_dates": sorted(
            str(x) for x in sfca.get("reference_date", pd.Series(dtype=str)).dropna().unique()
        ),
        "reach": [
            {
                "file": str(path.relative_to(processed)),
                "fingerprint": frame.attrs.get("input_fingerprint"),
            }
            for path, frame in zip(paths, frames, strict=True)
        ],
        "reach_reason": reach_reason if reach.empty else None,
    }
    return sfca, reach, source


def _join_access(areas: pd.DataFrame, sfca: pd.DataFrame) -> pd.DataFrame:
    fields = ["sfca_score", "sfca_score_norm", "sfca_reason", "sfca_reference_date"]
    areas = areas.drop(columns=fields, errors="ignore")
    if sfca.empty:
        return areas.assign(**dict.fromkeys(fields, None))
    scores = sfca.rename(columns={"reference_date": "sfca_reference_date"}).reindex(
        columns=["iris_code", *fields]
    )
    joined = areas.merge(scores, on="iris_code", how="left", validate="one_to_one")
    joined.attrs.update(areas.attrs)
    return joined


def _load_pm25_concentrations(
    raw: Path,
    path: Path,
    source: dict,
    codes: pd.Series,
) -> pd.DataFrame:
    france = raw / "france"
    polygons = france / IRIS_POLYGONS_FILE
    if source["resolution"] != "commune":
        return load_pm25_by_iris(path, source, codes, polygons)
    snapshot = load_snapshot(raw, COG_DATASET)
    history = france / f"fr1_cog_movements_{COG_GEOGRAPHY_YEAR}.csv"
    matching_snapshot = snapshot is not None and snapshot[1]["year"] == COG_GEOGRAPHY_YEAR
    if matching_snapshot or not history.is_file():
        return load_pm25_by_iris(path, source, codes, polygons)
    # Later COG releases can revise historical records. Prefer the release used by the pack.
    with TemporaryDirectory(prefix="aequitas-fr-cog-") as temporary:
        staged_raw = Path(temporary)
        local_pm25 = staged_raw / "france" / "pm25" / path.name
        local_pm25.parent.mkdir(parents=True)
        local_pm25.symlink_to(path.resolve())
        archive_cog(staged_raw, history, COG_DOWNLOAD)
        return load_pm25_by_iris(local_pm25, source, codes, polygons)


def _attach_environment_sources(
    raw: Path,
    areas_by_mode: dict[str, pd.DataFrame],
    extras_by_mode: dict[str, dict],
) -> None:
    """Load verified snapshots once and attach them to both network modes."""
    pm25 = load_snapshot(raw, "pm25")
    if pm25 is not None:
        path, source = pm25
        codes = pd.concat(
            [frame["iris_code"] for frame in areas_by_mode.values()], ignore_index=True
        )
        concentrations = _load_pm25_concentrations(raw, path, source, codes.drop_duplicates())
        refreshed = concentrations.columns.difference(["iris_code"])
        for mode, frame in areas_by_mode.items():
            joined = frame.drop(columns=refreshed, errors="ignore").merge(
                concentrations,
                on="iris_code",
                how="left",
                validate="one_to_one",
            )
            joined.attrs.update(frame.attrs)
            areas_by_mode[mode] = joined
            extras_by_mode[mode]["pm25_source"] = source
    ademe = load_snapshot(raw, "ademe")
    if ademe is not None:
        path, source = ademe
        factors = parse_ademe(path.read_bytes())
        params = PolicyParameters(
            bus_gco2e_per_pkm=factors[ADEME_BUS_ID]["kg_co2e"] * 1000,
            car_gco2e_per_pkm=factors[ADEME_CAR_ID]["kg_co2e"] * 1000,
            ademe_year=source["year"],
            ademe_source_url=source["url"],
        )
        selected_ids = {"bus": ADEME_BUS_ID, "car": ADEME_CAR_ID}
        for extras in extras_by_mode.values():
            extras.update(
                carbon_parameters=params,
                carbon_source={**source, "selected_factor_ids": selected_ids},
            )


def _network_tables(
    cfg: PipelineConfig,
    mode: str,
    geography: FrGeography,
    cache: Path,
    refresh: bool,
    fingerprint: str,
    feeds: Path | None = None,
    selection: FeedSelection | None = None,
) -> tuple[NetworkTables, bool]:
    """Load the current route generation, or rebuild it and report a cache miss."""
    if not refresh:
        saved = read_route_tables(cfg.processed_dir, mode, fingerprint)
        if saved is not None:
            return saved, False
        if any(path.is_file() for path in route_table_paths(cfg.processed_dir, mode).values()):
            logger.warning(
                "Saved {} route tables do not match the current feeds, areas or code,"
                " or mix generations; rebuilding",
                mode,
            )
    if feeds is None:
        feeds = cfg.raw_dir / "france" / "nap_gtfs"
    tables = build_network(feeds, mode=mode, geo=geography, cache_dir=cache, selection=selection)
    return tables, True


_EVICTABLE_CACHE = ("service", "scan", "ref_counts")


def _evict_nap_cache(cache_dir: Path, used_since: float, kinds: Sequence[str]) -> None:
    """Delete unused entries of the given kinds while the build lock is held."""
    for kind in kinds:
        folder = cache_dir / kind
        if not folder.is_dir():
            continue
        for entry in folder.iterdir():
            try:
                if (
                    not entry.name.startswith(NAP_CACHE_TOMBSTONE_PREFIX)
                    and entry.stat().st_mtime >= used_since
                ):
                    continue
                remove_nap_cache_entry(entry)
            except OSError as exc:
                logger.warning("NAP cache entry {} not evicted: {}", entry, exc)


_FEED_SNAPSHOT_PREFIX = ".aequitas-feeds-"


def _clean_stale_feed_snapshots(raw: Path) -> None:
    for snapshot in raw.glob(f"{_FEED_SNAPSHOT_PREFIX}*"):
        if snapshot.is_dir() and not snapshot.is_symlink():
            try:
                shutil.rmtree(snapshot)
            except OSError as exc:
                logger.warning("Stale feed snapshot {} not removed: {}", snapshot, exc)


def _pin_feed(source: Path, target: Path) -> None:
    """Make ``target`` show the bytes ``source`` holds now, whatever later replaces it."""
    resolved = source.resolve(strict=True)
    if os.statvfs(resolved).f_flag & os.ST_RDONLY:
        # A file on a read-only filesystem (an attached Kaggle dataset) cannot change.
        target.symlink_to(resolved)
        return
    try:
        # A refresh renames a new file over the catalog entry; the link keeps the old one.
        os.link(resolved, target)
    except OSError:
        shutil.copy2(resolved, target)


class _FeedSnapshot:
    """The local ZIPs and catalogue pinned in a private folder for one build.

    The fingerprint and the build read the same bytes: a ZIP that a concurrent
    refresh replaces keeps its old content here. ``verify`` refuses a ZIP rewritten
    in place (through a shared hard link) after it was hashed, before anything
    built from it is published.
    """

    def __init__(self, feeds: Path) -> None:
        self.feeds = Path(feeds)
        self.digests: dict[str, str] = {}

    def __enter__(self) -> _FeedSnapshot:
        parent = self.feeds.parent
        writable = parent.is_dir() and os.access(parent, os.W_OK)
        self._temporary = TemporaryDirectory(
            prefix=_FEED_SNAPSHOT_PREFIX, dir=parent if writable else None
        )
        try:
            self.folder = Path(self._temporary.name) / self.feeds.name
            self.folder.mkdir()
            for name in (CATALOGUE_NAME, MANIFEST_NAME):
                try:
                    metadata = (parent / name).read_bytes()
                except FileNotFoundError:
                    continue
                (self.folder.parent / name).write_bytes(metadata)
            for source in sorted(self.feeds.glob("*.zip")):
                _pin_feed(source, self.folder / source.name)
            self.selection = select_nap_feeds(self.folder)
            self.digests = (
                {name: row["sha256"] for name, row in self.selection.records.items()}
                if self.selection.records else
                {path.name: feed_sha256(path) for path in self.selection.paths}
            )
        except BaseException:
            self._temporary.cleanup()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        self._temporary.cleanup()

    def verify(self) -> None:
        for name, digest in self.digests.items():
            if feed_sha256(self.folder / name) != digest:
                raise RuntimeError(
                    f"NAP feed {name} changed in place during the build; nothing was cached"
                    " from it. Rerun once the refresh has finished."
                )


def _service_fingerprint(
    feeds: Path, base: pd.DataFrame, density: pd.DataFrame, selection: FeedSelection | None = None,
) -> str:
    selection = selection if selection is not None else select_nap_feeds(feeds)
    inputs = {
        "code": [nap_cache_version(), sha256_file(Path(__file__))],
        "feeds": [
            [zip_path.name, feed_sha256(zip_path), reference_date_overrides(zip_path.name)]
            for zip_path in selection.paths
        ],
        "selection": selection.records,
        "weekday": selection.weekday,
        "areas": sha256(base.to_parquet(index=True)).hexdigest(),
        "density": sha256(density.to_parquet(index=True)).hexdigest(),
    }
    return sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _save_service(path: Path, areas: pd.DataFrame, stops: pd.DataFrame) -> None:
    # Publish the two tables together. A hit must preserve the stop table as well as IRIS service.
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temporary:
        staged = Path(temporary)
        object_columns = {}
        for name, frame in (("iris", areas), ("stops", stops)):
            frame.to_parquet(staged / f"{name}.parquet", index=True)
            object_columns[name] = [
                column
                for column, dtype in frame.dtypes.items()
                if pd.api.types.is_object_dtype(dtype)
            ]
        (staged / "object_columns.json").write_text(json.dumps(object_columns), encoding="utf-8")
        publish_nap_cache_entry(staged, path)


def _read_service(path: Path) -> tuple[pd.DataFrame, pd.DataFrame] | None:
    try:
        object_columns = json.loads((path / "object_columns.json").read_text(encoding="utf-8"))
        areas = pd.read_parquet(path / "iris.parquet")
        stops = pd.read_parquet(path / "stops.parquet")
    except FileNotFoundError:
        return None
    mark_cache_used(path)
    # Pandas can infer string dtypes on read even when the source column was object.
    return (
        areas.astype(dict.fromkeys(object_columns["iris"], object)),
        stops.astype(dict.fromkeys(object_columns["stops"], object)),
    )


def _load_scheme_data(
    cfg: PipelineConfig,
    areas_by_mode: dict[str, pd.DataFrame],
    network_by_mode: dict[str, NetworkTables],
    selection: FeedSelection,
    *,
    rebuild_year: int | None,
    persisted: bool,
    route_fingerprint: str,
    fallback_inputs: dict,
) -> dict:
    """Load the scheme screen; with ``rebuild_year``, rebuild it once if its service pin is stale.

    The Kaggle warehouse kernel rebuilds service from GTFS, so a scheme screen staged
    from an older service snapshot fails the guard. The rebuild runs schemes.build()
    on this run's service and route tables, then the same guard checks the new pins.
    """
    try:
        return load_france_scheme_data(
            cfg.processed_dir, areas_by_mode=areas_by_mode, selection=selection,
        )
    except ValueError as exc:
        if rebuild_year is None or not str(exc).startswith(STALE_SCHEME_SERVICE):
            raise
        logger.warning(
            "{} Rebuilding it for opening year {} from this run's service tables.",
            exc, rebuild_year,
        )
    processed = cfg.processed_dir / "france"
    if not persisted:
        # schemes.build() reads the service and route tables from disk. Staged
        # inputs are links to read-only files: replace the link, never its target.
        for mode, built in areas_by_mode.items():
            for name in (
                f"iris_table_{mode}.parquet", f"gtfs_reference_dates_{mode}.json",
                IRIS_TABLE_FILE, "iris_centroids.parquet",
            ):
                if (processed / name).is_symlink():
                    (processed / name).unlink()
            built.attrs["route_fallback"] = {
                "fingerprint": route_fingerprint, "inputs": fallback_inputs,
            }
            write_processed(built, cfg.processed_dir, mode=mode)
            write_route_tables(
                network_by_mode[mode], cfg.processed_dir, mode=mode, fingerprint=route_fingerprint,
            )
    if (processed / "schemes.parquet").is_symlink():
        # The staged screen links to a read-only file; the rebuild writes a new one in place.
        (processed / "schemes.parquet").unlink()
    with (
        StageTimer(_C, "fr6_scheme_rebuild"),
        TemporaryDirectory(prefix="france-schemes-", dir=processed) as scratch,
    ):
        build_schemes(
            cfg.raw_dir / "france", processed, processed / "schemes.parquet",
            year=rebuild_year, scratch=Path(scratch),
        )
    return load_france_scheme_data(
        cfg.processed_dir, areas_by_mode=areas_by_mode, selection=selection,
    )


def _build_pack(
    cfg: PipelineConfig,
    dest: Path,
    *,
    refresh: bool = False,
    cache_dir: Path,
    workers: int = 1,
    scheme_opening_year: int | None = None,
) -> Path:
    """Assemble a pack while the caller holds the NAP build lock."""
    processed = cfg.processed_dir / "france"
    raw = cfg.raw_dir / "france"
    # Two seconds of slack for filesystems with coarse timestamps.
    cache_used_since = time.time() - 2
    with StageTimer(_C, "fr1_demographics"):
        geography, polygon_source = _load_iris_geography(raw)
        base, inputs = _load_demographics(raw, processed, geography)
    base, aoms = _load_aoms(raw, base, cache_dir)
    sfca, reach, access_source = _load_access(processed)
    geo = FrGeography.from_tables(
        geography, inputs["density"],
        base.reindex(columns=["com", "aom_id", "aom_name"]).dropna(),
    )
    areas_by_mode, extras_by_mode, stops_by_mode = {}, {}, {}
    routes_rebuilt = []
    with ExitStack() as stack:
        with StageTimer(_C, "fr2_supply_fingerprint"):
            # Hash and build from the same pinned bytes, whatever a refresh does meanwhile.
            snapshot = stack.enter_context(_FeedSnapshot(raw / "nap_gtfs"))
            feeds = snapshot.folder
            service_fingerprint = _service_fingerprint(
                feeds, base, inputs["density"], snapshot.selection,
            )
            route_fingerprint = sha256(
                f"{service_fingerprint}:{polygon_source['sha256']}".encode()
            ).hexdigest()
            fallback_inputs = route_fallback_inputs(snapshot.selection, polygon_source["sha256"])
        for mode in FR_MODES:
            service_key = f"{mode}-{service_fingerprint}"
            service_path = cache_dir / "service" / service_key
            with StageTimer(_C, f"fr2_service[{mode}]"):
                cached = _read_service(service_path)
                if cached is not None:
                    built, stops = cached
                else:
                    stops, departures, service_info = merge_nap_feeds(
                        feeds,
                        mode=mode,
                        cache_dir=cache_dir,
                        workers=workers,
                        selection=snapshot.selection,
                        bus_stops=stops_by_mode.get("bus"),
                    )
                    if stops.empty:
                        logger.warning("No metropolitan France NAP stops for {}", mode)
                        continue
                    built = build_fr_areas(
                        areas=base, stops=stops, stop_times=departures, density=inputs["density"]
                    )
                    built.attrs["fr6_service_inputs"] = {
                        "n_feeds": service_info["n_feeds"],
                        "national_reference_dates": service_info[NATIONAL_REFERENCE_DATES],
                        "n_fallback_feeds": service_info["n_fallback_feeds"],
                        "n_undated_feeds": service_info["n_undated_feeds"],
                        "feed_selection": service_info["feed_selection"],
                    }
                    snapshot.verify()
                    _save_service(service_path, built, stops)
                stops_by_mode[mode] = stops
            built = _join_access(built, sfca)
            built = demo.attach_commune_observations(
                built, health=inputs.get("health"), crime=inputs.get("crime"),
            )
            with StageTimer(_C, f"fr2_routes[{mode}]"):
                network, rebuilt = _network_tables(
                    cfg, mode, geo, cache_dir, refresh, route_fingerprint,
                    feeds, snapshot.selection,
                )
            routes_rebuilt.append(rebuilt)
            if rebuilt:
                snapshot.verify()
            areas_by_mode[mode] = built
            extras_by_mode[mode] = {
                **inputs,
                "network": network,
                "aoms": aoms,
                "reach": reach,
                "access_source": access_source,
            }
        verify_weekday_bus_subset(areas_by_mode)
        if refresh:
            for mode, built in areas_by_mode.items():
                built.attrs["route_fallback"] = {
                    "fingerprint": route_fingerprint, "inputs": fallback_inputs,
                }
                write_processed(built, cfg.processed_dir, mode=mode)
                write_route_tables(
                    extras_by_mode[mode]["network"], cfg.processed_dir,
                    mode=mode, fingerprint=route_fingerprint,
                )
    default_areas = areas_by_mode.get("bus", areas_by_mode.get("all", pd.DataFrame()))
    n_iris = len(default_areas)
    if n_iris < 20_000:
        raise RuntimeError(f"France warehouse is not IRIS-scale (n={n_iris})")
    if not sfca.empty or access_source.get("2sfca"):
        verify_sfca_snapshot(sfca, default_areas, snapshot.selection)
    scheme_data = _load_scheme_data(
        cfg, areas_by_mode, {mode: extras["network"] for mode, extras in extras_by_mode.items()},
        snapshot.selection, rebuild_year=scheme_opening_year, persisted=refresh,
        route_fingerprint=route_fingerprint, fallback_inputs=fallback_inputs,
    )
    # Audit of carpool routes left out of every mode; written even when no feed has one.
    carpool = carpool_route_table(snapshot.selection.records)
    for extras in extras_by_mode.values():
        extras.update(scheme_data, carpool_routes=carpool)
    _attach_environment_sources(cfg.raw_dir, areas_by_mode, extras_by_mode)
    n_with = int(default_areas["fedi_score"].notna().sum())
    vintages = {
        "population": demo.POPULATION_VINTAGE,
        "density": "INSEE grille communale de densité à sept niveaux 2025",
        "income": "INSEE Filosofi 2021, median disposable income by consumption unit",
        "gtfs": "NAP feeds, deduplicated by trip and stop, with reference-date provenance",
        "join_rate": f"{n_with / n_iris:.4f}",
        "n_with_index": str(n_with),
        "n_without_index": str(n_iris - n_with),
    }
    with StageTimer(_C, "fr6_warehouse"):
        result = build_france_warehouse(
            areas_by_mode,
            dest,
            extras_by_mode=extras_by_mode,
            vintages=vintages,
            stops_by_mode=stops_by_mode,
            iris_polygons=polygon_source,
        )
    # Scans and reference counts for every current feed are only read when every mode
    # rebuilt its routes; otherwise unread entries may still be current, so keep them.
    full_rebuild = len(routes_rebuilt) == len(FR_MODES) and all(routes_rebuilt)
    _evict_nap_cache(
        cache_dir, cache_used_since, _EVICTABLE_CACHE if full_rebuild else ("service",)
    )
    return result


def _rebuild_from_processed(
    cfg: PipelineConfig,
    dest: Path,
    *,
    cache_dir: Path | None = None,
    workers: int | None = None,
    scheme_opening_year: int | None = None,
) -> Path:
    """Build from local snapshots, leaving processed routing and service inputs in place.

    ``scheme_opening_year`` lets a stale scheme screen be rebuilt (Kaggle kernel only);
    that rebuild writes the service and route tables it is built from.
    """
    raw = cfg.raw_dir / "france"
    if not (raw / IRIS_POLYGONS_FILE).is_file():
        local_catalogue = (raw / "nap_gtfs").exists() or (raw / MANIFEST_NAME).exists()
        legacy_service = cfg.processed_dir / "france" / "iris_table_bus.parquet"
        if not local_catalogue and legacy_service.is_file():
            return _rebuild_legacy_processed(cfg, dest)
        return _build_legacy_raw(cfg, dest)
    if cache_dir is None:
        cache_dir = cfg.processed_dir / "france" / "nap_cache"
    return _build_pack(
        cfg,
        dest,
        cache_dir=cache_dir,
        workers=workers if workers is not None else (os.cpu_count() or 1),
        scheme_opening_year=scheme_opening_year,
    )


def run_france_pack(
    cfg: PipelineConfig | None = None,
    *,
    skip_download: bool = False,
    dest: Path | None = None,
    scheme_opening_year: int | None = None,
) -> Path:
    cfg = cfg or PipelineConfig()
    dest = dest or france_warehouse_path(cfg.project_root)
    cache_dir = cfg.processed_dir / "france" / "nap_cache"
    with nap_build_lock(cache_dir), run_timings(_C) as timings:
        _clean_stale_feed_snapshots(cfg.raw_dir / "france")
        if skip_download:
            result = _rebuild_from_processed(cfg, dest, scheme_opening_year=scheme_opening_year)
        else:
            with StageTimer(_C, "download"):
                download_fr1_sources(cfg.raw_dir, refresh_grid=False)
                download_iris_origins(cfg.raw_dir, refresh_grid=False)
                download_region_geojson(
                    cfg.raw_dir,
                    public_boundaries=cfg.project_root
                    / "frontend"
                    / "public"
                    / "boundaries"
                    / "france_regions.geojson",
                )
                harvest(cfg.raw_dir, refresh_stale=True)
                download_cerema_aom(cfg.raw_dir)
                refresh_environment_sources(cfg.raw_dir)
            result = _build_pack(
                cfg,
                dest,
                refresh=True,
                cache_dir=cache_dir,
                workers=os.cpu_count() or 1,
                scheme_opening_year=scheme_opening_year,
            )
        try:
            atomic_json(timings.to_dict(), dest.with_name("timings.json"))
        except (OSError, ValueError) as exc:
            logger.warning("France timing JSON not written: {}", exc)
        return result


# Compatibility for the pre-FR-1 raw and processed pack schemas.
def _load_fedi(path: Path) -> pd.DataFrame:
    df = pd.read_excel(
        path, sheet_name="EDI2021_IRIS", dtype={"IRIS": str, "REG": str, "DEP": str, "COM": str}
    )
    out = pd.DataFrame(
        {
            "iris_code": df["IRIS"].map(iris_text),
            "reg": df["REG"].astype(str).str.replace(".0", "", regex=False).str.zfill(2),
            "dep": df["DEP"].astype(str).str.replace(".0", "", regex=False),
            "com": df["COM"].astype(str).str.replace(".0", "", regex=False).str.zfill(5),
            "fedi_score": pd.to_numeric(df["EDI2021"], errors="coerce"),
        }
    )
    out["region"] = out["reg"].map(region_from_insee_reg)
    return out.drop_duplicates("iris_code")


def _load_density(path: Path | None) -> pd.DataFrame:
    if path is None or not path.exists():
        return pd.DataFrame(columns=["com", "density_level"])
    xl = pd.ExcelFile(path)
    sheet = xl.sheet_names[0]
    for s in xl.sheet_names:
        if "2024" in s or "dens" in s.lower() or "commune" in s.lower():
            sheet = s
            break
    header = 0
    peek = pd.read_excel(path, sheet_name=sheet, header=None, nrows=8)
    for i in range(len(peek)):
        vals = [str(v).strip().upper() for v in peek.iloc[i].tolist()]
        if "CODGEO" in vals or "DENS" in vals:
            header = i
            break
    df = pd.read_excel(path, sheet_name=sheet, header=header, dtype=str)
    cols = {c.lower(): c for c in df.columns}

    def pick(*names: str) -> str | None:
        for n in names:
            if n.lower() in cols:
                return cols[n.lower()]
        for key, orig in cols.items():
            if any(n in key for n in names):
                return orig
        return None

    com = pick("codgeo", "com", "code", "depcom")
    dens = pick("dens", "densite", "p-densite", "d7", "grille", "typologie")
    if com is None:
        logger.warning("Density file columns: {}", list(df.columns))
        return pd.DataFrame(columns=["com", "density_level"])
    out = pd.DataFrame({"com": df[com].astype(str).str.replace(".0", "", regex=False).str.zfill(5)})
    if dens:
        out["density_level"] = pd.to_numeric(df[dens], errors="coerce")
    else:
        # last numeric-looking column
        for c in df.columns[::-1]:
            num = pd.to_numeric(df[c], errors="coerce")
            if num.notna().mean() > 0.5:
                out["density_level"] = num
                break
    return out.dropna(subset=["com"]).drop_duplicates("com")


def _load_iris_pop(path: Path | None) -> pd.DataFrame:
    if path is None or not path.exists():
        return pd.DataFrame()
    extract = path.parent / "iris_pop_extract"
    extract.mkdir(parents=True, exist_ok=True)
    if not any(extract.glob("*")):
        with ZipFile(path) as zf:
            zf.extractall(extract)
    csvs = [p for p in extract.rglob("*") if p.suffix.lower() == ".csv"]
    if not csvs:
        logger.warning("No CSV in {}", path)
        return pd.DataFrame()
    # Prefer the IRIS table, not the meta dictionary
    iris_csvs = [p for p in csvs if "meta" not in p.name.lower()]
    use = iris_csvs[0] if iris_csvs else csvs[0]
    df = pd.read_csv(use, sep=";", dtype=str, low_memory=False)
    if df.shape[1] == 1:
        df = pd.read_csv(use, dtype=str, low_memory=False)
    cols = {c.upper(): c for c in df.columns}

    def col(*cands: str) -> str | None:
        for c in cands:
            if c.upper() in cols:
                return cols[c.upper()]
        for key, orig in cols.items():
            if any(c.upper() in key for c in cands):
                return orig
        return None

    iris = col("IRIS", "CODE_IRIS", "COMIRIS")
    if iris is None:
        logger.warning("IRIS pop columns: {}", list(df.columns)[:30])
        return pd.DataFrame()
    out = pd.DataFrame({"iris_code": df[iris].map(iris_text)})
    pop = col("P18_POP", "P17_POP", "P16_POP", "POP")
    if pop:
        out["population"] = pd.to_numeric(df[pop], errors="coerce")
    eld = col("P18_POP65P", "P18_POP65P_PLUS", "P17_POP65P")
    if eld and pop:
        out["elderly_share"] = pd.to_numeric(df[eld], errors="coerce") / out["population"].replace(
            0, np.nan
        )
    chom = col("P18_CHOM1564", "P18_CHOM15P", "C18_POP15P_CS8")
    act = col("P18_ACT1564", "P18_ACT15P")
    if chom and act:
        out["unemp_rate"] = pd.to_numeric(df[chom], errors="coerce") / pd.to_numeric(
            df[act], errors="coerce"
        ).replace(0, np.nan)
    if act and pop:
        out["activity_rate"] = pd.to_numeric(df[act], errors="coerce") / out["population"].replace(
            0, np.nan
        )
    men0 = col("C18_MEN_VOIT0", "P18_RP_VOIT0", "C18_MENVOIT0")
    men = col("C18_MEN", "P18_MEN")
    if men0 and men:
        out["no_car_share"] = pd.to_numeric(df[men0], errors="coerce") / pd.to_numeric(
            df[men], errors="coerce"
        ).replace(0, np.nan)
    imm = col("P18_POP_IMM", "P18_POPIMM", "P18_IMMI")
    if imm and pop:
        out["immig_share"] = pd.to_numeric(df[imm], errors="coerce") / out["population"].replace(
            0, np.nan
        )
    hlm = col("P18_RP_LOCHLMV", "P18_RP_HLM")
    rp = col("P18_RP")
    if hlm and rp:
        out["hlm_share"] = pd.to_numeric(df[hlm], errors="coerce") / pd.to_numeric(
            df[rp], errors="coerce"
        ).replace(0, np.nan)
    logger.info("INSEE IRIS pop {} rows from {}", len(out), use.name)
    return out.drop_duplicates("iris_code")


def _load_filosofi(path: Path | None) -> pd.DataFrame:
    if path is None or not path.exists():
        return pd.DataFrame()
    df = pd.read_excel(path, dtype=str)
    cols = {c.upper(): c for c in df.columns}
    iris = next((cols[k] for k in cols if "IRIS" in k), None)
    inc = next((cols[k] for k in cols if "DISP" in k or "MED" in k or "NIVVIE" in k), None)
    if iris is None or inc is None:
        return pd.DataFrame()
    return pd.DataFrame(
        {
            "iris_code": df[iris].map(iris_text),
            "income": pd.to_numeric(df[inc], errors="coerce"),
        }
    ).drop_duplicates("iris_code")


def _legacy_census_grid(raw: Path) -> pd.DataFrame:
    try:
        geography, _ = _load_iris_geography(raw)
        census = demo.read_rp2023_census(raw, "population")
        demo.require_census_grid(geography, census)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Cannot publish legacy France inputs without the pinned {IGN_IRIS_EDITION} "
            f"polygons and matching RP 2023 census grid: {exc}"
        ) from exc
    return census


def _rebuild_legacy_processed(cfg: PipelineConfig, dest: Path) -> Path:
    """Write warehouse from processed IRIS tables without re-reading 441 GTFS zips."""
    census = _legacy_census_grid(cfg.raw_dir / "france")
    processed = cfg.processed_dir / "france"
    areas_by_mode = {}
    for mode in FR_MODES:
        path = processed / f"iris_table_{mode}.parquet"
        if mode == "all" and not path.exists():
            continue
        areas = pd.read_parquet(path)
        _require_legacy_areas(areas, census, path)
        areas_by_mode[mode] = _join_access(
            demo.apply_processed_origins(areas, processed), pd.DataFrame(),
        )
    bus = areas_by_mode["bus"]
    gtfs_dir = cfg.raw_dir / "france" / "nap_gtfs"
    cache_dir = processed / "nap_cache"
    selection = select_nap_feeds(gtfs_dir)
    extras_by_mode = {
        mode: load_nap_network(gtfs_dir, mode=mode, cache_dir=cache_dir, selection=selection)
        for mode in areas_by_mode
    }
    verify_weekday_bus_subset(areas_by_mode)
    terms_idf = _score_terms(bus[bus["region"] == "ile-de-france"])
    terms_occ = _score_terms(bus[bus["region"] == "occitanie"])
    score_idf = compute_score(terms_idf).score
    score_occ = compute_score(terms_occ).score
    harvest_log = cfg.raw_dir / "france" / "nap_harvest_log.json"
    merged = skipped = 0
    if harvest_log.exists():
        payload = json.loads(harvest_log.read_text(encoding="utf-8"))
        merged = int((payload.get("summary") or {}).get("merged") or 0)
        skipped = int((payload.get("summary") or {}).get("skipped") or 0)
    n_with = int(bus["fedi_score"].notna().sum()) if "fedi_score" in bus else 0
    vintages = {
        "gtfs": f"NAP merged={merged} skipped={skipped}",
        "small_areas": f"{_LEGACY_SMALL_AREAS} n={len(bus)}",
        "join_rate": f"{(n_with / len(bus)):.4f}" if len(bus) else "0",
        "score_idf": str(score_idf),
        "score_occ": str(score_occ),
        "nap_merged": str(merged),
        "nap_skipped": str(skipped),
        "harvest_note": f"NAP merged={merged} skipped={skipped}",
        "n_with_index": str(n_with),
        "n_without_index": str(len(bus) - n_with),
    }
    scheme_data = load_france_scheme_data(
        cfg.processed_dir, areas_by_mode=areas_by_mode, selection=selection,
    )
    for extra in extras_by_mode.values():
        extra.update(scheme_data)
    _attach_environment_sources(cfg.raw_dir, areas_by_mode, extras_by_mode)
    return build_france_warehouse(
        areas_by_mode, dest, extras_by_mode=extras_by_mode, vintages=vintages, stops_by_mode=None
    )


def _require_legacy_areas(areas: pd.DataFrame, census: pd.DataFrame, path: Path) -> None:
    try:
        demo.require_census_grid(areas, census)
    except ValueError as exc:
        raise ValueError(
            f"Cannot publish {path} on the {IGN_IRIS_EDITION} IRIS grid: {exc}"
        ) from exc


def _build_legacy_raw(cfg: PipelineConfig, dest: Path) -> Path:
    raw = cfg.raw_dir
    census = _legacy_census_grid(raw / "france")
    iris_cent = raw / "france" / "iris_centroids.parquet"
    areas = pd.read_parquet(iris_cent)
    areas["iris_code"] = areas["iris_code"].map(iris_text)
    # drop DOM
    areas = areas[~areas["com"].astype(str).str.startswith("97")].copy()
    areas = areas[~areas["iris_code"].astype(str).str.startswith("97")].copy()
    _require_legacy_areas(areas, census, iris_cent)
    fedi_path = raw / "france" / "EDI2021_IRIS_FM.xlsx"
    # also accept data/france/raw copy
    alt_fedi = data_dir(cfg.project_root) / "france" / "raw" / "EDI2021_IRIS_FM.xlsx"
    if not fedi_path.exists() and alt_fedi.exists():
        fedi_path.parent.mkdir(parents=True, exist_ok=True)
        import shutil

        shutil.copy2(alt_fedi, fedi_path)

    areas = demo.apply_processed_origins(areas, cfg.processed_dir / "france")
    fedi = _load_fedi(fedi_path)
    areas = areas.merge(fedi, on="iris_code", how="left", suffixes=("", "_fedi"))
    if "com_fedi" in areas.columns:
        areas["com"] = areas["com"].fillna(areas["com_fedi"])
    if "region" not in areas.columns or areas["region"].isna().all():
        areas["region"] = areas.get("reg", pd.Series(index=areas.index)).map(region_from_insee_reg)
    else:
        areas["region"] = areas["region"].fillna(
            areas.get("reg", pd.Series(index=areas.index)).map(region_from_insee_reg)
        )

    dens = _load_density(raw / "france" / "grille_densite_7_niveaux_2024.xlsx")
    if not dens.empty:
        areas["com"] = areas["com"].astype(str).str.zfill(5)
        areas = areas.merge(dens, on="com", how="left")

    pop = _load_iris_pop(raw / "france" / "base-ic-evol-struct-pop-2018_csv.zip")
    if not pop.empty:
        areas = areas.merge(pop, on="iris_code", how="left")
    if "population" not in areas.columns:
        areas["population"] = np.nan
    # Keep IRIS with geography and unavailable census population.
    miss_pop = int(areas["population"].isna().sum())
    logger.info("IRIS missing population: {} / {}", miss_pop, len(areas))
    areas["population"] = pd.to_numeric(areas["population"], errors="coerce")

    filo = _load_filosofi(
        next((raw / "france").glob("BASE_TD_FILO*.xlsx"), None)
        if (raw / "france").exists()
        else None
    )
    if not filo.empty:
        areas = areas.merge(filo, on="iris_code", how="left")

    if areas["fedi_score"].notna().sum() >= 10:
        areas["fedi_decile"] = fedi_decile_from_score(areas["fedi_score"])
    else:
        areas["fedi_decile"] = np.nan

    areas_by_mode, stops_by_mode = {}, {}
    gtfs_dir = raw / "france" / "nap_gtfs"
    selection = select_nap_feeds(gtfs_dir)
    for mode in FR_MODES:
        stops, stop_times, _ = merge_nap_feeds(
            gtfs_dir, mode=mode, selection=selection, bus_stops=stops_by_mode.get("bus"),
        )
        areas_by_mode[mode] = build_fr_areas(
            areas=areas, stops=stops, stop_times=stop_times, density=dens
        )
        stops_by_mode[mode] = stops
    verify_weekday_bus_subset(areas_by_mode)
    scheme_data = load_france_scheme_data(
        cfg.processed_dir, areas_by_mode=areas_by_mode, selection=selection,
    )
    extras_by_mode = {mode: scheme_data.copy() for mode in areas_by_mode}
    _attach_environment_sources(raw, areas_by_mode, extras_by_mode)
    return build_france_warehouse(
        areas_by_mode,
        dest,
        extras_by_mode=extras_by_mode,
        stops_by_mode=stops_by_mode,
        vintages={
            "population": "INSEE RP 2018",
            "density": "INSEE density 2024",
            "small_areas": _LEGACY_SMALL_AREAS,
        },
    )
