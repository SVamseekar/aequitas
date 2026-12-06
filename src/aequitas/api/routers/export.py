"""Scoped research-pack and dimension exports."""

from __future__ import annotations

import re
from typing import Annotated, Literal

import duckdb
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from aequitas.api.auth.dependencies import require_session
from aequitas.api.deps import country_warehouse
from aequitas.api.models.sections import SectionEvidence, SectionScope
from aequitas.api.routers.studio import read_job
from aequitas.api.services.export_pack import (
    ResearchPack,
    pack_csv,
    pack_html,
    pack_payload,
    pack_tables,
)
from aequitas.api.services.export_pdf import evidence_pdf, field_text
from aequitas.api.services.reach_scope import current_reach_scope
from aequitas.api.services.section_evidence import query_section_evidence
from aequitas.api.services.warehouse import DIMENSION_PREFIXES

router = APIRouter(tags=["export"])


def _build_pdf(dimension: str, sections: list[SectionEvidence], scope: SectionScope) -> bytes:
    evidence = []
    for section in sections:
        rows = []
        if section.reach_status is not None:
            rows.append(("Reach status", section.reach_status.value.replace("_", " ")))
        groups = [("", section.fields), ("Chart / ", section.chart_fields)]
        if section.appraisal:
            appraisal_label = f"{section.appraisal.kind.title()} appraisal / "
            groups.append((appraisal_label, section.appraisal.fields))
        if section.scheme_screen:
            groups.append(("Scheme screen / ", section.scheme_screen.fields))
        for prefix, fields in groups:
            for pointer, field in fields.items():
                label = " / ".join(
                    key.replace("~1", "/").replace("~0", "~").replace("_", " ").title()
                    for key in pointer.strip("/").split("/")
                )
                rows.append((prefix + label, field_text(field)))
        evidence.append((section.section_id.replace("_", " ").title(), rows, section.narrative))
    return evidence_pdf(
        f"Aequitas — {dimension.replace('_', ' ').title()}",
        f"Country: {scope.country.title()} | Region: {scope.region} "
        f"| Area type: {scope.urban_rural} | Network: {scope.pack or 'current'} "
        f"| Mode: {scope.mode}",
        "Policy analysis tool only. This report does not constitute official guidance.",
        evidence,
    )


async def _studio_export_session(
    request: Request, studio_job: str | None = Query(None)
) -> dict | None:
    return await require_session(request) if studio_job else None


def _studio_export_job(
    session: Annotated[dict | None, Depends(_studio_export_session)],
    studio_job: str | None = Query(None),
) -> dict | None:
    if studio_job:
        assert session is not None
        return read_job(studio_job, session)
    return None


def _research_pack(
    job: Annotated[dict | None, Depends(_studio_export_job)],
    db: Annotated[duckdb.DuckDBPyConnection | None, Depends(country_warehouse)],
    region: str = Query("all"),
    urban_rural: str = Query("all"),
    dest_type: str = Query("jobs", pattern="^(jobs|gp|school)$"),
    cutoff: int = Query(45),
    country: str = Query("england"),
    pack: str | None = Query(None),
    as_of: str | None = Query(None),
    mode: Literal["bus", "all"] = Query("bus"),
) -> ResearchPack:
    if mode == "all" and (job is not None or country not in {"netherlands", "france"}):
        raise HTTPException(400, "The all-mode research pack is unavailable for this selection.")
    if job is not None:
        result = job.get("result") if job["status"] == "done" else None
        if (
            not result
            or not result.get("ok")
            or not result.get("areas")
            or (result.get("n_areas") or 0) <= 0
        ):
            raise HTTPException(404, "No computed Studio impact to export.")
        patch = job["patch"]
        if (patch["country"], patch["region"], patch["urban_rural"]) != (
            country,
            region,
            urban_rural,
        ):
            raise HTTPException(400, "The Studio result belongs to a different scope.")
    return pack_payload(
        db,
        region=region,
        urban_rural=urban_rural,
        dest_type=dest_type,
        cutoff=cutoff if cutoff in (15, 30, 45) else 45,
        country=country,
        pack=pack or as_of,
        mode=mode,
        studio_job=job,
    )


