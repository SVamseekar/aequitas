import { coveragePresentation } from '@/lib/coverage'

export const TIME_METRICS = [
  { id: 'score', label: 'In-country score', unit: '/ 100', digits: 1 },
  { id: 'pct_400m', label: '% within 400 m', unit: '%', digits: 1 },
  { id: 'evening_isolated_pct', label: 'Evening isolated %', unit: '%', digits: 1 },
  { id: 'mean_sqi', label: 'Mean SQI', unit: '/ 100', digits: 2 },
] as const

export function timeMetric(params: URLSearchParams, country: string) {
  const selection = TIME_METRICS.find(metric => metric.id === params.get('metric')) ?? TIME_METRICS[0]
  return { ...selection, label: selection.id === 'pct_400m' ? coveragePresentation(country).shortLabel : selection.label }
}
