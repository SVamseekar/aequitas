"""Refresh and archive official inputs for the France carbon and air-quality exhibits."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import time
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any
from zipfile import BadZipFile, ZipFile, is_zipfile

import pandas as pd
import requests
from loguru import logger
from rasterio.errors import RasterioIOError

from aequitas.core.datastore import _directory_lock
from aequitas.france.constants import COG_GEOGRAPHY_YEAR
from aequitas.france.environment import (
    _COMMUNE_CODE,
    INERIS_YEAR,
    read_cog_movements,
    read_eea_pm25,
    read_ineris_pm25,
)
from aequitas.france.policy_sources import ADEME_BASE_CARBONE_PAGE
from aequitas.france.process import ARRONDISSEMENT_PARENT

ADEME_API = "https://data.ademe.fr/data-fair/api/v1/datasets/base-carboner/lines"
ADEME_ID = "Identifiant_de_l'élément"
ADEME_BUS_ID = "43739"
ADEME_CAR_ID = "43807"
ADEME_FACTORS = {
    ADEME_BUS_ID: "kgCO2e/passager.km",
    "27998": "kgCO2e/passager.km",
    "27999": "kgCO2e/passager.km",
    "28000": "kgCO2e/passager.km",
    "43740": "kgCO2e/passager.km",
    "43791": "kgCO2e/km",
    ADEME_CAR_ID: "kgCO2e/passager.km",
}
ADEME_QUERY = {f"{ADEME_ID}_in": ",".join(ADEME_FACTORS), "Type_Ligne_eq": "Elément", "size": 20}

# Latest annual PM2.5 entry in EEA's Datahub series (interim 2025, published May 2026).
EEA_PAGE = (
    "https://www.eea.europa.eu/en/datahub/datahubitem-view/938bea70-07fc-47e9-8559-8a09f7f92494"
)
EEA_DOWNLOAD = "https://sdi.eea.europa.eu/data/078c8f19-b11e-414e-bb2e-f33c061ea958"
EEA_YEAR = 2025
INERIS_SLUG = "concentration-de-polluants-dans-lair"
INERIS_PAGE = f"https://www.data.gouv.fr/datasets/{INERIS_SLUG}"
INERIS_API = f"https://www.data.gouv.fr/api/1/datasets/{INERIS_SLUG}/"
INERIS_FILENAME = "concentration-de-polluants-dans-l-air-commune.csv"
COG_DATASET = "cog_movements"
COG_PAGE = "https://www.insee.fr/fr/information/8377162"
COG_DOWNLOAD = (
    f"https://www.insee.fr/fr/statistiques/fichier/8377162/v_mvt_commune_{COG_GEOGRAPHY_YEAR}.csv"
)
COMMUNE_AREAS_PAGE = "https://www.insee.fr/fr/statistiques/8205247"
COMMUNE_AREAS_DOWNLOAD = (
    "https://www.insee.fr/fr/statistiques/fichier/8205247/base-cc-serie-historique-2021_csv.zip"
)
COMMUNE_AREAS_DATASET = "commune_areas"
COMMUNE_AREAS_FILENAME = "fr1_commune_areas_2024.csv"


def parse_ademe(raw: bytes) -> dict[str, dict[str, Any]]:
    """Validate exactly one active emission total with the expected unit per requested ID."""
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ValueError("ADEME response has no results")
    factors = {}
    for row in payload["results"]:
        if not isinstance(row, dict):
            raise ValueError("Expected an ADEME emission factor object")
        factor_id = str(row.get(ADEME_ID))
        if factor_id not in ADEME_FACTORS or factor_id in factors:
            raise ValueError(f"Unexpected or duplicate ADEME factor ID {factor_id}")
        unit = row.get("Unité_français")
        if (
            unit != ADEME_FACTORS[factor_id]
            or row.get("Type_Ligne") != "Elément"
            or row.get("Type_de_l'élément") != "Facteur d'émission"
            or not str(row.get("Statut_de_l'élément")).startswith("Valide")
        ):
            raise ValueError(f"Invalid ADEME factor type, status or unit for ID {factor_id}")
        value = row.get("Total_poste_non_décomposé")
        if (
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(f"Invalid ADEME emission total for ID {factor_id}")
        modified = date.fromisoformat(row.get("Date_de_modification") or "")
        name = row.get("Nom_base_français")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Missing ADEME element label for ID {factor_id}")
        parts = [name, row.get("Nom_attribut_français"), row.get("Nom_frontière_français")]
        factors[factor_id] = {
            "kg_co2e": value,
            "unit": unit,
            "modified_at": modified.isoformat(),
            "validity": row.get("Période_de_validité"),
            "label": " — ".join(
                part.strip() for part in parts if isinstance(part, str) and part.strip()
            ),
        }
    if factors.keys() != ADEME_FACTORS.keys() or payload.get("total") != len(ADEME_FACTORS):
        raise ValueError("Incomplete ADEME factor response")
    return factors


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _publish_snapshot(
    folder: Path, path: Path, source: dict[str, Any], suffix: str, *,
    derived_csv: Path | None = None,
) -> dict[str, Any]:
    """Publish the pointer only after the complete validated payload has been archived."""
    fetched_at = datetime.now(UTC).isoformat()
    digest = _sha256(path)
    name = f"{fetched_at[:10]}-{digest}{suffix}"
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as staging:
        tmp = Path(staging) / name
        shutil.copyfile(path, tmp)
        tmp.replace(folder / name)
        manifest = {**source, "fetched_at": fetched_at, "sha256": digest, "file": name}
        tmp = Path(staging) / "latest.json"
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        if derived_csv is not None:
            derived_csv.replace(folder.parent / derived_csv.name)
        tmp.replace(folder / "latest.json")
    logger.info("Archived {} {} (sha256={})", source["name"], fetched_at, digest)
    return manifest


def archive_ademe(raw_dir: Path, raw: bytes, url: str) -> dict[str, Any]:
    factors = parse_ademe(raw)
    with NamedTemporaryFile() as staged:
        staged.write(raw)
        staged.flush()
        return _publish_snapshot(
            raw_dir / "france" / "ademe",
            Path(staged.name),
            {
                "name": "ADEME Base Carbone / Base Empreinte",
                "url": ADEME_BASE_CARBONE_PAGE,
                "download_url": url,
                "licence": "Licence Ouverte",
                "factor_ids": list(ADEME_FACTORS),
                "factor_labels": {factor_id: row["label"] for factor_id, row in factors.items()},
                "year": max(int(row["modified_at"][:4]) for row in factors.values()),
            },
            ".json",
        )


def archive_pm25(
    raw_dir: Path, path: Path, url: str, *, fallback_reason: str | None = None
) -> dict[str, Any]:
    if fallback_reason:
        read_ineris_pm25(path)
        source = {
            "name": "INERIS",
            "url": INERIS_PAGE,
            "year": INERIS_YEAR,
            "resolution": "commune",
            "licence": "Licence Ouverte",
            "fallback_reason": fallback_reason,
        }
        suffix = ".csv"
    else:
        read_eea_pm25(path)
        source = {
            "name": "European Environment Agency",
            "url": EEA_PAGE,
            "year": EEA_YEAR,
            "resolution": "1 km grid",
            "licence": "CC BY 4.0",
            "interim": True,
        }
        suffix = ".zip" if is_zipfile(path) else ".tif"
    return _publish_snapshot(
        raw_dir / "france" / "pm25", path, {**source, "download_url": url}, suffix
    )


def archive_cog(raw_dir: Path, path: Path, url: str) -> dict[str, Any]:
    read_cog_movements(path)
    return _publish_snapshot(
        raw_dir / "france" / COG_DATASET,
        path,
        {
            "name": "INSEE — Mouvements des communes",
            "url": COG_PAGE,
            "year": COG_GEOGRAPHY_YEAR,
            "download_url": url,
            "licence": "Licence Ouverte",
        },
        ".csv",
    )


def archive_commune_areas(raw_dir: Path, path: Path, url: str) -> dict[str, Any]:
    """Archive the official ZIP and atomically replace the CSV used for merger weights."""
    columns = ["CODGEO", "SUPERF"]
    with ZipFile(path) as archive, archive.open("base-cc-serie-historique-2021.CSV") as stream:
        rows = pd.read_csv(stream, sep=";", usecols=columns, dtype="string")
    rows = rows.loc[~rows["CODGEO"].isin(ARRONDISSEMENT_PARENT)]
    codes = rows["CODGEO"]
    areas = pd.to_numeric(rows["SUPERF"], errors="coerce")
    if (
        rows.empty
        or not codes.str.fullmatch(_COMMUNE_CODE, na=False).all()
        or codes.duplicated().any()
        or not areas.between(0, math.inf, inclusive="neither").fillna(False).all()
    ):
        raise ValueError("Invalid INSEE commune areas")

    folder = raw_dir / "france"
    snapshots = folder / COMMUNE_AREAS_DATASET
    with _directory_lock(snapshots), TemporaryDirectory(dir=folder) as staging:
        csv = Path(staging) / COMMUNE_AREAS_FILENAME
        rows.to_csv(csv, columns=columns, index=False)
        manifest = _publish_snapshot(
            snapshots,
            path,
            {
                "name": "INSEE — Séries historiques en 2021",
                "url": COMMUNE_AREAS_PAGE,
                "download_url": url,
                "licence": "Licence Ouverte v2.0",
                "year": 2024,
                "geography_date": "2024-01-01",
                "unit": "km²",
                "csv_file": COMMUNE_AREAS_FILENAME,
                "csv_sha256": _sha256(csv),
                "row_count": len(rows),
            },
            ".zip",
            derived_csv=csv,
        )
    return manifest


def load_snapshot(raw_dir: Path, dataset: str) -> tuple[Path, dict[str, Any]] | None:
    folder = raw_dir / "france" / dataset
    pointer = folder / "latest.json"
    if not pointer.exists():
        return None
    source = json.loads(pointer.read_text(encoding="utf-8"))
    filename = source["file"]
    if Path(filename).name != filename:
        raise ValueError(f"Invalid {dataset} snapshot filename")
    path = folder / filename
    if _sha256(path) != source["sha256"]:
        raise ValueError(f"Invalid {dataset} snapshot SHA-256")
    if dataset == "ademe" and "factor_labels" not in source:
        # Snapshots archived before labels were recorded still carry the original ADEME rows.
        factors = parse_ademe(path.read_bytes())
        source["factor_labels"] = {factor_id: row["label"] for factor_id, row in factors.items()}
    return path, source


def download_ademe(raw_dir: Path, session: requests.Session) -> dict[str, Any]:
    response = session.get(ADEME_API, params=ADEME_QUERY, timeout=45)
    response.raise_for_status()
    return archive_ademe(raw_dir, response.content, response.url)


def _stream(response: requests.Response, path: Path) -> None:
    response.raise_for_status()
    with path.open("wb") as stream:
        for block in response.iter_content(1024 * 1024):
            stream.write(block)


def download_cog(raw_dir: Path, session: requests.Session) -> dict[str, Any]:
    with TemporaryDirectory() as staged:
        path = Path(staged) / "commune-movements.csv"
        with session.get(COG_DOWNLOAD, stream=True, timeout=(15, 60)) as response:
            _stream(response, path)
            return archive_cog(raw_dir, path, response.url)


def download_commune_areas(raw_dir: Path, session: requests.Session) -> dict[str, Any]:
    with TemporaryDirectory() as staged:
        path = Path(staged) / "commune-areas.zip"
        with session.get(COMMUNE_AREAS_DOWNLOAD, stream=True, timeout=(15, 60)) as response:
            _stream(response, path)
            return archive_commune_areas(raw_dir, path, response.url)


def download_pm25(raw_dir: Path, session: requests.Session) -> dict[str, Any]:
    with TemporaryDirectory() as staged:
        path = Path(staged) / "annual-pm25"
        statuses = []
        for attempt in range(3):
            with session.get(EEA_DOWNLOAD, stream=True, timeout=(15, 120)) as response:
                if response.status_code not in {503, 504}:
                    _stream(response, path)
                    return archive_pm25(raw_dir, path, response.url)
                statuses.append(str(response.status_code))
            if attempt < 2:
                time.sleep(2**attempt)
        reason = (
            f"EEA {EEA_YEAR} grid unavailable after three attempts (HTTP {', '.join(statuses)})."
        )

        response = session.get(INERIS_API, timeout=30)
        response.raise_for_status()
        resources = [
            r
            for r in response.json()["resources"]
            if r.get("format", "").lower() == "csv"
            and r["url"].split("?")[0].endswith(f"/{INERIS_FILENAME}")
        ]
        if not resources:
            raise ValueError("INERIS commune CSV not found in data.gouv.fr catalogue")
        resource = max(resources, key=lambda r: r.get("last_modified") or "")
        with session.get(resource["url"], stream=True, timeout=(15, 120)) as response:
            _stream(response, path)
            return archive_pm25(raw_dir, path, response.url, fallback_reason=reason)


def refresh_environment_sources(raw_dir: Path) -> None:
    """Refresh the optional exhibit inputs independently during the France pack download."""
    with requests.Session() as session:
        for downloader in (download_ademe, download_cog, download_commune_areas, download_pm25):
            try:
                downloader(raw_dir, session)
            except (
                requests.RequestException,
                RasterioIOError,
                BadZipFile,
                ValueError,
                KeyError,
            ) as exc:
                logger.warning(
                    "{} failed; any prior validated snapshot is retained: {}",
                    downloader.__name__,
                    exc,
                )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    downloaders = {
        "ademe": download_ademe,
        "cog": download_cog,
        "commune-areas": download_commune_areas,
        "pm25": download_pm25,
    }
    parser.add_argument("source", choices=downloaders)
    parser.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    args = parser.parse_args()
    with requests.Session() as session:
        downloaders[args.source](args.raw_dir, session)


if __name__ == "__main__":
    main()
