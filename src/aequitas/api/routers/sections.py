"""Sections router — GET /api/sections."""

from __future__ import annotations

from typing import Annotated

import duckdb
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError

from aequitas.api.deps import country_warehouse
from aequitas.api.models.sections import SectionScope, SectionsResponse
from aequitas.api.services.section_evidence import query_section_evidence

router = APIRouter(tags=["sections"])


@router.get("/sections", response_model=SectionsResponse)
def get_sections(
    db: Annotated[duckdb.DuckDBPyConnection | None, Depends(country_warehouse)],
    dimension: str = Query(..., description="Section dimension ID"),
    region: str = Query("all", description="Country-specific region code or 'all'"),
    urban_rural: str = Query("all", description="'all', 'urban', or 'rural'"),
    country: str = Query("england"),
    mode: str | None = Query(None, description="bus | all"),
    pack: str | None = Query(None),
    as_of: str | None = Query(None),
) -> SectionsResponse:
    """Return the selected pack's sections and their typed evidence."""
    try:
        scope = SectionScope(
            country=country.strip().lower(),
            region=region,
            urban_rural=urban_rural,
            mode=mode if mode in {"bus", "all"} else "bus",
            pack=(pack or as_of or "").strip() or None,
        )
    except ValidationError as exc:
        raise HTTPException(
            404, "Unknown country. No fallback to another country's results."
        ) from exc
    return query_section_evidence(db, dimension, scope)
