from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class HeadlineStat(BaseModel):
    value: float | None
    label: str
    severity: str  # "high", "medium", "low"


class DimensionOverview(BaseModel):
    id: str
    name: str
    headline_stat: HeadlineStat
    summary: str
    route: str


class OverviewResponse(BaseModel):
    dimensions: list[DimensionOverview]
    built_at: str | None = None
    score: float | None = None
    score_note: str | None = None
    score_n_areas: int | None = None
    score_dropped: list[str] = Field(default_factory=list)


class SectionItem(BaseModel):
    section_id: str
    dimension: str
    stats: dict[str, Any]
    chart_data: dict[str, Any]
    narrative: str
    suppressed: bool


class LsoaResponse(BaseModel):
    rows: list[dict[str, Any]]
    total: int


class ProvenanceResponse(BaseModel):
    metric_id: str
    value: float | None
    formula: str
    inputs: dict[str, Any]
    source_files: list[str]
    description: str | None = None
    notebook: str | None = None
    input_values: dict[str, Any] | None = None
