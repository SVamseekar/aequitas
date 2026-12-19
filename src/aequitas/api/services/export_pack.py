"""Research pack evidence shared by JSON, CSV, HTML and PDF."""

from __future__ import annotations

import csv
import html
import io
import json
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from itertools import groupby
from typing import Any, Literal

import duckdb
from pydantic import BaseModel

from aequitas.analytics.reach import ITL1_NAMES
from aequitas.api.models.reach import ReachBandsResponse, ReachResult, ReachStatus
from aequitas.api.models.readouts import MapResponse, ScoreResponse
from aequitas.api.models.sections import FieldState, NullField, PartialField, ValueField
from aequitas.api.routers.map_data import get_map
from aequitas.api.services.reach_query import query_bands, read_reach
from aequitas.api.services.score import coverage_metadata, score_for_filter


class ResearchScope(BaseModel):
    country: str
    region: str
    urban_rural: str
    pack: str | None
    mode: Literal["bus", "all"]


class StudioDecile(BaseModel):
    imd_decile: int
    people_gained: int | None
    people_lost: int | None
    people_gained_reason: str | None = None
    people_lost_reason: str | None = None


class StudioArea(BaseModel):
    area: str
    name: str | None = None
    covered_before: bool | None = None
    covered_after: bool | None = None
    delta_people: int | None = None


class StudioPack(BaseModel):
    job_id: str
    mode: str | None
    note: str | None
    score_before: float | None
    score_after: float | None
    people_gained: int | None
    people_lost: int | None
    n_areas: int
    deciles: list[StudioDecile]
    areas: list[StudioArea]
    patch: dict[str, Any]
    label: str
    narrative: str | None = None
    default_region_note: str | None = None


class ResearchPack(BaseModel):
    title: str
    not_statutory_bsip: bool
    place: str
    filter: ResearchScope
    area_noun: str
    decile_noun: str
    vintages: dict[str, str]
    score: ScoreResponse
    coverage_map: MapResponse
    bands: ReachBandsResponse
    reach: ReachResult
    studio: StudioPack | None
    caveats: list[str]
    snapshot_id: str


CAVEATS = [
    "Research pack, not a statutory BSIP submission.",
    "Not DfT guidance and not an official appraisal.",
    "Not TfL PTAL and not labelled official PTAL.",
    "Deprivation ranks and the quoteable score stay inside England.",
    "Hansen-style index is omitted unless origin–destination minutes exist.",
    "15/30/45 destination counts appear only when r5py has written them for that ITL1.",
]

IE_CAVEATS = [
    "Research pack for the Republic of Ireland. Not a statutory NTA, CSO, or Pobal submission.",
    "Not official NTA / TFI / Pobal HP guidance and not an official CAF/PAG appraisal.",
    "Not TfL PTAL and not labelled official PTAL.",
    "Deprivation ranks and the quoteable score stay inside the Republic (Pobal HP 2022).",
    "Hansen-style index is omitted unless origin–destination minutes exist.",
    "15/30/45 destination counts appear only when r5py has written them for this country.",
]

_IE_COUNTIES = {
    "dublin": "Dublin",
    "cork": "Cork",
    "galway": "Galway",
    "limerick": "Limerick",
    "waterford": "Waterford",
    "kerry": "Kerry",
    "clare": "Clare",
    "tipperary": "Tipperary",
    "kilkenny": "Kilkenny",
    "wexford": "Wexford",
    "wicklow": "Wicklow",
    "kildare": "Kildare",
    "meath": "Meath",
    "louth": "Louth",
    "westmeath": "Westmeath",
    "offaly": "Offaly",
    "laois": "Laois",
    "carlow": "Carlow",
    "longford": "Longford",
    "roscommon": "Roscommon",
    "mayo": "Mayo",
    "sligo": "Sligo",
    "leitrim": "Leitrim",
    "donegal": "Donegal",
    "cavan": "Cavan",
    "monaghan": "Monaghan",
}


def _place(region: str, urban_rural: str, country: str = "england") -> str:
    fallback = region.replace("-", " ").title()
    if country == "ireland":
        name = "Republic of Ireland" if region == "all" else _IE_COUNTIES.get(region, fallback)
    elif country == "netherlands":
        from aequitas.netherlands.constants import PROVINCE_NAME_BY_SLUG

        name = "Netherlands" if region == "all" else PROVINCE_NAME_BY_SLUG.get(region, fallback)
    elif country == "france":
        from aequitas.france.constants import REGION_NAME_BY_SLUG

        name = "France" if region == "all" else REGION_NAME_BY_SLUG.get(region, fallback)
    else:
        name = ITL1_NAMES.get(region, "England") if region != "all" else "England"
    if urban_rural and urban_rural != "all":
        return f"{name} · {urban_rural}"
    return name


