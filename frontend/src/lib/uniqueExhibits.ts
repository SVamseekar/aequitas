import type { SectionItem } from "@/api/types"
import { EVIDENCE_VIEWS, evidenceView } from "./evidenceViews"

const CORRELATION_MATRIX_ID = "d1_coverage_deprivation"
const CORRELATION_SCATTER_IDS = new Set([
  "d2_coverage_unemployment",
  "d3_coverage_car",
  "d4_coverage_elderly",
  "d5_coverage_income",
  "d9a_health_access",
  "d9b_employment_access",
  "d9c_crime_access",
  "d9d_environment_access",
  "d9e_barriers_access",
])

const EQUITY_KEEP = new Set(["f1_gini", "f2_disparity_ratio", "f3_ethnic_access", "f5_rural_penalty"])
const ACCESS_KEEP = new Set(["a3_walking_distance", "a5_service_deserts", "a6_urban_rural_gap"])
const NETWORK_KEEP = new Set(["c1_route_length", "c2_stops_per_route", "c3_operator_hhi", "c6_route_archetypes"])
const ECONOMY_KEEP = new Set(["j1_economic_value", "j2_bcr", "j3_carbon"])

const IRELAND_ACCESS_KEEP = new Set([
  "a1_route_density",
  "a2_stop_density",
  "a3_walking_distance",
  "a4_coverage_equity",
  "a5_service_deserts",
  "a6_urban_rural_gap",
  "a7_investment_gap",
  "a8_coverage_prediction",
])
const IRELAND_EQUITY_KEEP = new Set(["f1_gini", "f2_disparity_ratio", "f3_ethnic_access", "f5_rural_penalty", "f6_equitable_regions"])
const IRELAND_NETWORK_KEEP = new Set([
  "c1_route_length",
  "c2_stops_per_route",
  "c3_operator_hhi",
  "c4_urban_rural_routes",
  "c5_length_vs_frequency",
  "c6_route_archetypes",
  "c7_network_topology",
])
const IRELAND_ECONOMY_KEEP = new Set(["j1_economic_value", "j2_bcr", "j3_carbon", "j4_investment_priority"])

/** Keep unique exhibits per question — warehouse still holds every metric. */
export function selectUniqueSections(
  dimensionId: string,
  sections: SectionItem[],
  country = "england",
): SectionItem[] {
  const ireland = country === "ireland" || country === "netherlands" || country === "france"
  if (dimensionId === "correlations") {
    if (country === "france") return scopedExhibits(dimensionId, sections, "all")
    if (ireland) {
      const matrix = sections.filter((s) => s.section_id === "d7_deprivation_urban_rural")
      const scatter = sections.filter((s) => s.section_id === CORRELATION_MATRIX_ID)
      const extra = sections.filter((s) => s.section_id === "d8_feature_importance")
      const omits = sections.filter((s) => s.stats?.omit).slice(0, 1)
      return [...matrix, ...scatter, ...extra, ...omits]
    }
    const matrix = sections.filter((s) => s.section_id === CORRELATION_MATRIX_ID)
    const scatter = sections.find(
      (s) => CORRELATION_SCATTER_IDS.has(s.section_id) && !s.stats?.omit,
    )
    const extra = sections.filter(
      (s) => s.section_id.startsWith("g") || s.section_id === "d6_transport_poverty" || s.section_id === "d8_feature_importance",
    )
    return [...matrix, ...(scatter ? [scatter] : []), ...extra]
  }
  if (dimensionId === "equity") {
    return sections.filter((s) => (ireland ? IRELAND_EQUITY_KEEP : EQUITY_KEEP).has(s.section_id))
  }
  if (dimensionId === "accessibility") {
    const filtered = sections.filter((s) => (ireland ? IRELAND_ACCESS_KEEP : ACCESS_KEEP).has(s.section_id))
    if (country === "france") {
      const order = [
        "a3_walking_distance",
        "a5_service_deserts",
        "a4_coverage_equity",
        "a6_urban_rural_gap",
        "a1_route_density",
        "a2_stop_density",
        "a7_investment_gap",
        "a8_coverage_prediction",
      ]
      const byId = new Map(filtered.map((s) => [s.section_id, s]))
      return order.map((id) => byId.get(id)).filter((s): s is SectionItem => Boolean(s))
    }
    return filtered
  }
  if (dimensionId === "route_network") {
    const keep = ireland ? IRELAND_NETWORK_KEEP : NETWORK_KEEP
    const filtered = sections.filter((s) => keep.has(s.section_id))
    if (country === "netherlands" || country === "france") {
      const order = [
        "c3_operator_hhi",
        "c1_route_length",
        "c2_stops_per_route",
        "c4_urban_rural_routes",
        "c5_length_vs_frequency",
        "c6_route_archetypes",
        "c7_network_topology",
      ]
      const byId = new Map(filtered.map((s) => [s.section_id, s]))
      return order.map((id) => byId.get(id)).filter((s): s is SectionItem => Boolean(s))
    }
    return filtered
  }
  if (country === "france" && dimensionId === "service_quality") {
    const order = [
      "b3_weekend_penalty",
      "b1_frequency",
      "b2_operating_hours",
      "b4_route_frequency",
      "b5_frequency_deprivation",
    ]
    const byId = new Map(sections.map((s) => [s.section_id, s]))
    return order.map((id) => byId.get(id)).filter((s): s is SectionItem => Boolean(s))
  }
  if ((country === "netherlands" || country === "france") && dimensionId === "scenarios") {
    const order = [
      "ps5_scenario_comparison",
      "ps1_freq_restoration",
      "ps2_evening_extension",
      "ps3_drt_rural",
      "ps4_franchise",
    ]
    const byId = new Map(sections.map((s) => [s.section_id, s]))
    return order.map((id) => byId.get(id)).filter((s): s is SectionItem => Boolean(s))
  }
  if (dimensionId === "economic") {
    return sections.filter((s) => (ireland ? IRELAND_ECONOMY_KEEP : ECONOMY_KEEP).has(s.section_id))
  }
  if (ireland && dimensionId === "bus_services_act") {
    return sections.filter((s) => s.section_id !== "bsa2_operator_concentration")
  }
  return sections
}

