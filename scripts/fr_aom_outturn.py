"""Extract France official outturn and inventory NAP bus routes without running a warehouse."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from math import isclose
from pathlib import Path
from subprocess import run
from urllib.request import urlopen
from zipfile import ZipFile

import pandas as pd
from loguru import logger

from aequitas.analytics.appraisal import parameters
from aequitas.france.feed_selection import select_nap_feeds
from aequitas.france.gtfs_repair import carpool_routes
from aequitas.france.network import AOM_SHEET, load_commune_aom
from aequitas.france.process import ARRONDISSEMENT_PARENT, route_types_for, select_feed_zips
from aequitas.france.schemes import (
    BUS_DEADHEAD_SCOPE,
    MIXED_OUTTURN_REASON,
    NETWORK_CONTEXT_SCOPE,
    NETWORK_DEADHEAD_SCOPE,
    OUTTURN_SCOPE,
    UNSCOPED_ROUTE,
    _utpf_rows,
    read_utpf_source,
    source_receipts,
    verify_source,
)

TCU_DATA = "open-data-tcu-dataenq.csv"
# ``outturn_reason`` withholds a row's figures (calibrate_outturn nulls them and
# keeps the row as provenance with that reason).
OUTTURN_FIELDS = [
    "aom", "year", "voyages", "veh_km", "source_file", "page", "scope", "method", "scope_reason",
    "outturn_reason",
]
# The scheme builder calibrates bus-only scopes and excludes mixed totals,
# so the scope names are shared with it.
NETWORK_SCOPE = NETWORK_CONTEXT_SCOPE
TCU_BUS_SCOPE = BUS_DEADHEAD_SCOPE
TCU_NETWORK_SCOPE = NETWORK_DEADHEAD_SCOPE
TCU_INPUTS = (
    TCU_DATA,
    "open-data-tcu-variables.csv",
    "tcu/tcu-enquete.csv",
    "tcu/tcu-persmorale.csv",
    "tcu/tcu-reseau.csv",
    "tcu/tcu-famille.csv",
    "tcu/open-data-tcu-lisezmoi.txt",
    "tcu/questionnaire-tcu-donnees-2016-expl.pdf",
    "tcu/questionnaire-tcu-donnees-2016-aom.pdf",
)
TCU_JOURNEYS = {"504": "journeys_thousand", "5688": "tad_journeys", "5689": "pmr_journeys"}
TCU_MILEAGE = {"5875": "bus_km", "5878": "regular_km", "2201": "total_km"}
TCU_SERVICES = {
    "5274": "tad_service",
    "5275": "pmr_service",
    "5276": "school_service",
    "5733": "includes_school_journeys",
}
TCU_VARS = {**TCU_JOURNEYS, **TCU_MILEAGE, **TCU_SERVICES}
THOUSANDS = r"([0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+)"
MILLIONS = r"([0-9]+(?:,[0-9]+)?)"
ROUTE_FIELDS = ["route_id", "feed", "aom_id", "scope", "scope_reason", "source", "feed_sha256"]
NAP_API = "https://transport.data.gouv.fr/api/datasets"
LINKS_CSV = "aom_feed_links.csv"
LINK_FIELDS = [
    "aom_id", "network", "status", "feed", "dataset_id", "dataset_title", "sub_types",
    "source_url", "api_url", "api_sha256", "fetched_at", "reason",
]
# Feeds whose routes are split by reviewed per-route rules for an AOM report (route_match).
RULE_FEEDS = frozenset({"81678", "80590", "39589"})


def pdf_text(path: Path, first: int, last: int | None = None) -> str:
    return run(
        ["pdftotext", "-layout", "-f", str(first), "-l", str(last or first), str(path), "-"],
        capture_output=True,
        check=True,
        text=True,
    ).stdout


def numbers(pattern: str, text: str, multiplier: int = 1) -> tuple[int, ...]:
    match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
    if match is None:
        raise ValueError(f"Official report text no longer matches {pattern}")
    return tuple(
        round(float(re.sub(r"\s", "", value).replace(",", ".")) * multiplier)
        for value in match.groups()
    )


def report_outturn(directory: Path) -> list[dict]:
    receipts = source_receipts(directory)
    rows = []

    def extract(source: str, first: int, last: int | None = None) -> str:
        name = f"aom_reports/{source}.pdf"
        verify_source(directory, name, receipts[name])
        return pdf_text(directory / name, first, last)

    def add(
        aom: str,
        year: int,
        trips: int,
        km: int,
        source: str,
        page: str,
        scope: str = OUTTURN_SCOPE,
        method: str = "pdftotext",
    ) -> None:
        rows.append(
            dict(
                zip(
                    OUTTURN_FIELDS,
                    (
                        aom,
                        year,
                        trips,
                        km,
                        f"aom_reports/{source}.pdf",
                        page,
                        scope,
                        method,
                        "",
                        "",
                    ),
                    strict=True,
                )
            )
        )

    source = "tisseo_chiffres_cles_2025"
    total_trips, total_km = numbers(
        rf"Total réseau BUS\s+{THOUSANDS}\s+{THOUSANDS}", extract(source, 65)
    )
    exceptions = extract(source, 63)
    tad_trips, tad_km = numbers(rf"^TAD\s+{THOUSANDS}\s+{THOUSANDS}", exceptions)
    school_trips, school_km = numbers(rf"\nSCOLAIRE\s+{THOUSANDS}\s+{THOUSANDS}", exceptions)
    add(
        "253100986",
        2025,
        total_trips - tad_trips - school_trips,
        total_km - tad_km - school_km,
        source,
        "63, 65 (bus total less TAD and school)",
    )

    source = "besancon_delib_20240926"
    (trips,) = numbers(rf"lignes de bus, avec {THOUSANDS} voyages", extract(source, 7))
    # The PDF table is graphical. Extracted text retains number rows and page.
    # The chart identifies the middle row as operated urban bus commercial km.
    km = 3_920_288
    if not re.search(r"3 951 850\s+3 920 288", extract(source, 6)):
        raise ValueError("Besançon urban bus commercial-km row changed")
    add(
        "242500361",
        2023,
        trips,
        km,
        source,
        "6 (km), 7 (voyages)",
        method="manual (km), pdftotext (voyages)",
    )

    source = "rtm_ra2024"
    (trips,) = numbers(rf"{MILLIONS} millions de validations en", extract(source, 14), 1_000_000)
    (km,) = numbers(rf"Bus Marseille\s+[0-9 ]+?\s{{2,}}{THOUSANDS}", extract(source, 98), 1000)
    add("200054807", 2024, trips, km, source, "14 (validations), 98 (km; Marseille RTM contract)")

    source = "angers_ra2025"
    text = extract(source, 31)
    (trips,) = numbers(rf"{MILLIONS} millions de voyages", text, 1_000_000)
    (km,) = numbers(rf"{MILLIONS} millions de kilomètres parcourus par le réseau", text, 1_000_000)
    add("244900015", 2025, trips, km, source, "31 (Irigo)", NETWORK_SCOPE)

    source = "brest_rad2024"
    trips, km = numbers(
        rf"{MILLIONS} millions de voyages pour {MILLIONS} millions de km commerciaux",
        extract(source, 491),
        1_000_000,
    )
    add("242900314", 2024, trips, km, source, "491 (Bibus)", NETWORK_SCOPE)

    source = "smtc_clermont_ra2024"
    text = extract(source, 5)
    (trips,) = numbers(
        rf"{MILLIONS} millions de[ \t]*\n[^\n]*\n[^\n]*voyages effectués", text, 1_000_000
    )
    (km,) = numbers(rf"{MILLIONS} millions de km", text, 1_000_000)
    add("256300120", 2024, trips, km, source, "5 (T2C)", NETWORK_SCOPE)

    source = "dijon_delib_2024_049"
    text = extract(source, 2)
    (_, km) = numbers(rf"Kilom.tres\s+{THOUSANDS}\s+{THOUSANDS}", text, 1000)
    (_, trips) = numbers(rf"Voyages réalisés \(en\s+{THOUSANDS}\s+{THOUSANDS}", text, 1000)
    add("242100410", 2023, trips, km, source, "2 (Divia)", NETWORK_SCOPE)
    return rows


def tcu_csv(directory: Path, name: str, columns: list[str]) -> pd.DataFrame:
    return pd.read_csv(directory / name, sep=";", encoding="latin1", dtype=str, usecols=columns)


def tcu_outturn(directory: Path, communes: pd.DataFrame) -> list[dict]:
    """Link complete survey pairs to today's AOM via the reporting network's principal commune."""
    variables = tcu_csv(directory, "open-data-tcu-variables.csv", ["var_id", "var_unite"])
    units = variables.set_index("var_id")["var_unite"]
    if (
        not units.index.is_unique
        or not units.reindex(TCU_JOURNEYS).eq("milliers de voyages").all()
        or not units.reindex(TCU_MILEAGE).eq("km").all()
        or not set(TCU_SERVICES) <= set(units.index)
    ):
        raise ValueError("TCU journey or mileage units changed")

    survey = tcu_csv(directory, "tcu/tcu-enquete.csv", ["enq_id", "enq_nomcourt"])
    survey["year"] = survey["enq_nomcourt"].str.extract(r"^TCU (201[67])$").astype("Int64")
    survey = survey.dropna(subset=["year"])[["enq_id", "year"]]
    operators = tcu_csv(
        directory,
        "tcu/tcu-persmorale.csv",
        ["pm_id", "res_id", "perstype_id", "pm_datedebut", "pm_datefin"],
    )
    operators = operators[operators["perstype_id"].eq("2")]
    networks = tcu_csv(
        directory,
        "tcu/tcu-reseau.csv",
        [
            "res_id",
            "res_nom",
            "res_insee_com_pricipale",
            "res_datedebut",
            "res_datefin",
            "res_fusion_id",
        ],
    )
    keys = ["enq_id", "pm_id", "var_id"]
    raw = tcu_csv(directory, TCU_DATA, [*keys, "dat_valeur"])
    matched = raw.loc[raw["var_id"].isin(TCU_VARS)].merge(
        survey, on="enq_id", validate="many_to_one"
    )
    matched["dat_valeur"] = pd.to_numeric(
        matched["dat_valeur"].str.replace(",", ".", regex=False), errors="coerce"
    )
    # Some 2017 calculated values repeat under one identifier. Conflicting
    # values cannot support a pair, and input order cannot resolve them.
    matched = matched.drop_duplicates([*keys, "dat_valeur"])
    doubtful_subtotal = matched["var_id"].isin(("5688", "5689"))
    conflicting = matched.duplicated(keys, keep=False)
    # A conflicting or malformed journey subtotal cannot establish a zero.
    matched.loc[doubtful_subtotal & (conflicting | matched["dat_valeur"].isna()), "dat_valeur"] = -1
    matched = matched[~conflicting | doubtful_subtotal].drop_duplicates(keys)
    numbers = (
        matched.pivot(index=["enq_id", "year", "pm_id"], columns="var_id", values="dat_valeur")
        .reindex(columns=list(TCU_VARS))
        .rename(columns=TCU_VARS)
        .reset_index()
    )
    numbers = numbers[
        numbers["journeys_thousand"].between(0, float("inf"), inclusive="left")
        & numbers["total_km"].between(0, float("inf"), inclusive="neither")
    ]
    rows = numbers.merge(operators, on="pm_id", validate="many_to_one").merge(
        networks, on="res_id", validate="many_to_one"
    )
    # TCU stores operator dates as Excel serial days, and network dates as ISO.
    start = pd.to_datetime(rows["year"].astype(str) + "-01-01")
    end = pd.to_datetime(rows["year"].astype(str) + "-12-31")
    for prefix in ("pm", "res"):
        for field, boundary, check in (("datedebut", end, "le"), ("datefin", start, "ge")):
            values = rows[f"{prefix}_{field}"]
            dates = (
                pd.to_datetime(pd.to_numeric(values), unit="D", origin="1899-12-30")
                if prefix == "pm"
                else pd.to_datetime(values, format="%Y-%m-%d")
            )
            rows = rows.loc[dates.isna() | getattr(dates, check)(boundary.loc[rows.index])]

    principal = rows["res_insee_com_pricipale"].str.strip().str.upper().str.zfill(5)
    rows = rows.assign(com=principal.replace(ARRONDISSEMENT_PARENT)).merge(
        communes[["com", "aom_id"]], on="com", validate="many_to_one"
    )
    # Several operators or predecessor networks may map to the same current
    # AOM. Their survey scopes can overlap. Keep only unambiguous pairs; an
    # ambiguous AOM-year keeps one withheld row, so it never reads as unreported.
    ambiguous = rows.duplicated(["aom_id", "year"], keep=False)
    shared = rows[ambiguous]
    rows = rows[~ambiguous]
    logger.info(
        "TCU exports {} unambiguous current-AOM historical pairs, {} withheld shared AOM-years",
        len(rows),
        shared[["aom_id", "year"]].drop_duplicates().shape[0],
    )
    result = []
    for row in rows.itertuples(index=False):
        reason = (
            None if row.regular_km == row.bus_km == row.total_km else MIXED_OUTTURN_REASON
        )
        method = "TCU operator CSV and Cerema commune register"
        journeys = row.journeys_thousand
        if reason is None:
            deductions = {}
            missing = []
            for label, subtotal, offered in (
                ("TAD", row.tad_journeys, row.tad_service),
                ("PMR", row.pmr_journeys, row.pmr_service),
            ):
                if 0 <= subtotal < float("inf"):
                    deductions[label] = subtotal
                elif pd.isna(subtotal) and offered == 0:
                    continue
                else:
                    missing.append(label)
            if missing:
                reason = (
                    f"No reconcilable {' or '.join(missing)} journey subtotal "
                    "or confirmed absence."
                )
            elif sum(deductions.values()) > journeys:
                reason = "TCU TAD and PMR journey subtotals exceed total journeys."
            elif row.school_service == 1 and row.includes_school_journeys != 0:
                reason = "Dedicated school service is reported, with no confirmed journey split."
            else:
                journeys -= sum(deductions.values())
                for label, amount in deductions.items():
                    field = "5688" if label == "TAD" else "5689"
                    method += f"; subtracted {amount * 1000:g} {label} journeys (TCU {field})"
        result.append({
            "aom": row.aom_id,
            "year": int(row.year),
            "voyages": journeys * 1000,
            "veh_km": row.total_km,
            "source_file": TCU_DATA,
            "page": (
                f"enq_id={row.enq_id}; pm_id={row.pm_id}; res_id={row.res_id} ({row.res_nom}); "
                f"vars={','.join(TCU_VARS)}; principal INSEE={row.com}; "
                f"fusion successor={row.res_fusion_id if pd.notna(row.res_fusion_id) else 'none'}; "
                f"base-rt-2026.ods {AOM_SHEET}"
            ),
            "scope": TCU_BUS_SCOPE if reason is None else TCU_NETWORK_SCOPE,
            "method": method,
            "scope_reason": reason or "",
            "outturn_reason": "",
        })
    for (aom, year), group in shared.groupby(["aom_id", "year"], sort=True):
        pairs = "; ".join(
            f"enq_id={row.enq_id}, pm_id={row.pm_id}, res_id={row.res_id} ({row.res_nom}), "
            f"principal INSEE={row.com}"
            for row in group.sort_values(["res_id", "pm_id"]).itertuples(index=False)
        )
        result.append({
            "aom": aom,
            "year": int(year),
            "voyages": None,
            "veh_km": None,
            "source_file": TCU_DATA,
            "page": f"{pairs}; vars={','.join(TCU_VARS)}; base-rt-2026.ods {AOM_SHEET}",
            "scope": TCU_NETWORK_SCOPE,
            "method": "TCU operator CSV and Cerema commune register",
            "scope_reason": "",
            "outturn_reason": (
                f"{len(group)} Cerema TCU {int(year)} operator pairs map to this AOM through "
                "their networks' principal communes. Their survey scopes may overlap, so no "
                "single pair or sum is the AOM total."
            ),
        })
    return result


def latest_outturn(rows: list[dict]) -> list[dict]:
    """Newest TCU row and newest other-source row per AOM, so TCU stays as sensitivity.

    A withheld row (``outturn_reason``) is kept only when the AOM has no row with values
    from the same source family.
    """
    keys = {(r["aom"], r["year"]) for r in rows}
    if len(keys) != len(rows):
        raise ValueError("More than one outturn for the same AOM and year")
    latest = {}
    for row in sorted(rows, key=lambda r: (not r.get("outturn_reason"), r["year"])):
        latest[(row["aom"], row["source_file"] == TCU_DATA)] = row
    return sorted(latest.values(), key=lambda r: (r["aom"], r["year"]))


def calibratable_aoms(networks: pd.DataFrame) -> dict[str, str]:
    """AOM SIREN -> UTPF network, for single-network bus-only UTPF 2023 rows with values.

    The same tests as the scheme builder's UTPF rows (one network per AOM, in the
    panel, trips and km printed, no TCSP icon). The Cerema BHNS census check stays
    in the scheme builder, so census-BHNS AOMs are linked too and nulled there.
    """
    matched = networks.loc[networks["aom_siren"].notna()]
    rows = _utpf_rows(matched, "", {})
    usable = rows.loc[rows["scope"].eq(BUS_DEADHEAD_SCOPE) & rows["outturn_reason"].isna()]
    names = matched.set_index("aom_siren")["network"]
    return {aom: str(names[aom]) for aom in usable["aom_id"]}


def fetch_datasets(url: str = NAP_API) -> tuple[list[dict], dict[str, str]]:
    """transport.data.gouv.fr dataset list plus its provenance (URL, SHA-256, fetch time)."""
    with urlopen(url, timeout=300) as response:  # noqa: S310 (fixed https URL)
        body = response.read()
    provenance = {
        "api_url": url,
        "api_sha256": hashlib.sha256(body).hexdigest(),
        "fetched_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    logger.info("Fetched {} ({} bytes, sha256 {})", url, len(body), provenance["api_sha256"])
    return json.loads(body), provenance


def load_datasets(path: Path) -> tuple[list[dict], dict[str, str]]:
    """A saved copy of the NAP dataset list; the file's write time stands as its fetch time."""
    body = path.read_bytes()
    fetched = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    provenance = {
        "api_url": NAP_API,
        "api_sha256": hashlib.sha256(body).hexdigest(),
        "fetched_at": fetched.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    logger.info("Read {} ({} bytes, sha256 {})", path, len(body), provenance["api_sha256"])
    return json.loads(body), provenance


def feed_links(
    datasets: list[dict],
    aoms: dict[str, str],
    feeds: set[str],
    provenance: dict[str, str],
    excluded: Mapping[str, str] | None = None,
) -> list[dict]:
    """Link each AOM to the selected GTFS feeds of NAP datasets it alone legally owns.

    A link needs the dataset's ``legal_owners`` to list exactly one SIREN, the AOM's,
    and the NAP ``sub_types`` to include "urban". Multi-owner aggregates, school-only
    or other datasets and feeds outside the selection never link. Names and places
    are not read. An AOM without a link gets one row with the search in its reason;
    ``excluded`` (feed -> shared feed-selection reason) says why a feed is not selected.
    """
    found: dict[str, list[tuple[dict, list[str | None]]]] = {aom: [] for aom in aoms}
    for dataset in datasets:
        if dataset.get("type") != "public-transit":
            continue
        owners = [owner.get("siren") for owner in dataset.get("legal_owners") or []]
        for siren in set(owners) & found.keys():
            found[siren].append((dataset, owners))
    base = {field: "" for field in LINK_FIELDS} | {
        key: provenance.get(key, "") for key in ("api_url", "api_sha256", "fetched_at")
    }
    rows: list[dict] = []
    owner_of: dict[str, str] = {}
    for aom in sorted(aoms):
        linked = []
        for dataset, owners in found[aom]:
            if owners != [aom] or "urban" not in (dataset.get("sub_types") or []):
                continue
            for resource in dataset.get("resources") or []:
                feed = str(resource.get("id"))
                if str(resource.get("format", "")).upper() != "GTFS" or feed not in feeds:
                    continue
                if owner_of.setdefault(feed, aom) != aom:
                    raise ValueError(
                        f"NAP feed {feed} is owned by two AOMs: {owner_of[feed]}, {aom}"
                    )
                linked.append(base | {
                    "aom_id": aom,
                    "network": aoms[aom],
                    "status": "linked",
                    "feed": feed,
                    "dataset_id": dataset.get("id", ""),
                    "dataset_title": dataset.get("title", ""),
                    "sub_types": "|".join(dataset.get("sub_types") or []),
                    "source_url": dataset.get("page_url", ""),
                })
        if linked:
            rows.extend(linked)
            continue
        rows.append(base | {
            "aom_id": aom,
            "network": aoms[aom],
            "status": "unlinked",
            "reason": _unlinked_reason(aom, found[aom], provenance, excluded or {}),
        })
    return rows


def _unlinked_reason(
    aom: str,
    found: list[tuple[dict, list[str | None]]],
    provenance: dict[str, str],
    excluded: Mapping[str, str],
) -> str:
    searched = (
        f"Searched legal_owners SIREN {aom} in {provenance.get('api_url', 'the NAP API')} "
        f"(fetched {provenance.get('fetched_at', 'unknown')})."
    )
    if not found:
        return f"No transport.data.gouv.fr dataset lists legal owner SIREN {aom}. {searched}"
    notes = []
    for dataset, owners in found:
        gtfs = [
            r for r in dataset.get("resources") or []
            if str(r.get("format", "")).upper() == "GTFS"
        ]
        label = f"{dataset.get('page_url') or dataset.get('id')}"
        if owners != [aom]:
            notes.append(f"{label} is a multi-owner aggregate ({len(owners)} legal owners)")
        elif "urban" not in (dataset.get("sub_types") or []):
            kinds = "|".join(dataset.get("sub_types") or []) or "none"
            notes.append(f"{label} has NAP sub_types {kinds}, not urban")
        elif not gtfs:
            notes.append(f"{label} has no GTFS resource")
        else:
            feeds = ", ".join(_unselected_feed(resource, excluded) for resource in gtfs)
            notes.append(f"{label} GTFS {feeds} not in the selected NAP feeds")
    return f"No sole-owner urban GTFS feed in the selection: {'; '.join(notes)}. {searched}"


def _unselected_feed(resource: dict, excluded: Mapping[str, str]) -> str:
    """Feed id with the selection's reason and the NAP metadata validity, when known."""
    feed = str(resource.get("id"))
    notes = []
    if feed in excluded:
        notes.append(f"shared feed selection: {excluded[feed]}")
    metadata = resource.get("metadata") or {}
    if metadata.get("start_date") or metadata.get("end_date"):
        notes.append(
            f"NAP metadata validity {metadata.get('start_date') or 'unknown'} to "
            f"{metadata.get('end_date') or 'unknown'}"
        )
    return f"{feed} ({'; '.join(notes)})" if notes else feed


def read_links(path: Path) -> dict[str, tuple[str, str]]:
    """Feed -> (AOM SIREN, cited source) from the linked rows of ``aom_feed_links.csv``."""
    if not path.is_file():
        return {}
    links = pd.read_csv(path, dtype=str, keep_default_na=False)
    linked = links.loc[links["status"].eq("linked")]
    if linked["feed"].duplicated().any() or not linked["source_url"].str.startswith("https://").all():
        raise ValueError(f"{path.name}: each linked feed needs one AOM and a cited URL")
    return {
        row.feed: (
            row.aom_id,
            f"NAP dataset {row.source_url} legal owner SIREN {row.aom_id} (sole, urban); "
            f"UTPF 2023 network {row.network}",
        )
        for row in linked.itertuples(index=False)
    }


def route_match(feed: str, short_name: str) -> tuple[str, str]:
    if (
        feed == "81678"
        and re.fullmatch(r"L\d+|AERO|\d+", short_name)
        and short_name not in {"119", "170", "171"}
    ):
        return "253100986", "NAP 81678 Tisséo; 2025 report pp. 58–65, fixed bus"
    if feed == "80590" and short_name in {
        "L3",
        "L4",
        "L5",
        "L6",
        "7",
        "8",
        "9",
        "10",
        "11",
        "12",
        "20",
        "21",
        "22",
        "23",
        "24",
    }:
        return "242500361", "NAP 80590 Ginko; 2023 report pp. 6–9, urban bus"
    if feed == "39589" and re.fullmatch(r"\d{1,3}[A-Z]?|B\d+[A-Z]?|N\d+", short_name):
        return "200054807", "NAP 39589 RTM; 2024 report pp. 14, 98, Marseille bus contract"
    return "", ""


def route_inventory(
    directory: Path, links: dict[str, tuple[str, str]] | None = None
) -> list[dict]:
    """Bus routes with trips per selected feed; ``links`` scope whole feeds to one AOM."""
    links = links or {}
    if clash := sorted(RULE_FEEDS & links.keys()):
        raise ValueError(f"Feeds {clash} are linked to an AOM and also split by a route rule")
    rows = []
    for path in select_feed_zips(directory):
        with ZipFile(path) as feed:
            members = {Path(member).name: member for member in feed.namelist()}
            if not {"routes.txt", "trips.txt"} <= members.keys():
                logger.warning("Skipping {}, missing routes or trips", path.name)
                continue
            routes = pd.read_csv(feed.open(members["routes.txt"]), dtype=str, keep_default_na=False)
            trips = pd.read_csv(feed.open(members["trips.txt"]), usecols=["route_id"], dtype=str)
            agency = (
                pd.read_csv(feed.open(members["agency.txt"]), dtype=str, keep_default_na=False)
                if "agency.txt" in members else pd.DataFrame()
            )
        # Carpool lines published as bus are not bus (FR-07b shared rule).
        carpool = routes.index.isin(carpool_routes(routes, agency).index)
        bus = routes[
            pd.to_numeric(routes["route_type"], errors="coerce").isin(route_types_for("bus"))
            & routes["route_id"].isin(trips["route_id"])
            & ~carpool
        ]
        ambiguous = set(routes.loc[routes["route_id"].duplicated(keep=False), "route_id"])
        digest = ""
        for route in bus.drop_duplicates("route_id").itertuples(index=False):
            if route.route_id in ambiguous:
                aom, source = "", ""
                reason = "Route identifier is repeated in the GTFS routes table."
            else:
                aom, source = links.get(path.stem) or route_match(
                    path.stem, str(getattr(route, "route_short_name", "")).strip()
                )
                reason = "" if aom else UNSCOPED_ROUTE
            if aom and not digest:
                with path.open("rb") as archive:
                    digest = hashlib.file_digest(archive, "sha256").hexdigest()
            rows.append(
                dict(
                    zip(
                        ROUTE_FIELDS,
                        (
                            route.route_id,
                            path.stem,
                            aom,
                            OUTTURN_SCOPE if aom else "unscoped",
                            reason,
                            source,
                            digest if aom else "",
                        ),
                        strict=True,
                    )
                )
            )
    return sorted(rows, key=lambda r: (r["feed"], r["route_id"]))


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def emp_car_parameters(path: Path) -> dict[str, float]:
    with ZipFile(path) as archive, archive.open("k_deploc_public_V2.csv") as csv_file:
        trips = pd.read_csv(
            csv_file,
            sep=";",
            encoding="latin1",
            dtype={"mtp": str},
            usecols=["mtp", "POND_JOUR", "MDISTTOT_fin", "MNBMOD", "mobloc"],
        )
    road = trips[
        trips["mtp"].isin(["3.1", "3.2"])
        & trips["MNBMOD"].eq(1)
        & trips["mobloc"].eq(1)
        & trips["MDISTTOT_fin"].gt(0)
        & trips["POND_JOUR"].gt(0)
    ]
    km = road["MDISTTOT_fin"] * road["POND_JOUR"]
    driver_km = km[road["mtp"].eq("3.1")].sum()
    if driver_km <= 0:
        raise ValueError("EMP 2019 contains no usable weighted local car driver km")
    return {
        "distance_km": float(km.sum() / road["POND_JOUR"].sum()),
        "occupancy": float(km.sum() / driver_km),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, default=Path("data/raw/france"))
    parser.add_argument("--processed", type=Path, default=Path("data/processed/france"))
    parser.add_argument(
        "--outturn-only", action="store_true", help="Leave the route crosswalk as is"
    )
    parser.add_argument(
        "--fetch-links",
        action="store_true",
        help=f"Refresh {LINKS_CSV} from the transport.data.gouv.fr dataset API",
    )
    parser.add_argument(
        "--datasets",
        type=Path,
        help=f"Refresh {LINKS_CSV} from a saved copy of the dataset API response",
    )
    args = parser.parse_args()
    directory = args.raw / "schemes"
    receipts = source_receipts(directory)
    verify_source(directory, "emp-2019.zip", receipts["emp-2019.zip"])
    expected = parameters("france")["car_travel_emp"].value
    measured = emp_car_parameters(directory / "emp-2019.zip")
    if any(not isclose(measured[key], expected[key], rel_tol=1e-12) for key in measured):
        raise ValueError("EMP 2019 car distance and occupancy differ from france.yaml")
    reports = report_outturn(directory)
    for name in TCU_INPUTS:
        verify_source(directory, name, receipts[name])
    communes = load_commune_aom(args.raw / "cerema_aom_2026" / "base-rt-2026.ods")
    reports.extend(tcu_outturn(directory, communes))
    outturn = latest_outturn(reports)
    args.processed.mkdir(parents=True, exist_ok=True)
    write_csv(args.processed / "aom_outturn.csv", OUTTURN_FIELDS, outturn)
    if not args.outturn_only:
        feeds_dir = args.raw / "nap_gtfs"
        links_path = args.processed / LINKS_CSV
        if args.fetch_links or args.datasets:
            networks, _ = read_utpf_source(args.raw)
            aoms = calibratable_aoms(networks)
            datasets, provenance = (
                load_datasets(args.datasets) if args.datasets else fetch_datasets()
            )
            selection = select_nap_feeds(feeds_dir)
            selected = {path.stem for path in selection.paths}
            excluded = {
                Path(name).stem: f"{record['reason']} ({selection.weekday})"
                for name, record in selection.records.items()
                if Path(name).stem not in selected and record.get("reason")
            }
            link_rows = feed_links(datasets, aoms, selected, provenance, excluded)
            write_csv(links_path, LINK_FIELDS, link_rows)
            linked = {row["aom_id"] for row in link_rows if row["status"] == "linked"}
            logger.info("Linked {} of {} calibratable UTPF AOMs to feeds", len(linked), len(aoms))
        routes = route_inventory(feeds_dir, read_links(links_path))
        write_csv(args.processed / "bus_route_scope.csv", ROUTE_FIELDS, routes)
        logger.info("Inventoried {} bus routes", len(routes))
    pairs = [row for row in outturn if not row["outturn_reason"]]
    fresh = sum(row["year"] > 2017 for row in pairs)
    historical = len(pairs) - fresh
    logger.info(
        "AOMs with the latest official pair: {} fresh, {} historical, {} without a pair",
        fresh,
        historical,
        communes["aom_id"].nunique() - len({row["aom"] for row in pairs}),
    )


if __name__ == "__main__":
    main()
