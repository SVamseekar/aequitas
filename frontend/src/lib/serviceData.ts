import type { SectionItem } from '@/api/types'

export const finiteObservation = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value)
export function roundDisplay(value: unknown, digits: number): number | undefined {
  if (!finiteObservation(value)) return undefined
  // Python rounded exact halfway values to even when creating the older packs.
  const halfway = Math.abs(value) * 2 ** (digits + 1)
  if (Number.isSafeInteger(halfway) && halfway % 2 === 1) {
    const scale = 10 ** digits
    return Math.round(value * scale / 2) * 2 / scale
  }
  return Number(value.toFixed(digits))
}
export function formatMaxDigits(value: number, maxDigits: number, grouping = true): string {
  const rounded = roundDisplay(value, maxDigits) ?? value
  return rounded.toLocaleString('en-GB', { maximumFractionDigits: maxDigits, useGrouping: grouping })
}

export function displayedDistributionSkew(stats: Record<string, unknown>): string | undefined {
  const { mean, median, std, skew_label: label } = stats
  if (typeof label !== 'string') return undefined
  const values = [mean, median, std].map(value => roundDisplay(value, 2))
  if (!values.every(finiteObservation)) return label
  const [displayedMean, displayedMedian, displayedStd] = values.map(value => Math.round(value * 100))
  const difference = 5 * (displayedMean - displayedMedian)
  if (displayedStd === 0) return 'approximately symmetric'
  if (difference > displayedStd) return 'right-skewed (positive)'
  if (difference < -displayedStd) return 'left-skewed (negative)'
  return 'approximately symmetric'
}
export const serviceNumber = (value: unknown, digits = 0) => finiteObservation(value) ? value.toLocaleString('en-GB', { minimumFractionDigits: digits, maximumFractionDigits: digits }) : '—'

/** Null/NaN/non-finite (e.g. no GTFS reference date for that day type) reads "Unavailable", never 0. */
export const serviceObservation = (value: unknown, digits = 0, suffix = '') =>
  finiteObservation(value) ? `${serviceNumber(value, digits)}${suffix}` : 'Unavailable'

export function serviceClock(value: unknown): string {
  if (!finiteObservation(value) || value < 0) return '—'
  const minutes = Math.round(value), day = Math.floor(minutes / 1440)
  return `${String(Math.floor(minutes % 1440 / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}${day ? ` (+${day}d)` : ''}`
}

export function operatingHours(chart: Record<string, unknown>) {
  const categories = Array.isArray(chart.categories) ? chart.categories as string[] : []
  const series = Array.isArray(chart.series) ? chart.series as { name: string; values?: unknown[]; data?: unknown[] }[] : []
  const first = series.find(row => row.name === 'First service (min)')
  const last = series.find(row => row.name === 'Last service (min)')
  return categories.map((label, index) => ({ label, first: (first?.values ?? first?.data)?.[index], last: (last?.values ?? last?.data)?.[index] }))
}

export interface RankedRoute { route_short_name: string; agency_name?: string; n_trips_per_day: number; primary_region?: string }
export function rankedRoutes(section: SectionItem, lowest: boolean): RankedRoute[] {
  const raw = section.stats[lowest ? 'bottom_routes' : 'top_routes']
  if (!Array.isArray(raw)) return []
  return (raw as RankedRoute[]).filter(row => typeof row.route_short_name === 'string' && finiteObservation(row.n_trips_per_day))
    .sort((a, b) => lowest ? a.n_trips_per_day - b.n_trips_per_day : b.n_trips_per_day - a.n_trips_per_day)
}
