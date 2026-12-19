"""UTPF *Chiffres clés du transport public 2023* (Oct 2025): per-network table.

The PDF is a paid publication served at an open UTPF URL; it is cited, page by
page, never redistributed in derived form beyond the per-network figures.

Layout facts read from the PDF (spreads; each PDF page carries the whole spread
text, the left page shows the network, population and km columns, the right page
trips to operating spend):

* data spreads: pp. 24-25 (class 1), 28-29 and 30-31 (class 2),
  36-37, 38-39 and 40-41 (class 3). Ratio spreads are not read.
* 150 networks are printed (27 + 54 + 69). The panel is 139 (27 + 51 + 61,
  p. 23 and p. 13). N.S. ("réseau non retenu pour les ratios") networks are
  printed in italics: 12 rows. Troyes is italic, yet the printed class 2 total
  "(51 réseaux)" includes it (its trips close the sum exactly), so
  ``in_class_total`` is italics-off plus Troyes: 139 rows. It means "counted in
  the printed class network count", not "the row values add up to the printed
  total": that is ``total_reconciles``, set per class by ``load_utpf``.
* class 1 (p. 24): the printed "Total Classe 1 (27 réseaux)", repeated on p. 13,
  is not the sum of the 27 printed rows (trips 2,098,920 vs 2,118,376;
  km 530,234 vs 541,880). p. 23 prints "27 réseaux de classe 1 sur 27" and no
  class 1 row is italic, so the PDF does not explain the gap. No cause is
  claimed: rows and total are kept as printed, the gap is not apportioned, and
  the class gets ``total_reconciles`` False with the gap in ``class_total_reason``.
* two vector icons sit left of the figures: "Méthode voyage" (trips mostly from
  ticketing data) and "TCSP". ``modes`` is "tcsp" when the TCSP icon is printed,
  else "bus_only"; ``bus_only`` means "no TCSP icon printed". It mirrors the icon
  and is not a mode census: the print does not apply the icon to every BHNS
  (Metz, Mettis BHNS, has none on p. 30; Lens, BHNS only, has one on p. 24).
* all money in k€, km and trips in thousands, population in thousands. A cell
  printed "ns", or a 0 on an N.S. row, is left empty with ``value_reason``.

``extract_utpf_pdf`` rebuilds ``utpf_2023_networks.csv`` from the PDF (needs
``pdfplumber``: ``uv run --with pdfplumber``). ``load_utpf`` reads the CSV plus
the network -> AOM crosswalk ``network_aom.csv``.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd
from loguru import logger

if TYPE_CHECKING:
    from pdfplumber.page import Page  # extraction-only dependency

UTPF_SUBDIR = Path("schemes") / "utpf"
PDF_NAME = "utpf2025_chiffres_cles_2023.pdf"
NETWORKS_CSV = "utpf_2023_networks.csv"
CROSSWALK_CSV = "network_aom.csv"
# INSEE COG 2026 commune events since 1943 (name changes, mergers); see cog/SOURCE.json.
COG_EVENTS = Path("cog/v_mvt_commune_2026.csv")
# COG event types that create a commune out of another one which keeps existing.
SPLIT_MODS = ("20", "21")

# (left data page, UTPF class). The right page is left + 1.
DATA_SPREADS: tuple[tuple[int, int], ...] = (
    (24, 1),
    (28, 2),
    (30, 2),
    (36, 3),
    (38, 3),
    (40, 3),
)

# Published column order on a data spread (values and their "Var. 2023/2022").
_PRINTED_COLUMNS: tuple[str, ...] = (
    "population_k",
    "population_var",
    "area_km2",
    "area_var",
    "line_length_km",
    "km_produced_k",
    "km_var",
    "trips_k",
    "trips_var",
    "fleet",
    "fleet_var",
    "staff",
    "staff_var",
    "revenue_k_eur",
    "revenue_var",
    "opex_k_eur",
    "opex_var",
)
VALUE_COLUMNS: tuple[str, ...] = (
    "population_k",
    "km_produced_k",
    "trips_k",
    "fleet",
    "revenue_k_eur",
    "opex_k_eur",
)
NETWORK_COLUMNS: tuple[str, ...] = (
    "network",
    "utpf_class",
    *VALUE_COLUMNS,
    "modes",
    "trips_from_ticketing",
    "not_in_panel",
    "in_class_total",
    "page",
    "value_reason",
)
# Italic (N.S.) rows that the printed class total nevertheless includes (see module doc).
ITALIC_IN_CLASS_TOTAL: frozenset[str] = frozenset({"Troyes"})
CROSSWALK_COLUMNS: tuple[str, ...] = (
    "network",
    "aom_siren",
    "aom_name",
    "match_method",
    "aom_reason",
    "shared_aom_networks",
)
MODES = ("tcsp", "bus_only")
_FLAG_COLUMNS: tuple[str, ...] = ("trips_from_ticketing", "not_in_panel", "in_class_total")

# Printed class totals: (networks, km_produced_k, trips_k, page). "Total Classe N
# (n réseaux)" rows on the cited pages, repeated in millions on p. 13.
CLASS_TOTALS: dict[int, tuple[int, int, int, str]] = {
    1: (27, 530_234, 2_098_920, "24-25"),
    2: (51, 233_039, 439_903, "30-31"),
    3: (61, 77_810, 101_611, "40-41"),
}

# Networks the exact-name rule leaves without a SIREN, each with the reason
# found by reading the PDF row and the Cerema base-rt-2026 sheets (2026-12-09).
# ``crosswalk_from_cerema`` fails if the unmatched set and these keys differ.
UNMATCHED_REASONS: dict[str, str] = {
    "Valence / Romans": (
        "'Romans' is Romans-sur-Isère; the exact name 'Romans' hits only homonyms, in "
        "CC Haut Val de Sèvre (200041994) and under a regional AOM (200053767). Cerema "
        "2026 lists Valence and Romans-sur-Isère "
        "under Valence-Romans déplacements (200024818). The INSEE COG 2026 event list "
        "(v_mvt_commune_2026.csv, since 1943) records no commune named 'Romans', so no "
        "official rename links it to Romans-sur-Isère: not split and not assigned."
    ),
    "Berre (Etang de)": (
        "Names the Etang de Berre area, not a commune: p.28 prints 348k people on 906 km2, "
        "far above the commune Berre-l'Étang. Its towns sit in Métropole d'Aix-Marseille-"
        "Provence (200054807), which already holds Marseille, Aix-en-Provence and "
        "Fos-sur-Mer / Salon de Provence; the PDF does not list the area's communes."
    ),
    "Nancy Suburbain": (
        "Not a commune: a suburban network printed apart from 'Nancy' (p.24, Métropole du "
        "Grand Nancy 245400676), with its own 267k people and 296 km2 on p.30. Cerema 2026 "
        "has no AOM or commune of that name, and the PDF does not name its AOM."
    ),
    "Monaco": (
        "Principality of Monaco, outside France (p.38: 35k people, 2 km2). The Cerema 2026 "
        "base lists French AOMs and communes only; no French SIREN exists."
    ),
    "Saint-Jean-De-Luz / Urbain pays basque": (
        "'Saint-Jean-de-Luz' is a member of Syndicat des mobilités Pays Basque - Adour "
        "(256401605), which also holds 'Bayonne' (p.28). 'Urbain pays basque' is a service "
        "label, not a commune, so the network's extent within the syndicate is unknown."
    ),
    "Vierzon": (
        "Cerema 2026 lists Vierzon's AOM as Région Centre-Val de Loire (234500023, for CC "
        "Vierzon-Sologne-Berry). Regional AOMs are excluded by rule: one regional SIREN "
        "covers many unrelated territories."
    ),
}


class UtpfError(ValueError):
    """The UTPF files are missing or inconsistent."""


# --------------------------------------------------------------------------- loader


def load_utpf(raw: Path) -> pd.DataFrame:
    """Per-network UTPF 2023 figures joined to the AOM crosswalk.

    ``raw`` is ``data/raw/france``. Missing values stay ``NA`` with
    ``value_reason``; networks without a single AOM keep ``aom_siren`` NA with
    ``aom_reason``. No row is dropped. Each row also carries its class's
    ``total_reconciles`` and ``class_total_reason`` (``class_reconciliation``).
    """
    folder = Path(raw) / UTPF_SUBDIR
    net_path, xw_path = folder / NETWORKS_CSV, folder / CROSSWALK_CSV
    for path in (net_path, xw_path):
        if not path.is_file():
            raise UtpfError(f"UTPF file missing: {path}")
    nets = pd.read_csv(net_path, dtype=str, keep_default_na=False)
    xw = pd.read_csv(xw_path, dtype=str, keep_default_na=False)
    for frame, cols, path in ((nets, NETWORK_COLUMNS, net_path), (xw, CROSSWALK_COLUMNS, xw_path)):
        missing = [c for c in cols if c not in frame.columns]
        if missing:
            raise UtpfError(f"{path.name}: columns missing {missing}")
    if nets["network"].duplicated().any() or xw["network"].duplicated().any():
        raise UtpfError("UTPF network names must be unique")
    if set(nets["network"]) != set(xw["network"]):
        raise UtpfError("network_aom.csv must list exactly the UTPF networks")

    out = nets.loc[:, list(NETWORK_COLUMNS)].copy()
    for col in VALUE_COLUMNS:
        raw_cells = out[col].replace("", pd.NA)
        numbers = pd.to_numeric(raw_cells, errors="coerce")
        bad = raw_cells.notna() & numbers.isna()
        if bad.any():
            cells = list(zip(out.loc[bad, "network"], raw_cells[bad], strict=True))
            raise UtpfError(f"{col} must be a number or blank: {cells}")
        out[col] = numbers.astype("Float64")
    bad_class = ~out["utpf_class"].isin(["1", "2", "3"])
    if bad_class.any():
        raise UtpfError(f"utpf_class must be 1, 2 or 3: {out.loc[bad_class, 'network'].tolist()}")
    out["utpf_class"] = out["utpf_class"].astype(int)
    for col in _FLAG_COLUMNS:
        bad = ~out[col].isin(["true", "false"])
        if bad.any():
            raise UtpfError(f"{col} must be 'true' or 'false': {out.loc[bad, 'network'].tolist()}")
        out[col] = out[col].eq("true")
    bad_modes = set(out["modes"]) - set(MODES)
    if bad_modes:
        raise UtpfError(f"unknown modes {sorted(bad_modes)}")
    entries = out["value_reason"].map(lambda r: {p.split(":")[0].strip() for p in r.split(";")})
    for col in VALUE_COLUMNS:
        # value_reason is "col: why; col: why"; each missing field needs its own entry.
        unexplained = out[col].isna() & ~entries.map(lambda named, c=col: c in named)
        if unexplained.any():
            raise UtpfError(
                f"{col} missing without a reason naming it: "
                f"{out.loc[unexplained, 'network'].tolist()}"
            )

    xw = xw.loc[:, list(CROSSWALK_COLUMNS)].replace("", pd.NA)
    has_siren, has_reason = xw["aom_siren"].notna(), xw["aom_reason"].notna()
    if (~has_siren & ~has_reason).any():
        bad_rows = xw.loc[~has_siren & ~has_reason, "network"].tolist()
        raise UtpfError(f"networks without AOM or reason: {bad_rows}")
    if (has_siren & has_reason).any():
        bad_rows = xw.loc[has_siren & has_reason, "network"].tolist()
        raise UtpfError(f"networks with both an AOM and a reason: {bad_rows}")
    bad_siren = has_siren & ~xw["aom_siren"].fillna("").str.fullmatch(r"\d{9}")
    if bad_siren.any():
        raise UtpfError(f"aom_siren must be 9 digits: {xw.loc[bad_siren, 'network'].tolist()}")
    out = out.merge(xw, on="network", how="left", validate="one_to_one")
    out = out.merge(class_reconciliation(out, CLASS_TOTALS), on="utpf_class", how="left")
    out["bus_only"] = out["modes"].eq("bus_only")
    out["value_reason"] = out["value_reason"].replace("", pd.NA)
    logger.info(
        "UTPF 2023: {} networks, {} matched to one AOM", len(out), out["aom_siren"].notna().sum()
    )
    return out


def class_reconciliation(
    frame: pd.DataFrame, totals: dict[int, tuple[int, int, int, str]]
) -> pd.DataFrame:
    """Per class: do the ``in_class_total`` rows add up to the printed class total?

    ``totals`` maps class -> (networks, km_produced_k, trips_k, page). Rows and
    totals are printed in whole thousands, so if each is rounded to the nearest
    thousand, n rows can miss the total by at most 0.5 * n + 0.5 from rounding
    alone (derived from the print precision, not a chosen tolerance). A class
    reconciles when the network count matches and km and trips fall within that
    bound. Otherwise ``class_total_reason`` states the gap and claims no cause.
    """
    rows: list[tuple[int, bool, str | None]] = []
    for klass, (n, km, trips, page) in sorted(totals.items()):
        part = frame[frame["utpf_class"].eq(klass) & frame["in_class_total"]]
        bound = 0.5 * len(part) + 0.5
        problems = [f"{len(part)} rows counted against {n} printed"] if len(part) != n else []
        for name, col, printed in (("km", "km_produced_k", km), ("trips", "trips_k", trips)):
            gap = float(part[col].sum()) - printed
            if abs(gap) > bound:
                problems.append(f"{name} {gap:,.0f}k")
        reason = None
        if problems:
            reason = (
                f"Rows counted in the class {klass} total do not add up to the printed total "
                f"(p.{page}), row sum minus printed: " + "; ".join(problems) + ". "
                "The gap is not explained by the PDF; rows and total are kept as printed."
            )
        rows.append((klass, not problems, reason))
    out = pd.DataFrame(rows, columns=["utpf_class", "total_reconciles", "class_total_reason"])
    return out.astype({"total_reconciles": bool, "class_total_reason": "string"})


# --------------------------------------------------------------------------- PDF extraction


@dataclass(frozen=True)
class _Row:
    top: float
    bottom: float
    cells: list[tuple[float, str]]  # (right edge, text)


def _num(text: str) -> str | None:
    """Printed French number ("4 369,0") -> plain decimal text ("4369.0"); else None."""
    digits = text.replace(" ", "").replace(" ", "").replace("\xa0", "")
    return digits.replace(",", ".") if re.fullmatch(r"\d+(,\d+)?", digits) else None


def _merge_cells(words: list[dict[str, Any]], gap: float = 2.5) -> list[tuple[float, str]]:
    """Join words split by thousand spaces ("1 579") into right-aligned cells."""
    cells: list[tuple[float, float, str]] = []
    for w in sorted(words, key=lambda w: w["x0"]):
        if (
            cells
            and w["x0"] - cells[-1][1] <= gap
            and re.fullmatch(r"\d{3}(,\d+)?", w["text"])
            and re.fullmatch(r"\d{1,3}( \d{3})*", cells[-1][2])
        ):
            x0, _, text = cells[-1]
            cells[-1] = (x0, w["x1"], f"{text} {w['text']}")
        else:
            cells.append((w["x0"], w["x1"], w["text"]))
    return [(x1, text) for _, x1, text in cells]


def _column_edges(rows: list[_Row], page_no: int) -> list[float]:
    """Right edges of the printed columns: clusters of cell right edges on the page."""
    xs = sorted(x1 for r in rows for x1, _ in r.cells)
    clusters: list[list[float]] = []
    for x in xs:
        if clusters and x - clusters[-1][-1] <= 6:
            clusters[-1].append(x)
        else:
            clusters.append([x])
    if len(clusters) != len(_PRINTED_COLUMNS):
        raise UtpfError(
            f"p.{page_no}: {len(clusters)} column edges, expected {len(_PRINTED_COLUMNS)}"
        )
    return [max(c) for c in clusters]


def _icons(page: Page, top: float, bottom: float) -> tuple[bool, bool]:
    """(ticketing icon, TCSP icon) drawn in the row band left of the figures."""
    ticket = tcsp = False
    mid = (top + bottom) / 2
    for c in page.curves:
        if c["x0"] > 240 or abs((c["top"] + c["bottom"]) / 2 - mid) > 6:
            continue
        w, h = c["x1"] - c["x0"], c["bottom"] - c["top"]
        if (
            3.5 <= w <= 4.6
            and 4.5 <= h <= 5.3
            and tuple(c.get("stroking_color") or ()) == (0, 0, 0, 1)
        ):
            ticket = True
        if 5.8 <= w <= 6.6 and 10.5 <= h <= 11.5:
            tcsp = True
    return ticket, tcsp


def _spread_rows(page: Page) -> tuple[list[dict[str, Any]], list[_Row]]:
    # Names need the font (italic = N.S.); figures must not split on font changes.
    names = [
        w
        for w in page.extract_words(extra_attrs=["fontname"])
        if 250 < w["top"] < 800 and w["x0"] < 185
    ]
    figures = [w for w in page.extract_words() if 250 < w["top"] < 800 and 235 < w["x0"] < 1045]
    lines: dict[int, list[dict[str, Any]]] = {}
    for w in figures:
        key = next((k for k in lines if abs(k - w["top"]) < 2.5), round(w["top"]))
        lines.setdefault(key, []).append(w)
    rows = [
        _Row(min(w["top"] for w in ws), max(w["bottom"] for w in ws), _merge_cells(ws))
        for _, ws in sorted(lines.items())
    ]
    return names, rows


def extract_utpf_pdf(pdf_path: Path) -> tuple[pd.DataFrame, dict[str, dict[str, str]]]:
    """Per-network rows and the printed totals rows, keyed by label, from the PDF."""
    import pdfplumber  # extraction-only dependency: uv run --with pdfplumber

    records: list[dict[str, Any]] = []
    totals: dict[str, dict[str, str]] = {}
    with pdfplumber.open(pdf_path) as pdf:
        for left, klass in DATA_SPREADS:
            page = pdf.pages[left - 1]
            names, rows = _spread_rows(page)
            edges = _column_edges(rows, left)
            label_rows: list[tuple[_Row, str, bool]] = []
            for r in rows:
                mid = (r.top + r.bottom) / 2
                near = sorted(
                    (n for n in names if abs((n["top"] + n["bottom"]) / 2 - mid) <= 8),
                    key=lambda n: (round(n["top"]), n["x0"]),
                )
                text = " ".join(n["text"] for n in near).replace("/ ", " / ")
                text = re.sub(r"\s+", " ", text).strip()
                italic = any("Italic" in n["fontname"] for n in near)
                label_rows.append((r, text, italic))
            for r, text, italic in label_rows:
                values: dict[str, str] = {}
                for x1, cell in r.cells:
                    col = min(range(len(edges)), key=lambda i: abs(edges[i] - x1))
                    if abs(edges[col] - x1) > 6:
                        raise UtpfError(f"p.{left}: cell {cell!r} at x1={x1:.0f} fits no column")
                    if col in values:
                        raise UtpfError(
                            f"p.{left}: two cells in column {_PRINTED_COLUMNS[col]} ({text})"
                        )
                    values[_PRINTED_COLUMNS[col]] = cell
                if (
                    not text
                    or text.startswith("Total")
                    or text.startswith("(")
                    or text.startswith("à ")
                ):
                    totals[f"p{left}:{text or 'unlabelled'}:{round(r.top)}"] = {
                        k: v
                        for k, v in ((k, _num(values.get(k, ""))) for k in VALUE_COLUMNS)
                        if v is not None
                    }
                    continue
                ticket, tcsp = _icons(page, r.top, r.bottom)
                rec: dict[str, Any] = {"network": text, "utpf_class": klass}
                reasons = []
                for col in VALUE_COLUMNS:
                    raw_cell = values.get(col)
                    parsed = _num(raw_cell) if raw_cell is not None else None
                    where = f"p.{left}-{left + 1}"
                    if parsed is None:
                        shown = "blank" if raw_cell is None else f"'{raw_cell}'"
                        reasons.append(f"{col}: printed {shown} on {where}")
                    elif italic and float(parsed) == 0:
                        reasons.append(
                            f"{col}: printed 0 on an N.S. row on {where} (UTPF: data may be biased)"
                        )
                        parsed = None
                    rec[col] = "" if parsed is None else parsed
                rec.update(
                    modes="tcsp" if tcsp else "bus_only",
                    trips_from_ticketing="true" if ticket else "false",
                    not_in_panel="true" if italic else "false",
                    in_class_total="true"
                    if (not italic or text in ITALIC_IN_CLASS_TOTAL)
                    else "false",
                    page=f"{left}-{left + 1}",
                    value_reason="; ".join(reasons),
                )
                records.append(rec)
    frame = pd.DataFrame(records, columns=list(NETWORK_COLUMNS))
    return frame, totals


# --------------------------------------------------------------------------- AOM crosswalk


def norm_name(text: str) -> str:
    """Accent, case and punctuation-free name.

    "Havre (Le)" -> "lehavre"; "Chalon s/Saône" -> "chalonsursaone";
    "Roche s/Yon (La)" -> "larochesuryon"; a non-article qualifier in
    brackets is a brand, not part of the town: "Voiron (Réunir Dauphiné)" -> "voiron".
    """
    s = re.sub(r"\bs/", "sur ", text.strip())
    s = re.sub(r"^(.*?)\s*\((L'|L’|Le|La|Les)\)\s*$", r"\2 \1", s)
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("st-", "saint-").replace("ste-", "sainte-")
    return re.sub(r"[^a-z0-9]+", "", s)


def cog_current_names(
    path: Path, current: set[str] | None = None
) -> dict[str, tuple[str, str]]:
    """Former commune name (``norm_name``) -> (INSEE code, current name), from the COG.

    Each event row maps a name before the event to the commune after it. A former name
    is followed by its code through later events of type COM until none is left, so a
    chain of renames and mergers ends at today's commune. A former name held by more
    than one code is dropped: the COG cannot say which town a printed name means.
    Creation and re-establishment rows (MOD 20, 21) are skipped: the commune before
    them still exists, so its name does not move to the new commune. A former name in
    ``current`` (``norm_name`` of communes that exist today) is dropped as well.
    """
    events = pd.read_csv(path, dtype=str, keep_default_na=False)
    events = events[
        events["TYPECOM_AV"].eq("COM")
        & events["TYPECOM_AP"].eq("COM")
        & ~events["MOD"].isin(SPLIT_MODS)
    ]
    events = events.sort_values("DATE_EFF", kind="stable")
    later: dict[str, list[tuple[str, str, str]]] = {}
    for row in events.itertuples(index=False):
        later.setdefault(row.COM_AV, []).append((row.DATE_EFF, row.COM_AP, row.LIBELLE_AP))
    codes: dict[str, set[str]] = {}
    first: dict[tuple[str, str], str] = {}
    for row in events.itertuples(index=False):
        key = norm_name(row.LIBELLE_AV)
        codes.setdefault(key, set()).add(row.COM_AV)
        first.setdefault((key, row.COM_AV), row.DATE_EFF)
    out: dict[str, tuple[str, str]] = {}
    for key, held in codes.items():
        if len(held) != 1 or (current is not None and key in current):
            continue
        code = next(iter(held))
        date, name = first[(key, code)], ""
        while True:
            step = [e for e in later.get(code, []) if e[0] >= date and e[2] != name]
            if not step:
                break
            date, code, name = step[0]
        if name and norm_name(name) != key:
            out[key] = (code, name)
    return out


def build_crosswalk(
    networks: list[str],
    aom: pd.DataFrame,
    members: pd.DataFrame,
    renamed: dict[str, tuple[str, str]] | None = None,
) -> pd.DataFrame:
    """Network -> one local AOM SIREN, or NA with a reason. Never a guess.

    ``aom``: Cerema RT_2026_AOM sheet (aom_siren, aom_name, principal, legal_form).
    ``members``: RT_2026_composition_communale (commune_name, aom_siren).
    A network name lists one or more towns ("Valence / Romans"). Each town must
    resolve to exactly one non-regional AOM, first by AOM principal commune,
    else by member commune name; all towns must resolve to the same AOM.
    Member names are also checked against regional AOMs: a town found there too
    may be a homonym, so its local match needs another town of the network that
    has no regional hit. Names are compared exactly after ``norm_name``.
    ``renamed`` (from :func:`cog_current_names`): a town matching no AOM by exact name
    is retried once under its current INSEE COG name, and the method says so.
    """
    regional = aom["legal_form"].str.strip().eq("Région")
    local = aom[~regional].copy()
    local["key"] = local["principal"].map(norm_name)
    regional_sirens = set(aom.loc[regional, "aom_siren"])
    # Member names are matched against every AOM, regions included: a name that also
    # sits under an excluded regional AOM may be a homonym of the network's town.
    mem = members.assign(key=lambda d: d["commune_name"].map(norm_name))
    names = dict(zip(local["aom_siren"], local["aom_name"], strict=True))
    rows = []
    for net in networks:
        towns = [t for t in re.split(r"\s+/\s+", net) if t.strip()]
        found: list[tuple[str, set[str], str]] = []
        for town in towns:
            hit = _town_sirens(norm_name(town), local, mem)
            if not hit[0] and renamed and norm_name(town) in renamed:
                code, current = renamed[norm_name(town)]
                sirens_now, how = _town_sirens(norm_name(current), local, mem)
                if sirens_now:
                    hit = (sirens_now, f"cog_rename+{how}")
                    town = f"{town} (COG {code} {current})"
            found.append((town, *hit))
        locals_ = [s - regional_sirens for _, s, _ in found]
        sirens = set().union(*locals_)
        # A town also found under a regional AOM may be a homonym; the local match
        # stands only if another town of the same network has no regional hit.
        homonym = [bool(s & regional_sirens) for _, s, _ in found]
        method = "+".join(sorted({m for _, _, m in found}))
        evidence = "; ".join(f"{t!r} -> {sorted(s) or 'none'} by {m}" for t, s, m in found)
        if any(not s for _, s, _ in found):
            reason = (
                "no single Cerema 2026 local AOM: a town matches no principal or member "
                f"commune ({evidence})"
            )
        elif any(not s for s in locals_):
            reason = (
                "a town resolves only to a regional Cerema 2026 AOM; regional AOMs are "
                f"excluded ({evidence})"
            )
        elif any(len(s) > 1 for s in locals_):
            reason = f"town name is ambiguous across Cerema 2026 local AOMs ({evidence})"
        elif len(sirens) > 1:
            reason = (
                f"towns resolve to different Cerema 2026 local AOMs by exact name "
                f"(a homonym is possible); not split ({evidence})"
            )
        elif all(homonym):
            reason = (
                "the town name is also a member commune under an excluded regional AOM and "
                f"no other town confirms the local match; a homonym is possible ({evidence})"
            )
        else:
            siren = next(iter(sirens))
            rows.append((net, siren, names[siren], method, "", ""))
            continue
        rows.append((net, "", "", method, reason, ""))
    out = pd.DataFrame(rows, columns=list(CROSSWALK_COLUMNS))
    # Several UTPF networks under one AOM: keep the SIREN, list the siblings so a
    # per-AOM figure is never built from one network alone (no double count, no split).
    matched = out[out["aom_siren"].ne("")]
    groups = matched.groupby("aom_siren")["network"].agg(list)
    shared = matched["aom_siren"].map(lambda s: groups[s] if len(groups[s]) > 1 else [])
    out.loc[matched.index, "shared_aom_networks"] = [
        " | ".join(n for n in sib if n != own)
        for sib, own in zip(shared, matched["network"], strict=True)
    ]
    return out


def _town_sirens(
    key: str, local: pd.DataFrame, mem: pd.DataFrame
) -> tuple[set[str], str]:
    by_principal = set(local.loc[local["key"].eq(key), "aom_siren"])
    if by_principal:
        return by_principal, "principal_commune"
    return set(mem.loc[mem["key"].eq(key), "aom_siren"]), "member_commune"


def crosswalk_from_cerema(
    ods_path: Path, networks: list[str], cog_path: Path | None = None
) -> pd.DataFrame:
    """``build_crosswalk`` on the Cerema base ``cerema_aom_2026/base-rt-2026.ods``.

    ``cog_path`` defaults to ``COG_EVENTS`` beside the Cerema folder; it must exist,
    because renamed towns in ``UNMATCHED_REASONS`` are matched only through it.
    """
    from aequitas.france.network import read_ods_sheet

    cog_path = cog_path or ods_path.parent.parent / COG_EVENTS
    if not cog_path.exists():
        raise FileNotFoundError(f"INSEE COG commune events missing: {cog_path}")

    aom = read_ods_sheet(
        ods_path,
        "RT_2026_AOM",
        {
            "N° SIRENAOM": "aom_siren",
            "Nom de l’AOM": "aom_name",
            "Commune principaleDe l’AOM": "principal",
            "Forme juridiqueDe l’AOM": "legal_form",
        },
    )
    aom = aom[aom["aom_siren"].str.fullmatch(r"\d{9}")]
    members = read_ods_sheet(
        ods_path,
        "RT_2026_composition_communale",
        {
            "Nom membre": "commune_name",
            "N° SIRENAOM": "aom_siren",
        },
    )
    renamed = cog_current_names(cog_path, current=set(members["commune_name"].map(norm_name)))
    out = build_crosswalk(networks, aom, members, renamed)
    unmatched = out["aom_siren"].eq("")
    if set(out.loc[unmatched, "network"]) != set(UNMATCHED_REASONS):
        raise UtpfError(
            f"unmatched networks {sorted(out.loc[unmatched, 'network'])} "
            f"differ from UNMATCHED_REASONS {sorted(UNMATCHED_REASONS)}"
        )
    out.loc[unmatched, "aom_reason"] = [
        f"{UNMATCHED_REASONS[net]} Exact-name rule: {rule}"
        for net, rule in zip(
            out.loc[unmatched, "network"], out.loc[unmatched, "aom_reason"], strict=True
        )
    ]
    return out
