"""End-to-end Ireland pack: download → process → warehouse.

Failed builds write a temp file and do not touch data/aequitas.duckdb.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from loguru import logger

from aequitas.analytics.appraisal import load_schemes
from aequitas.core.config import PipelineConfig
from aequitas.core.gtfs_tables import feed_tables
from aequitas.core.timing import StageTimer, run_timings
from aequitas.ireland.constants import IRELAND_EVENING_NOTE, POBAL_HP_2022_CKAN_DUMP, slug_county
from aequitas.ireland.demographics import (
    HP_UNAVAILABLE,
    load_ie1_areas,
    record_hp_provenance,
    restrict_county_hp,
)
from aequitas.ireland.download import (
    download_cso_sa_geojson,
    download_cso_saps,
    download_ie1_inputs,
    download_pobal_hp,
    download_tfi_gtfs,
    tfi_gtfs_path,
    verified_ie1_or_fallback,
)
from aequitas.ireland.process import (
    build_ireland_areas,
    load_pobal_hp,
    load_tfi_stop_times_sample,
    load_tfi_stops,
    write_processed,
)
from aequitas.ireland.warehouse import build_ireland_warehouse, ireland_warehouse_path


def _norm_ed(raw: object) -> str:
    s = str(raw or "").strip()
    digits = "".join(ch for ch in s if ch.isdigit())
    if digits:
        return digits.zfill(6)
    return s


def _load_sa_geojson(path: Path) -> pd.DataFrame | None:
    """Stream CSO SA polygons — do not load 487 MB into a GeoDataFrame."""
    cache = path.with_suffix(".centroids.parquet")
    if cache.exists() and cache.stat().st_mtime >= path.stat().st_mtime:
        logger.info("Using cached SA centroids {}", cache.name)
        cached = pd.read_parquet(cache)
        if "region" in cached.columns:
            cached["region"] = cached["region"].astype(str).map(slug_county)
        return cached

    try:
        from pyproj import Transformer
        from shapely.geometry import shape
        from shapely.ops import transform as shp_transform
    except ImportError:
        logger.warning("shapely/pyproj missing — cannot read SA polygons")
        return None

    to_itm = Transformer.from_crs("EPSG:4326", "EPSG:2157", always_xy=True).transform
    raw = json.loads(path.read_text(encoding="utf-8"))
    features = raw.get("features") or []
    del raw
    if not features:
        return None
    sample_props = (features[0].get("properties") or {})
    schema_props = {str(k).lower(): k for k in sample_props}

    def pick(*names: str) -> str | None:
        for n in names:
            if n in schema_props:
                return schema_props[n]
        for key, orig in schema_props.items():
            if any(n in key for n in names):
                return orig
        return None

    code_col = pick("sa_guid_2022", "sa_guid", "sa2022", "guid", "small_area", "sa_code")
    if code_col is None:
        logger.warning("SA geojson has no code column: {}", list(schema_props))
        return None
    county_col = pick("county_english", "county", "countyname", "contae", "local_authority")
    name_col = pick("ed_english", "sa_name", "ed_name", "name")
    ed_col = pick("ed_id_str", "ed_id", "ed_official")
    pub_col = pick("sa_pub2022", "sa_geogid_2022")
    nuts1_col = pick("sa_nuts1", "nuts1")

    rows: list[dict] = []
    for feat in features:
        props = feat.get("properties") or {}
        geom = feat.get("geometry")
        if not geom:
            continue
        if nuts1_col:
            nuts = str(props.get(nuts1_col) or "")
            if nuts and ("UKN" in nuts or "Northern" in nuts):
                continue
        try:
            shp = shape(geom)
            if shp.is_empty:
                continue
            itm = shp_transform(to_itm, shp)
            cent = shp.centroid
        except Exception:  # noqa: BLE001
            continue
        row = {
            "sa_code": str(props.get(code_col)),
            "lat": float(cent.y),
            "lon": float(cent.x),
            "area_km2": float(itm.area) / 1e6,
        }
        row["name"] = str(props.get(name_col) or row["sa_code"]) if name_col else row["sa_code"]
        if county_col:
            row["region"] = slug_county(str(props.get(county_col) or ""))
        if ed_col:
            row["ed_code"] = _norm_ed(props.get(ed_col))
        if pub_col:
            row["sa_pub"] = str(props.get(pub_col))
        rows.append(row)
        if len(rows) % 4000 == 0:
            logger.info("Streamed {} SA polygons…", len(rows))
    del features

    if len(rows) < 1000:
        logger.warning("SA geojson yielded only {} rows", len(rows))
        return None
    out = pd.DataFrame(rows)
    out.to_parquet(cache, index=False)
    logger.info("Loaded {} Small Area polygons from {} (cached {})", len(out), path.name, cache.name)
    return out


def _attach_population(areas: pd.DataFrame, saps_path: Path | None) -> pd.DataFrame:
    if saps_path is None or not saps_path.exists():
        if "population" not in areas.columns:
            areas = areas.copy()
            areas["population"] = float("nan")
            areas.attrs["pop_note"] = "SAPS missing — population left null"
        return areas
    try:
        sap = pd.read_csv(saps_path, usecols=lambda c: str(c).lower() in {"guid", "sa_guid_2022", "t1_1agett"})
    except Exception as exc:  # noqa: BLE001
        logger.warning("SAPS parse failed: {}", exc)
        areas = areas.copy()
        if "population" not in areas.columns:
            areas["population"] = float("nan")
        areas.attrs["pop_note"] = "SAPS unreadable — population left null"
        return areas
    cols = {c.lower(): c for c in sap.columns}
    code = cols.get("guid") or cols.get("sa_guid_2022")
    if code is None:
        for key in ("guid", "small_area", "cso_sa"):
            for c, orig in cols.items():
                if c == key or c.endswith(key):
                    code = orig
                    break
            if code:
                break
    # Census 2022 usually-resident persons — not T1_1AGE0T (age 0).
    pop_col = cols.get("t1_1agett")
    if pop_col is None:
        for c, orig in cols.items():
            if c in {"t1_1agett", "t1_1age_tt"}:
                pop_col = orig
                break
    if code is None or pop_col is None:
        logger.warning("SAPS columns not recognised: {}", list(sap.columns)[:20])
        areas = areas.copy()
        areas["population"] = float("nan")
        areas.attrs["pop_note"] = "SAPS columns unrecognised — population left null"
        return areas
    sap = sap[[code, pop_col]].copy()
    sap.columns = ["_sa_key", "population"]
    sap["_sa_key"] = sap["_sa_key"].astype("string").str.strip().str.lower()
    sap = sap.loc[sap["_sa_key"].ne("ie0")].drop_duplicates("_sa_key")
    sap["population"] = pd.to_numeric(sap["population"], errors="coerce")
    left = areas.drop(columns=["population"], errors="ignore").copy()
    left["_sa_key"] = left["sa_code"].astype("string").str.strip().str.lower()
    merged = left.merge(sap, on="_sa_key", how="left").drop(columns=["_sa_key"])
    merged.attrs.update(areas.attrs)
    hole = merged["population"].isna().mean()
    if hole > 0:
        merged.attrs["pop_note"] = "CSO SAPS has no population value for some input geography IDs."
    logger.info("SAPS join missing {:.2%} (GUID ↔ SA_GUID_2022, pop=T1_1AGETT)", hole)
    return merged


def _merge_hp(
    areas: pd.DataFrame,
    hp: pd.DataFrame | None,
    *,
    source_url: str | None = None,
) -> pd.DataFrame:
    left = areas.copy()
    if hp is None:
        left["hp_relative"] = float("nan")
        left["hp_decile"] = float("nan")
        record_hp_provenance(left, missing_note=HP_UNAVAILABLE)
        return left

    hp_cols = ["hp_relative", "hp_decile"] + [c for c in ("region",) if c in hp.columns]

    def _take(merged: pd.DataFrame) -> pd.DataFrame:
        if "region_hp" in merged.columns:
            merged["region"] = merged["region"].fillna(merged["region_hp"])
            merged = merged.drop(columns=["region_hp"])
        deciles = merged["hp_decile"].where(merged["hp_relative"].notna())
        merged["hp_decile"] = deciles.astype("Int64") if deciles.isna().any() else deciles
        merged.attrs.update(left.attrs)
        return merged

    sa_join = None
    # Prefer SA code join when the Pobal file is SA-level.
    if "sa_code" in hp.columns and hp["sa_code"].nunique() > 5000:
        hp2 = hp.drop_duplicates("sa_code")
        merged = left.merge(
            hp2[["sa_code", *hp_cols]],
            on="sa_code",
            how="left",
            suffixes=("", "_hp"),
        )
        merged = _take(merged)
        rate = merged["hp_relative"].notna().mean()
        logger.info("HP join on SA code: {:.2%}", rate)
        if rate > 0:
            record_hp_provenance(
                merged,
                note="Pobal HP 2022 Small Area relative index joined via CSO Small Area code.",
                missing_note="No Pobal HP 2022 score matched this CSO Small Area code.",
                url=source_url,
                grain="small_area",
            )
            if rate >= 0.5:
                return merged
            sa_join = merged
    # Official 2022 CKAN file is ED-level (Index22_ED_std_rel_wt × ED_ID_STR).
    if "ed_code" in hp.columns and "ed_code" in left.columns:
        hp2 = hp.dropna(subset=["ed_code"]).drop_duplicates("ed_code")
        merged = left.merge(
            hp2[["ed_code", *hp_cols]],
            on="ed_code",
            how="left",
            suffixes=("", "_hp"),
        )
        merged = _take(merged)
        rate = float(merged["hp_relative"].notna().mean())
        logger.info("HP join on ED_ID_STR: {:.2%}", rate)
        if rate >= 0.5 or (rate > 0 and sa_join is None):
            record_hp_provenance(
                merged,
                note="Pobal HP 2022 ED relative index fallback joined via CSO ED_ID_STR.",
                url=source_url or POBAL_HP_2022_CKAN_DUMP,
                missing_note="No Pobal HP 2022 ED score matched this CSO ED_ID_STR.",
                grain="electoral_division",
            )
            return merged
    if sa_join is not None:
        return sa_join
    left["hp_relative"] = float("nan")
    left["hp_decile"] = float("nan")
    record_hp_provenance(left, missing_note="No Pobal HP 2022 score matched the CSO area IDs.")
    return left


def _deprivation_vintage(
    built: pd.DataFrame, areas: pd.DataFrame | None = None,
) -> dict[str, str | None]:
    attrs = (built.attrs,) if areas is None else (built.attrs, areas.attrs)
    notes = [str(meta[key]) for key in ("hole", "pop_note") for meta in attrs if meta.get(key)]
    notes.append(built.attrs.get("hp_join") or HP_UNAVAILABLE)
    return {"hole": "\n".join(dict.fromkeys(notes)), "hp": built.attrs.get("hp_url")}


def _county_fallback_areas(
    hp: pd.DataFrame, stops: pd.DataFrame, saps_path: Path | None, hp_url: str | None,
) -> pd.DataFrame:
    logger.warning("SA polygons missing — building county-level areas from HP + TFI stops")
    lat = float(stops["stop_lat"].mean()) if len(stops) else 53.3
    lon = float(stops["stop_lon"].mean()) if len(stops) else -8.0
    areas = pd.DataFrame([
        {
            "sa_code": f"HP-{slug}",
            "name": slug,
            "lat": lat,
            "lon": lon,
            "region": slug,
            "hp_relative": float(group["hp_relative"].mean()),
            "area_km2": 500.0,
        }
        for slug, group in hp.groupby("region")
    ])
    areas.attrs["hole"] = "CSO SA 2022 polygons not downloaded — county aggregates only"
    areas = _attach_population(areas, saps_path)
    areas["hp_decile"] = float("nan")
    record_hp_provenance(
        areas,
        note="County means of Pobal HP 2022 scores (county-level geography).",
        url=hp_url,
        grain="county",
        missing_note="No Pobal HP 2022 scores are available for this county.",
    )
    return restrict_county_hp(areas)


_C = "ireland"


def run_ireland_pack(cfg: PipelineConfig | None = None, *, skip_download: bool = False) -> Path:
    with run_timings(_C):
        return _run_ireland_pack(cfg, skip_download=skip_download)


def _run_ireland_pack(cfg: PipelineConfig | None = None, *, skip_download: bool = False) -> Path:
    cfg = cfg or PipelineConfig()
    raw = cfg.raw_dir
    processed = cfg.processed_dir
    dest = ireland_warehouse_path(cfg.project_root)

    t_dl = StageTimer(_C, "download").start() if not skip_download else None
    if not skip_download:
        try:
            download_tfi_gtfs(raw)
        except Exception as exc:
            logger.warning("TFI download: {}", exc)
        try:
            download_pobal_hp(raw)
        except Exception as exc:
            logger.warning("Pobal download: {}", exc)
        download_cso_sa_geojson(raw)
        download_cso_saps(raw)
        if tfi_gtfs_path(raw) is not None:
            download_ie1_inputs(raw, include_saps=False)
        from aequitas.ireland.download import download_ireland_counties

        download_ireland_counties(
            raw,
            public_boundaries=cfg.project_root / "frontend" / "public" / "boundaries" / "ireland_counties.geojson",
        )

    if t_dl is not None:
        t_dl.stop()

    gtfs = tfi_gtfs_path(raw)
    hp_path = raw / "ireland" / "hp_deprivation_2022.csv"
    sa_path = raw / "ireland" / "sa_2022.geojson"
    saps_path = verified_ie1_or_fallback(
        raw / "ireland" / "saps_2022_ie1.csv", raw / "ireland" / "saps_2022.csv"
    )

    if gtfs is None:
        raise FileNotFoundError("TFI GTFS missing — run download or place data/raw/tfi/GTFS_All.zip")

    with feed_tables(gtfs):
        with StageTimer(_C, "load_gtfs") as t:
            county_boundaries = raw / "ireland" / "counties_2019.geojson"
            stops = (
                load_tfi_stops(gtfs, county_boundaries=county_boundaries)
                if county_boundaries.is_file() else load_tfi_stops(gtfs)
            )
            t.rows_out = len(stops)
        # Full TFI stop_times (not a row cap).
        logger.info("Reading TFI stop_times (evening / Sunday)…")
        with StageTimer(_C, "load_stop_times") as t:
            stop_times = load_tfi_stop_times_sample(gtfs)
            t.rows_out = len(stop_times)
        extras: dict = {}
        with StageTimer(_C, "network"):
            try:
                from aequitas.ireland.network import load_tfi_network

                extras = load_tfi_network(gtfs)
            except Exception as exc:  # noqa: BLE001
                logger.warning("TFI network/HHI: {}", exc)

    t_geo = StageTimer(_C, "load_geography_population_deprivation").start()
    hp = None
    if hp_path.is_file():
        try:
            hp = load_pobal_hp(hp_path)
        except (OSError, ValueError) as exc:
            logger.warning("Pobal HP source unreadable: {}", exc)
    hp_source = hp_path.with_suffix(".csv.url.txt")
    hp_url = hp_source.read_text(encoding="utf-8").strip() if hp_source.is_file() else None
    if sa_path.exists():
        areas = _load_sa_geojson(sa_path)
    else:
        areas = None
    if areas is None or areas.empty:
        # Honest fallback: one row per HP geography with county centroid-ish from stops
        if hp is not None:
            # Use stop mean per county as a stand-in centroid only if HP has region
            if "region" not in hp.columns:
                msg = (
                    "CSO SA 2022 GeoJSON missing and Pobal CSV has no county — "
                    "cannot build Small Areas. Place sa_2022.geojson under data/raw/ireland/."
                )
                raise FileNotFoundError(msg)
            areas = _county_fallback_areas(hp, stops, saps_path, hp_url)
        else:
            msg = "Need CSO SA GeoJSON or Pobal HP CSV"
            raise FileNotFoundError(msg)
    else:
        areas = _attach_population(areas, saps_path if saps_path.exists() else None)
        areas = _merge_hp(areas, hp, source_url=hp_url)

    deciles = areas["hp_decile"]
    areas["hp_equity_decile"] = deciles.astype(float) if deciles.isna().any() else deciles

    t_geo.rows_out = len(areas)
    t_geo.stop()

    with StageTimer(_C, "build_areas", rows_in=len(areas)) as t:
        built = build_ireland_areas(areas=areas, stops=stops, stop_times=stop_times)
        built = load_ie1_areas(built, raw)
        t.rows_out = len(built)
    with StageTimer(_C, "write_processed", rows_in=len(built)):
        write_processed(built, processed)

    join_rate = float(built["sa_code"].notna().mean())
    n_with_pop = int((built["population"] > 0).sum())
    vintages = {
        "gtfs": f"TFI GTFS_All.zip ({datetime.now(timezone.utc).date().isoformat()})",
        "small_areas": "CSO Small Areas 2022" if sa_path.exists() else "county fallback — SA polygons missing",
        "join_rate": f"{join_rate:.4f}",
        "n_with_pop": str(n_with_pop),
        **_deprivation_vintage(built, areas),
        "evening": IRELAND_EVENING_NOTE,
    }
    (processed / "ireland" / "vintages.json").write_text(json.dumps(vintages, indent=2), encoding="utf-8")

    with StageTimer(_C, "warehouse", rows_in=len(built)):
        extras["bus_appraisals"] = load_schemes(processed, "ireland")
        path = build_ireland_warehouse(built, dest, stops=stops, vintages=vintages, extras=extras)
    from aequitas.ireland.bands import write_ireland_bands

    with StageTimer(_C, "bands"):
        write_ireland_bands(cfg)
    return path
