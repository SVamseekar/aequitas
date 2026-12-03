"""£0 download helpers for TFI GTFS, Pobal HP 2022, CSO SA / SAPS."""

from __future__ import annotations

import csv
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

import requests
from loguru import logger

from aequitas.ingestion.download import (
    _sha256,
    _stream_to,
    _write_meta,
    read_meta,
    refresh_gtfs_zip,
)
from aequitas.ireland.constants import (
    CSO_SA_2022_URLS,
    CSO_SAPS_POP_URLS,
    IRELAND_COUNTY_GEOJSON_URLS,
    POBAL_HP_2022_URLS,
    TFI_GTFS_URL,
    slug_county,
)


def download_tfi_gtfs(raw_dir: Path, stamp: str | None = None, *, refresh: bool = True) -> Path:
    """Fetch TFI GTFS_All.zip into data/raw/tfi/ (gitignored); latest unless refresh=False."""
    dest = raw_dir / "tfi" / "GTFS_All.zip"
    res = refresh_gtfs_zip(
        (TFI_GTFS_URL,),
        dest,
        raw_dir=raw_dir,
        source="tfi",
        stamp=stamp,
        refresh=refresh,
        min_bytes=1_000_000,
    )
    return res.path


def _try_urls(urls: tuple[str, ...], dest: Path, *, min_bytes: int = 200) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    last: Exception | None = None
    for url in urls:
        try:
            _stream_to(url, dest)
            if dest.stat().st_size < min_bytes:
                raise RuntimeError(f"too small ({dest.stat().st_size} B) from {url}")
            logger.info("Saved {} from {}", dest.name, url)
            dest.with_suffix(dest.suffix + ".url.txt").write_text(url + "\n", encoding="utf-8")
            return dest
        except Exception as exc:  # noqa: BLE001
            last = exc
            logger.warning("Download failed ({}): {}", url, exc)
    raise RuntimeError(f"All URLs failed for {dest.name}: {last}")


def download_pobal_hp(raw_dir: Path) -> Path:
    dest = raw_dir / "ireland" / "hp_deprivation_2022.csv"
    if dest.exists() and dest.stat().st_size > 200:
        return dest
    return _try_urls(POBAL_HP_2022_URLS, dest, min_bytes=200)


_SA_FEATURESERVERS = (
    # Tailte Éireann / GeoHive — paginate; a single query of 19k polygons 400s.
    "https://services-eu1.arcgis.com/PxbTDTskGHCe4sv6/arcgis/rest/services/"
    "CSO_Small_Areas_National_Statistical_Boundaries_2022_Generalised_20m/FeatureServer/0",
    "https://services1.arcgis.com/PxbTDTskGHCe4sv6/arcgis/rest/services/"
    "CSO_Small_Areas_National_Statistical_Boundaries_2022_Generalised_20m/FeatureServer/0",
)


def _download_arcgis_paginated(layer_url: str, dest: Path, *, page: int = 2000) -> Path:
    import json

    features: list = []
    offset = 0
    while True:
        q = (
            f"{layer_url}/query?where=1%3D1&outFields=*&f=geojson"
            f"&resultOffset={offset}&resultRecordCount={page}&outSR=4326"
        )
        tmp = dest.with_suffix(f".page{offset}.geojson")
        _stream_to(q, tmp)
        chunk = json.loads(tmp.read_text(encoding="utf-8"))
        tmp.unlink(missing_ok=True)
        if chunk.get("error"):
            raise RuntimeError(chunk["error"])
        batch = chunk.get("features") or []
        features.extend(batch)
        logger.info("SA FeatureServer +{} (total {})", len(batch), len(features))
        if len(batch) < page:
            break
        offset += page
        if offset > 50_000:
            break
    if len(features) < 1000:
        raise RuntimeError(f"FeatureServer returned only {len(features)} SAs")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps({"type": "FeatureCollection", "features": features}), encoding="utf-8")
    return dest


def download_cso_sa_geojson(raw_dir: Path) -> Path | None:
    dest = raw_dir / "ireland" / "sa_2022.geojson"
    if dest.exists() and dest.stat().st_size > 1_000_000:
        return dest
    try:
        return _try_urls(CSO_SA_2022_URLS, dest, min_bytes=1_000_000)
    except RuntimeError as exc:
        logger.warning("Packaged SA GeoJSON failed: {}", exc)
    for layer in _SA_FEATURESERVERS:
        try:
            logger.info("Paginating SA FeatureServer {}", layer)
            return _download_arcgis_paginated(layer, dest)
        except Exception as page_exc:  # noqa: BLE001
            logger.warning("SA FeatureServer failed ({}): {}", layer, page_exc)
    logger.warning("CSO SA 2022 GeoJSON not downloaded")
    return None


