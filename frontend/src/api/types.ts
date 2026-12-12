// Generated from FastAPI OpenAPI. Run npm run api:types to regenerate.

export type CountryPacks = {
  "packReady": boolean
  "regions"?: Array<Record<string, unknown>> | null
  "dates": Array<PackDateRow>
}

export type DestinationSource = {
  "available": boolean
  "rows": number
  "path": string | null
  "source"?: string | null
}

export type DestinationsResponse = {
  "country": string
  "destinations": Record<string, DestinationSource>
  "official_distances": OfficialDistances | null
  "facility_400m": Record<string, FacilityCoverage>
  "note": string | null
}

export type DimensionOverview = {
  "id": string
  "name": string
  "headline_stat": HeadlineStat
  "summary": string
  "route": string
}

export type FacilityCoverage = {
  "available": boolean
  "n_areas": number
  "n_within_400m": number
  "people_share": number | null
  "path": string
  "note"?: string | null
}

export type FieldState = ValueField | RangeField | NullField | PartialField

export type HeadlineStat = {
  "value": number | null
  "label": string
  "severity": string
}

export type LsoaResponse = {
  "rows": Array<Record<string, unknown>>
  "total": number
}

export type MapArea = {
  "area_code": string
  "area_name": string
  "value": number
}

export type MapResponse = {
  "geography": string
  "metric_label": string
  "data": Array<MapArea>
  "empty": boolean
  "empty_reason": string | null
  "title_count"?: number | null
}

export type NullField = {
  "state": "null"
  "value": null
  "reason": string
}

export type OfficialDistances = {
  "available": boolean
  "rows": number
  "path": string
  "columns": Array<string>
}

export type OpsImdRow = {
  "imd_decile": number
  "n_updates": number
  "n_with_delay": number
  "n_late": number
  "pct_late": number | null
}

export type OpsRegionRow = {
  "code": string
  "name": string
  "n_updates": number
  "n_with_delay": number
  "n_late": number
  "n_skipped": number
  "pct_late": number | null
}

export type OpsResponse = {
  "country": string
  "empty": boolean
  "empty_reason": string | null
  "window_start": string
  "window_end": string
  "window_note": string
  "late_threshold_seconds": number
  "late_threshold_note": string
  "n_entities": number
  "n_updates": number
  "n_with_delay": number
  "n_late": number
  "n_early": number
  "n_on_time": number
  "pct_late": number | null
  "pct_early": number | null
  "n_skipped": number
  "n_cancelled": number
  "n_static_routes": number | null
  "n_routes_with_update": number
  "coverage_pct": number | null
  "coverage_sentence": string
  "vintage": string
  "feeds": Array<Record<string, unknown>>
  "by_region": Array<OpsRegionRow>
  "by_imd_decile": Array<OpsImdRow>
  "n_gtfs_rt_listed"?: number | null
  "n_sampled"?: number | null
  "skipped_n"?: number | null
  [key: string]: unknown
}

export type OverviewResponse = {
  "dimensions": Array<DimensionOverview>
  "built_at"?: string | null
  "score"?: number | null
  "score_note"?: string | null
  "score_n_areas"?: number | null
  "score_dropped"?: Array<string>
}

export type PackDateRow = {
  "pack_id": string
  "as_of": string
  "current"?: boolean
  "score"?: number | null
  "pct_400m"?: number | null
  "n_areas"?: number | null
  [key: string]: unknown
}

export type PacksResponse = {
  "england": CountryPacks
  "ireland": CountryPacks
  "netherlands": CountryPacks
  "france": CountryPacks
}

export type PartialField = {
  "state": "partial"
  "value": string | number | boolean | null
  "low": number | null
  "high": number | null
  "reason": string
}

export type ProvenanceResponse = {
  "metric_id": string
  "value": number | null
  "formula": string
  "inputs": Record<string, unknown>
  "source_files": Array<string>
  "description"?: string | null
  "notebook"?: string | null
  "input_values"?: Record<string, unknown> | null
}

