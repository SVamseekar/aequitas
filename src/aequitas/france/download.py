"""£0 download helpers for NAP GTFS, IGN IRIS, F-EDI, INSEE density / recensement."""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
import requests
from loguru import logger

from aequitas.france.constants import (
    FEDI_IRIS_RESOURCE,
    FILOSOFI_IRIS_CANDIDATES,
    IGN_IRIS_WFS,
    IGN_IRIS_WFS_HITS,
    INSEE_DENSITY_XLSX,
    INSEE_IRIS_POP_ZIP,
    NAP_DATASETS_URL,
    iris_text,
)
from aequitas.ingestion.download import _stream_to, fetch_validated, read_meta

_TIMEOUT = (30, 180)
_WFS_PAGE = 1_000
_UA = {"User-Agent": "Aequitas/0.1 (Wave 9 France pack; research)"}


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(_UA)
    return s


def nap_catalog_path(raw_dir: Path) -> Path:
    return raw_dir / "france" / "nap_gtfs_catalog.json"


def fetch_nap_catalog(raw_dir: Path) -> list[dict]:
    dest = nap_catalog_path(raw_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    logger.info("NAP catalog {}", NAP_DATASETS_URL)
    resp = _session().get(NAP_DATASETS_URL, timeout=(30, 180))
    dest.with_suffix(".json.http.txt").write_text(
        f"{resp.status_code} {len(resp.content)} {NAP_DATASETS_URL}\n", encoding="utf-8"
    )
    resp.raise_for_status()
    data = resp.json()
    slim: list[dict] = []
    for ds in data:
        for res in ds.get("resources") or []:
            fmt = (res.get("format") or "").lower()
            if fmt != "gtfs":
                continue
            slim.append(
                {
                    "dataset_id": ds.get("id"),
                    "title": ds.get("title"),
                    "resource_id": res.get("id"),
                    "resource_title": res.get("title"),
                    "url": res.get("url") or res.get("original_url"),
                    "filesize": res.get("filesize"),
                    "updated": res.get("updated") or res.get("last_update"),
                    "is_available": res.get("is_available"),
                }
            )
    dest.write_text(json.dumps(slim, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info("NAP GTFS resources: {}", len(slim))
    return slim


def download_nap_gtfs(raw_dir: Path, *, limit: int | None = None) -> dict:
    """Download available GTFS zips. Returns merged/skipped counts. Never invents URLs."""
    catalog = fetch_nap_catalog(raw_dir)
    dest_dir = raw_dir / "france" / "nap_gtfs"
    dest_dir.mkdir(parents=True, exist_ok=True)
    log_rows: list[dict] = []
    merged = skipped = 0
    taken = 0
    for rec in catalog:
        if rec.get("is_available") is False:
            skipped += 1
            log_rows.append({**rec, "status": "unavailable"})
            continue
        url = rec.get("url")
        if not url:
            skipped += 1
            log_rows.append({**rec, "status": "no-url"})
            continue
        if limit is not None and taken >= limit:
            skipped += 1
            log_rows.append({**rec, "status": "deferred-limit"})
            continue
        rid = rec.get("resource_id") or rec.get("dataset_id") or taken
        dest = dest_dir / f"{rid}.zip"
        if dest.exists() and dest.stat().st_size > 500 and zipfile.is_zipfile(dest):
            merged += 1
            taken += 1
            log_rows.append({**rec, "status": "cached", "path": str(dest)})
            continue
        try:
            _stream_to(url, dest)
            if dest.stat().st_size < 200 or not zipfile.is_zipfile(dest):
                dest.unlink(missing_ok=True)
                skipped += 1
                log_rows.append({**rec, "status": "not-zip"})
                continue
            merged += 1
            taken += 1
            log_rows.append({**rec, "status": "ok", "bytes": dest.stat().st_size})
        except Exception as exc:  # noqa: BLE001
            skipped += 1
            dest.unlink(missing_ok=True)
            log_rows.append({**rec, "status": f"error:{type(exc).__name__}", "error": str(exc)[:240]})
            logger.warning("NAP skip {} ({})", url, exc)
    summary = {
        "catalog": len(catalog),
        "merged": merged,
        "skipped": skipped,
        "dir": str(dest_dir),
    }
    (raw_dir / "france" / "nap_harvest_log.json").write_text(
        json.dumps({"summary": summary, "rows": log_rows}, indent=2, default=str),
        encoding="utf-8",
    )
    logger.info("NAP harvest merged={} skipped={} catalog={}", merged, skipped, len(catalog))
    return summary


def download_fedi_iris(raw_dir: Path) -> Path:
    dest = raw_dir / "france" / "EDI2021_IRIS_FM.xlsx"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 100_000:
        return dest
    _stream_to(FEDI_IRIS_RESOURCE, dest)
    dest.with_suffix(".xlsx.url.txt").write_text(FEDI_IRIS_RESOURCE + "\n", encoding="utf-8")
    return dest


def download_insee_density(raw_dir: Path) -> Path | None:
    dest = raw_dir / "france" / "grille_densite_7_niveaux_2024.xlsx"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 10_000:
        return dest
    try:
        _stream_to(INSEE_DENSITY_XLSX, dest)
        dest.with_suffix(".xlsx.url.txt").write_text(INSEE_DENSITY_XLSX + "\n", encoding="utf-8")
        return dest
    except Exception as exc:  # noqa: BLE001
        logger.warning("INSEE density failed: {}", exc)
        dest.with_suffix(".xlsx.fail.txt").write_text(str(exc), encoding="utf-8")
        return dest if dest.exists() else None


def download_insee_iris_pop(raw_dir: Path) -> Path | None:
    dest = raw_dir / "france" / "base-ic-evol-struct-pop-2018_csv.zip"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 10_000:
        return dest
    try:
        _stream_to(INSEE_IRIS_POP_ZIP, dest)
        dest.with_suffix(".zip.url.txt").write_text(INSEE_IRIS_POP_ZIP + "\n", encoding="utf-8")
        return dest
    except Exception as exc:  # noqa: BLE001
        logger.warning("INSEE IRIS pop failed: {}", exc)
        dest.with_suffix(".zip.fail.txt").write_text(str(exc), encoding="utf-8")
        return dest if dest.exists() else None


def download_filosofi_iris(raw_dir: Path) -> Path | None:
    dest_dir = raw_dir / "france"
    dest_dir.mkdir(parents=True, exist_ok=True)
    log = []
    for url in FILOSOFI_IRIS_CANDIDATES:
        dest = dest_dir / Path(url).name
        try:
            _stream_to(url, dest)
            log.append({"url": url, "status": "ok", "bytes": dest.stat().st_size})
            dest.with_suffix(".xlsx.url.txt").write_text(url + "\n", encoding="utf-8")
            (dest_dir / "filosofi_try.json").write_text(json.dumps(log, indent=2), encoding="utf-8")
            return dest
        except Exception as exc:  # noqa: BLE001
            log.append({"url": url, "status": type(exc).__name__, "error": str(exc)[:240]})
            dest.unlink(missing_ok=True)
    (dest_dir / "filosofi_try.json").write_text(json.dumps(log, indent=2), encoding="utf-8")
    logger.info("Filosofi IRIS not free at tried URLs — d5 omit unless later file appears")
    return None


def download_iris_wfs(raw_dir: Path, *, refresh_grid: bool = True) -> Path:
    """Build the raw origin table read by the France processing pipeline."""
    import geopandas as gpd

    from aequitas.france.demographics import read_filosofi_population_grid, weighted_iris_origins

    dest = raw_dir / "france" / "iris_centroids.parquet"
    dest.parent.mkdir(parents=True, exist_ok=True)
    legacy = dest.with_name("iris_centroids_vertex_mean.parquet")
    download_fr1_sources(raw_dir, ["filosofi_200m_2021"], refresh_grid=refresh_grid)
    grid = dest.parent / FR1_SOURCES["filosofi_200m_2021"]["file"]
    polygons = download_iris_polygons_wfs(raw_dir)
    with TemporaryDirectory(dir=dest.parent) as temporary:
        if not legacy.exists():
            staged_legacy = Path(temporary) / legacy.name
            if dest.exists():
                shutil.copy2(dest, staged_legacy)
            else:
                _download_vertex_mean_origins(staged_legacy)
                staged_legacy.with_suffix(".parquet.url.txt").replace(
                    legacy.with_suffix(".parquet.url.txt")
                )
            staged_legacy.replace(legacy)
        origins = weighted_iris_origins(
            pd.read_parquet(legacy), gpd.read_parquet(polygons), read_filosofi_population_grid(grid)
        )
        staged = Path(temporary) / dest.name
        origins.to_parquet(staged, index=False)
        staged.replace(dest)
    logger.info("Weighted IRIS origins: {}", origins["origin_method"].value_counts().to_dict())
    return dest


def _download_vertex_mean_origins(dest: Path) -> None:
    """Fetch the IGN WFS vertex means for areas without any grid weights."""
    sess = _session()
    hits = sess.get(IGN_IRIS_WFS_HITS, timeout=_TIMEOUT)
    n_matched = None
    try:
        # numberMatched="49386"
        text = hits.text
        if "numberMatched=" in text:
            n_matched = int(text.split("numberMatched=\"")[1].split("\"")[0])
    except Exception:  # noqa: BLE001
        n_matched = None
    logger.info("IGN WFS hits HTTP {} numberMatched={}", hits.status_code, n_matched)
    frames: list[pd.DataFrame] = []
    start = 0
    while True:
        url = f"{IGN_IRIS_WFS}&COUNT={_WFS_PAGE}&STARTINDEX={start}"
        logger.info("WFS IRIS start={}", start)
        resp = sess.get(url, timeout=_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json()
        feats = payload.get("features") or []
        if not feats:
            break
        rows = []
        for f in feats:
            props = f.get("properties") or {}
            geom = f.get("geometry") or {}
            lat = lon = None
            coords = geom.get("coordinates")
            if coords:
                # MultiPolygon — average first ring vertices (cheap centroid)
                ring = coords
                while isinstance(ring, list) and ring and isinstance(ring[0], list) and not isinstance(ring[0][0], (int, float)):
                    ring = ring[0]
                if ring and isinstance(ring[0], (list, tuple)):
                    xs = [p[0] for p in ring if isinstance(p, (list, tuple)) and len(p) >= 2]
                    ys = [p[1] for p in ring if isinstance(p, (list, tuple)) and len(p) >= 2]
                    if xs and ys:
                        lon = float(sum(xs) / len(xs))
                        lat = float(sum(ys) / len(ys))
            rows.append(
                {
                    "iris_code": iris_text(props.get("code_iris")),
                    "com": str(props.get("code_insee") or ""),
                    "name": props.get("nom_iris") or props.get("nom_commune"),
                    "commune_name": props.get("nom_commune"),
                    "type_iris": props.get("type_iris"),
                    "lat": lat,
                    "lon": lon,
                }
            )
        frames.append(pd.DataFrame(rows))
        if len(feats) < _WFS_PAGE:
            break
        start += _WFS_PAGE
        if start > 80_000:
            break
    if not frames:
        raise RuntimeError("IGN WFS returned no IRIS")
    out = pd.concat(frames, ignore_index=True).drop_duplicates("iris_code")
    out.to_parquet(dest, index=False)
    dest.with_suffix(".parquet.url.txt").write_text(
        f"{IGN_IRIS_WFS}\nhits={n_matched} rows={len(out)}\n", encoding="utf-8"
    )
    logger.info("IRIS centroids {} (WFS matched {})", len(out), n_matched)


def download_region_geojson(raw_dir: Path, public_boundaries: Path | None = None) -> Path | None:
    dest = raw_dir / "france" / "regions.geojson"
    url = "https://raw.githubusercontent.com/gregoiredavid/france-geojson/master/regions-version-simplifiee.geojson"
    if dest.exists() and dest.stat().st_size > 2_000:
        _copy_public(dest, public_boundaries)
        return dest
    try:
        _stream_to(url, dest)
        dest.with_suffix(".geojson.url.txt").write_text(url + "\n", encoding="utf-8")
        _copy_public(dest, public_boundaries)
        return dest
    except Exception as exc:  # noqa: BLE001
        logger.warning("Région geojson failed: {}", exc)
        return dest if dest.exists() else None


def _copy_public(src: Path, public_boundaries: Path | None) -> None:
    if public_boundaries is None:
        return
    public_boundaries.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, public_boundaries)


def write_download_manifest(raw_dir: Path, facts: dict) -> Path:
    dest = raw_dir / "france" / "phase0_counts.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(facts, indent=2, default=str), encoding="utf-8")
    return dest


# --- FR-1: geography, 2023 census and socio-economic sources ----------------------------------

_MELODI = "https://api.insee.fr/melodi/file/{ds}/{ds}_2023_CSV_FR"
_INSEE_FILO = "https://www.insee.fr/fr/statistiques/fichier/8229323/BASE_TD_FILO_IRIS_2021_{part}_CSV.zip"
_DREES_APL = (
    "https://data.drees.solidarites-sante.gouv.fr/api/explore/v2.1/catalog/datasets/"
    "530_l-accessibilite-potentielle-localisee-apl/attachments/"
    "indicateur_d_apl_aux_medecins_generalistes_xlsx"
)
_SSMSI_CRIME = (
    "https://static.data.gouv.fr/resources/bases-statistiques-communale-departementale-et-regionale-"
    "de-la-delinquance-enregistree-par-la-police-et-la-gendarmerie-nationales/20260709-120017/"
    "donnee-comm-data.gouv-parquet-2025-geographie2026-produit-le2026-06-25.parquet"
)
_LOV2 = "Licence Ouverte v2.0"
# key -> file name, official URL, licence, vintage, kind. url None = a file kept from an earlier
# harvest whose exact URL could not be re-verified; the manifest records that explicitly.
FR1_SOURCES: dict[str, dict] = {
    "population_2023": dict(
        file="fr1_population_2023_melodi.zip", url=_MELODI.format(ds="DS_RP_POPULATION_PRINC_IRIS"),
        licence=_LOV2, vintage="RP 2023, IRIS geography", kind="zip"),
    "population_communes_2023": dict(
        file="fr1_population_communes_2023_melodi.zip",
        url="https://api.insee.fr/melodi/file/DS_RP_POPULATION_PRINC/DS_RP_POPULATION_PRINC_2023_CSV_FR",
        licence=_LOV2, vintage="RP 2023, commune grain (sanity totals for the IRIS file)", kind="zip"),
    "employment_2023": dict(
        file="fr1_employment_2023_melodi.zip", url=_MELODI.format(ds="DS_RP_EMPLOI_LR_PRINC_IRIS"),
        licence=_LOV2, vintage="RP 2023, IRIS geography", kind="zip"),
    "activity_2023": dict(
        file="fr1_activity_2023_melodi.zip", url=_MELODI.format(ds="DS_RP_ACTIVITE_PRINC_IRIS"),
        licence=_LOV2, vintage="RP 2023, IRIS geography", kind="zip"),
    "housing_2023": dict(
        file="fr1_housing_2023_melodi.zip", url=_MELODI.format(ds="DS_RP_LOGEMENT_PRINC_IRIS"),
        licence=_LOV2, vintage="RP 2023, IRIS geography", kind="zip"),
    "filosofi_disp_2021": dict(
        file="fr1_filosofi_disposable_2021.zip", url=_INSEE_FILO.format(part="DISP"),
        licence=_LOV2, vintage="Filosofi 2021 (IRIS)", kind="zip"),
    "fedi_2021": dict(
        file="fr1_fedi_2021.xlsx", url=FEDI_IRIS_RESOURCE, licence=_LOV2,
        vintage="F-EDI 2021, IRIS 01.01.2023", kind="file"),
    "filosofi_200m_2021": dict(
        file="fr1_filosofi_200m_2021.zip",
        url="https://www.insee.fr/fr/statistiques/fichier/8735162/Filosofi2021_carreaux_200m_csv.zip",
        licence=_LOV2, vintage="Filosofi 2021, 200 m grid, published 2026-02-12", kind="zip"),
    "cog_commune_2025": dict(
        file="fr1_cog_2025.csv", url="https://www.insee.fr/fr/statistiques/fichier/8377162/v_commune_2025.csv",
        licence=_LOV2, vintage="COG 01.01.2025", kind="file"),
    "cog_movements_2026": dict(
        file="fr1_cog_movements_2026.csv", url=None, licence=_LOV2, vintage="COG 2026 mouvements", kind="file"),
    "density_2025": dict(
        file="fr1_density_2025.xlsx", url=None, licence=_LOV2, kind="file",
        vintage="INSEE grille de densité 2025 (https://www.insee.fr/fr/information/8391822)"),
    "cog_movements_2025": dict(
        file="fr1_cog_movements_2025.csv",
        url="https://www.insee.fr/fr/statistiques/fichier/8377162/v_mvt_commune_2025.csv",
        licence=_LOV2, vintage="COG mouvements to 01.01.2025", kind="file"),
    "bpe_counts_2025": dict(
        file="fr1_bpe_counts_2025.zip", url=None, licence=_LOV2, kind="zip",
        vintage="INSEE BPE 2025 counts by IRIS (Mélodi ds_bpe_iris_2025_geo_2025.csv)"),
    "bpe_labels_2025": dict(
        file="fr1_bpe_labels_2025.zip", url="https://api.insee.fr/melodi/file/DS_BPE/DS_BPE_2025_CSV_FR",
        licence=_LOV2, vintage="INSEE BPE 2025 (code labels)", kind="zip"),
    "apl_gp": dict(
        file="fr1_apl.xlsx", url=_DREES_APL, licence=_LOV2, vintage="DREES APL médecins généralistes 2022-2024",
        kind="file"),
    "crime_2025": dict(
        file="fr1_crime_2025.parquet", url=_SSMSI_CRIME, licence=_LOV2, vintage="SSMSI 2025, geography 2026",
        kind="file"),
}


def _sha256_file(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _fetch_resumable(url: str, dest: Path, *, block: int = 4 << 20, retries: int = 12) -> None:
    """Download in fixed Range blocks, each on its own connection.

    INSEE's Mélodi gateway cuts a connection after roughly 8 MiB and sometimes ignores resume
    offsets, so one long GET (requests or curl -C -) never completes; 4 MiB blocks do.
    """
    import time

    part = dest.with_suffix(dest.suffix + ".part")
    part.unlink(missing_ok=True)
    total: int | None = None
    offset = 0
    while total is None or offset < total:
        last: Exception | None = None
        for attempt in range(retries):
            try:
                response = requests.get(
                    url, headers={**_UA, "Accept-Encoding": "identity",
                                  "Range": f"bytes={offset}-{offset + block - 1}"},
                    timeout=(30, 60),
                )
                if response.status_code == 200 and offset == 0 and len(response.content) <= block:
                    chunk, total = response.content, len(response.content)  # server sent everything
                elif response.status_code == 206:
                    total = int(response.headers["Content-Range"].rsplit("/", 1)[1])
                    chunk = response.content
                else:
                    raise RuntimeError(f"HTTP {response.status_code}")
                if not chunk:
                    raise RuntimeError("empty block")
                break
            except (requests.RequestException, RuntimeError, KeyError, ValueError) as exc:
                last = exc
                time.sleep(min(2 ** attempt, 20))
        else:
            raise RuntimeError(f"download of {url} stalled at byte {offset}: {last}")
        with part.open("ab") as handle:
            handle.write(chunk)
        offset += len(chunk)
    part.replace(dest)


def _valid_fr1_file(path: Path, kind: str) -> bool:
    if not path.exists() or path.stat().st_size < 1_000:
        return False
    if kind == "zip":
        try:
            with zipfile.ZipFile(path) as archive:
                return archive.testzip() is None
        except zipfile.BadZipFile:
            return False
    if path.suffix == ".parquet":
        try:
            import pyarrow.parquet as pq

            pq.ParquetFile(path)
            return True
        except Exception:  # noqa: BLE001
            return False
    return True


def download_fr1_sources(
    raw_dir: Path, keys: list[str] | None = None, *, refresh_grid: bool = True
) -> Path:
    """Fetch or verify the FR-1 inputs and write their provenance to ``fr1_manifest.json``.

    The population grid uses the shared validated refresh. Other complete files are reused.
    """
    folder = raw_dir / "france"
    folder.mkdir(parents=True, exist_ok=True)
    manifest_path = folder / "fr1_manifest.json"
    manifest = json.loads(manifest_path.read_text("utf-8")) if manifest_path.exists() else {}
    for key in keys or FR1_SOURCES:
        spec = FR1_SOURCES[key]
        dest = folder / spec["file"]
        status = "present"
        if key == "filosofi_200m_2021":
            result = fetch_validated(
                spec["url"], dest, refresh=refresh_grid, min_bytes=80_000_000, stamp="2021"
            )
            status = "downloaded" if result.changed else "present"
        elif not _valid_fr1_file(dest, spec["kind"]):
            if spec["url"] is None:
                manifest[key] = {**spec, "status": "missing", "sha256": None}
                continue
            _fetch_resumable(spec["url"], dest)
            if not _valid_fr1_file(dest, spec["kind"]):
                raise RuntimeError(f"{key}: downloaded file failed validation")
            status = "downloaded"
        manifest[key] = {**spec, "status": status, "bytes": dest.stat().st_size,
                         "sha256": _sha256_file(dest), "checked": pd.Timestamp.now().date().isoformat()}
        if key == "filosofi_200m_2021":
            meta = read_meta(dest) or {}
            manifest[key].update(
                fetched_at=meta.get("fetched_at"), last_modified=meta.get("last_modified")
            )
        if spec["url"] is None:
            manifest[key]["url_note"] = "file kept from earlier harvest; exact official URL not re-verifiable"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest_path


def download_iris_polygons_wfs(raw_dir: Path) -> Path:
    """Page IGN CONTOURS-IRIS polygons in Lambert-93 (EPSG:2154) into one parquet."""
    import geopandas as gpd

    dest = raw_dir / "france" / "fr1_iris_polygons_2154.parquet"
    if dest.exists() and dest.stat().st_size > 1_000_000:
        return dest
    session = _session()
    frames, start = [], 0
    while True:
        url = f"{IGN_IRIS_WFS}&srsName=EPSG:2154&SORTBY=code_iris&COUNT={_WFS_PAGE}&STARTINDEX={start}"
        for attempt in range(6):
            try:
                response = session.get(url, timeout=_TIMEOUT)
                response.raise_for_status()
                features = response.json().get("features") or []
                break
            except (requests.RequestException, ValueError) as exc:
                logger.warning("IRIS WFS page {} attempt {}: {}", start, attempt + 1, exc)
                if attempt == 5:
                    raise
        if not features:
            break
        frames.append(gpd.GeoDataFrame.from_features(features, crs=2154)[["code_iris", "code_insee", "geometry"]])
        if len(features) < _WFS_PAGE:
            break
        start += _WFS_PAGE
    if not frames:
        raise RuntimeError("IGN WFS returned no IRIS polygons")
    out = pd.concat(frames, ignore_index=True).drop_duplicates("code_iris")
    gpd.GeoDataFrame(out, geometry="geometry", crs=2154).to_parquet(dest)
    dest.with_suffix(".parquet.url.txt").write_text(f"{IGN_IRIS_WFS}\nrows={len(out)}\n", encoding="utf-8")
    return dest