_STUDIO_MISSING = "No stored value for this Studio result field."


def _studio_result(job: dict[str, Any]) -> StudioPack:
    result = job["result"]
    observed = {area.get("imd_decile") for area in result["areas"]}
    changes = {
        row.get("imd_decile", row.get("hp_decile")): row for row in result.get("deciles", [])
    }
    deciles = []
    for rank in range(1, 11):
        totals = {}
        for key in ("people_gained", "people_lost"):
            change = changes.get(rank)
            value = None if rank not in observed else change.get(key) if change is not None else 0
            totals[key] = value
            if value is None:
                totals[f"{key}_reason"] = (
                    "The run does not supply this decile observation."
                    if rank not in observed
                    else _STUDIO_MISSING
                )
        deciles.append(StudioDecile(imd_decile=rank, **totals))
    return StudioPack(
        job_id=job["id"],
        mode=result.get("mode"),
        note=result.get("note"),
        score_before=result.get("score_before"),
        score_after=result.get("score_after"),
        people_gained=result.get("people_gained"),
        people_lost=result.get("people_lost"),
        n_areas=result["n_areas"],
        deciles=deciles,
        areas=result["areas"],
        patch=result.get("patch") or job["patch"],
        label=result.get("note") or "Walk-to-stop change.",
        narrative=result.get("narrative"),
        default_region_note=result.get("default_region_note"),
    )


def pack_payload(
    db: duckdb.DuckDBPyConnection | None,
    *,
    region: str,
    urban_rural: str,
    dest_type: str = "jobs",
    cutoff: int = 45,
    studio_job: dict[str, Any] | None = None,
    country: str = "england",
    pack: str | None = None,
    mode: Literal["bus", "all"] = "bus",
) -> ResearchPack:
    key = (country or "england").strip().lower()
    from aequitas.warehouse.packs import resolve_pack

    has_mode = mode == "bus" or (
        db is not None
        and any(
            row[1] == "mode"
            for row in db.execute("PRAGMA table_info('section_results')").fetchall()
        )
    )
    score = (
        score_for_filter(db, region, urban_rural, mode=mode).to_dict()
        if db is not None and has_mode
        else {
            "score": None,
            "components": [],
            "n_areas": None,
            "note": "Warehouse not open."
            if db is None
            else "No all-mode warehouse evidence is stored.",
            "formula": "",
            "dropped": [],
            "filter": {"region": region, "urban_rural": urban_rural},
        }
    )
    score.update(coverage_metadata(key))
    for component in score["components"]:
        if component["id"] == "pop_within_400m":
            component["label"] = score["coverage_label"]
    coverage = get_map(
        region=region,
        urban_rural=urban_rural,
        country=key,
        mode=mode,
        metric="coverage",
        db=db if has_mode else None,
    )
    if db is None or not has_mode:
        coverage["metric_label"] = f"{score['coverage_label']} (%)"
        coverage["empty_reason"] = score["note"]
    coverage["data"].sort(key=lambda row: row["area_code"])
    bands = ReachBandsResponse.model_validate(
        query_bands(region, urban_rural, country=key, mode=mode)
    )
    reach = read_reach(dest_type, cutoff, region, urban_rural, country=key, mode=mode)
    studio = _studio_result(studio_job) if studio_job else None
    if key == "ireland":
        vintages = {
            "network": "TFI GTFS_All.zip (Republic, pack vintage)",
            "census": "CSO Small Areas 2022",
            "hp": "Pobal HP Deprivation Index 2022 (ED join)",
            "centroids": "CSO SA 2022 centroids (Republic)",
        }
        caveats = IE_CAVEATS
        area_noun = "Small Areas"
        decile_noun = "HP"
    elif key == "netherlands":
        vintages = {
            "network": "OVapi gtfs-nl.zip (Netherlands, pack vintage)",
            "census": "CBS / PDOK buurt 2024",
            "ses_woa": "CBS SES-WOA 2023 (86092NED)",
            "centroids": "CBS Wijk- en Buurtkaart centroids",
        }
        caveats = [
            "Research pack for the Netherlands. Not a statutory CBS, PBL, or OV-wet submission.",
            "Not official concession guidance and not an official PBL appraisal.",
            "Deprivation ranks and the quoteable score stay inside the Netherlands (SES-WOA).",
            "15/30/45 destination counts appear only when r5py has written them for this country.",
        ]
        area_noun = "buurten"
        decile_noun = "SES-WOA"
    elif key == "france":
        vintages = {
            "network": "NAP GTFS harvest (metropolitan France, pack vintage)",
            "census": "IGN CONTOURS-IRIS + INSEE recensement 2018",
            "fedi": "F-EDI 2021 (IRIS).",
            "centroids": "IGN WFS IRIS centroids",
        }
        caveats = [
            "Research pack for metropolitan France. "
            "Not a statutory INSEE, ADEME, or AOM submission.",
            "Not official SPC guidance and not an official ADEME appraisal.",
            "Deprivation ranks and the quoteable score stay inside France (F-EDI).",
            "15/30/45 destination counts appear only when r5py has written them for this country.",
            "NAP harvest logs skipped resources (timeout / 403 / 404). DOM out.",
        ]
        area_noun = "IRIS"
        decile_noun = "F-EDI"
    else:
        vintages = {
            "network": "BODS GTFS bulk (pack vintage)",
            "census": "Census 2021 LSOAs",
            "imd": "IMD 2025 ranks (in-country)",
            "centroids": "ONS LSOA Dec 2021 population-weighted centroids",
        }
        caveats = CAVEATS
        area_noun = "LSOAs"
        decile_noun = "IMD"
    if reach.available:
        vintages["reach"] = "Stored r5py destination counts"
    current = resolve_pack(key, pack)
    if current and current.get("current"):
        for field in ("as_of", "pack_id"):
            if value := current.get(field):
                key_for_vintage = "network_date" if field == "as_of" else "network_pack_id"
                vintages[key_for_vintage] = str(value)
    payload = ResearchPack(
        snapshot_id="",
        title="Aequitas research briefing pack",
        not_statutory_bsip=True,
        place=_place(region, urban_rural, key),
        filter=ResearchScope(
            country=key, region=region, urban_rural=urban_rural, pack=pack, mode=mode
        ),
        area_noun=area_noun,
        decile_noun=decile_noun,
        vintages=vintages,
        score=ScoreResponse.model_validate(score),
        coverage_map=MapResponse.model_validate(coverage),
        bands=bands,
        reach=reach,
        studio=studio,
        caveats=caveats,
    )
    # Hash the complete response, including scope, source dates and reasons.
    # The same payload is rendered after a download request verifies this hash.
    canonical = json.dumps(payload.model_dump(mode="json", exclude={"snapshot_id"}), sort_keys=True)
    return payload.model_copy(update={"snapshot_id": sha256(canonical.encode()).hexdigest()})


