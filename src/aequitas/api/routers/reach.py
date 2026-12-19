"""GET /api/reach — 15/30/45 destination counts for the Access exhibit."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from aequitas.api.models.reach import ReachBandsResponse, ReachResult
from aequitas.api.models.readouts import DestinationsResponse
from aequitas.api.services.reach_scope import current_reach_scope

router = APIRouter(tags=["reach"], dependencies=[Depends(current_reach_scope)])


@router.get("/reach", response_model=ReachResult, response_model_exclude_unset=True)
def get_reach(
    dest_type: str = Query("jobs", pattern="^(jobs|gp|school)$"),
    cutoff: int = Query(45),
    region: str = Query("all"),
    urban_rural: str = Query("all"),
    country: str = Query("england"),
    mode: str = Query("bus", pattern="^(bus|all)$"),
) -> ReachResult:
    if cutoff not in (15, 30, 45):
        cutoff = 45
    from aequitas.api.services.reach_query import read_reach

    return read_reach(dest_type, cutoff, region, urban_rural, country=country, mode=mode)


@router.get("/destinations", responses={200: {"model": DestinationsResponse}})
def get_destinations(country: str = Query("england")) -> dict:
    from aequitas.analytics.destinations import COUNTRIES, destinations_inventory
    from aequitas.core.config import PipelineConfig

    if country not in COUNTRIES:
        country = "england"
    return destinations_inventory(PipelineConfig().processed_dir, country)


@router.get("/reach/bands", responses={200: {"model": ReachBandsResponse}})
def get_reach_bands(
    region: str = Query("all"),
    urban_rural: str = Query("all"),
    country: str = Query("england"),
    mode: str = Query("bus", pattern="^(bus|all)$"),
) -> dict:
    from aequitas.api.services.reach_query import query_bands

    return query_bands(region, urban_rural, country=country, mode=mode)
