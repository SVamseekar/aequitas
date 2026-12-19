"""£0 download helpers for NAP GTFS, IGN IRIS, F-EDI, INSEE density / recensement."""

from __future__ import annotations

import json
import shutil
import zipfile
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import pandas as pd
import requests
from loguru import logger

from aequitas.france.constants import (
    FEDI_IRIS_RESOURCE,
    FILOSOFI_IRIS_CANDIDATES,
    IGN_IRIS_ARCHIVE_BYTES,
    IGN_IRIS_ARCHIVE_FILE,
    IGN_IRIS_ARCHIVE_SHA256,
    IGN_IRIS_ARCHIVE_URL,
    IGN_IRIS_COLUMNS,
    IGN_IRIS_EDITION,
    IGN_IRIS_FEATURES,
    IGN_IRIS_GPKG_LAYER,
    IGN_IRIS_GPKG_MEMBER,
    IGN_IRIS_PRODUCT,
    INSEE_DENSITY_XLSX,
    INSEE_IRIS_POP_ZIP,
    IRIS_POLYGONS_FILE,
    IRIS_POLYGONS_RECEIPT,
    NAP_DATASETS_URL,
    iris_text,
)
from aequitas.ingestion.download import _stream_to, fetch_validated, read_meta

if TYPE_CHECKING:
    import geopandas as gpd

_TIMEOUT = (30, 180)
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


def download_iris_origins(raw_dir: Path, *, refresh_grid: bool = True) -> Path:
    """Build the raw origin table read by the France processing pipeline.

    The legacy vertex-mean table must hold exactly the pinned IRIS polygon codes. A table
    from another IRIS edition is rebuilt from the pinned polygons with the same method.
    """
    from aequitas.france.demographics import read_filosofi_population_grid, weighted_iris_origins

    dest = raw_dir / "france" / "iris_centroids.parquet"
    dest.parent.mkdir(parents=True, exist_ok=True)
    legacy = dest.with_name("iris_centroids_vertex_mean.parquet")
    download_fr1_sources(raw_dir, ["filosofi_200m_2021"], refresh_grid=refresh_grid)
    grid = dest.parent / FR1_SOURCES["filosofi_200m_2021"]["file"]
    download_iris_polygons(raw_dir)
    shapes, _receipt = read_pinned_iris_polygons(dest.parent)
    codes = set(shapes["code_iris"].map(iris_text))
    with TemporaryDirectory(dir=dest.parent) as temporary:
        staged_legacy = Path(temporary) / legacy.name
        if legacy.exists():
            shutil.copy2(legacy, staged_legacy)
        if not staged_legacy.exists() or set(
            pd.read_parquet(staged_legacy, columns=["iris_code"])["iris_code"].map(iris_text)
        ) != codes:
            logger.info("Vertex-mean origins rebuilt from IGN CONTOURS-IRIS {}", IGN_IRIS_EDITION)
            vertex_mean_origins(shapes).to_parquet(staged_legacy, index=False)
            staged_legacy.with_suffix(".parquet.url.txt").write_text(
                f"{IGN_IRIS_ARCHIVE_URL}\nedition={IGN_IRIS_EDITION} rows={len(shapes)}\n",
                encoding="utf-8",
            )
            staged_legacy.with_suffix(".parquet.url.txt").replace(
                legacy.with_suffix(".parquet.url.txt")
            )
        staged_legacy.replace(legacy)
        origins = weighted_iris_origins(
            pd.read_parquet(legacy), shapes, read_filosofi_population_grid(grid)
        )
        staged = Path(temporary) / dest.name
        origins.to_parquet(staged, index=False)
        staged.replace(dest)
    logger.info("Weighted IRIS origins: {}", origins["origin_method"].value_counts().to_dict())
    return dest


