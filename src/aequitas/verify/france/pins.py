"""Verifier-owned pins for France raw inputs.

Values come from docs/plan/countries/france.md and the pinned snapshot receipt
data/raw/france/fr1_iris_polygons_2154.parquet.source.json. They are not
imported from production code.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

IRIS_POLYGONS_FILE = "fr1_iris_polygons_2154.parquet"
IRIS_POLYGONS_RECEIPT = f"{IRIS_POLYGONS_FILE}.source.json"
IGN_IRIS_EDITION = "2025-01-01"
IGN_IRIS_ARCHIVE_URL = (
    "https://data.geopf.fr/telechargement/download/CONTOURS-IRIS/"
    "CONTOURS-IRIS_3-0__GPKG_LAMB93_FXX_2025-01-01/"
    "CONTOURS-IRIS_3-0__GPKG_LAMB93_FXX_2025-01-01.7z"
)
IGN_IRIS_ARCHIVE_SHA256 = "6d0dc95116e4bf53a30cffa380b40c1fe268a2bf653818bb277d4b819d43c06d"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def check_iris_polygons(raw: Path) -> dict:
    """Return the polygon receipt; raise ValueError unless it binds the pinned IGN archive."""
    polygons = raw / IRIS_POLYGONS_FILE
    receipt_path = raw / IRIS_POLYGONS_RECEIPT
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{IRIS_POLYGONS_RECEIPT}: unreadable receipt ({exc})") from exc
    if not isinstance(receipt, dict):
        raise ValueError(f"{IRIS_POLYGONS_RECEIPT}: receipt is not a JSON object")
    expected = {
        "edition": IGN_IRIS_EDITION,
        "url": IGN_IRIS_ARCHIVE_URL,
        "archive_sha256": IGN_IRIS_ARCHIVE_SHA256,
    }
    for key, value in expected.items():
        if receipt.get(key) != value:
            raise ValueError(
                f"{IRIS_POLYGONS_RECEIPT}: {key}={receipt.get(key)!r} is "
                f"not the pinned IGN CONTOURS-IRIS edition {IGN_IRIS_EDITION} ({key}={value!r})"
            )
    actual = _sha256(polygons)
    if receipt.get("parquet_sha256") != actual:
        raise ValueError(
            f"{IRIS_POLYGONS_FILE}: SHA-256 {actual} does not match the receipt "
            f"parquet_sha256 {receipt.get('parquet_sha256')!r}"
        )
    return receipt