type Cell = str | float | int | bool | None
type PackRow = tuple[str, str, Cell]


def _reach_median(reach: ReachResult) -> FieldState:
    if not reach.available or reach.median is None:
        return NullField(
            state="null",
            value=None,
            reason=reach.note or "No stored travel-time counts match this selection.",
        )
    if reach.status == ReachStatus.PARTIAL:
        return PartialField(
            state="partial",
            value=reach.median,
            low=None,
            high=None,
            reason=reach.note or "Only some matching origins have travel-time counts.",
        )
    return ValueField(state="value", value=reach.median)


def pack_rows(payload: ResearchPack) -> list[PackRow]:
    """One set of scoped evidence rows, including blank numeric cells and their reasons."""
    scope = payload.filter
    score, bands, reach = payload.score, payload.bands, payload.reach
    median = _reach_median(reach)
    band_reason = bands.empty_reason or "No classified population is stored for this field."
    score_reason = score.note or "The selected pack does not supply this field."
    rows: list[PackRow] = [
        ("Cover", "Title", payload.title),
        ("Cover", "Place", payload.place),
        ("Cover", "Country", scope.country),
        ("Cover", "Region", scope.region),
        ("Cover", "Urban or rural", scope.urban_rural),
        ("Cover", "Network", scope.pack or "Current registered network"),
        ("Cover", "Network mode", scope.mode),
        ("Cover", "Snapshot ID", payload.snapshot_id),
        *(("Vintage", key, value) for key, value in payload.vintages.items()),
    ]

    def metric(section: str, item: str, value: Cell, reason: str) -> None:
        rows.append((section, item, value))
        if value is None:
            rows.append((section, f"{item} reason", reason))

    metric("Score", "In-country score", score.score, score_reason)
    metric("Score", "Areas", score.n_areas, score_reason)
    if score.note:
        rows.append(("Score", "Note", score.note))
    for component in score.components:
        metric(
            "Score component",
            component.label or component.id,
            component.value,
            "No stored value for this score component.",
        )
    components = {component.id: component.value for component in score.components}
    for key, label, complement in (
        ("pop_within_400m", f"{score.coverage_label} (%)", False),
        ("weekday_frequency", "Mean service quality (points out of 100)", False),
        ("evening_served", "Evening isolated (%)", True),
    ):
        component = components.get(key)
        value = (
            None
            if component is None
            else float(
                Decimal(str(100 * (1 - component if complement else component))).quantize(
                    Decimal("0.1"), rounding=ROUND_HALF_UP
                )
            )
        )
        metric("Key findings", label, value, "No stored value for this score component.")

    coverage = payload.coverage_map
    rows.append(("Coverage map", "Measure", coverage.metric_label))
    if coverage.empty_reason:
        rows.append(("Coverage map", "Reason", coverage.empty_reason))
    for area in coverage.data:
        rows.append(("Coverage map", f"{area.area_name} ({area.area_code})", area.value))

    rows.append(("Bands", "Mode", bands.mode))
    lowest_bands = [row for row in bands.band_totals if 1 <= row.band <= 2]
    missing_population = next((row for row in lowest_bands if row.people is None), None)
    if bands.empty or not any(row.band > 0 for row in bands.band_totals) or missing_population:
        metric(
            "Bands",
            "People in lowest two bands",
            None,
            (missing_population.people_reason if missing_population else bands.empty_reason)
            or "No classified band totals are stored.",
        )
    else:
        rows.append(
            (
                "Bands",
                "People in lowest two bands",
                sum(row.people for row in lowest_bands if row.people is not None),
            )
        )
    if bands.mode == "mixed":
        metric(
            "Bands",
            "Travel-time areas",
            bands.n_travel_time,
            "The stored mixed classification does not supply a travel-time area count.",
        )
    metric(
        "Bands", "People", None if bands.empty else bands.people, bands.people_reason or band_reason
    )
    metric(
        "Bands",
        payload.area_noun,
        None if bands.empty else bands.n_areas,
        bands.empty_reason or "No area count is stored for this scope.",
    )
    metric(
        "Bands",
        "Share in worst two bands (%)",
        bands.pct_worst_two,
        bands.pct_worst_two_reason or band_reason,
    )
    share = bands.population_with_area_stop_share
    metric(
        "Bands",
        "Population in areas with a stop (%)",
        None if share is None else share * 100,
        bands.population_with_area_stop_reason or band_reason,
    )
    for item, value in (
        ("Formula", bands.formula),
        ("Narrative", bands.narrative),
        ("Hansen note", bands.hansen_note),
        ("Map aggregation", bands.map_aggregation),
        ("Unmatched note", bands.unmatched_note),
    ):
        if value:
            rows.append(("Bands", item, value))
    if bands.unmatched_areas:
        rows.append(("Bands", "Unmatched areas", bands.unmatched_areas))
        metric(
            "Bands", "Unmatched people", bands.unmatched_people, bands.unmatched_note or band_reason
        )
    for row in bands.band_totals:
        metric("Band totals", f"{row.label} · people", row.people, row.people_reason or band_reason)
        rows.append(("Band totals", f"{row.label} · areas", row.n_areas))
    for unit, field in (("People", "people"), ("Areas", "n_areas")):
        for row in bands.people_by_band_decile:
            decile = row.imd_decile if row.imd_decile is not None else "unlinked"
            item = f"Band {row.band} · decile {decile}"
            section = f"{unit} by band and {payload.decile_noun} decile"
            value = row.people if field == "people" else row.n_areas
            metric(section, item, value, row.people_reason or band_reason)
    if bands.map.data:
        label = bands.map.metric_label or "Band map value"
        for area in bands.map.data:
            item = f"{area.area_name} ({area.area_code}) · {label}"
            metric("Band map", item, area.value, area.value_reason or band_reason)
    note = median.reason if isinstance(median, (NullField, PartialField)) else reach.note
    rows.extend(
        [
            ("Reach", "Available", reach.available),
            ("Reach", "Status", reach.status.value),
            ("Reach", "Destination type", reach.dest_type),
            ("Reach", "Cutoff (minutes)", reach.cutoff),
        ]
    )
    if reach.reference_date:
        rows.append(("Reach", "Routing reference date", reach.reference_date))
    if reach.input_fingerprint:
        rows.append(("Reach", "Routing input fingerprint", reach.input_fingerprint))
    metric("Reach", "Median destinations", median.value, note or "No median is available.")
    metric(
        "Reach", "Covered origins", reach.n_areas, note or "No covered-origin count is available."
    )
    if note:
        rows.append(("Reach", "Note", note))
    if reach.available:
        rows.extend(("Reach distribution", row.bin, row.n) for row in reach.histogram)
        rows.extend(("Reach ranked origins", row.lsoa, row.value) for row in reach.ranked)
    if studio := payload.studio:
        rows.append(("Studio", "Job", studio.job_id))
        before, after = studio.score_before, studio.score_after
        change = after - before if before is not None and after is not None else None
        for label, value, reason in (
            ("Mode", studio.mode, _STUDIO_MISSING),
            ("Score before", before, _STUDIO_MISSING),
            ("Score after", after, _STUDIO_MISSING),
            ("Change", change, "Change requires both scores."),
            ("People gained", studio.people_gained, _STUDIO_MISSING),
            ("People lost", studio.people_lost, _STUDIO_MISSING),
        ):
            metric("Studio", label, value, reason)
        rows.extend(
            [
                ("Studio", "Areas analysed", studio.n_areas),
                ("Studio", "Label", studio.label),
                ("Studio", "Patch JSON", json.dumps(studio.patch, sort_keys=True)),
            ]
        )
        if studio.narrative:
            rows.append(("Studio", "Narrative", studio.narrative))
        if studio.default_region_note:
            rows.append(("Studio", "Scope note", studio.default_region_note))
        for decile in studio.deciles:
            cohort = f"{payload.decile_noun} decile {decile.imd_decile}"
            metric(
                "Studio decile",
                f"{cohort} · People gained",
                decile.people_gained,
                decile.people_gained_reason or _STUDIO_MISSING,
            )
            metric(
                "Studio decile",
                f"{cohort} · People lost",
                decile.people_lost,
                decile.people_lost_reason or _STUDIO_MISSING,
            )
        for area in studio.areas:
            name = (
                f"{area.name} ({area.area})" if area.name and area.name != area.area else area.area
            )
            metric(
                "Studio area", f"{name} · Baseline coverage", area.covered_before, _STUDIO_MISSING
            )
            metric("Studio area", f"{name} · After coverage", area.covered_after, _STUDIO_MISSING)
            metric(
                "Studio area",
                f"{name} · Change in people covered",
                area.delta_people,
                "The run does not supply a population change for this area.",
            )
    rows.extend(("Caveat", "Research note", caveat) for caveat in payload.caveats)
    return rows


