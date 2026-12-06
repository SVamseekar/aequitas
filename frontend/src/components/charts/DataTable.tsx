import { useState } from 'react'
import { FieldValue } from '@/components/fieldState/FieldValue'
import { fieldNumber, fieldText, readField } from '@/components/fieldState/fieldState'
import { chartTableData } from './chartTableData'
import { formatMaxDigits, roundDisplay } from '@/lib/serviceData'
import { formatPearsonCoefficient, pearsonChartCountry } from '@/lib/pearsonPresentation'
import { isHhi, isPercentageMap } from './chartPrecision'

const PAGE_SIZE = 25

export function DataTable({ chartData, fallback = 'No data available' }: {
  chartData: Record<string, unknown>
  fallback?: string
}) {
  const { rows, columns, labels, unit, reason, fieldReasons } = chartTableData(chartData)
  const [requestedPage, setPage] = useState(0)
  const pageCount = Math.ceil(rows.length / PAGE_SIZE)
  const page = Math.min(requestedPage, Math.max(0, pageCount - 1))
  const start = page * PAGE_SIZE
  const title = fieldText(chartData.title) ?? 'Chart data'
  if (!rows.length || !columns.length) {
    return <p className="text-sm text-foreground"><FieldValue state={{ kind: 'null', reason: reason ?? fallback }} /></p>
  }

  return <>
    <div className="overflow-x-auto focus-visible:outline-2 focus-visible:outline-ring" tabIndex={0} role="region" aria-label={`${title} table`}>
      <table className="min-w-full text-sm border border-border">
        <caption className="sr-only">{title}</caption>
        <thead className="bg-muted">
          <tr>{columns.map(col => (
            <th key={col} scope="col" className="px-3 py-2 text-left font-medium border-b border-border">
              {labels[col] ?? col.replaceAll('_', ' ')}
            </th>
          ))}</tr>
        </thead>
        <tbody>
          {rows.slice(start, start + PAGE_SIZE).map((row, index) => (
            <tr key={start + index} className={String(row.Scenario ?? '').includes('My Custom Scenario') ? 'bg-primary/10 font-semibold border-b border-border' : 'border-b border-border'}>
              {columns.map(col => {
                const raw = row[col]
                const boxValue = chartData.type === 'box_violin' && ['min', 'q1', 'median', 'q3', 'max', 'outliers'].includes(col)
                const valueUnit = fieldText(row.unit) ?? unit ?? ''
                const colContext = `${labels[col] ?? ''} ${valueUnit} ${title} ${chartData.type === 'kpi_tiles' ? fieldText(row.label) ?? '' : ''}`
                const scalarDigits = boxValue ? 2 : col === 'value'
                  ? (isHhi(colContext) || (chartData.type === 'choropleth' && isPercentageMap(chartData.color_mode)) ? 1
                    : /readiness|0[–-]100/i.test(colContext) ? 2 : undefined)
                  : undefined
                const value = Array.isArray(raw)
                  ? raw.filter(fieldNumber).map(item => boxValue ? roundDisplay(item, 2) : item).join(', ')
                  : raw
                const state = readField({ ...row, [col]: value }, col, {
                  reason: fieldText(fieldReasons[col]),
                  fallbackReason: reason,
                  unit: ['value', 'band'].includes(col) || boxValue
                    ? fieldText(row.unit) ?? unit : undefined,
                })
                const Cell = ['label', 'name', 'id', 'Scenario'].includes(col) ? 'th' : 'td'
                return <Cell key={col} scope={Cell === 'th' ? 'row' : undefined} className="px-3 py-2 text-left align-top">
                  {chartData.type === 'gauge' && !(col in row) ? null : <FieldValue state={state} format={
                    col === 'r' ? value => formatPearsonCoefficient(value, pearsonChartCountry(chartData))
                      : scalarDigits === undefined ? undefined : value => fieldNumber(value) ? formatMaxDigits(value, scalarDigits) : String(value)
                  } />}
                </Cell>
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
    {pageCount > 1 && <div className="flex flex-wrap items-center gap-2 py-2">
      <p role="status">{start + 1}–{Math.min(start + PAGE_SIZE, rows.length)} of {rows.length} rows</p>
      <button type="button" className="app-panel-button" disabled={page === 0} onClick={() => setPage(page - 1)}>Previous rows</button>
      <button type="button" className="app-panel-button" disabled={page + 1 >= pageCount} onClick={() => setPage(page + 1)}>Next rows</button>
    </div>}
  </>
}

export function ChartDataDisclosure({ chartData }: { chartData: Record<string, unknown> }) {
  const [opened, setOpened] = useState(false)
  return <details className="mt-2 text-sm text-foreground" onToggle={event => {
    if (event.currentTarget.open) setOpened(true)
  }}>
    <summary className="cursor-pointer rounded px-1 py-2 font-medium focus-visible:outline-2 focus-visible:outline-ring">View data table</summary>
    {opened && <DataTable chartData={chartData} />}
  </details>
}