_PXSTAT = "https://ws.cso.ie/public/api.restful/PxStat.Data.Cube_API.ReadDataset/{}/CSV/1.0/en"
GARDA_LAYER = (
    "https://services2.arcgis.com/7PnQ6FpwxNXZjOqd/arcgis/rest/services/"
    "NEW_GARDA_SUB_DISTRICTS_GEN20M_ITM_15012026/FeatureServer/0"
)
POBAL_SA_QUERY = (
    "https://services8.arcgis.com/AF8wcIoCeDo33LsM/arcgis/rest/services/"
    "PobalHPDeprivationIndexSmallArea2022/FeatureServer/84/query"
)
_POBAL_FIELDS = ("small_area_id", "pobal_hp_index_2022")
_GARDA_QUERY = (
    GARDA_LAYER + "/query?where=1%3D1&outFields=FID%2Cstn_code%2Csub_dstric%2Csub_distri%2Cdivision"
    "&orderByFields=FID&outSR=4326&f=geojson"
)


def ie1_sources() -> dict[str, tuple[tuple[str, ...], Callable[[Path], object]]]:
    from functools import partial

    from aequitas.ireland.air_quality import validate_airquality_stations
    from aequitas.ireland.crime import read_cja11, read_garda_districts
    from aequitas.ireland.demographics import read_ed_income, read_pobal_sa
    from aequitas.ireland.saps import validate_saps

    def require_rows(reader: Callable, minimum: int, path: Path) -> None:
        if len(reader(path)) < minimum:
            raise ValueError(f"Incomplete official dataset: {path.name}")

    return {
        "saps_2022_ie1.csv": (CSO_SAPS_POP_URLS, validate_saps),
        "pobal_hp_2022_sa.csv": ((POBAL_SA_QUERY,), partial(require_rows, read_pobal_sa, 18_919)),
        "gpiia01.csv": ((_PXSTAT.format("GPIIA01"),), partial(require_rows, read_ed_income, 3421)),
        "cja11.csv": ((_PXSTAT.format("CJA11"),), partial(require_rows, read_cja11, 564)),
        "garda_subdistricts.geojson": ((_GARDA_QUERY,), partial(require_rows, read_garda_districts, 567)),
        "airquality_ie_2022_stations.csv": (
            ("https://airquality.ie/assets/php/get-monitors.php",),
            validate_airquality_stations,
        ),
    }


def _fetch_ie1_source(url: str, dest: Path) -> None:
    if url != POBAL_SA_QUERY:
        _stream_to(url, dest, retries=1)
        return

    # The ArcGIS service caps responses. Request attributes only, in stable
    # OBJECTID order, and keep the published ID as text (leading zeros).
    page_size = 1000
    with requests.Session() as session, dest.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=_POBAL_FIELDS, lineterminator="\n", extrasaction="ignore",
        )
        writer.writeheader()
        for offset in range(0, 18_919, page_size):
            params = {
                "where": "1=1",
                "outFields": ",".join(_POBAL_FIELDS),
                "orderByFields": "OBJECTID",
                "returnGeometry": "false",
                "resultOffset": offset,
                "resultRecordCount": page_size,
                "f": "json",
            }
            response = session.get(url, params=params, timeout=(15, 60))
            response.raise_for_status()
            page = response.json()
            if not page.get("features") or page.get("error"):
                raise ValueError(f"Pobal Small Area source failed at offset {offset}")
            writer.writerows(feature.get("attributes", {}) for feature in page["features"])


