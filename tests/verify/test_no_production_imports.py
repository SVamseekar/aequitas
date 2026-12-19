"""The France verifier never imports production France code (RULES: verifier independence)."""

import ast
import hashlib
import json
from pathlib import Path

import pytest

import aequitas.verify.france as verifier
from aequitas.verify.france import pins

PACKAGE = Path(verifier.__file__).parent
FORBIDDEN = "aequitas.france"


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def test_france_verifier_has_no_production_imports() -> None:
    offenders = [
        f"{path.relative_to(PACKAGE)}: {name}"
        for path in sorted(PACKAGE.rglob("*.py"))
        for name in _imports(path)
        if name == FORBIDDEN or name.startswith(f"{FORBIDDEN}.")
    ]
    assert offenders == []


def test_france_verifier_text_has_no_production_imports() -> None:
    offenders = [
        str(path.relative_to(PACKAGE))
        for path in sorted(PACKAGE.rglob("*.py"))
        if f"from {FORBIDDEN}" in path.read_text(encoding="utf-8")
        or f"import {FORBIDDEN}" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def _pinned(raw: Path, **overrides: str) -> None:
    (raw / pins.IRIS_POLYGONS_FILE).write_bytes(b"polygons")
    receipt = {
        "edition": pins.IGN_IRIS_EDITION,
        "url": pins.IGN_IRIS_ARCHIVE_URL,
        "archive_sha256": pins.IGN_IRIS_ARCHIVE_SHA256,
        "parquet_sha256": hashlib.sha256(b"polygons").hexdigest(),
    }
    receipt.update(overrides)
    (raw / pins.IRIS_POLYGONS_RECEIPT).write_text(json.dumps(receipt), encoding="utf-8")


def test_iris_pin_accepts_bound_receipt(tmp_path: Path) -> None:
    _pinned(tmp_path)
    assert pins.check_iris_polygons(tmp_path)["edition"] == "2025-01-01"


@pytest.mark.parametrize("key", ["edition", "url", "archive_sha256"])
def test_iris_pin_rejects_other_archive(tmp_path: Path, key: str) -> None:
    _pinned(tmp_path, **{key: "other"})
    with pytest.raises(ValueError, match="not the pinned IGN CONTOURS-IRIS edition"):
        pins.check_iris_polygons(tmp_path)


def test_iris_pin_rejects_changed_parquet(tmp_path: Path) -> None:
    _pinned(tmp_path, parquet_sha256="0" * 64)
    with pytest.raises(ValueError, match="does not match the receipt"):
        pins.check_iris_polygons(tmp_path)
