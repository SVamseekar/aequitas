import type { FieldState, SectionItem } from '@/api/types'
import { evidenceText, nestedEvidence } from '@/components/evidence/evidenceFields'
import { evidenceReason } from '@/components/fieldState/fieldState'
import { evidenceGroup, evidenceList, type EvidenceGroup } from './scenarioEvidenceFields'

function indexed(group: EvidenceGroup, key: string) {
  const raw = group.record[key]
  return evidenceGroup(nestedEvidence(group.fields, '/' + key), Array.isArray(raw) ? { ...raw } : {})
}

export function governanceChart(section: SectionItem) {
  const chart = evidenceGroup(section.chart_fields, section.chart_data, evidenceReason(section.stats))
  const stats = evidenceGroup(section.fields, section.stats)
  const categories = indexed(chart, 'categories')
  const labels = Object.keys(categories.fields ?? {}).length ? Object.keys(categories.fields ?? {}).length
    : Object.keys(categories.record).length
  const data = evidenceList(nestedEvidence(chart.fields, '/data'), chart.record.data)
  const chartRows = evidenceList(nestedEvidence(stats.fields, '/chart_rows'), stats.record.chart_rows)
  const series = evidenceList(nestedEvidence(chart.fields, '/series'), chart.record.series)
  const rows = [...(data.length ? data : chartRows)].map(row => ({
    id: String(row.index), name: evidenceText(row.read('label', 'area_name', 'name', 'area_code')) ?? `Area ${row.index + 1}`,
    field: row.read('value'),
  }))
  if (rows.length) return rows
  return series.flatMap(row => {
    const observations = row.has('data') || Object.keys(nestedEvidence(row.fields, '/data')).length
      ? indexed(row, 'data') : indexed(row, 'values')
    const group = evidenceText(row.read('name', 'label'))
    return Array.from({ length: labels }, (_, index) => {
      const category = evidenceText(categories.read(String(index))) ?? `Area ${index + 1}`
      return { id: `${row.index}/${index}`, name: series.length > 1 && group ? `${category} · ${group}` : category,
        field: observations.read(String(index)) }
    })
  })
}

export function governanceTiers(section: SectionItem, stats: EvidenceGroup) {
  const labels = evidenceGroup(nestedEvidence(stats.fields, '/tier_labels'), stats.record.tier_labels)
  const chart = governanceChart(section)
  const named = evidenceGroup(nestedEvidence(stats.fields, '/tiers'), stats.record.tiers)
  const keys = new Set([...Object.keys(named.record), ...Object.keys(named.fields ?? {}).map(pointer =>
    pointer.slice(1).replaceAll('~1', '/').replaceAll('~0', '~'),
  )])
  if (keys.size) return [...keys].map(name => ({ id: name, name, field: named.read(name) }))

  const tiers = [1, 2, 3].flatMap((number, index) => stats.has(`n_tier${number}`) ? [{
    id: String(number),
    name: evidenceText(labels.read(String(number))) ?? chart[index]?.name ?? `Tier ${number}`,
    field: stats.read(`n_tier${number}`),
  }] : chart[index] ? [chart[index]] : [])
  if (stats.has('n_unclassified')) tiers.push({
    id: 'unclassified', name: 'Unclassified', field: stats.read('n_unclassified'),
  })
  return tiers.length ? tiers : chart
}

export function gaugeObservation(field: FieldState) {
  return field.state === 'value' && typeof field.value === 'number' && Number.isFinite(field.value) ? field.value : undefined
}