def _refresh_validated(dest: Path, urls: tuple[str, ...], validate: Callable[[Path], object]) -> Path:
    """Fetch fresh bytes on every invocation, validating before replacing a good snapshot."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as stage:
        downloaded = Path(stage) / dest.name
        for url in urls:
            try:
                _fetch_ie1_source(url, downloaded)
                validate(downloaded)
                digest = _sha256(downloaded)
                downloaded.replace(dest)
                meta = _write_meta(dest, url, {}, None)
                if meta["sha256"] != digest:
                    raise ValueError(f"SHA-256 changed after publishing {dest.name}")
                return dest
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("IE-1 refresh failed for {}: {}", url, exc)
    raise RuntimeError(f"Could not refresh {dest.name}")


def validate_ie1_download(path: Path) -> None:
    """Validate and fingerprint bytes downloaded from the primary publisher URL."""
    urls, validate = ie1_sources()[path.name]
    validate(path)
    _write_meta(path, urls[0], {}, None)


def verified_ie1_file(path: Path) -> Path | None:
    if not path.is_file():
        return None
    meta = read_meta(path)
    if not meta or meta.get("sha256") != _sha256(path):
        raise ValueError(f"Missing or mismatched IE-1 SHA-256 for {path}")
    return path


def verified_ie1_or_fallback(path: Path, fallback: Path) -> Path:
    """Return verified IE-1 file, falling back to `fallback` if IE-1 is missing or fails hash."""
    try:
        verified = verified_ie1_file(path)
    except ValueError as exc:
        if fallback.is_file():
            logger.warning("IE-1 verification failed for {} ({}); falling back to {}", path.name, exc, fallback.name)
            return fallback
        raise
    return verified if verified is not None else fallback


def download_cso_saps(raw_dir: Path) -> Path | None:
    name = "saps_2022_ie1.csv"
    path = raw_dir / "ireland" / name
    try:
        return _refresh_validated(path, *ie1_sources()[name])
    except RuntimeError:
        return verified_ie1_file(path)


def download_ie1_inputs(raw_dir: Path, *, include_saps: bool = True) -> dict[str, Path]:
    """Refresh all IE-1 sources, retaining verified snapshots on a failed refresh."""
    from aequitas.ireland.air_quality import download_air_quality, find_eea_rimm_rasters

    paths = {}
    for name, source in ie1_sources().items():
        if name == "airquality_ie_2022_stations.csv":
            continue
        if not include_saps and name == "saps_2022_ie1.csv":
            continue
        path = raw_dir / "ireland" / name
        try:
            paths[name] = _refresh_validated(path, *source)
        except RuntimeError:
            if verified_ie1_file(path) is not None:
                paths[name] = path

    aq_paths = download_air_quality(raw_dir)
    if aq_paths:
        for p in aq_paths.values():
            paths[p.name] = p
    else:
        for p in find_eea_rimm_rasters(raw_dir).values():
            paths[p.name] = p
        for candidate in (
            "eea_pm25_2022.tif",
            "eea_no2_2022.tif",
            "epa_pm25_2022.tif",
            "epa_no2_2022.tif",
            "airquality_ie_2022_stations.csv",
        ):
            p = raw_dir / "ireland" / candidate
            if verified_ie1_file(p) is not None:
                paths[p.name] = p
    return paths


def tfi_gtfs_path(raw_dir: Path) -> Path | None:
    p = raw_dir / "tfi" / "GTFS_All.zip"
    return p if p.exists() else None


def download_ireland_counties(raw_dir: Path, public_boundaries: Path | None = None) -> Path | None:
    """Fetch official county polygons and write frontend/public/boundaries if given."""
    dest = raw_dir / "ireland" / "counties_2019.geojson"
    try:
        if not (dest.exists() and dest.stat().st_size > 10_000):
            _try_urls(IRELAND_COUNTY_GEOJSON_URLS, dest, min_bytes=10_000)
    except RuntimeError as exc:
        logger.warning("County polygons not downloaded: {}", exc)
        return None
    if public_boundaries is None:
        return dest
    try:
        import json

        raw = json.loads(dest.read_text(encoding="utf-8"))
        features = []
        for feat in raw.get("features") or []:
            props = feat.get("properties") or {}
            keys = {str(k).lower(): k for k in props}
            name = None
            for cand in ("county", "english", "nameenglish", "counties", "name"):
                if cand in keys:
                    name = str(props[keys[cand]])
                    break
            if not name:
                continue
            slug = slug_county(name)
            feat["properties"] = {
                "COUNTY_SLUG": slug,
                "COUNTY": name.replace("County ", "").title(),
                "county": name.replace("County ", "").title(),
            }
            features.append(feat)
        out = {"type": "FeatureCollection", "features": features}
        public_boundaries.parent.mkdir(parents=True, exist_ok=True)
        public_boundaries.write_text(json.dumps(out), encoding="utf-8")
        logger.info("Wrote {} county polygons → {}", len(features), public_boundaries)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not rewrite county geojson: {}", exc)
    return dest