def vertex_mean_origins(shapes: pd.DataFrame) -> pd.DataFrame:
    """Mean of the first exterior ring's WGS84 vertices, kept for areas without grid weights.

    This is the method the IGN WFS harvest used: the first polygon's exterior ring, with its
    closing vertex, averaged in longitude and latitude.
    """
    import geopandas as gpd
    import shapely

    frame = gpd.GeoDataFrame(shapes, geometry="geometry").to_crs(4326)
    parts = shapely.get_parts(frame.geometry.array, return_index=True)
    first = pd.Series(range(len(parts[1]))).groupby(parts[1]).first()
    rings = shapely.get_exterior_ring(parts[0][first.to_numpy()])
    xy, owner = shapely.get_coordinates(rings, return_index=True)
    means = pd.DataFrame(xy, columns=["lon", "lat"]).groupby(owner).mean()
    means.index = first.index[means.index]
    means = means.reindex(range(len(frame)))
    named = frame["nom_iris"].fillna("").astype(str).ne("")
    return pd.DataFrame(
        {
            "iris_code": frame["code_iris"].map(iris_text).to_numpy(),
            "com": frame["code_insee"].astype(str).to_numpy(),
            "name": frame["nom_iris"].where(named, frame["nom_commune"]).to_numpy(),
            "commune_name": frame["nom_commune"].to_numpy(),
            "type_iris": frame["type_iris"].to_numpy(),
            "lat": means["lat"].to_numpy(),
            "lon": means["lon"].to_numpy(),
        }
    )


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
    "ign_contours_iris_2025": dict(
        file=IGN_IRIS_ARCHIVE_FILE, url=IGN_IRIS_ARCHIVE_URL, licence=_LOV2, kind="file",
        vintage=f"IGN {IGN_IRIS_PRODUCT}, édition {IGN_IRIS_EDITION} (IRIS geography of RP 2023)"),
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


def _read_pinned_gpkg(archive: Path, workdir: Path) -> gpd.GeoDataFrame:
    """Extract the one GeoPackage of the pinned archive and read its IRIS layer."""
    import geopandas as gpd

    try:
        import py7zr
    except ImportError as exc:  # optional: only needed to rebuild the polygon parquet
        raise RuntimeError(
            "Reading the IGN CONTOURS-IRIS 7z archive needs py7zr. "
            "Run with: uv run --with py7zr ..."
        ) from exc
    with py7zr.SevenZipFile(archive) as source:
        if IGN_IRIS_GPKG_MEMBER not in source.getnames():
            raise RuntimeError(f"{archive.name} has no {IGN_IRIS_GPKG_MEMBER}")
        source.extract(path=workdir, targets=[IGN_IRIS_GPKG_MEMBER])
    return gpd.read_file(workdir / IGN_IRIS_GPKG_MEMBER, layer=IGN_IRIS_GPKG_LAYER)


def pinned_iris_polygons(folder: Path, *, digest: str | None = None) -> dict:
    """Return the receipt of the pinned polygon parquet, or fail if the bytes are not bound.

    The receipt must name the pinned IGN archive (edition, URL, SHA-256) and the SHA-256 of
    the parquet bytes on disk. Anything else is an unpinned IRIS geography.
    """
    receipt_path = folder / IRIS_POLYGONS_RECEIPT
    polygons = folder / IRIS_POLYGONS_FILE
    if not receipt_path.is_file():
        raise ValueError(
            f"{polygons} has no pinned receipt {IRIS_POLYGONS_RECEIPT}. Rebuild it from "
            f"IGN CONTOURS-IRIS {IGN_IRIS_EDITION} with download_iris_polygons."
        )
    receipt = json.loads(receipt_path.read_text("utf-8"))
    if not isinstance(receipt, dict):
        raise ValueError(f"{receipt_path} is not a valid pinned IGN CONTOURS-IRIS receipt.")
    expected = {
        "edition": IGN_IRIS_EDITION,
        "url": IGN_IRIS_ARCHIVE_URL,
        "archive_sha256": IGN_IRIS_ARCHIVE_SHA256,
    }
    wrong = {key: receipt.get(key) for key, value in expected.items() if receipt.get(key) != value}
    if wrong:
        raise ValueError(f"{receipt_path} is not the pinned IGN CONTOURS-IRIS edition: {wrong}")
    digest = digest or _sha256_file(polygons)
    if receipt.get("parquet_sha256") != digest:
        raise ValueError(
            f"{polygons} SHA-256 {digest} differs from its pinned receipt "
            f"{receipt.get('parquet_sha256')}. Rebuild it with download_iris_polygons."
        )
    return receipt


