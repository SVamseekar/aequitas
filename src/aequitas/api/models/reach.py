"""Reach payload and availability shared by the API and section evidence."""

from enum import StrEnum

from pydantic import BaseModel


class ReachStatus(StrEnum):
    AVAILABLE = "available"
    PARTIAL = "partial"
    MIXED_SNAPSHOT = "mixed_snapshot"
    INVALID_SNAPSHOT = "invalid_snapshot"
    MISSING_DATA = "missing_data"
    EMPTY_SCOPE = "empty_scope"
    MODE_UNAVAILABLE = "mode_unavailable"
    CLASSIFICATION_UNAVAILABLE = "classification_unavailable"


class ReachBin(BaseModel):
    bin: str
    n: int


class ReachRankedArea(BaseModel):
    lsoa: str
    value: float


class ReachResponse(BaseModel):
    available: bool
    geographies: list[str]
    dest_type: str
    cutoff: int
    median: float | None
    n_areas: int | None
    histogram: list[ReachBin]
    ranked: list[ReachRankedArea]
    note: str | None
    region_name: str | None = None
    unit: str | None = None


class ReachResult(ReachResponse):
    status: ReachStatus
    reference_date: str | None = None
    input_fingerprint: str | None = None


class ReachBandRow(BaseModel):
    band: int
    imd_decile: int | None
    people: float | None
    n_areas: int
    people_reason: str | None = None


class ReachBandTotal(BaseModel):
    band: int
    label: str
    people: float | None
    n_areas: int
    people_reason: str | None = None


class ReachBandArea(BaseModel):
    area_code: str
    area_name: str
    value: float | None
    people: float | None = None
    value_reason: str | None = None
    imd_decile: int | None = None
    why: str | None = None
    hover: str | None = None


class ReachBandMap(BaseModel):
    geography: str
    data: list[ReachBandArea]
    metric_label: str | None = None
    color_mode: str | None = None
    aggregation: str | None = None


class ReachBandsResponse(BaseModel):
    empty: bool
    empty_reason: str | None
    mode: str
    n_travel_time: int | None = None
    n_service: int | None = None
    label: str | None = None
    not_tfl_ptal: bool
    hansen_available: bool
    hansen_note: str | None = None
    map: ReachBandMap
    people_by_band_decile: list[ReachBandRow]
    band_totals: list[ReachBandTotal]
    n_areas: int
    people: float | None
    people_reason: str | None = None
    pct_worst_two: float | None
    pct_worst_two_reason: str | None = None
    narrative: str
    formula: str
    geographies_with_times: list[str]
    coverage_400m_share: float | None = None
    population_with_area_stop_share: float | None = None
    population_with_area_stop_reason: str | None = None
    map_aggregation: str | None = None
    unmatched_people: float | None = None
    unmatched_areas: int | None = None
    unmatched_note: str | None = None