export type RangeField = {
  "state": "range"
  "low": number
  "high": number
}

export type ReachBandArea = {
  "area_code": string
  "area_name": string
  "value": number | null
  "people"?: number | null
  "value_reason"?: string | null
  "imd_decile"?: number | null
  "why"?: string | null
  "hover"?: string | null
}

export type ReachBandMap = {
  "geography": string
  "data": Array<ReachBandArea>
  "metric_label"?: string | null
  "color_mode"?: string | null
  "aggregation"?: string | null
}

export type ReachBandRow = {
  "band": number
  "imd_decile": number | null
  "people": number | null
  "n_areas": number
  "people_reason"?: string | null
}

export type ReachBandsResponse = {
  "empty": boolean
  "empty_reason": string | null
  "mode": string
  "n_travel_time"?: number | null
  "n_service"?: number | null
  "label"?: string | null
  "not_tfl_ptal": boolean
  "hansen_available": boolean
  "hansen_note"?: string | null
  "map": ReachBandMap
  "people_by_band_decile": Array<ReachBandRow>
  "band_totals": Array<ReachBandTotal>
  "n_areas": number
  "people": number | null
  "people_reason"?: string | null
  "pct_worst_two": number | null
  "pct_worst_two_reason"?: string | null
  "narrative": string
  "formula": string
  "geographies_with_times": Array<string>
  "coverage_400m_share"?: number | null
  "population_with_area_stop_share"?: number | null
  "population_with_area_stop_reason"?: string | null
  "map_aggregation"?: string | null
  "unmatched_people"?: number | null
  "unmatched_areas"?: number | null
  "unmatched_note"?: string | null
}

export type ReachBandTotal = {
  "band": number
  "label": string
  "people": number | null
  "n_areas": number
  "people_reason"?: string | null
}

export type ReachBin = {
  "bin": string
  "n": number
}

export type ReachRankedArea = {
  "lsoa": string
  "value": number
}

export type ReachResult = {
  "available": boolean
  "geographies": Array<string>
  "dest_type": string
  "cutoff": number
  "median": number | null
  "n_areas": number | null
  "histogram": Array<ReachBin>
  "ranked": Array<ReachRankedArea>
  "note": string | null
  "region_name"?: string | null
  "unit"?: string | null
  "status": ReachStatus
  "reference_date"?: string | null
  "input_fingerprint"?: string | null
}

export type ReachStatus = "available" | "partial" | "mixed_snapshot" | "invalid_snapshot" | "missing_data" | "empty_scope" | "mode_unavailable" | "classification_unavailable"

export type ResearchPack = {
  "title": string
  "not_statutory_bsip": boolean
  "place": string
  "filter": ResearchScope
  "area_noun": string
  "decile_noun": string
  "vintages": Record<string, string>
  "score": ScoreResponse
  "coverage_map": MapResponse
  "bands": ReachBandsResponse
  "reach": ReachResult
  "studio": StudioPack | null
  "caveats": Array<string>
  "snapshot_id": string
}

export type ResearchScope = {
  "country": string
  "region": string
  "urban_rural": string
  "pack": string | null
  "mode": "bus" | "all"
}

export type SchemeScreen = {
  /** Short identifier supplied by the scheme screen producer. */
  "section_id": string
  /** Canonical exhibit for the screen. */
  "exhibit_id": string
  "scope": SectionScope
  /** Stored screen fields keyed by JSON Pointer. */
  "fields": Record<string, FieldState>
  /** Exhibits for short IDs in comparison rows and rankings. */
  "row_exhibits": Record<string, string>
}

export type ScoreComponent = {
  "id": string
  "label": string
  "design_weight": number
  "weight_used": number
  "value": number | null
  "missing": boolean
}

export type ScoreFilter = {
  "region": string
  "urban_rural": string
}