def read_pinned_iris_polygons(folder: Path) -> tuple[gpd.GeoDataFrame, dict]:
    """Read the polygon parquet and its receipt, hashing and reading the same bytes.

    Fails unless the bytes are the pinned IGN CONTOURS-IRIS edition (see
    ``pinned_iris_polygons``). Returns the polygons and the receipt.
    """
    import geopandas as gpd

    with (folder / IRIS_POLYGONS_FILE).open("rb") as source:
        digest = file_digest(source, "sha256").hexdigest()
        receipt = pinned_iris_polygons(folder, digest=digest)
        source.seek(0)
        return gpd.read_parquet(source), receipt


def download_iris_polygons(raw_dir: Path) -> Path:
    """Write the pinned IGN CONTOURS-IRIS 2025-01-01 polygons (EPSG:2154) as one parquet.

    The archive is fetched once, checked against its pinned SHA-256 and recorded in
    ``fr1_manifest.json``. The receipt binds the parquet bytes to that archive.
    """
    import geopandas as gpd

    folder = raw_dir / "france"
    dest = folder / IRIS_POLYGONS_FILE
    try:
        pinned_iris_polygons(folder)
        return dest
    except (ValueError, FileNotFoundError):
        pass
    download_fr1_sources(raw_dir, ["ign_contours_iris_2025"])
    archive = folder / IGN_IRIS_ARCHIVE_FILE
    archive_sha256, archive_bytes = _sha256_file(archive), archive.stat().st_size
    if archive_sha256 != IGN_IRIS_ARCHIVE_SHA256 or archive_bytes != IGN_IRIS_ARCHIVE_BYTES:
        raise RuntimeError(
            f"{archive} is not the pinned IGN CONTOURS-IRIS {IGN_IRIS_EDITION} archive: "
            f"SHA-256 {archive_sha256}, {archive_bytes} bytes"
        )
    with TemporaryDirectory(dir=folder) as temporary:
        shapes = _read_pinned_gpkg(archive, Path(temporary))
        if shapes.crs is None or shapes.crs.to_epsg() != 2154:
            raise RuntimeError(f"IGN CONTOURS-IRIS CRS is {shapes.crs}, expected EPSG:2154")
        codes = shapes["code_iris"].map(iris_text)
        duplicates = int(codes.duplicated().sum())
        if len(shapes) != IGN_IRIS_FEATURES or duplicates:
            raise RuntimeError(
                f"IGN CONTOURS-IRIS {IGN_IRIS_EDITION}: {len(shapes)} features, {duplicates} "
                f"duplicate codes; expected {IGN_IRIS_FEATURES} unique"
            )
        out = shapes.assign(code_iris=codes)[[*IGN_IRIS_COLUMNS, "geometry"]]
        out = gpd.GeoDataFrame(
            out.sort_values("code_iris", kind="stable").reset_index(drop=True),
            geometry="geometry", crs=2154,
        )
        staged = Path(temporary) / dest.name
        out.to_parquet(staged)
        receipt = {
            "product": IGN_IRIS_PRODUCT,
            "edition": IGN_IRIS_EDITION,
            "url": IGN_IRIS_ARCHIVE_URL,
            "archive_file": IGN_IRIS_ARCHIVE_FILE,
            "archive_bytes": IGN_IRIS_ARCHIVE_BYTES,
            "archive_sha256": archive_sha256,
            "member": IGN_IRIS_GPKG_MEMBER,
            "layer": IGN_IRIS_GPKG_LAYER,
            "crs": "EPSG:2154",
            "features": len(out),
            "parquet_sha256": _sha256_file(staged),
            "built": pd.Timestamp.now().date().isoformat(),
        }
        staged_receipt = Path(temporary) / IRIS_POLYGONS_RECEIPT
        staged_receipt.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        staged.replace(dest)
        staged_receipt.replace(folder / IRIS_POLYGONS_RECEIPT)
    dest.with_suffix(".parquet.url.txt").unlink(missing_ok=True)
    logger.info("IGN CONTOURS-IRIS {}: {} polygons", IGN_IRIS_EDITION, len(out))
    return dest
