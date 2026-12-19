"""Typed evidence for scoped warehouse exhibits."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from aequitas.analytics.appraisal import Country
from aequitas.api.models.reach import ReachStatus
from aequitas.api.models.responses import SectionItem

Scalar = str | int | float | bool


class ValueField(BaseModel):
    state: Literal["value"]
    value: Scalar


class RangeField(BaseModel):
    state: Literal["range"]
    low: int | float
    high: int | float


class NullField(BaseModel):
    state: Literal["null"]
    value: None
    reason: str


class PartialField(BaseModel):
    state: Literal["partial"]
    value: Scalar | None
    low: int | float | None
    high: int | float | None
    reason: str


type FieldState = Annotated[
    ValueField | RangeField | NullField | PartialField,
    Field(discriminator="state"),
]
FieldStates = dict[str, FieldState]


class SectionScope(BaseModel):
    country: Country
    region: str
    urban_rural: str
    mode: Literal["bus", "all"] | None = Field(
        description="Applied mode. Null when the warehouse offers no mode filter."
    )
    pack: str | None


class SchemeScreen(BaseModel):
    section_id: str = Field(description="Short identifier supplied by the scheme screen producer.")
    exhibit_id: str = Field(description="Canonical exhibit for the screen.")
    scope: SectionScope
    fields: FieldStates = Field(description="Stored screen fields keyed by JSON Pointer.")
    row_exhibits: dict[str, str] = Field(
        description="Exhibits for short IDs in comparison rows and rankings."
    )


class SectionAppraisal(BaseModel):
    kind: Literal["reviewed", "indicative", "unavailable"]
    fields: FieldStates = Field(description="Appraisal evidence keyed by JSON Pointer.")


class SectionEvidence(SectionItem):
    fields: FieldStates = Field(description="Statistics and combined ranges keyed by JSON Pointer.")
    chart_fields: FieldStates = Field(
        description="Chart fields keyed by JSON Pointer with array indices."
    )
    scheme_screen: SchemeScreen | None
    appraisal: SectionAppraisal | None
    reach_status: ReachStatus | None


class SectionsResponse(BaseModel):
    dimension: str
    sections: list[SectionEvidence]
    scope: SectionScope
