"""OpenAPI models for the read-only dashboard endpoints."""

from typing import Any

from pydantic import BaseModel, ConfigDict


class ScoreComponent(BaseModel):
    id: str
    label: str
    design_weight: float
    weight_used: float
    value: float | None
    missing: bool


class ScoreFilter(BaseModel):
    region: str
    urban_rural: str


class ScoreResponse(BaseModel):
    score: float | None
    components: list[ScoreComponent]
    dropped: list[str]
    n_areas: int | None
    note: str | None
    formula: str
    filter: ScoreFilter
    pack_id: str | None = None
    coverage_basis: str | None = None
    coverage_label: str | None = None
    coverage_note: str | None = None


class TimePoint(BaseModel):
    pack_id: str
    as_of: str
    value: float | None
    n_areas: int | None
    current: bool = False


class TimeSeriesResponse(BaseModel):
    country: str
    region: str
    urban_rural: str
    metric: str
    area_noun: str
    points: list[TimePoint]
    one_date: bool
    empty: bool
    empty_reason: str | None
    note: str
    current: str | None = None


class PackDateRow(BaseModel):
    model_config = ConfigDict(extra="allow")

    pack_id: str
    as_of: str
    current: bool = False
    score: float | None = None
    pct_400m: float | None = None
    n_areas: int | None = None


class CountryPacks(BaseModel):
    packReady: bool
    regions: list[dict[str, Any]] | None = None
    dates: list[PackDateRow]


class PacksResponse(BaseModel):
    england: CountryPacks
    ireland: CountryPacks
    netherlands: CountryPacks
    france: CountryPacks


class OpsRegionRow(BaseModel):
    code: str
    name: str
    n_updates: int
    n_with_delay: int
    n_late: int
    n_skipped: int
    pct_late: float | None


class OpsImdRow(BaseModel):
    imd_decile: int
    n_updates: int
    n_with_delay: int
    n_late: int
    pct_late: float | None


class OpsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    country: str
    empty: bool
    empty_reason: str | None
    window_start: str
    window_end: str
    window_note: str
    late_threshold_seconds: int
    late_threshold_note: str
    n_entities: int
    n_updates: int
    n_with_delay: int
    n_late: int
    n_early: int
    n_on_time: int
    pct_late: float | None
    pct_early: float | None
    n_skipped: int
    n_cancelled: int
    n_static_routes: int | None
    n_routes_with_update: int
    coverage_pct: float | None
    coverage_sentence: str
    vintage: str
    feeds: list[dict[str, Any]]
    by_region: list[OpsRegionRow]
    by_imd_decile: list[OpsImdRow]
    n_gtfs_rt_listed: int | None = None
    n_sampled: int | None = None
    skipped_n: int | None = None


class MapArea(BaseModel):
    area_code: str
    area_name: str
    value: float


class MapResponse(BaseModel):
    geography: str
    metric_label: str
    data: list[MapArea]
    empty: bool
    empty_reason: str | None
    title_count: int | None = None


class DestinationSource(BaseModel):
    available: bool
    rows: int
    path: str | None
    source: str | None = None


class OfficialDistances(BaseModel):
    available: bool
    rows: int
    path: str
    columns: list[str]


class FacilityCoverage(BaseModel):
    available: bool
    n_areas: int
    n_within_400m: int
    people_share: float | None
    path: str
    note: str | None = None


class DestinationsResponse(BaseModel):
    country: str
    destinations: dict[str, DestinationSource]
    official_distances: OfficialDistances | None
    facility_400m: dict[str, FacilityCoverage]
    note: str | None
