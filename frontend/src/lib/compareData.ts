import type { FieldState, ReachResult, ReachStatus, ScoreResponse, SectionsResponse } from '@/api/types'
import { evidenceNumber, missingEvidence, sectionMetric } from '@/components/evidence/evidenceFields'
import { reachField, reachStatus, type reachRequestFailure } from '@/components/reach/reachEvidence'
import type { CompareMetricId } from './compareLabels'

type ReachFailure = ReturnType<typeof reachRequestFailure>
type SideReach = { data: ReachResult } | { failure: ReachFailure }

export interface CompareSide {
  access: SectionsResponse
  service: SectionsResponse
  score: ScoreResponse
  reach: SideReach
  equity: SectionsResponse
}

type CompareStatus = ReachStatus | ReachFailure['status'] | FieldState['state']
export type MetricEvidence = { field: FieldState; status: CompareStatus; reason?: string }

export function sideValues(bundle: CompareSide | undefined): Record<CompareMetricId, MetricEvidence> {
  const metric = (field: FieldState): MetricEvidence => ({
    field, status: field.state, reason: 'reason' in field ? field.reason : undefined,
  })
  const sectionField = (sections: SectionsResponse | undefined, id: string, key: string) => {
    const section = sections?.sections.find(item => item.section_id === id)
    return metric(section ? sectionMetric({ ...section, chart_data: section.chart_data ?? {} }, key)
      : missingEvidence('This exhibit is unavailable for the selected scope.'))
  }
  const reach = bundle?.reach
  const failure = reach && 'failure' in reach ? reach.failure : undefined
  const data = reach && 'data' in reach ? reach.data : undefined
  const jobs = failure ? missingEvidence(failure.reason) : reachField(data, 'median')
  const score = bundle?.score.score
  return {
    pct_within_400m: sectionField(bundle?.access, 'a3_walking_distance', 'pct_covered'),
    evening_isolated: sectionField(bundle?.service, 'b2_operating_hours', 'pct_evening_isolated'),
    in_country_score: metric(score != null && Number.isFinite(score)
      ? { state: 'value', value: score } : missingEvidence(bundle?.score.note ?? undefined)),
    jobs_45: {
      field: jobs,
      status: failure?.status ?? reachStatus(data),
      reason: 'reason' in jobs ? jobs.reason : data?.note ?? undefined,
    },
    gini: sectionField(bundle?.equity, 'f1_gini', 'gini'),
  }
}

export const plotValue = (metric: MetricEvidence) => evidenceNumber(metric.field) ?? null

export function compareCsvValues(a: MetricEvidence, b: MetricEvidence) {
  const bounds = (field: FieldState) => 'low' in field ? [field.low, field.high] : [null, null]
  return [
    plotValue(a), plotValue(b), ...bounds(a.field), ...bounds(b.field),
    a.status, b.status, a.reason, b.reason,
  ]
}
export const compareDefinitions: Record<CompareMetricId, string> = {
  in_country_score: 'Points · 0–100 · available score components',
  pct_within_400m: '% of population · within 400 m of a stop',
  evening_isolated: '% of areas · no service after 19:00',
  gini: '0–1 · inequality in service distribution',
  jobs_45: 'Destination points · median reachable within 45 minutes',
}
export const compareShortLabels: Record<CompareMetricId, string> = {
  in_country_score: 'In-country score', pct_within_400m: 'Population within 400 m',
  evening_isolated: 'Evening isolated areas', gini: 'Service inequality Gini', jobs_45: 'Access within 45 minutes',
}
export const compareUnits: Record<CompareMetricId, string> = {
  in_country_score: 'Points · 0–100', pct_within_400m: '% of population',
  evening_isolated: '% of areas · after 19:00', gini: '0–1', jobs_45: 'Median destination points',
}