export function isUrbanDrtEmpty(sectionId: string, urbanRural: string): boolean {
  return canonicalExhibitId("scenarios", sectionId) === "ps3_drt_rural" && urbanRural === "urban"
}

export function isLondonRural(region: string, urbanRural: string): boolean {
  return region === "E12000007" && urbanRural === "rural"
}

/** Drop only the DRT card on an urban filter — keep the rest of Scenarios. */
export function filterImpossibleSections(
  sections: SectionItem[],
  urbanRural: string,
): SectionItem[] {
  return sections.filter((s) => !isUrbanDrtEmpty(s.section_id, urbanRural))
}

/** Short producer IDs and existing exhibit URLs share the same catalogue. */
export function canonicalExhibitId(dimension: string, requested: string | null): string | null {
  if (!requested) return null
  const ids = (EVIDENCE_VIEWS[dimension] ?? []).flatMap(view => view.sections)
  return ids.find(id => id.startsWith(`${requested}_`)) ?? requested
}

export function scopedExhibits(dimension: string, sections: SectionItem[], areaType: string): SectionItem[] {
  const byId = new Map<string, SectionItem>()
  for (const section of filterImpossibleSections(sections, areaType)) {
    const id = canonicalExhibitId(dimension, section.section_id) ?? section.section_id
    if (!byId.has(id) || id === section.section_id) {
      byId.set(id, id === section.section_id ? section : { ...section, section_id: id })
    }
  }
  return [...byId.values()]
}

export function scopedEvidenceView(dimension: string, params: URLSearchParams) {
  const requested = canonicalExhibitId(dimension, params.get('view'))
  const exhibit = canonicalExhibitId(dimension, params.get('exhibit'))
  const views = EVIDENCE_VIEWS[dimension] ?? []
  const parent = views.find(view => exhibit && view.sections.includes(exhibit))
  return parent ? evidenceView(dimension, parent.id, exhibit) : evidenceView(dimension, requested)
}

export function requestedExhibitId(dimension: string, params: URLSearchParams): string | null {
  const id = canonicalExhibitId(dimension, params.get('exhibit') ?? params.get('view'))
  return (EVIDENCE_VIEWS[dimension] ?? []).some(view => id && view.sections.includes(id)) ? id : null
}

export function evidenceSearch(params: URLSearchParams, view: string): URLSearchParams {
  const next = new URLSearchParams(params)
  next.set('view', view)
  next.delete('exhibit')
  return next
}