def _pinned_research_pack(
    payload: Annotated[ResearchPack, Depends(_research_pack)],
    snapshot_id: Annotated[str, Query(pattern="^[0-9a-f]{64}$")],
) -> ResearchPack:
    if payload.snapshot_id != snapshot_id:
        raise HTTPException(
            409,
            detail={
                "code": "research_snapshot_changed",
                "message": "Research evidence changed. Refresh the preview before downloading.",
            },
        )
    return payload


def _download(
    body: bytes, extension: str, media_type: str, name: str, *, inline: bool = False
) -> StreamingResponse:
    filename = re.sub(r"[^a-zA-Z0-9_-]", "_", name)
    disposition = "inline" if inline else "attachment"
    return StreamingResponse(
        iter([body]),
        media_type=media_type,
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'{disposition}; filename="{filename}.{extension}"',
        },
    )


def _pack_filename(payload: ResearchPack) -> str:
    scope = payload.filter
    return f"aequitas_research_pack_{scope.region}_{scope.urban_rural}"


@router.get(
    "/export/pack.json",
    dependencies=[Depends(current_reach_scope)],
    response_model_exclude_unset=True,
)
def review_research_pack(
    payload: Annotated[ResearchPack, Depends(_research_pack)],
    response: Response,
) -> ResearchPack:
    response.headers["Cache-Control"] = "no-store"
    return payload


@router.get(
    "/export/pack.csv",
    dependencies=[Depends(current_reach_scope)],
)
def export_research_pack_csv(
    payload: Annotated[ResearchPack, Depends(_pinned_research_pack)],
) -> StreamingResponse:
    return _download(pack_csv(payload).encode(), "csv", "text/csv", _pack_filename(payload))


@router.get(
    "/export/pack.html",
    dependencies=[Depends(current_reach_scope)],
)
def export_research_pack_html(
    payload: Annotated[ResearchPack, Depends(_pinned_research_pack)],
) -> StreamingResponse:
    return _download(
        pack_html(payload).encode(), "html", "text/html", _pack_filename(payload), inline=True
    )


@router.get(
    "/export/pack.pdf", dependencies=[Depends(require_session), Depends(current_reach_scope)]
)
def export_research_pack_pdf(
    payload: Annotated[ResearchPack, Depends(_pinned_research_pack)],
) -> StreamingResponse:
    pdf = evidence_pdf(
        payload.title,
        payload.place,
        "Research pack, not a statutory submission.",
        [(section, rows, "") for section, rows in pack_tables(payload)],
    )
    return _download(pdf, "pdf", "application/pdf", _pack_filename(payload))


@router.get(
    "/export/{dimension}",
    dependencies=[Depends(require_session), Depends(current_reach_scope)],
)
async def export_dimension_pdf(
    dimension: str,
    db: Annotated[duckdb.DuckDBPyConnection | None, Depends(country_warehouse)],
    region: str = Query("all"),
    urban_rural: str = Query("all"),
    country: str = Query("england"),
    pack: str | None = Query(None),
    as_of: str | None = Query(None),
    mode: Literal["bus", "all"] = Query("bus"),
) -> StreamingResponse:
    """Generate a PDF report for a dimension + filter combination."""
    if dimension not in DIMENSION_PREFIXES:
        raise HTTPException(400, f"Unknown dimension: {dimension}")
    scope = SectionScope(
        country=country, region=region, urban_rural=urban_rural, mode=mode, pack=pack or as_of
    )
    evidence = query_section_evidence(db, dimension, scope)
    if mode == "all" and evidence.scope.mode != "all":
        raise HTTPException(400, "All-mode dimension evidence is unavailable for this selection.")
    pdf = _build_pdf(dimension, evidence.sections, scope)
    return _download(pdf, "pdf", "application/pdf", f"aequitas_{dimension}_{region}_{urban_rural}")