export type ScoreResponse = {
  "score": number | null
  "components": Array<ScoreComponent>
  "dropped": Array<string>
  "n_areas": number | null
  "note": string | null
  "formula": string
  "filter": ScoreFilter
  "pack_id"?: string | null
  "coverage_basis"?: string | null
  "coverage_label"?: string | null
  "coverage_note"?: string | null
}

export type SectionAppraisal = {
  "kind": "reviewed" | "indicative" | "unavailable"
  /** Appraisal evidence keyed by JSON Pointer. */
  "fields": Record<string, FieldState>
}

export type SectionEvidence = {
  "section_id": string
  "dimension": string
  "stats": Record<string, unknown>
  "chart_data": Record<string, unknown>
  "narrative": string
  "suppressed": boolean
  /** Statistics and combined ranges keyed by JSON Pointer. */
  "fields": Record<string, FieldState>
  /** Chart fields keyed by JSON Pointer with array indices. */
  "chart_fields": Record<string, FieldState>
  "scheme_screen": SchemeScreen | null
  "appraisal": SectionAppraisal | null
  "reach_status": ReachStatus | null
}

export type SectionScope = {
  "country": "england" | "ireland" | "netherlands" | "france"
  "region": string
  "urban_rural": string
  /** Applied mode. Null when the warehouse offers no mode filter. */
  "mode": "bus" | "all" | null
  "pack": string | null
}

export type SectionsResponse = {
  "dimension": string
  "sections": Array<SectionEvidence>
  "scope": SectionScope
}

export type StudioArea = {
  "area": string
  "name"?: string | null
  "covered_before"?: boolean | null
  "covered_after"?: boolean | null
  "delta_people"?: number | null
}

export type StudioDecile = {
  "imd_decile": number
  "people_gained": number | null
  "people_lost": number | null
  "people_gained_reason"?: string | null
  "people_lost_reason"?: string | null
}

export type StudioPack = {
  "job_id": string
  "mode": string | null
  "note": string | null
  "score_before": number | null
  "score_after": number | null
  "people_gained": number | null
  "people_lost": number | null
  "n_areas": number
  "deciles": Array<StudioDecile>
  "areas": Array<StudioArea>
  "patch": Record<string, unknown>
  "label": string
  "narrative"?: string | null
  "default_region_note"?: string | null
}

export type TimePoint = {
  "pack_id": string
  "as_of": string
  "value": number | null
  "n_areas": number | null
  "current"?: boolean
}

export type TimeSeriesResponse = {
  "country": string
  "region": string
  "urban_rural": string
  "metric": string
  "area_noun": string
  "points": Array<TimePoint>
  "one_date": boolean
  "empty": boolean
  "empty_reason": string | null
  "note": string
  "current"?: string | null
}

export type ValueField = {
  "state": "value"
  "value": string | number | boolean
}

export interface DashboardResponses {
  "/overview": OverviewResponse
  "/sections": SectionsResponse
  "/reach": ReachResult
  "/reach/bands": ReachBandsResponse
  "/destinations": DestinationsResponse
  "/export/pack.json": ResearchPack
  "/score": ScoreResponse
  "/time": TimeSeriesResponse
  "/ops": OpsResponse
  "/packs": PacksResponse
  "/map": MapResponse
  "/provenance/{metric_id}": ProvenanceResponse
  "/lsoa/{table}": LsoaResponse
}

// Presentation fixtures and synthetic errors can omit the additive evidence fields.

type OptionalEvidence<T, Keys extends keyof T> = Omit<T, Keys> & Partial<Pick<T, Keys>>

export type SectionItem = OptionalEvidence<SectionEvidence, "fields" | "chart_fields" | "scheme_screen" | "appraisal" | "reach_status">

export type ReachResponse = OptionalEvidence<ReachResult, "status">

/** One route left out of the frequency rankings (`stats.on_demand_routes`). */
export interface OnDemandRoute {
  route_id: string
  route_short_name: string
  reason: string
}

/** `scenario.population_geography`: set when the population ignores the area filters. */
export type PopulationGeography = 'national'