def pack_csv(payload: ResearchPack) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Section", "Item", "Value"])
    writer.writerows(pack_rows(payload))
    return buf.getvalue()


def human_cell(section: str, item: str, value: Cell) -> str:
    if value is None:
        return "Unavailable"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if section == "Reach" and item == "Status":
        if value == ReachStatus.MIXED_SNAPSHOT:
            return "Mixed snapshots"
        return str(value).replace("_", " ").capitalize()
    return str(value)


def pack_tables(payload: ResearchPack) -> list[tuple[str, list[tuple[str, str]]]]:
    return [
        (section, [(item, human_cell(section, item, value)) for _, item, value in rows])
        for section, rows in groupby(pack_rows(payload), key=lambda row: row[0])
    ]


def pack_html(payload: ResearchPack) -> str:
    esc = html.escape
    tables = []
    for section, rows in pack_tables(payload):
        body = "".join(
            f'<tr><th scope="row">{esc(item)}</th><td>{esc(value)}</td></tr>'
            for item, value in rows
            if value
        )
        tables.append(
            f'<h2>{esc(section)}</h2><table aria-label="{esc(section)}">'
            f'<thead><tr><th scope="col">Item</th><th scope="col">Value</th></tr></thead>'
            f"<tbody>{body}</tbody></table>"
        )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{esc(payload.title)} — {esc(payload.place)}</title>
  <style>
    body {{ font-family: Georgia, serif; margin: 2rem auto; max-width: 48rem;
      color: #141311; padding: 0 1rem; }}
    table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; }}
    th, td {{ border: 1px solid #888; padding: 0.35rem 0.5rem;
      text-align: left; overflow-wrap: anywhere; }}
    tr {{ break-inside: avoid; }}
    @media print {{ body {{ margin: 1rem; }} }}
  </style>
</head>
<body>
  <h1>{esc(payload.title)}</h1>
  <p>{esc(payload.place)} · Research pack, not a statutory submission.</p>
  {"".join(tables)}
</body>
</html>
"""
