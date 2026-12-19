import type { FieldState, PopulationGeography, SectionItem } from '@/api/types'
import {
  evidenceField, evidenceNumber, evidenceText, humanFieldName, nestedEvidence, type EvidenceFields, type EvidenceMetric,
} from '@/components/evidence/evidenceFields'
import { evidenceReason, fieldNumber, fieldPointer, fieldRecord } from '@/components/fieldState/fieldState'

export function evidenceGroup(fields: EvidenceFields | undefined, legacy: unknown, reason?: string) {
  const record = fieldRecord(legacy)
  const gap = (keys: string[]) => keys.find(key => fieldPointer([key]) in (fields ?? {}))
    ?? keys.find(key => key in record || key in fieldRecord(record.unavailable))
  return {
    fields,
    record,
    has: (...keys: string[]) => gap(keys) !== undefined,
    read: (key: string, ...aliases: string[]) => evidenceField(fields, gap([key, ...aliases]) ?? key, record, reason),
    range: (key: string, low: string, high: string): FieldState => {
      const typed = fields?.[fieldPointer([key])]
      if (typed) return typed
      const lowField = evidenceField(fields, low, record, reason)
      const highField = evidenceField(fields, high, record, reason)
      const lower = evidenceNumber(lowField)
      const upper = evidenceNumber(highField)
      const reasons = Array.from(new Set([lowField, highField].flatMap(field => 'reason' in field ? [field.reason] : [])))
      if (lower !== undefined && upper !== undefined && lower > upper) {
        return { state: 'null', value: null, reason: 'The supplied lower bound exceeds the upper bound.' }
      }
      if (lower !== undefined && upper !== undefined && !reasons.length) return { state: 'range', low: lower, high: upper }
      if (lower !== undefined || upper !== undefined) return {
        state: 'partial', value: null, low: lower ?? null, high: upper ?? null,
        reason: reasons.join(' ') || 'The selected pack supplies only one endpoint.',
      }
      if (gap([low, high])) return { state: 'null', value: null, reason: reasons.join(' ') }
      return evidenceField(fields, key, record, reason)
    },
  }
}
export type EvidenceGroup = ReturnType<typeof evidenceGroup>

export function evidenceList(fields: EvidenceFields | undefined, legacy: unknown) {
  const stored = Array.isArray(legacy) ? legacy : []
  const indices = new Set(stored.map((_, index) => index))
  Object.keys(fields ?? {}).forEach(pointer => {
    const index = pointer.split('/')[1]
    if (/^\d+$/.test(index)) indices.add(Number(index))
  })
  return Array.from(indices).sort((a, b) => a - b).map(index => ({
    index, ...evidenceGroup(nestedEvidence(fields, '/' + index), stored[index]),
  }))
}

export function groupMetrics(group: EvidenceGroup,
  rows: ReadonlyArray<readonly [key: string, label: string, unit?: string, options?: Partial<EvidenceMetric>]>): EvidenceMetric[] {
  return rows.filter(([key]) => group.has(key)).map(([key, label, unit, options]) => ({
    label, field: group.read(key), unit, grouping: !key.endsWith('_year'), ...options,
  }))
}

export function topLevelMetrics(group: EvidenceGroup, exclude: readonly string[] = []): EvidenceMetric[] {
  const keys = new Set([
    ...Object.keys(group.record),
    ...Object.keys(group.fields ?? {}).flatMap(pointer => /^\/[^/]+$/.test(pointer)
      ? [pointer.slice(1).replaceAll('~1', '/').replaceAll('~0', '~')] : []),
  ])
  return [...keys].flatMap(key => {
    const legacy = group.record[key]
    if (exclude.includes(key) || (!group.fields?.[fieldPointer([key])] && legacy != null && typeof legacy === 'object')) return []
    return [{ label: humanFieldName(key), field: group.read(key), grouping: !key.endsWith('_year') }]
  })
}

/** Say so when a scenario population ignores the selected area filters. */
export function targetPopulationLabel(target: EvidenceGroup): string {
  const national: PopulationGeography = 'national'
  return evidenceText(target.read('population_geography')) === national ? 'Target population (national)' : 'Target population'
}

export const scenarioExhibits: Record<string, string> = {
  ps1: 'ps1_freq_restoration',
  ps2: 'ps2_evening_extension',
  ps3: 'ps3_drt_rural',
  ps4: 'ps4_franchise',
}

const defaultCurrencies: Record<string, string> = { england: 'GBP', ireland: 'EUR', netherlands: 'EUR', france: 'EUR' }

export function scenarioEvidence(section: SectionItem, country?: string) {
  const stats = evidenceGroup(section.fields, section.stats)
  const target = evidenceGroup(nestedEvidence(section.fields, '/scenario'), section.stats.scenario, evidenceReason(section.stats))
  const legacyAppraisal = fieldRecord(section.stats.appraisal ?? target.record.appraisal)
  const appraisal = evidenceGroup(section.appraisal?.fields, legacyAppraisal)
  const legacyScreen = fieldRecord(section.stats.scheme_screen)
  const screen = evidenceGroup(section.scheme_screen?.fields, legacyScreen)
  const screenUnit = evidenceText(screen.read('unit'))
  const currency = evidenceText(appraisal.read('currency')) ?? evidenceText(target.read('currency'))
    ?? evidenceText(stats.read('currency')) ?? screenUnit?.match(/^(EUR|GBP)\b/)?.[1]
    ?? defaultCurrencies[section.scheme_screen?.scope.country ?? country ?? evidenceText(stats.read('country')) ?? '']
  const hasScreen = !!section.scheme_screen || Object.keys(legacyScreen).length > 0
  return { stats, target, screen, screenUnit, currency, hasScreen, legacyAppraisal, appraisal }
}

export function hasScenarioMark(field: FieldState) {
  return field.state !== 'null' && (('value' in field && fieldNumber(field.value)) ||
    ('low' in field && fieldNumber(field.low)) || ('high' in field && fieldNumber(field.high)))
}

const defaultLabels = ['Population affected', 'Population remaining']

export function populationEvidence(section: SectionItem) {
  const plot = evidenceGroup(nestedEvidence(section.chart_fields, '/proportion'), section.chart_data.proportion,
    evidenceReason(section.chart_data) ?? evidenceReason(section.stats) ?? 'No paired population is stored for this scope.')
  const groups = evidenceList(nestedEvidence(plot.fields, '/series'), plot.record.series)
  const categories = Array.isArray(plot.record.categories) ? { ...plot.record.categories } : {}
  const label = evidenceText(evidenceGroup(nestedEvidence(plot.fields, '/categories'), categories).read('0'))
  const rows = groups.flatMap((row, index) => {
    const key = Array.isArray(row.record.data) || row.fields?.['/data/0'] !== undefined ? 'data' : 'values'
    const series = row.record[key]
    const field = evidenceGroup(nestedEvidence(row.fields, '/' + key), Array.isArray(series) ? { ...series } : {},
      evidenceReason(row.record) ?? evidenceReason(plot.record) ?? evidenceReason(section.stats)).read('0')
    const name = evidenceText(row.read('name', 'label')) ?? defaultLabels[index] ?? 'Population'
    return [{ name, field, index }]
  })
  return { rows, label, reason: evidenceReason(plot.record) ?? evidenceReason(section.chart_data)
    ?? evidenceReason(section.stats) ?? 'No paired population is stored for this scope.' }
}

