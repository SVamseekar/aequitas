import { evidenceReason, fieldNumber, fieldRecord, fieldText, isFieldEnvelope, readField, reasonFor } from '@/components/fieldState/fieldState'
import { hhiBandLabel, isHhi } from './chartPrecision'

export interface ChartTableData {
  rows: Record<string, unknown>[]
  columns: string[]
  labels: Record<string, string>
  unit?: string
  reason?: string
  fieldReasons: Record<string, unknown>
}

const rowsFrom = (value: unknown) => Array.isArray(value) ? value.map(fieldRecord) : []
const array = (value: unknown): unknown[] => Array.isArray(value) ? value : []

export function groupedRows(chart: Record<string, unknown>) {
  const flat = rowsFrom(chart.data)
  if (flat.some(row => 'group' in row) || !Array.isArray(chart.categories) || !Array.isArray(chart.series)) return flat
  return rowsFrom(chart.series).flatMap((series, seriesIndex) => {
    const values = array(series.values ?? series.data)
    return array(chart.categories).map((label, index) => ({
      label, group: series.name, value: values[index],
      ...(!fieldNumber(values[index]) ? {
        unavailable: { value: reasonFor(series, String(index)) ?? reasonFor(series, 'values')
          ?? reasonFor(chart, `series.${seriesIndex}.${index}`) ?? reasonFor(chart, 'series') },
      } : {}),
    }))
  })
}

export function chartTableData(chart: Record<string, unknown>): ChartTableData {
  const labels: Record<string, string> = { label: 'Label', group: 'Series', row: 'Row', column: 'Column' }
  const fieldReasons = { ...fieldRecord(chart.unavailable) }
  let rows = rowsFrom(chart.data ?? chart.groups ?? chart.features)
  let unit = fieldText(chart.unit)
  switch (chart.type) {
    case 'grouped_bar':
    case 'stacked_bar':
      rows = groupedRows(chart)
      labels.value = fieldText(chart.x_label) ?? 'Value'
      break
    case 'horizontal_bar':
    case 'histogram':
    case 'ecdf':
      labels.value = fieldText(chart.x_label) ?? 'Value'
      break
    case 'scatter_regression':
    case 'scatter_clusters':
      labels.x = fieldText(chart.x_label) ?? 'X'
      labels.y = fieldText(chart.y_label) ?? 'Y'
      rows = rows.map(row => ({ x: null, y: null, ...row }))
      break
    case 'heatmap': {
      const values = array(chart.values ?? chart.z)
      labels.value = chart.measure === 'population_400m_pct' ? 'Population within 400 m' : 'Value'
      if (chart.measure === 'population_400m_pct') unit = '%'
      rows = array(chart.y_labels).flatMap((row, y) => array(chart.x_labels).map((column, x) => ({
        row, column, value: array(values[y])[x],
        unavailable: { value: reasonFor(chart, `values.${y}.${x}`) ?? reasonFor(chart, 'values') ?? reasonFor(chart, 'z') },
      })))
      break
    }
    case 'lorenz_curve':
      rows = rowsFrom(chart.curve_points ?? chart.data)
      labels.x = 'Cumulative population share'
      labels.y = 'Cumulative service share'
      labels.cum_pop = 'Cumulative population share (0–1)'
      labels.cum_service = 'Cumulative service share (0–1)'
      break
    case 'shap_bar':
      rows = rowsFrom(chart.features).map(row => ({
        importance: null, ...row, reason: row.reason ?? row.note,
      }))
      labels.importance = 'Feature importance'
      fieldReasons.importance ??= reasonFor(chart, 'features')
      break
    case 'kpi_tiles':
      rows = rowsFrom(chart.tiles).map(row => ({
        value: null, ...row,
        unavailable: { value: reasonFor(row, 'value') ?? reasonFor(chart, String(row.label)) ?? reasonFor(chart, 'tiles') },
      }))
      fieldReasons.value ??= reasonFor(chart, 'tiles')
      break
    case 'gauge':
      rows = [
        ...rowsFrom(chart.markers),
        ...(Array.isArray(chart.markers) && chart.markers.length ? [] : [{ label: 'Selected value', value: chart.value }]),
        ...rowsFrom(chart.bands).map(({ label, min, max }) => ({
          label,
          band: isHhi(unit ?? '') && fieldNumber(min) && (max === null || fieldNumber(max))
            ? hhiBandLabel(min, max)
            : max === null && fieldNumber(min) ? `${min} and above` : { low: min, high: max },
        })),
      ]
      break
    case 'choropleth':
      labels.value = fieldText(chart.metric_label) ?? fieldText(chart.metric) ?? 'Value'
      break
    case 'box_violin':
      rows = rowsFrom(chart.groups ?? chart.data)
      Object.assign(labels, { min: 'Minimum', q1: '25th percentile', median: 'Median', q3: '75th percentile', max: 'Maximum', outliers: 'Outliers' })
      fieldReasons.median ??= reasonFor(chart, 'groups')
      break
  }
  const keys = array(chart.columns).filter((key): key is string => typeof key === 'string')
  const dataColumns = new Set(rows.flatMap(row => Object.keys(row)))
  const metadata = new Set(['reason', 'unavailable', 'unit', 'color', 'colour', 'color_hint'])
  const columns = [...new Set([...keys, ...dataColumns])].filter(key =>
    !metadata.has(key) && rows.some(row => key in row && (
      row[key] == null || typeof row[key] !== 'object' || isFieldEnvelope(row[key]) || Array.isArray(row[key])
    )),
  )
  return { rows, columns, labels, unit, fieldReasons, reason: evidenceReason(chart) }
}

/** Keep source intervals and missing values out of scalar marks. */
export function plotObservation(raw: unknown): unknown {
  if (!isFieldEnvelope(raw)) return raw
  const state = readField({ value: raw }, 'value')
  return state.kind === 'value' || state.kind === 'partial' ? state.value ?? null : null
}
