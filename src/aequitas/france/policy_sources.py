"""Downloaders / parsers for FR-5 datasets (Cerema AOM base, ADEME Base Carbone).

Official sources only. No value is ever invented here: a parser that cannot
identify exactly one matching row returns ``None``.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

import pandas as pd
import requests
from loguru import logger

CEREMA_AOM_URL = "https://www.data.gouv.fr/api/1/datasets/r/73d0cdbb-cd5e-48df-8159-386a93d1ceae"
CEREMA_AOM_YEAR = 2026
CEREMA_AOM_LICENCE = "ODbL"

ADEME_BASE_CARBONE_PAGE = "https://data.ademe.fr/datasets/base-carboner"
# data-fair "lines" convention for the dataset above. Not verified in the session that
# wrote this module: fails loudly (raise_for_status) if the endpoint differs.
ADEME_BASE_CARBONE_LINES = "https://data.ademe.fr/data-fair/api/v1/datasets/base-carboner/lines"

QUINET_VAC_URL = (
    "https://www.strategie-plan.gouv.fr/publications/"
    "la-valeur-de-laction-pour-le-climat-une-reference-pour-evaluer-et-agir"
)

_TIMEOUT = (30, 180)
_UA = {"User-Agent": "Aequitas/0.1 (France policy sources; research)"}

# canonical column -> accepted source spellings (compared after _key()).
_AOM_COLUMNS: dict[str, tuple[str, ...]] = {
    "aom_id": ("id_aom", "n_siren_aom", "siren_aom", "code_aom", "aom_id"),
    "aom_name": ("nom_aom", "nom_de_l_aom", "nom_de_laom", "aom", "nom", "aom_name"),
    "forme_juridique": ("forme_juridique", "forme_juridique_aom", "nature_juridique"),
    "vm_taux": ("vm_taux", "taux_vm", "taux_versement_mobilite", "taux_versement_transport"),
    "region": ("region", "nom_region", "reg", "nom_de_la_region"),
    "population_aom": ("population_aom", "population", "pop_aom", "population_totale"),
}


def _key(name: object) -> str:
    s = unicodedata.normalize("NFKD", str(name))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def download_cerema_aom(raw_dir: Path, *, session: requests.Session | None = None) -> Path:
    """Download the Cerema *Base nationale des AOM* (2026, ODbL). Returns the saved path."""
    dest = Path(raw_dir) / "france" / "cerema_aom_2026.bin"
    dest.parent.mkdir(parents=True, exist_ok=True)
    sess = session or requests.Session()
    sess.headers.update(_UA)
    logger.info("Cerema AOM {}", CEREMA_AOM_URL)
    with sess.get(CEREMA_AOM_URL, timeout=_TIMEOUT, stream=True) as resp:
        resp.raise_for_status()
        with dest.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                fh.write(chunk)
    dest.with_suffix(".http.txt").write_text(f"{CEREMA_AOM_URL}\n{CEREMA_AOM_YEAR}\n", encoding="utf-8")
    return dest


def fetch_ademe_base_carbone_lines(
    raw_dir: Path,
    query: str,
    *,
    size: int = 100,
    session: requests.Session | None = None,
) -> Path:
    """Search ADEME Base Carbone lines for ``query`` and save the raw JSON. Returns the path."""
    dest = Path(raw_dir) / "france" / "ademe_base_carbone_lines.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    sess = session or requests.Session()
    sess.headers.update(_UA)
    resp = sess.get(ADEME_BASE_CARBONE_LINES, params={"q": query, "size": size}, timeout=_TIMEOUT)
    resp.raise_for_status()
    dest.write_text(json.dumps(resp.json(), ensure_ascii=False, indent=2), encoding="utf-8")
    return dest


def normalise_aom_table(df: pd.DataFrame) -> pd.DataFrame:
    """Rename Cerema AOM columns to the canonical names used by ``france.policy``.

    Columns not found stay absent (never filled). First matching source column wins.
    """
    by_key = {}
    for col in df.columns:
        by_key.setdefault(_key(col), col)
    rename: dict[str, str] = {}
    for canon, candidates in _AOM_COLUMNS.items():
        for cand in candidates:
            if cand in by_key and by_key[cand] not in rename:
                rename[by_key[cand]] = canon
                break
    out = df[list(rename)].rename(columns=rename).copy()
    if "aom_id" in out:
        out["aom_id"] = out["aom_id"].astype(str).str.strip()
    if "vm_taux" in out:
        out["vm_taux"] = pd.to_numeric(out["vm_taux"].astype(str).str.replace(",", ".", regex=False), errors="coerce")
    return out


def read_cerema_aom(path: Path) -> pd.DataFrame:
    """Read a downloaded Cerema AOM file (CSV, XLSX or ODS) and normalise columns."""
    p = Path(path)
    head = p.read_bytes()[:4]
    if head.startswith(b"PK"):
        engine = "odf" if _is_ods(p) else None
        raw = pd.read_excel(p, engine=engine)
    else:
        raw = pd.read_csv(p, sep=None, engine="python", encoding="utf-8")
    return normalise_aom_table(raw)


def _is_ods(path: Path) -> bool:
    import zipfile

    with zipfile.ZipFile(path) as zf:
        return "mimetype" in zf.namelist() and b"opendocument" in zf.read("mimetype")


def parse_ademe_factor(
    lines: pd.DataFrame,
    *,
    name_contains: str,
    unit_contains: str,
    name_col: str = "Nom_base_français",
    unit_col: str = "Unité_français",
    value_col: str = "Total_poste_non_décomposé",
    to_grams: bool = True,
) -> float | None:
    """Return one Base Carbone factor, or ``None`` unless EXACTLY one row matches.

    ``value_col`` is kgCO2e per ``unit`` in Base Carbone; ``to_grams`` multiplies by 1000.
    Missing columns / zero or several matches / non-numeric value -> ``None``
    (the caller then reports the factor as unavailable, never a guess).
    """
    if not {name_col, unit_col, value_col}.issubset(lines.columns):
        return None
    name = lines[name_col].map(_key)
    unit = lines[unit_col].map(_key)
    hit = lines[name.str.contains(_key(name_contains), regex=False) & unit.str.contains(_key(unit_contains), regex=False)]
    if len(hit) != 1:
        return None
    val = pd.to_numeric(hit[value_col].iloc[0], errors="coerce")
    if pd.isna(val):
        return None
    return float(val) * (1000.0 if to_grams else 1.0)
